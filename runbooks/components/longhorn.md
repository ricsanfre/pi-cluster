# Longhorn Runbooks

Operational procedures for Longhorn storage, volume snapshots and backup space management.

## LONGHORN-001 Longhorn Snapshot and Backup Space Reclamation

<a id="runbook-longhorn-001"></a>
Runbook ID: `LONGHORN-001`
Owner: Platform Storage
Severity: `SEV-3` (proactive) or `SEV-2` when `/storage` is filling and `NodeFilesystemSpaceFillingUp` fires

Objective: Reclaim `/storage` space on Longhorn nodes when snapshot chains and orphaned
backup/snapshot objects pin deleted blocks, **without** deleting a recovery point that a live
Velero backup still needs.

Preconditions:
- `kubectl` access to the production context (`--context picluster-prod`).
- Confirmed that the alert is on `/storage` (Longhorn `defaultDataPath`), not `/` (container images
  live in `/var/lib/rancher/k3s/agent/containerd`; use `CLUSTER-016` for image cache).
- Explicit operator approval: deleting Longhorn snapshots/backups is permanent and removes recovery
  points.
- `jq` for the read-only inventory commands.
- Host SSH access for the per-replica `du` checks (e.g. `ssh node-hp-3`).

Key facts:

- Longhorn data lives on `/storage/replicas/<volume>-<replica>/`; snapshots are
  `volume-snap-<snapshot-name>.img` files next to `volume-head-*.img`. Deleting a snapshot merges
  its chain into the next entry and frees the blocks it pinned.
- Longhorn snapshots are `snapshots.longhorn.io` CRs. Longhorn backups are `backups.longhorn.io`
  CRs linked to a snapshot by `spec.snapshotName`; `status.backupCreatedAt` is the backup time.
- Velero's daily `full` schedule (`kubernetes/platform/velero/config/base/backup-schedule.yaml`) uses
  the `velero-longhorn-backup-vsc` VolumeSnapshotClass (`type: bak`, `deletionPolicy: Retain`). A
  retained `VolumeSnapshotContent` carries `status.snapshotHandle: bak://<volume>/backup-<id>` and
  the label `velero.io/backup-name`; its `VolumeSnapshot` carries the same backup-name label.
- **Do not classify by timestamp alone.** The Dec 6 19:39–19:46 Longhorn backups belong to the
  still-existing Velero backups `full-20261205085933` (Failed) and `full-20261206094644`
  (PartiallyFailed) even though their timestamps fall outside the Velero run windows. A backup is
  orphaned only when its Velero backup CR is gone / expired **and** no live `VolumeSnapshotContent`
  points at it.
- `spec.createSnapshot: false` + `status.markRemoved: true` snapshot CRs created during a backup are
  v1 engine cleanup placeholders (often the parent of `volume-head`). **Do not delete them
  manually**: they clear by themselves as adjacent snapshot chains merge (4 of 15 cleared during the
  2026-12-19 cleanup); re-check after the next backup.
- `auto-cleanup-when-delete-backup` was **false** during the 2026-12-19 cleanup (verified). PR #2193
  sets `autoCleanupSnapshotWhenDeleteBackup: true` in the Longhorn Helm values; until that change is
  reconciled, deleting a `backups.longhorn.io` CR removes the backup from the RustFS target but
  leaves its local `snapshots.longhorn.io` CR behind. Delete the backup CR, then its snapshot CR
  separately.
- Longhorn performs a block-reference GC when a backup is deleted: blocks still referenced by another
  backup stay in the RustFS target, so deleting an older incremental backup does not break newer
  backups of the same volume.
- **Longhorn 1.13.1 purge-limiter bug:** when `snapshot-heavy-task-concurrent-limit` denies a purge
  (per-node replica load), `snapshot_controller.go` returns `nil` without requeueing the snapshot
  CR. Bulk deletions such as the daily `snapshot-delete` job can leave most volumes stuck in
  `Deleting` with `status.error` empty and no further controller logs. The Helm values keep
  `snapshotHeavyTaskConcurrentLimit: 20` (max replicas/node is 19 on node-hp-3) so all volumes can
  start their purge; never trigger a global re-enqueue while the limit is still 5 (most volumes
  will be skipped again).
- Replication multiplies the cost: a snapshot size from `status.size` is per replica; most volumes
  here have `numberOfReplicas: 3`. The 2026-12-19 audit found the two largest chains on 10 GiB PVCs
  (Prometheus `pvc-77fe916d…` ~58.6 GiB/rep; Elasticsearch `pvc-5a194ccc…` ~33.5 GiB/rep).

Procedure:

1. Confirm the filesystem and the dominant consumer (read-only):

