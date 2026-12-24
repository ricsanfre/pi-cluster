# S3 Storage (RustFS) Runbooks

> Runbook IDs retain the historical `MINIO-*` prefix for continuity.
> The object store actually deployed in this cluster is RustFS (S3-compatible).

## MINIO-001 MinIO Service Degradation Triage

<a id="runbook-minio-001"></a>
Runbook ID: `MINIO-001`
Owner: Platform Storage
Severity: `SEV-1` or `SEV-2`

Objective: Restore MinIO availability and S3 operations.

Procedure:

1. Check MinIO pods, service endpoints, and logs.

```bash
kubectl -n minio get pods,svc,endpoints
kubectl -n minio logs deploy/minio --tail=200
```

2. Validate object store credentials and TLS configuration.
3. Check backing storage health and capacity.
4. Confirm client operations using `mc` (list buckets, put/get object).
5. Reconcile MinIO manifests if configuration drift is suspected.

Verify:

- MinIO API and console endpoints respond.
- Backup systems and S3 clients recover.

Rollback:

1. Revert recent MinIO config/image changes in Git.
2. Reconcile MinIO Kustomization.

## MINIO-005 MinIO (RustFS) Upgrade and Rollback

<a id="runbook-minio-005"></a>
Runbook ID: `MINIO-005`
Owner: Platform Storage
Severity: `Maintenance`

Objective: Upgrade the RustFS server binary (`rustfs_server_version`) on `node1` without losing object
data, and roll back safely if the new release changes the on-disk layout.

The `MINIO-*` prefix is historical — the deployed object store is **RustFS**, installed as a binary and
a systemd unit by the `ricsanfre.rustfs` role. There is no container in production (the `image:` entry
in `dev/external-services/compose.yaml` is the k3d dev environment only).

Preconditions:
- `~/.secrets/vault.env` present (the playbook reads `secret/s3/rustfsadmin` from Vault) and Vault
  **unsealed** — the play aborts at the credential assert before touching the binary if it is not.
- No backup in flight, and the window is **outside 02:30–04:00 UTC** (CNPG base backups 02:30/02:45,
  restic timer 03:00, Velero `full` schedule 04:00).
- `ls /tmp/rustfs` is empty. The role's `unarchive` uses `creates: /tmp/rustfs`, so a leftover file from
  a failed run makes it skip extraction and reinstall the **old** binary.

**Every consumer below reads and writes this object store.** An upgrade that goes wrong does not lose
"the backups" — it loses the Velero backups, the Longhorn backup target, both CNPG PITR archives, all
restic repositories, and Loki/Tempo storage at the same time.

| Consumer | Use | Schedule (UTC) |
| --- | --- | --- |
| CNPG `postgres-keycloak` | barman WAL archiving (continuous) + base backup | daily 02:30 |
| CNPG `postgres-ecommerce` | barman WAL archiving (continuous) + base backup | daily 02:45 |
| restic (8 hosts) | node backup repositories, `s3:…/restic` | daily 03:00 |
| Velero | BSL `default` + VolumeSnapshot backups | daily 04:00 |
| Longhorn | `BackupTarget/default` → `s3://k3s-longhorn@eu-west-1/`; **polls the target every 300 s** (`defaultBackupStore.pollInterval`), so a full sync plus Velero's snapshot uploads | continuous poll + Velero runs |
| Loki | chunks + index, continuous writes | continuous |
| Tempo | trace blocks, continuous writes + flushes | continuous |

