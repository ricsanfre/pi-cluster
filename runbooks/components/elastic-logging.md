# Elastic and Logging Runbooks

## ELASTIC-001 Elasticsearch Red or Yellow Cluster Recovery

<a id="runbook-elastic-001"></a>
Runbook ID: `ELASTIC-001`
Owner: Observability Platform
Severity: `SEV-1` or `SEV-2`

Objective: Recover Elasticsearch cluster health and restore ingestion/query functionality.

Preconditions:

- Access to Elasticsearch API endpoint and admin credentials.

Procedure:

1. Check cluster health and shard allocation issues.

```bash
curl -s http://efk-es-http.elastic.svc:9200/_cluster/health?pretty
curl -s http://efk-es-http.elastic.svc:9200/_cat/shards?v
curl -s http://efk-es-http.elastic.svc:9200/_cluster/allocation/explain?pretty -H 'Content-Type: application/json' -d '{}'
```

2. Validate node availability, disk watermarks, and PVC capacity.
3. Resolve root cause:
  - Missing node or pod not ready.
  - Disk pressure/watermark exceeded.
  - Unassigned replica due to single-node constraints.
4. Reconcile Elastic stack config if template/policy drift is suspected.

```bash
flux reconcile kustomization elastic-stack-config -n flux-system --with-source
```

Verify:

- Cluster health returns to expected state for environment.
- Ingestion resumes (Fluent Bit/Fluentd pipelines healthy).
- Kibana queries return expected data.

Rollback:

1. Revert recent index template/ILM/config changes.
2. Temporarily reduce replica requirements in low-capacity incidents.

### Corrupt primary shards (`no_valid_shard_copy`)

Symptom: cluster `red`, `_cluster/health` shows `unassigned_primary_shards > 0`, and the ES log
reports `corrupt file (source: [flush])` / `CorruptIndexException`. This is a **storage-layer**
symptom: on this cluster it followed a Longhorn iSCSI session loss
(`session recovery timed out`, LUN `limit=0`), not an Elasticsearch bug.

1. Confirm the shards have no valid copy and whether a snapshot exists.

```bash
curl -s -u "elastic:$PW" "$ES/_cluster/health?filter_path=status,unassigned_primary_shards"
curl -s -u "elastic:$PW" -H 'Content-Type: application/json' \
  -X POST "$ES/_cluster/allocation/explain" \
  -d '{"index":"<index>","shard":0,"primary":true}'   # expect no_valid_shard_copy
curl -s -u "elastic:$PW" "$ES/_snapshot/_all"         # {} = no snapshot: data is unrecoverable
```

2. List **all** red indices, including hidden data-stream backing indices.

```bash
curl -s -u "elastic:$PW" "$ES/_cat/indices?expand_wildcards=all&health=red&h=index,health,pri,rep"
```

3. If a red index is a data-stream **write index** it cannot be removed or deleted (8.19 API). Roll the
   data stream over first — the rollover target is the data-stream name, **not** `/_data_stream/<name>`:

```bash
# correct
curl -s -u "elastic:$PW" -X POST "$ES/<data-stream>/_rollover"
# wrong in 8.19: POST /_data_stream/<data-stream>/_rollover -> "no handler found"
```

4. Detach the now-non-write backing indices, then delete them.

```bash
curl -s -u "elastic:$PW" -H 'Content-Type: application/json' -X POST "$ES/_data_stream/_modify" -d '{
 "actions":[
  {"remove_backing_index":{"data_stream":"<data-stream>","index":".ds-<...>-00000N"}}
 ]}'
curl -s -u "elastic:$PW" -X DELETE "$ES/.ds-<...>-00000N"
```

For a regular ILM-managed index (e.g. Fluentd `fluentd-host-default-000005`), roll over its write
alias (`POST /fluentd-host/_rollover`) and then `DELETE` the old index.

5. Fallback when a rollover is refused because the write index is red: delete the whole data stream
   (`DELETE /_data_stream/<data-stream>`). This removes every backing index in the stream;
   Kibana/ILM/Elasticsearch recreate it. Document the data loss.

Notes:

- `delete_backing_index` in `_data_stream/_modify` only exists from **9.5**; on 8.19 use
  `remove_backing_index` + `DELETE`.
- Credentials: `efk-es-elastic-user` (the `elastic` superuser) or the `admin` file-realm user;
  the exporter (`prometheus`) is `monitor`-only and Kibana's service account has no index `manage`.