```bash
ssh node-hp-3 'df -BG / /storage'
kubectl --context picluster-prod -n longhorn-system get nodes.longhorn.io \
  -o custom-columns='NAME:.metadata.name,DISKSTATUS:.status.diskStatus' --no-headers
kubectl --context picluster-prod -n longhorn-system get volumes.longhorn.io \
  -o custom-columns='NAME:.metadata.name,SIZE:.spec.size,ACTUAL:.status.actualSize,REPLICAS:.spec.numberOfReplicas,NODE:.status.currentNodeID,ROBUSTNESS:.status.robustness' \
  --no-headers | sort -k3 -n | tail -10
ssh node-hp-3 'sudo -n du -sh /storage/replicas/* | sort -h | tail -15'
ssh node-hp-3 "sudo -n sh -c 'du -m /storage/replicas/<volume>-<replica>/*.img | sort -n'"
```

Volumes where `ACTUAL` is far above `SIZE` are pinned by snapshot chains. Cross-check the node's
image cache on `/` before blaming Longhorn (`CLUSTER-016`); images do not live on `/storage`.

2. Inventory snapshot/backup ownership (read-only). Do not delete anything until every candidate has
   been classified.

```bash
kubectl --context picluster-prod -n longhorn-system get snapshots.longhorn.io \
  -o custom-columns='NAME:.metadata.name,VOLUME:.spec.volume,CREATED:.metadata.creationTimestamp' --no-headers | wc -l
kubectl --context picluster-prod -n longhorn-system get backups.longhorn.io \
  -o custom-columns='NAME:.metadata.name,VOLUME:.metadata.labels.backup-volume,SNAPSHOT:.spec.snapshotName,STATE:.status.state,CREATED:.status.backupCreatedAt' --no-headers
kubectl --context picluster-prod -n velero get backups.velero.io \
  -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,START:.status.startTimestamp,COMPLETE:.status.completionTimestamp,EXPIRES:.status.expiration' --no-headers
kubectl --context picluster-prod get volumesnapshot -A \
  -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,CREATED:.metadata.creationTimestamp,BACKUP:.metadata.labels.velero\.io/backup-name' --no-headers
kubectl --context picluster-prod get volumesnapshotcontents \
  -o custom-columns='NAME:.metadata.name,CREATED:.metadata.creationTimestamp,DELETING:.metadata.deletionTimestamp,HANDLE:.status.snapshotHandle,BACKUP:.metadata.labels.velero\.io/backup-name' --no-headers
```

Classify each object:

- **Tracked** — snapshot is in `spec.snapshotName` of a `backups.longhorn.io` belonging to an
  existing Velero backup (time window or VSC `velero.io/backup-name`). Keep; these are the live
  recovery points, including `Failed`/`PartiallyFailed` backups still inside TTL.
- **Orphan Longhorn backup** — a `backups.longhorn.io` whose Velero backup (`velero.io/backup-name`
  on the matching VSC/VolumeSnapshot, or its creation window) no longer exists/expired. Delete the
  Longhorn backup (removes it from the RustFS backup target) and its stale `VolumeSnapshot` /
  `VolumeSnapshotContent`.
- **Unreferenced snapshot** — a `snapshots.longhorn.io` whose name is not any backup's
  `spec.snapshotName` and is not a VSC snapshot handle. These are abandoned snapshot attempts; safe
  to remove after a final check.
- **Placeholder** — `createSnapshot: false` + `status.markRemoved: true`; remove only if it persists
  across a backup cycle and is confirmed unreferenced.

Quick unreferenced-snapshot listing (then subtract VSC handles and placeholders manually):

```bash
comm -23 \
  <(kubectl --context picluster-prod -n longhorn-system get snapshots.longhorn.io -o json | jq -r '.items[].metadata.name' | sort) \
  <(kubectl --context picluster-prod -n longhorn-system get backups.longhorn.io -o json | jq -r '.items[].spec.snapshotName // empty' | sort)
```

3. Reclaim in small batches, after approval. Prefer the Longhorn UI or the corresponding Longhorn
   CR deletion; never edit a live volume, delete a PVC, or touch `longhorn-system` workloads.
   Verified sequence for one orphan Longhorn backup on 2026-12-19:

```bash
# 1. Remove the backup from the RustFS target (blocks shared with surviving backups are kept).
kubectl --context picluster-prod -n longhorn-system delete backups.longhorn.io <backup-name> --timeout=240s

# 2. Delete its local snapshot separately unless autoCleanupSnapshotWhenDeleteBackup already did
#    it (PR #2193); treat NotFound as success when Longhorn has already cleaned the snapshot.
kubectl --context picluster-prod -n longhorn-system delete snapshots.longhorn.io <snapshot-name> --timeout=240s

# 3. Remove the stale CSI objects (only after the Velero backup is gone).
kubectl --context picluster-prod -n <namespace> delete volumesnapshot <vs-name> --timeout=120s
kubectl --context picluster-prod delete volumesnapshotcontent <vsc-name> --timeout=120s
```