**Observability gap.** RustFS exposes no Prometheus scrape endpoint, and `RUSTFS_OBS_ENDPOINT` is not
configured on `node1`, so a scanner/CPU regression is visible only as host CPU/load
(`node_load1{kubernetes_node="node1"}`), RustFS CPU, and `/var/log/rustfs/rustfs.log` (the scanner
checkpoint errors). The OTLP push + log-tail design is
[#2131](https://github.com/ricsanfre/pi-cluster/issues/2131); until it lands, include those signals in the
post-upgrade verification.

Procedure:

1. Capture the healthy state of every consumer, so a post-upgrade failure is attributable.

```bash
curl -sk -o /dev/null -w '%{http_code}\n' https://object-store.homelab.ricsanfre.com:9091   # 403
kubectl --context picluster-prod -n velero get backupstoragelocation default -o jsonpath='{.status.phase}'
kubectl --context picluster-prod -n databases get cluster -o json \
  | jq -r '.items[]|"\(.metadata.name) \([.status.conditions[]?|select(.type=="ContinuousArchiving")|.status])"'
kubectl --context picluster-prod -n longhorn-system get backuptargets.longhorn.io default \
  -o jsonpath='{.spec.backupTargetURL}{"  available="}{.status.available}{"\n"}'
kubectl --context picluster-prod -n velero get backups --no-headers | head -3
./ansible-runner/ansible-runner.sh ansible s3 -i inventory.yml -b -m shell \
  -a "systemctl is-active rustfs; /usr/local/bin/rustfs --version | grep 'git tag'; du -sh /storage/rustfs"
```

2. Take the safety copy. Bulk pass while running, then a delta with the service stopped so the copy is
   consistent and the outage lasts seconds, not minutes.

```bash
rsync -a /storage/rustfs/ /storage/rustfs.bak-<current-version>/
systemctl stop rustfs
rsync -a --delete /storage/rustfs/ /storage/rustfs.bak-<current-version>/
systemctl start rustfs
```

3. Optionally quiesce the schedules for a zero-failure run, and undo it in step 6.

```bash
kubectl --context picluster-prod -n velero patch schedule full --type merge -p '{"spec":{"paused":true}}'
kubectl --context picluster-prod -n databases patch scheduledbackup postgres-keycloak-daily \
  --type merge -p '{"spec":{"suspend":true}}'
kubectl --context picluster-prod -n databases patch scheduledbackup postgres-ecommerce-daily \
  --type merge -p '{"spec":{"suspend":true}}'
# restic has no cluster object: stop restic-backup.timer on the 8 hosts, or stay out of 03:00 UTC
```

4. Bump `rustfs_server_version` in `ansible/vars/picluster.yml` and deploy.

```bash
make deploy-rustfs
```

The role compares `rustfs --version` with `rustfs_server_version`, downloads the release zip with
SHA256SUMS verification, copies it to `/usr/local/bin/rustfs`, and notifies `Restart rustfs`. The unit
is `Type=notify`, so systemd waits for the readiness notification before the play continues.

5. Expect a short S3 outage while the unit restarts. Velero, Loki, Tempo and CNPG retry; in-flight
   **DELETE** requests may return **503** right after the switch (upstream 1.0.5 upgrade note) — retry
   them. Single node, so there is no mixed-version window.

Verify:

- `/usr/local/bin/rustfs --version` reports the new tag, and `systemctl is-active rustfs` is `active`.
- Root endpoint returns `403`; the Velero `BackupStorageLocation default` is `Available`.
- Both CNPG clusters report `ContinuousArchiving=True`; check `pg_wal` has not grown abnormally.
- Longhorn `BackupTarget/default` reports `available=true` again after the next 300 s poll, and one test
  backup completes to S3.
- `/etc/restic/restic-wrapper.sh cat config` succeeds (repository still readable).
- Loki ingestion rate is non-zero and Tempo `failed_flushes_total` stays flat across one flush cycle.
- A second `make deploy-rustfs` reports **no changes** (role idempotency).
- Unpause/resume what step 3 paused.

Rollback:

1. Reinstall the previous binary — the role detects the version mismatch and swaps it back:

```bash
./ansible-runner/ansible-runner.sh ansible-playbook deploy_rustfs.yml -e rustfs_server_version=<previous>
```

2. If a release migrated the on-disk layout (1.0.5 changed inline-layout and delete-recovery handling),
   a binary rollback alone is not sufficient — restore the copy:

```bash
systemctl stop rustfs
mv /storage/rustfs /storage/rustfs.failed-<new-version>
cp -a /storage/rustfs.bak-<current-version> /storage/rustfs
systemctl start rustfs
```

3. Re-verify every consumer before unpausing the schedules.

References:
- `ansible/deploy_rustfs.yml`, `ansible/vars/picluster.yml` (`rustfs_server_version`)
- `ansible/requirements.yml` (`ricsanfre.rustfs`)
- `kubernetes/clusters/prod/config/cluster-settings.yaml` (`S3_SERVER`)
- `kubernetes/platform/longhorn/app/components/backup/values.yaml` (backup target)
- RustFS release notes for upgrade restrictions

## MINIO-002 RustFS IAM User Key Rotation

<a id="runbook-minio-002"></a>
Runbook ID: `MINIO-002`
Owner: Platform Storage
Severity: `Maintenance` or `SEV-2`

Objective: Rotate an S3 IAM user secret (`s3/<user>`) used by cluster consumers without losing access to backups or observability storage.

Preconditions:
- Vault and ESO are healthy; target Vault path is `s3/<user>` (`username` + `key`, generated by `terraform/vault`).
- **Known gap/unverified prerequisite:** `terraform/minio/main.tf` currently reads `data.vault_kv_secret_v2` and sets `minio_iam_user.secret` without `update_secret`/write-only secret version. Do not run this procedure in production until that module is updated (and tested in dev) to reliably update the RustFS IAM user secret.
- Maintenance window outside scheduled backup windows; no backup in flight; a RustFS IAM user has one secret (no dual-key overlap).
- Consumers are known:

| User path | Cluster consumer(s) | Consumer-specific check |
| --- | --- | --- |
| `s3/barman` | CNPG Barman `postgres-ecommerce-s3-secret`, `postgres-keycloak-s3-secret` | CNPG `ContinuousArchiving` and ScheduledBackups |
| `s3/elastic` | ECK `es-s3-snapshot-settings` | ES snapshot repository verify / SLM |
| `s3/loki` | Loki `loki-s3-secret` (write/backend/read) | Loki ingestion and retention |
| `s3/longhorn` | Longhorn `longhorn-s3-secret` | Longhorn BackupTarget available |
| `s3/restic` | Host restic (`make configure-os-backup`) | `restic` timer / repository access |
| `s3/tempo` | Tempo `tempo-s3-secret` | Tempo block writes/flush |
| `s3/velero` | Velero `velero-secret` | BSL available and test backup |

Procedure:

1. Identify the target user and all consuming ExternalSecrets; record current health and ensure no backup is running.
2. Rotate the value in Vault through its owner (`terraform/vault`; do not use a bare `vault kv put` against a Terraform-managed path without reconciling state). Run `make configure-vault` if using the Terraform path and confirm no drift.
3. Apply the new IAM user secret to RustFS with `make configure-minio` (requires the `terraform/minio` update support above). Confirm the user secret change; never print the secret.
4. Force ESO sync for the consumers in the table:

```bash
# Example; repeat for each affected ExternalSecret namespace/name:
kubectl --context picluster-prod -n <namespace> annotate externalsecret <name> \
  force-sync=$(date +%s) --overwrite
```

5. Reload/restart consumers that read env or files at startup:
   - Loki write/backend/read; Tempo components; Velero Deployment; CNPG/Barman and Elasticsearch reconciliation as applicable.
   - Re-run `make configure-os-backup` for `s3/restic` so host backup units use the new credentials.
   - Check Longhorn `BackupTarget/default` after its poll interval and verify a test backup.
6. Verify each consumer in the table has no S3 auth errors and complete a test operation (backup/snapshot/read as appropriate).

Verify:
- RustFS IAM user authenticates with the new key; old key is rejected.
- ESO ExternalSecrets are `SecretSynced=True`.
- Velero BSL/backup, CNPG archiving/backups, ES snapshot repository, Loki/Tempo, Longhorn backup target and restic repository checks pass.
- No `AccessDenied`/`SignatureDoesNotMatch` errors in consumer logs.

Rollback:
1. Restore the previous Vault value through its owner (`terraform/vault`) and reconcile.
2. Re-run `make configure-minio` to restore the RustFS IAM user secret, restart/reload consumers, and re-verify backups. Do not delete backup data or repositories.

References:
- `terraform/minio/main.tf` — IAM users and the `update_secret` gap
- `terraform/vault/resources/secrets/s3.json`
- `kubernetes/platform/longhorn/app/components/backup/`, `kubernetes/platform/velero/app/base/velero-external-secret.yaml`
- `kubernetes/platform/tempo/app/components/s3-backend/`, `kubernetes/platform/elastic-stack/app/components/snapshots/`
- `design/secrets-rotation-spike.md` — S3 rotation caveats

## MINIO-006 RustFS Root Credential Rotation

<a id="runbook-minio-006"></a>
Runbook ID: `MINIO-006`
Owner: Platform Storage
Severity: `Maintenance` or `SEV-2`

Objective: Rotate the RustFS root credential (`s3/rustfsadmin`) used by Ansible deployment/configuration and the `terraform/minio` provider.

Preconditions:
- Vault is unsealed and `~/.secrets/vault.env` is available on the controller.
- A current backup/configuration record exists; maintenance window outside backup schedules.
- `make deploy-rustfs` and `make configure-minio` are the approved paths; do not edit `/etc/rustfs/rustfs.conf` directly.
- No dual root credential: RustFS restarts with one root key; clients/scripts using root credentials must be updated in the same window.

Procedure:

1. Record current RustFS health, version and active backup state (`MINIO-005` step 1 is a suitable baseline).
2. Rotate `s3/rustfsadmin` in Vault through its owner (`terraform/vault`; avoid bare `vault kv put` without reconciling state). Preserve the `username`/`key` keys.
3. Re-run the RustFS deployment so the Ansible role reads the new Vault value, rewrites `/etc/rustfs/rustfs.conf` and restarts the service:

```bash
make deploy-rustfs
```

4. Re-run MinIO/RustFS resource configuration so the Terraform provider uses the new admin credential:

```bash
make configure-minio
```

5. Update any operator-side `rc`/`mc` aliases or scripts that used the old root credential; do not store it in Git.

Verify:
- `systemctl is-active rustfs` is `active`, `/usr/local/bin/rustfs --version` reports the expected version.
- The RustFS endpoint responds as expected (`curl` returns the expected status; no auth error) and S3 buckets/users remain accessible through the admin path.
- `make configure-minio` completes without provider auth errors and Terraform plans/applies cleanly.
- Existing consumers (Velero, Longhorn, CNPG/Barman, Loki, Tempo, restic) remain healthy.

Rollback:
1. Restore the previous `s3/rustfsadmin` values through the Vault owner.
2. Re-run `make deploy-rustfs` to restore `/etc/rustfs/rustfs.conf` and restart RustFS, then `make configure-minio`.
3. Re-verify consumers and backups.

References:
- `ansible/deploy_rustfs.yml`, `ansible/configure_minio.yml`
- `terraform/vault/resources/secrets/s3.json`, `terraform/minio/`
- `runbooks/components/s3-storage.md#runbook-minio-005`