- After the cluster returns green, Kibana starts again (it requires its system indices green).
- Do not run `elasticsearch-shard remove-corrupted-data` unless partial recovery is worth stopping
  Elasticsearch; it is a last resort when no snapshot exists.

### Corrupted ext4 on the Longhorn data volume (`fsck`)

Symptom: the ES pod is stuck in `Init` and the kubelet reports:

```
MountVolume.MountDevice failed ... 'fsck' found errors on device /dev/longhorn/<pvc> ...
Directory inode ... directory corrupted
UNEXPECTED INCONSISTENCY; RUN fsck MANUALLY.
```

The Longhorn volume can be `attached`/`healthy` (the block device is fine) while the **ext4**
filesystem on it is corrupt. The CSI's automatic `fsck -a` cannot fix it, so the volume never
mounts. Do not delete the volume while there may be recoverable data; this procedure runs a manual
fsck and then the corrupt-shard cleanup above.

Preconditions:

- Elasticsearch is down for the duration; the ES StatefulSet and the ECK operator must not
  reconcile.
- The volume is not mounted on the node.
- There is no snapshot repository (check `_snapshot/_all`); if there is one, prefer a restore.

Procedure:

1. Stop reconciliation and the pod. The ECK operator is a StatefulSet in the `elastic` namespace;
   scale it and the ES StatefulSet to 0.

```bash
kubectl -n elastic scale sts elastic-operator --replicas=0
kubectl -n elastic scale sts efk-es-default --replicas=0
# wait for the pod gone and the Longhorn volume detached
kubectl -n longhorn-system get volumes.longhorn.io <volume> \
  -o jsonpath='{.status.state}{"\n"}'
```

2. Attach the volume to a node for the fsck. A plain `spec.nodeID` patch is overridden by the
   Longhorn **attachment-ticket** controller ("no matching attachment ticket"); create a
   `VolumeAttachment` with a manual `csi-attacher` ticket instead (name = the volume):

```bash
kubectl -n longhorn-system apply -f - <<'EOF'
apiVersion: longhorn.io/v1beta2
kind: VolumeAttachment
metadata:
  name: <volume>
  namespace: longhorn-system
spec:
  volume: <volume>
  attachmentTickets:
    csi-manual-fsck:
      generation: 0
      id: csi-manual-fsck
      nodeID: <node>
      parameters:
        disableFrontend: "false"
        lastAttachedBy: ""
      type: csi-attacher
EOF
# wait until attached; the device must be unmounted on the node
kubectl -n longhorn-system get volumes.longhorn.io <volume> \
  -o jsonpath='{.status.state} {.status.currentNodeID}{"\n"}'
ssh <node> 'mount | grep <volume> || true'
```

3. Run the fsck on the raw Longhorn device (unmounted, no consumer attached).

```bash
ssh <node> 'sudo fsck.ext4 -f -y /dev/longhorn/<volume>'
```

`fsck` returns 1 when it corrected errors ("FILE SYSTEM WAS MODIFIED"); uncorrected errors mean stop
and assess the data loss.

4. Detach and restore. Delete the manual `VolumeAttachment`; if it hangs on the `longhorn.io`
   finalizer, remove the finalizer so the volume detaches, then scale the StatefulSets back.

```bash
kubectl -n longhorn-system delete volumeattachment.longhorn.io <volume>
# if it is stuck Terminating with the longhorn.io finalizer:
kubectl -n longhorn-system patch volumeattachment.longhorn.io <volume> \
  --type merge -p '{"metadata":{"finalizers":[]}}'
# wait for detached, then:
kubectl -n elastic scale sts efk-es-default --replicas=1
kubectl -n elastic scale sts elastic-operator --replicas=1
```

5. After ES starts, the ext4 may be clean but **Lucene shards may still be corrupt** (the ES log
   shows `failed recovery`). Follow "Corrupt primary shards" above (rollover →
   `remove_backing_index` → delete) until the cluster is green.

Verify:

```bash
kubectl -n elastic get pod efk-es-default-0
kubectl -n elastic get elasticsearch efk -o jsonpath='{.status.phase} {.status.health}{"\n"}'
kubectl -n elastic get pods | grep -E 'efk-es|efk-kb|elastic-operator'
```

Rollback / caveats:

- **`fsck -y` can delete files**; without a snapshot the corrupt data is already lost. Take a
  Longhorn snapshot/backup first if the volume has any recoverable data.
