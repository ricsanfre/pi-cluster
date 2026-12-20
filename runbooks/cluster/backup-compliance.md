# Backup and Compliance Runbooks

## BACKUP-001 Velero Namespace Restore Drill

<a id="runbook-backup-001"></a>
Runbook ID: `BACKUP-001`
Owner: Platform
Severity: `Maintenance`

Objective: Validate an isolated namespace backup/restore end to end, including the Longhorn CSI
snapshot path, without touching production namespaces.

Preconditions:

- `kubectl` and `velero` access to `picluster-prod` (`--context picluster-prod` /
  `--kubecontext picluster-prod`; Velero CLI v1.18.4 or matching server).
- Velero backup storage location `default` is available and Longhorn `BackupTarget/default` is
  `available=true`.
- `velero-example` namespace does not exist and no unrelated workload uses that name.
- Longhorn and Velero healthy: no backup/restore in progress, enough `/storage` headroom.
- Agreed test namespace (`velero-example`); this runbook never restores into a production namespace.
- For the data proof, either `kubectl exec` is allowed or the writer variant in step 2 is used
  (agent policy denies `kubectl exec`; the variant prints existing file content to stdout so it is
  visible in `kubectl logs`).

Procedure:

1. Confirm preconditions and record the current state:

```bash
kubectl --context picluster-prod get ns velero-example
kubectl --context picluster-prod -n longhorn-system get backuptargets.longhorn.io default \
  -o jsonpath='{.status.available}{"\n"}'
velero --kubecontext picluster-prod backup get
```

2. Create the isolated test workload from `test/velero/example.yaml`:

```bash
kubectl --context picluster-prod apply -f test/velero/example.yaml
kubectl --context picluster-prod -n velero-example wait --for=condition=Ready \
  pod -l app=velero-example --timeout=120s
kubectl --context picluster-prod -n velero-example get deploy,pvc,pods -o wide
```

Record the PVC's `VOLUME` name (Longhorn volume ID, `pvc-…`) and the Deployment pod name. Wait
until the heartbeat has at least a few lines:

```bash
# If kubectl exec is allowed:
kubectl --context picluster-prod -n velero-example exec deploy/velero-example -- tail -5 /data/heartbeat.log
```

If `kubectl exec` is denied, copy `test/velero/example.yaml` to a scratch file and change the writer
command to print existing content at startup and tee new writes to stdout, then apply that version:

```yaml
          command:
            - /bin/sh
            - -c
            - |
              echo "=== existing heartbeat at start ==="
              cat /data/heartbeat.log 2>/dev/null || true
              echo "=== new writes ==="
              while true; do date -u +%FT%TZ | tee -a /data/heartbeat.log; sleep 5; done
```

```bash
kubectl --context picluster-prod -n velero-example logs deploy/velero-example --tail=20
```

Keep these pre-backup heartbeat timestamps — they are the data-integrity proof for step 8.

3. Create a namespace backup and confirm the CSI snapshot completed:

```bash
timeout 300s velero --kubecontext picluster-prod backup create velero-example-backup \
  --include-namespaces velero-example --wait
velero --kubecontext picluster-prod backup describe velero-example-backup --details
kubectl --context picluster-prod -n velero get backups.velero.io velero-example-backup -o jsonpath='{.status.phase} csi={.status.csiVolumeSnapshotsCompleted}/{.status.csiVolumeSnapshotsAttempted} errors={.status.errors} warnings={.status.warnings}{"\n"}'
```

Expected: `Completed`, `csi=1/1`, empty errors/warnings; `backup describe` lists the `velero-data`
PVC snapshot and `Longhorn` backup `bak://pvc-…/backup-…`. The matching `backups.longhorn.io` and
`snapshots.longhorn.io` CRs exist for the recorded volume.

4. Capture the pre-disaster evidence, then simulate the disaster:

```bash
# capture the heartbeat lines (exec or logs variant from step 2)
kubectl --context picluster-prod -n velero-example exec deploy/velero-example -- tail -10 /data/heartbeat.log
# delete only the isolated test namespace
kubectl --context picluster-prod delete namespace velero-example --timeout=120s
kubectl --context picluster-prod get ns velero-example
kubectl --context picluster-prod -n velero-example get deploy,pvc
```

Expected: namespace `NotFound`; its PV/PVC and Longhorn volume disappear (check
`kubectl --context picluster-prod -n longhorn-system get volumes.longhorn.io <volume>` returns
`NotFound`).

5. Restore from the namespace backup:

```bash
timeout 300s velero --kubecontext picluster-prod restore create velero-example-restore \
  --from-backup velero-example-backup --wait
velero --kubecontext picluster-prod restore get
velero --kubecontext picluster-prod restore describe velero-example-restore --details
```

Expected: `Completed`, `0` errors. Warnings for existing cluster-scoped/built-in objects
(`ciliumendpoints` CRD, `kube-root-ca.crt`/`istio-ca-*` ConfigMaps) are benign. Confirm the
`CSI Snapshot Restores` section shows the Longhorn backup ID
(`bak://<old-volume>/backup-…`) for `velero-example/velero-data`.