For a snapshot that belongs to no Longhorn backup or VSC, delete only step 2:

```bash
kubectl --context picluster-prod -n longhorn-system delete snapshots.longhorn.io <snapshot-name> --timeout=180s
```

If a stale `VolumeSnapshotContent` is stuck (`deletionTimestamp` set, finalizer
`snapshot.storage.kubernetes.io/volumesnapshotcontent-bound-protection`), the bound
`VolumeSnapshot` still exists: delete the `VolumeSnapshot` first, then the content — the
`deletionPolicy: Retain` class does not block VSC deletion once the VolumeSnapshot is gone (verified
2026-12-19). Never delete a Longhorn backup if its Velero backup still exists — retire that Velero
backup explicitly (`velero backup delete <name> --confirm`) before considering its Longhorn backups
orphaned.

4. Check retention cleanup so the problem does not come back:

```bash
kubectl --context picluster-prod -n velero get backups.velero.io \
  -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,EXPIRES:.status.expiration' --no-headers | sort -k3
```

Watch the next scheduled expiry and confirm its Longhorn backups/snapshots/VSCs actually disappear.
If they remain (known failure mode with `velero-longhorn-backup-vsc` `deletionPolicy: Retain` and
`type: bak`), stop relying on cleanup and open a design/PR fix rather than repeating manual
deletions.