- Do not run the fsck while the device is mounted or a consumer is attached.
- Remove the manual `VolumeAttachment` before the CSI attaches the volume to the pod, otherwise the
  attachment tickets conflict.
- Deleting the PVC (fresh volume) is the last resort and loses all ES data; prefer the fsck and the
  shard cleanup.

### Restore from a snapshot

Snapshots live in the RustFS bucket `k3s-elastic-snapshots`, registered in Elasticsearch as the
repository of the same name and managed by the `k3s-daily` SLM policy
(`terraform/elastic/snapshot.tf`). Credentials are in the ES keystore (`s3.client.default.*`),
synced from Vault `secret/s3/elastic` through the `es-s3-snapshot-settings` Secret.

Read the admin password from the ECK secret without echoing it:

```bash
ES_PW=$(kubectl -n elastic get secret efk-es-elastic-user -o jsonpath='{.data.elastic}' | base64 --decode)
ES=https://elasticsearch.homelab.ricsanfre.com

# repository health and available snapshots
curl -sk -u "elastic:$ES_PW" "$ES/_snapshot/_all"
curl -sk -u "elastic:$ES_PW" "$ES/_snapshot/k3s-elastic-snapshots/_all"

# re-verify the repository after a credential or endpoint change
curl -sk -u "elastic:$ES_PW" -X POST "$ES/_snapshot/k3s-elastic-snapshots/_verify"
```

Restore **one index at a time into a temporary name** — never over the live index:

```bash
SNAP=k3s-snap-2026.12.12-000000001   # from the _all listing
curl -sk -u "elastic:$ES_PW" -H 'Content-Type: application/json' \
  -X POST "$ES/_snapshot/k3s-elastic-snapshots/$SNAP/_restore" \
  -d '{"indices":"fluentd-kube-system",
       "rename_pattern":"(.+)","rename_replacement":"restored-$1",
       "include_global_state":false}'

# progress: wait for the shards to reach a terminal state
curl -sk -u "elastic:$ES_PW" "$ES/_recovery?active_only=true"
curl -sk -u "elastic:$ES_PW" "$ES/_cat/recovery/restored-fluentd-kube-system?v"
```

1. Compare `_cat/count/restored-<index>` (or `_cat/indices`) with the source index.
2. If the data is what you need, either reindex into the live index
   (`POST _reindex {"source":{"index":"restored-X"},"dest":{"index":"X"}}` with the target rolled
   over or removed first), or repoint the consumer.
3. Delete the temporary index: `DELETE restored-<index>`.

For a data stream, restore the **backing index**, not the stream: `rename_pattern` turns
`.ds-<stream>-<date>-<gen>` into a regular index detached from the stream (verified on 8.19 with
`logs-generic.otel-default`: the copy came back as `restored-.ds-…`, `_data_stream/_stats` still
showed the original single backing index, and the document count matched the source at the
snapshot's `end_time`). Restoring the data stream itself is refused while the stream exists, and
`rename_pattern` does not apply to streams, so a full-stream recovery needs a fresh cluster or
deleting the stream first.

The restored count is a point-in-time value: compare it with `_count` filtered by
`{"range":{"@timestamp":{"lte":"<snapshot end_time>"}}}`, not with the live `_count`, which keeps
growing after the snapshot.

Verify:

```bash
curl -sk -u "elastic:$ES_PW" "$ES/_cat/indices/restored-*?v"
curl -sk -u "elastic:$ES_PW" "$ES/_cluster/health?pretty"
```

Rollback / caveats:

- A snapshot **cannot** be restored over an open index with the same name. Use `rename_pattern`
  (as above) or close/delete the target first.
- System indices (`.security`, `.kibana`) are **not** in the snapshots. Elasticsearch users and
  roles come from Terraform/Vault; Kibana saved objects are provisioned from code.
- The snapshot carries data and index metadata, not ILM state: a restored index does not resume
  its lifecycle until it is attached to a policy again.
- `include_global_state` is `false` in the policy. A whole-cluster restore would also need cluster
  settings, templates and pipelines, which are managed in Git.
- If the repository is missing after a rebuild, reconcile the ExternalSecret and the
  `secureSettings` patch (`kubernetes/platform/elastic-stack/app/components/snapshots/`) before
  attempting a restore.
- A restored index keeps the settings of the snapshot; a mapping or analysis change made after the
  snapshot is not present in the copy.

