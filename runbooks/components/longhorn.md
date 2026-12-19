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
  cleanup placeholders, not regular snapshots; inspect them if they persist across a backup cycle.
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

```bash
# Unreferenced snapshot (belongs to no Longhorn backup or VSC):
kubectl --context picluster-prod -n longhorn-system delete snapshots.longhorn.io <snapshot-name>

# Orphan Longhorn backup (also removes the backup from the RustFS target):
kubectl --context picluster-prod -n longhorn-system delete backups.longhorn.io <backup-name>

# Stale CSI objects left by that orphan backup (only after its Velero backup is gone):
kubectl --context picluster-prod -n <namespace> delete volumesnapshot <vs-name>
kubectl --context picluster-prod delete volumesnapshotcontent <vsc-name>
```

If a stale `VolumeSnapshotContent` is stuck (`deletionTimestamp` set, finalizer
`snapshot.storage.kubernetes.io/volumesnapshotcontent-bound-protection`), the bound
`VolumeSnapshot` still exists: delete the `VolumeSnapshot` first, then the content. Never delete
the Longhorn backup first if the Velero backup still exists — retire that Velero backup explicitly
(`velero backup delete <name> --confirm`) before considering its Longhorn backups orphaned.

4. Check retention cleanup so the problem does not come back:

```bash
kubectl --context picluster-prod -n velero get backups.velero.io \
  -o custom-columns='NAME:.metadata.name,PHASE:.status.phase,EXPIRES:.status.expiration' --no-headers | sort -k3
```

Watch the next scheduled expiry and confirm its Longhorn backups/snapshots/VSCs actually disappear.
If they remain (known failure mode with `velero-longhorn-backup-vsc` `deletionPolicy: Retain` and
`type: bak`), stop relying on cleanup and open a design/PR fix rather than repeating manual
deletions.

Verify:

- `ssh node-hp-3 'df -BG /storage'` shows recovered space; `NodeFilesystemSpaceFillingUp` clears.
- `kubectl --context picluster-prod -n longhorn-system get volumes.longhorn.io` shows all volumes
  `attached`/`detached` as expected with `robustness=healthy`.
- Longhorn pods ready; `kubectl --context picluster-prod -n longhorn-system get backuptargets.longhorn.io default`
  reports available after the 300 s poll.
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
snapshots (~32.3 GiB), and 15 stuck `markRemoved` placeholders (~2.5 GiB) — ~61 GiB cleanup
candidates cluster-wide (~20.5 GiB on node-hp-3). Images were on `/` (≈16 GiB imagefs), not the
cause. No deletion was executed during the audit.

References:
- `runbooks/cluster/nodes-capacity.md#runbook-cluster-016` — node root filesystem/image cache (`/`), not Longhorn
- `runbooks/cluster/nodes-capacity.md#runbook-cluster-012` — active disk pressure response
- `runbooks/cluster/backup-compliance.md#runbook-backup-003` — backup retention policy
- `kubernetes/platform/longhorn/app/base/values.yaml` — `defaultDataPath: "/storage"`
- `kubernetes/platform/longhorn/app/components/backup/volume-snapshot-class.yaml` — snapshot classes
- `kubernetes/platform/velero/config/base/backup-schedule.yaml` — daily full schedule (TTL 30 d)
- `kubernetes/platform/velero/config/components/longhorn-snapshot/longhorn-volume-snapshot-class.yaml` — `velero-longhorn-backup-vsc`
- `operational-status/prod/cluster-status.md` §3.44 (untracked live record)