Prevention in Git (PR #2193): `autoCleanupSnapshotWhenDeleteBackup: true` plus a daily
`snapshot-delete` `RecurringJob` (`groups: [default]`, `retentionPolicy: count-based`, `retain: 1`,
06:00 UTC), and `snapshotHeavyTaskConcurrentLimit: 20` to avoid the Longhorn 1.13.1 concurrent
limiter skip. After `longhorn-app` reconciles, expect at most one local snapshot per volume (plus
v1 `markRemoved` placeholders); verify the first 06:00 UTC run with `df -BG /storage` and a
`BACKUP-001` restore drill.

If a `snapshot-delete` run leaves snapshot CRs stuck in `Deleting` (no `status.error`, engine still
lists removed snapshots, no `Starting SnapshotPurge` logs for the volume), the limiter skipped
them. Re-enqueue **one volume at a time** so the node load stays below the limit:

```bash
# pick one deleting snapshot on the stuck volume and annotate it (harmless informer update)
VOL=pvc-5a194ccc-f164-4746-898a-396b9a1191b4
SN=$(kubectl --context picluster-prod -n longhorn-system get snapshots.longhorn.io \
  -l longhornvolume="$VOL" -o jsonpath='{range .items[?(@.metadata.deletionTimestamp)]}{.metadata.name}{"\n"}{end}' | head -1)
kubectl --context picluster-prod -n longhorn-system annotate snapshots.longhorn.io "$SN" \
  longhorn.io/purge-retry="$(date +%s)" --overwrite

# wait until this volume has no deleting snapshots (allow a few minutes for large volumes)
kubectl --context picluster-prod -n longhorn-system get snapshots.longhorn.io -l longhornvolume="$VOL" \
  -o json | jq '[.items[] | select(.metadata.deletionTimestamp)] | length'
```

The purge starts for that volume and its engine-status change re-enqueues the rest of the
volume's snapshots. 2026-12-20: 13 volumes cleared in seconds to ~3 min each; the 33 GiB ES volume
took several minutes (engine purge progress 13–40 %). Do not move to the next volume until the
current one reaches 0 deleting snapshots, and never annotate while a purge is already `in_progress`.

Verify:

- `ssh node-hp-3 'df -BG /storage'` shows recovered space; `NodeFilesystemSpaceFillingUp` clears.
  After the 2026-12-19 cleanup: hp-3 `/storage` 73 %→64 % used (48→63 GiB free); hp-1 68→64 GiB
  used, hp-2 97→83, node5 89→75 — about 48 GiB freed cluster-wide.
- `kubectl --context picluster-prod -n longhorn-system get volumes.longhorn.io` shows all volumes
  `attached`/`detached` as expected with `robustness=healthy` (19/19 after the cleanup).
- Longhorn pods ready; `kubectl --context picluster-prod -n longhorn-system get backuptargets.longhorn.io default`
  reports available after the 300 s poll.
- Remaining snapshot count should be `tracked backups + surviving placeholders` only; no
  unreferenced snapshots. (2026-12-19: 206 = 195 tracked + 11 placeholders; backups 218→211,
  VSC/VS 14→7.)
- Next Velero backup completes (`kubectl --context picluster-prod -n velero get backups.velero.io`).
- Node `Ready`, `DiskPressure=False`, no new `FailedMount`/volume events.

Rollback:

1. Snapshot and backup deletion is permanent — no undo. Stop the batch at the first unexpected
   reference or warning; do not continue with other volumes.
2. If a needed recovery point was removed, use the remaining retained Velero backup; if none exists,
   take a fresh backup immediately and record the gap.
3. If the alert persists after orphan cleanup, do not delete tracked snapshots: the remaining growth
   is the active backup chains; escalate to the Velero/Longhorn retention design fix and revisit the
   `Prometheus`/`Elasticsearch` daily snapshot policy.

Incident note (2026-12-19): `NodeFilesystemSpaceFillingUp` fired on node-hp-3 `/storage` (48.1 GiB
free, 26.5 %; predicted to fill in 24 h). Root cause was Longhorn snapshot chains on 10 GiB PVCs
(Prometheus 58.6 GiB/replica, Elasticsearch 33.5 GiB/replica) plus leaked objects from expired
Velero backups. Audit found 234 snapshot CRs: 195 tracked by live Velero backups (~288 GiB
cluster-wide), 7 orphan Longhorn backups with 6 matching snapshot CRs (~26.6 GiB), 18 unreferenced
snapshots (~32.3 GiB), and 15 `markRemoved` placeholders (~2.5 GiB) — ~61 GiB cleanup candidates
cluster-wide (~20.5 GiB on node-hp-3). Images were on `/` (≈16 GiB imagefs), not the cause.

**Cleanup applied 12:25Z (approved):** deleted the 18 unreferenced snapshots (snapshots 234→212;
4 placeholders cleared automatically by the adjacent merges) and the 7 orphan Longhorn backups + 6
snapshot CRs + 7 stale `VolumeSnapshot`/`VolumeSnapshotContent` objects (snapshots 212→206, backups
218→211, VSC/VS 14→7). `/storage` used: hp-1 68→64 GiB, hp-2 97→83, hp-3 125→109, node5 89→75
(~48 GiB freed); node-hp-3 73→64 % used / 48→63 GiB free; the `/storage` alert cleared. 19/19
volumes stayed `attached`/`healthy`; Longhorn backup target and Velero backups healthy. Left in
place: 11 `markRemoved` placeholders (do not force-delete) and the 195 live-backup snapshots.
Follow-up: PR #2193 enables `autoCleanupSnapshotWhenDeleteBackup` and a daily `snapshot-delete`
RecurringJob (retain 1); reconcile `longhorn-app`, then verify the first 06:00 UTC prune and a
`BACKUP-001` restore drill. Watch `full-20261120121153` expiry at 2026-12-20 12:11Z.

**2026-12-20 prune run:** Velero `full-20261220040003` Completed 04:16Z (19/19 CSI); the 06:00Z
`snapshot-delete` run marked 130 snapshots `Deleting` across all 19 volumes but only ~9 volumes
started `SnapshotPurge` — Longhorn 1.13.1's concurrent limiter denied the rest and returned `nil`
without requeue (see Key facts). Disk still dropped ~132 GiB; hp-3 `/storage` 109→65 GiB used
(38 %, 108 GiB free; alerts 0). Unstuck by annotating one deleting snapshot per stuck volume
(one volume at a time): 13 of 14 volumes cleared in seconds–3 min; the 33 GiB ES volume was still
purging at 09:27Z (engine progress 16–47 %). `snapshotHeavyTaskConcurrentLimit` raised to 20 so
future simultaneous runs do not re-stick.

References:
- `runbooks/cluster/nodes-capacity.md#runbook-cluster-016` — node root filesystem/image cache (`/`), not Longhorn
- `runbooks/cluster/nodes-capacity.md#runbook-cluster-012` — active disk pressure response
- `runbooks/cluster/backup-compliance.md#runbook-backup-003` — backup retention policy
- `kubernetes/platform/longhorn/app/base/values.yaml` — `defaultDataPath: "/storage"`
- `kubernetes/platform/longhorn/app/components/backup/volume-snapshot-class.yaml` — snapshot classes
- `kubernetes/platform/velero/config/base/backup-schedule.yaml` — daily full schedule (TTL 30 d)
- `kubernetes/platform/velero/config/components/longhorn-snapshot/longhorn-volume-snapshot-class.yaml` — `velero-longhorn-backup-vsc`
- `operational-status/prod/cluster-status.md` §3.44 (untracked live record)