6. Verify the restored Deployment, PVC and data:

```bash
kubectl --context picluster-prod -n velero-example wait --for=condition=Ready \
  pod -l app=velero-example --timeout=120s
kubectl --context picluster-prod -n velero-example get deploy,pvc,pods -o wide
kubectl --context picluster-prod -n velero-example logs deploy/velero-example --tail=30
# if kubectl exec is allowed:
kubectl --context picluster-prod -n velero-example exec deploy/velero-example -- tail -10 /data/heartbeat.log
```

Expected: Deployment `1/1`, PVC `Bound` to a **new** PV, pod `Running`; heartbeat output contains
the pre-delete timestamps captured in step 4, followed by new writes after restore. If the
pre-delete lines are absent, the CSI restore did not preserve data — stop and investigate before
declaring the drill passed.

7. Clean up the drill (namespace, restore and backup):

```bash
kubectl --context picluster-prod delete namespace velero-example --timeout=120s
velero --kubecontext picluster-prod restore delete velero-example-restore --confirm
velero --kubecontext picluster-prod backup delete velero-example-backup --confirm
```

Wait for the Velero backup CR to disappear, then check the Longhorn cleanup for the recorded
volume:

```bash
kubectl --context picluster-prod -n velero get backups.velero.io | grep velero-example || true
kubectl --context picluster-prod -n longhorn-system get backups.longhorn.io -l backup-volume=<pvc-id> --no-headers
kubectl --context picluster-prod -n longhorn-system get snapshots.longhorn.io -l longhornvolume=<pvc-id> --no-headers
```

With `autoCleanupSnapshotWhenDeleteBackup: true` (current Helm values), deleting the Velero backup
deletes the Longhorn backup and its local snapshot automatically. If the Longhorn backup is still
`Deleting`, wait for the backup-target GC; do not delete the snapshot manually while the backup
CR exists.

**Known leftover:** Velero's CSI restore can leave a `VolumeSnapshotContent` from the restored
namespace with `deletionPolicy: Retain` and the `volumesnapshotcontent-bound-protection` finalizer
even after the namespace is deleted (Velero issue #9186). Find and delete it after the namespace is
gone and the Longhorn backup is removed:

```bash
kubectl --context picluster-prod get volumesnapshotcontents | grep -E '<old-volume>|<restored-vsc>'
kubectl --context picluster-prod delete volumesnapshotcontent <vsc-name> --timeout=30s
```

If the VSC remains stuck with the bound-protection finalizer, check for any restored
`VolumeSnapshot` object in the namespace first (namespace must be gone), then remove the VSC. Never
force-remove a VSC while its VolumeSnapshot still exists.

Verify:

- `velero-example` namespace, `velero-example-backup` backup and `velero-example-restore` restore
  are gone; Longhorn drill backup/snapshot CRs are gone and no leftover `VolumeSnapshotContent`.
- Cluster snapshot count is back to one local snapshot per volume (19 after 2026-12-20 drill) and
  `kubectl --context picluster-prod -n longhorn-system get volumes.longhorn.io` shows all volumes
  `attached`/`healthy`.
- No production namespace or volume was touched; Velero backup list and next scheduled full backup
  are unaffected.

Rollback:

1. The drill is isolated: deleting the test namespace never affects production namespaces. If the
   restore fails, do **not** delete `velero-example-backup`; inspect
   `velero restore describe … --details` / `velero restore logs …` and retry the restore.
2. If cleanup cannot delete a restored resource, stop and inspect it; never delete production PVs,
   PVCs or Longhorn volumes to free the test namespace.
3. If a leftover VSC cannot be removed, record it and keep the drill result as failed cleanup until
   resolved; do not patch finalizers unless the referenced VolumeSnapshot is confirmed absent.

Verified 2026-12-20: backup `Completed` (28 items, 1/1 CSI, Longhorn backup `backup-56fba6a28ded4057`);
restore `Completed` 15/15 items, 0 errors, 4 benign warnings; restored pod Ready and pre-delete
heartbeat lines 10:06:47–10:07:07Z recovered from
`bak://pvc-29aea49e-c743-427b-b4ac-9850efe52655/backup-56fba6a28ded4057`; Longhorn backup/snapshot
auto-cleaned on backup delete; leftover restore VSC `35a1c262…` removed manually; cluster back to
19 snapshots and 19/19 healthy volumes.

References:
- `test/velero/example.yaml` — sample namespace + Longhorn PVC + heartbeat writer
- `docs/_docs/backup.md` — Velero installation, CSI snapshot configuration and manual test
- `velero.io/docs/latest/csi/` — Velero CSI snapshot restore behaviour
- `runbooks/components/longhorn.md#runbook-longhorn-001` — Longhorn snapshot/backup space cleanup

## BACKUP-002 Velero Full-Cluster Restore Drill

<a id="runbook-backup-002"></a>
Runbook ID: `BACKUP-002`
Owner: Platform
Severity: `Maintenance`

Objective: Validate end-to-end disaster recovery readiness using full-cluster restore simulation.

Preconditions:

- Isolated test environment or dedicated recovery cluster.
- Recent backup and object store access validated.

Procedure:

1. Select backup snapshot and capture baseline metadata.

```bash
velero backup get
velero backup describe <backup-name> --details
```

2. Trigger full restore in test environment.

```bash
velero restore create restore-full-<test-id> --from-backup <backup-name>
```

3. Track restore progress and inspect warnings/errors.

```bash
velero restore get
velero restore describe restore-full-<test-id> --details
```

4. Validate core services (Flux, DNS, ingress, storage, observability).
5. Record RTO/RPO metrics and gaps.

Verify:

- Restore completed successfully.
- Core platform functionality passes smoke tests.
- Targeted stateful apps recover expected data.

Rollback:

1. Tear down test restore environment.
2. Keep logs/reports and open remediation tasks for failures.

## BACKUP-003 Backup Retention and Cleanup Execution

<a id="runbook-backup-003"></a>
Runbook ID: `BACKUP-003`
Owner: Platform
Severity: `Maintenance`

Objective: Enforce retention policy and prevent backup storage exhaustion.

Procedure:

1. Inventory current backup objects and sizes.

```bash
velero backup get
```

2. Compare current state against retention policy.
3. Delete expired backup objects in controlled batches.

```bash
velero backup delete <backup-name> --confirm
```

4. Verify backup storage health and free capacity.
5. Update policy docs if retention requirements changed.

Verify:

- Retention targets met.
- New backup jobs continue to succeed.

Rollback:

1. If accidental deletion occurs, escalate to object-storage versioning recovery (if enabled).
2. Temporarily pause cleanup automation until root cause is addressed.

## BACKUP-004 restic Agent Upgrade

<a id="runbook-backup-004"></a>
Runbook ID: `BACKUP-004`
Owner: Platform
Severity: `Maintenance`

Objective: Upgrade the restic binary on the eight backup hosts (`restic_version`) and confirm the
repositories are still usable — without silently leaving the old binary in place.

**A `restic_version` bump alone does nothing.** `ricsanfre.backup` gates the install task on
`not restic_binary.stat.exists or restic_force_install`, `restic_force_install` defaults to `false`, and
the role never compares `restic --version` with `restic_version` (unlike `ricsanfre.vault` and
`ricsanfre.rustfs`). The upgrade therefore requires an explicit extra var.

The repository is **format version 2** and restic's migration (`restic migrate upgrade_repo_v2`) is
opt-in, never automatic — so no migration step is needed for an in-place upgrade, and none can be
triggered accidentally by bumping the binary.

Preconditions:
- RustFS healthy (the repository is `s3:{{ rustfs_url }}/restic`) — do `MINIO-005` first if both change.
- Outside the 03:00 UTC backup window; no `restic-backup.service` running.
- Shell access to the hosts through the runner (`ansible-runner.sh`).

Procedure:

1. Record the installed version on every host.

```bash
./ansible-runner/ansible-runner.sh ansible picluster -i inventory.yml -b -m command \
  -a "/usr/local/bin/restic version"
```

2. Confirm the repository is readable and note its format before changing anything.

```bash
./ansible-runner/ansible-runner.sh ansible s3 -i inventory.yml -b -m shell \
  -a "/etc/restic/restic-wrapper.sh cat config | jq -r .version"
```

3. Bump `restic_version` in `ansible/vars/picluster.yml` and run the playbook **with the force flag**:

```bash
./ansible-runner/ansible-runner.sh ansible-playbook backup_configuration.yml -e restic_force_install=true
```

`make configure-os-backup` runs the same playbook on `hosts: picluster` but passes no extra vars, so on
its own it reports success and installs nothing — that is the trap this runbook exists for.

4. The repo-init script is guarded (`restic cat config` first) so it will not re-initialise. If restic is
   upgraded on a subset of hosts, finish the rest before the next backup window.

Verify:

- `restic version` on all eight hosts reports the new version (the previous step's command, re-run).
- `/etc/restic/restic-wrapper.sh cat config` still returns version 2 and the same repository id.
- `/etc/restic/restic-wrapper.sh check --read-data-subset=1%` succeeds.
- The next scheduled `restic-backup.service` run completes (`systemctl list-timers restic-backup.timer`,
  then inspect `journalctl -u restic-backup`).

Rollback:

1. Re-run the playbook pinning the previous version and forcing the reinstall:

```bash
./ansible-runner/ansible-runner.sh ansible-playbook backup_configuration.yml \
  -e restic_version=<previous> -e restic_force_install=true
```

2. A repository already migrated to format 2 cannot be read by clients older than 0.17 — check
   `cat config` before downgrading further than that.

References:
- `ansible/backup_configuration.yml`, `ansible/vars/picluster.yml` (`restic_version`, `restic_repository`)
- `ansible/requirements.yml` (`ricsanfre.backup`)
- `runbooks/components/s3-storage.md#runbook-minio-005` (object store upgrade)
- restic migration docs: https://restic.readthedocs.io/en/stable/045_working_with_repos.html
