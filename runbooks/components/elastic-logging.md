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

### Corrupt translog on a write index (`TranslogCorruptedException`)

Symptom: after an **unclean shutdown or power loss**, Elasticsearch starts and one or more *current
write indices* (the ILM rollover target, for Fluentd `fluentd-<dataset>-default-00000N`) never become
active. `_cluster/health` is `red` with `unassigned_primary_shards > 0`, and the ES log carries:

```
failed shard on node [...]: failed to recover from translog
Caused by: org.elasticsearch.index.translog.TranslogCorruptedException:
  translog from source [.../indices/<uuid>/0/translog/translog-306.tlog] is corrupted, translog truncated
  ... or: operation size must be at least 4 but was: 0
```

This is a **translog** failure, not a segment failure: the committed Lucene files are usually intact,
and `allocate_empty_primary` discards them. Compare the two sizes before deciding how much you care:

```bash
PW=...   # elastic superuser; see the credentials note in the section above
kubectl -n elastic exec efk-es-default-0 -c elasticsearch -- curl -s -u "elastic:$PW" \
  'localhost:9200/_cat/indices/<index>?v&h=index,health,status,docs.count,store.size'
kubectl -n elastic exec efk-es-default-0 -c elasticsearch -- bash -c \
  'du -sh /usr/share/elasticsearch/data/indices/<uuid>/0/{translog,index}'
```

1. Confirm no valid copy exists and that a snapshot covers the older history.

```bash
curl -s -u "elastic:$PW" -H 'Content-Type: application/json' -X POST "$ES/_cluster/allocation/explain" \
  -d '{"index":"<index>","shard":0,"primary":true}'     # expect no_valid_shard_copy
curl -s -u "elastic:$PW" "$ES/_snapshot/<repo>/<snapshot>?filter_path=snapshots.indices" \
  | tr ',' '\n' | grep '<index>'
```

2. **Preserve history**: restore the last good snapshot under a `restored-` prefix. Restore with
   `include_aliases:false` or the rollover alias (`fluentd-<dataset>`) would gain a second write index.

```bash
curl -s -u "elastic:$PW" -H 'Content-Type: application/json' -X POST \
  "$ES/_snapshot/<repo>/<snapshot>/_restore?wait_for_completion=false" -d '{
    "indices": "<index>",
    "ignore_unavailable": true,
    "include_global_state": false,
    "include_aliases": false,
    "rename_pattern": "(.+)",
    "rename_replacement": "restored-$1",
    "index_settings": {"index.number_of_replicas": 0}
  }'
# wait, then verify docs counts against the snapshot's end_time
curl -s -u "elastic:$PW" "$ES/_cat/indices/restored-*?v&h=index,health,docs.count"
```

3. **Recover the live index**: re-initialise the shard empty. `node` is mandatory, and the loss is
   accepted explicitly.

```bash
curl -s -u "elastic:$PW" -H 'Content-Type: application/json' -X POST "$ES/_cluster/reroute" -d '{
  "commands": [
    {"allocate_empty_primary": {"index": "<index>", "shard": 0,
                                "node": "efk-es-default-0", "accept_data_loss": true}}
  ]}'
```

Repeat steps 2–3 for each red write index (batch the `allocate_empty_primary` commands in one
`_cluster/reroute`). Fluentd keeps retrying with bounded buffers, so it **replays its backlog** into
the fresh index once the primary is active — expect the doc count to recover further than the
snapshot alone.

4. Verify: `unassigned_primary_shards` is 0, the alias still has `is_write_index=true`, and Fluentd
   stops logging `read timeout reached` / `buffer overflow action=:drop_oldest_chunk`. Then let Flux
   re-converge: `flux reconcile kustomization elastic-stack-app -n flux-system` (the ES health check
   failing keeps every dependent Kustomization blocked).

**Two dead ends** (observed 2026-12-13, ES 9.6.0) — do not burn time on them:

- **Moving the `translog` directory aside does not work.** Recovery aborts with
  `java.nio.file.NoSuchFileException: .../translog/translog.ckp`; a *valid* checkpoint is mandatory,
  and ES only writes one itself when it opens a shard it considers clean.
- **`elasticsearch-shard remove-corrupted-data` refuses to run while Elasticsearch is up**:
  `failed to lock node's directory, is Elasticsearch still running? … Lock held by another program:
  /usr/share/elasticsearch/data/node.lock`. Using it means a real stop (scale the `Elasticsearch` CR
  nodeSet to 0, run the tool from a helper pod on the data PVC, scale back). It is only worth it when
  the committed segments must be preserved — and note the ES 9 image ships `elasticsearch-shard`, not
  the old `elasticsearch-translog`.

Notes:

- Replica shards that cannot be allocated on a single-node cluster (system indices with `replica=1`)
  leave the cluster **yellow**. That is the healthy steady state here; check
  `unassigned_primary_shards = 0` instead of insisting on green.
- After such a recovery, Fluentd's ILM templates and policy are re-asserted on its next flush
  (`Template '…' overwritten`, `Installing ILM policy`) — that is normal, not a rollback.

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
- If Elasticsearch is reachable and the snapshot repository exists (check `_snapshot/_all`), prefer
  restoring the affected indices from its last snapshot. When Elasticsearch cannot start because the
  volume will not mount, keep a Longhorn snapshot/backup as the recovery asset and proceed with the
  manual fsck below.

Procedure:

1. Stop reconciliation and the pod. Suspend the Flux Kustomization first so its health checks and
   reconciles do not fight the scale-down; the ECK operator is a StatefulSet in the `elastic`
   namespace, so scale it and the ES StatefulSet to 0.

```bash
flux suspend kustomization elastic-stack-app -n flux-system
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
and assess the data loss. Observed 2026-12-19: on the freshly reattached device `fsck.ext4 -f -y`
returned `0` (clean), yet the mount failure cleared after the detach/attach and ES recovered without
data loss. Always run the fsck, and inspect the ES startup log for `failed recovery` in step 5.

4. Detach and restore. Delete the manual `VolumeAttachment`; if it hangs on the `longhorn.io`
   finalizer, remove the finalizer so the volume detaches, then scale the operator up **first** and
   the StatefulSet second, and resume Flux.

```bash
kubectl -n longhorn-system delete volumeattachment.longhorn.io <volume>
# if it is stuck Terminating with the longhorn.io finalizer:
kubectl -n longhorn-system patch volumeattachment.longhorn.io <volume> \
  --type merge -p '{"metadata":{"finalizers":[]}}'
# wait for detached, then operator first, STS second:
kubectl -n elastic scale sts elastic-operator --replicas=1
kubectl -n elastic scale sts efk-es-default --replicas=1
flux resume kustomization elastic-stack-app -n flux-system
flux reconcile kustomization elastic-stack-app --with-source
```

Longhorn's admission webhook re-adds the `longhorn.io` finalizer on every `VolumeAttachment` update,
so deleting the object makes Longhorn recreate an empty placeholder owned by the Volume. That is
expected: success is an empty `spec.attachmentTickets` and the volume `detached`, not an absent
object. Do not keep deleting the placeholder.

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

**Incident record (2026-12-19).** A cold boot left the ES data volume with kubelet `fsck -a` errors
(`Invalid inode number for '.' in directory inode …`). Following this procedure, the manual
`fsck.ext4 -f -y` on the reattached device returned clean (`rc=0`) and the fresh detach/attach cleared
the mount; ES started and recovered to yellow with 121 active primaries and 0 unassigned primaries, no
Lucene `failed recovery`, and no data loss. The `VolumeAttachment` delete triggered the empty
placeholder recreate described in step 4. A leftover `readyToUse=false`, size-0 Longhorn snapshot
remained on the volume; inspect it before removing it once ES is healthy.

### Volume stuck after a pod recreate (`applyFSGroup … bad message`)

Symptom: the ES pod stays in `Init` and the kubelet reports, repeatedly:

```
MountVolume.SetUp failed for volume "pvc-…":
applyFSGroup failed … readdirent …/mount/indices/<uuid>/0/index: bad message
```

The Longhorn volume is `attached`/`healthy`, all replicas `running`, and the engine logs show no block
errors. This is **not** the ext4 corruption above: `bad message` (EBADMSG) on a directory read comes
from a mount left behind by the pod that owned the volume, and the kubelet's fsGroup walk trips over
it. A fresh detach/attach clears it — running `fsck` for this signature wastes a node-level
intervention and does not address the cause.

Procedure:

1. Stop both controllers so nothing recreates the pod while the volume is detached. Suspend Flux for
   the elastic app first, otherwise the reconcile fights the scale-down.

```bash
flux suspend kustomization elastic-stack-app -n flux-system
kubectl -n elastic scale sts elastic-operator --replicas=0
kubectl -n elastic scale sts efk-es-default --replicas=0
```

2. Wait until Longhorn reports the volume `detached` (10–30 s):

```bash
kubectl -n longhorn-system get volumes.longhorn.io <volume> -o jsonpath='{.status.state}{"\n"}'
```

3. Scale the operator back **first**, then the StatefulSet. The ECK operator issues the transport
   certificates the init container waits for; scaling only the StatefulSet leaves the pod stuck on
   `waiting for the transport certificates (/mnt/elastic-internal/transport-certificates/…tls.key)`.

```bash
kubectl -n elastic scale sts elastic-operator --replicas=1
kubectl -n elastic scale sts efk-es-default --replicas=1
```

4. Confirm the mount and the cluster:

```bash
kubectl -n elastic describe pod efk-es-default-0 | grep -c FailedMount   # expect 0
kubectl -n elastic get elasticsearch efk -o jsonpath='{.status.phase} {.status.health}{"\n"}'
```

5. Resume Flux and reconcile. The CR remains the source of truth for `count` and the resources, so
   the StatefulSet scale is not drift:

```bash
flux resume kustomization elastic-stack-app -n flux-system
flux reconcile kustomization elastic-stack-app --with-source
```

Observed 2026-12-12: a pod recreate from a memory change hit this signature; detach/attach fixed it in
about 2 minutes with no filesystem errors and no data loss. `count: 0` on the Elasticsearch CR is
**not** an option — ECK rejects it with `Elasticsearch needs to have at least one master node` — which
is why the scale-down is done on the StatefulSet with the operator paused.

### Restore from a snapshot

Snapshots live in the RustFS bucket `k3s-elastic-snapshots`, registered in Elasticsearch as the
repository of the same name and managed by the `k3s-daily` SLM policy
(`terraform/elastic/snapshot.tf`). Credentials are in the ES keystore (`s3.client.default.*`),
synced from Vault `secret/s3/elastic` through the `es-s3-snapshot-settings` Secret.

Read the admin password from the ECK secret without echoing it:

```bash
# operator terminal only; agent sessions must use scripts/k8s-secret.py (ADR 0013)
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

## ELASTIC-005 Elastic Stack Upgrade and Rollback

<a id="runbook-elastic-005"></a>
Runbook ID: `ELASTIC-005`
Owner: Observability Platform
Severity: `Maintenance` (planned), `SEV-2` if the rollback path is needed

Objective: move the Elastic stack to a new major/minor with the log pipeline intact, and be able to
get back to a working previous version.

Preconditions:

- A current, verified snapshot (`ELASTIC-001`, "Restore from a snapshot") — this is the **only**
  rollback path, there is no in-place downgrade.
- The aggregator image variant matching the **target** ES major exists and is published for both
  `linux/amd64` and `linux/arm64` (`ghcr.io/ricsanfre/fluentd-aggregator`), e.g.
  `v1.20.1-debian-1.1-es9` for ES 9.
- Memory headroom: ES needs ≥2 GiB and Kibana ≥1.5 GiB for 9.x (measured: 1420 MiB / 1000–1200 MiB).
- The OTel collector is healthy first — otherwise the second ingest path cannot be verified.
- Change window outside the SLM run (02:30 UTC).

### Version pairing rules

| Aggregator image | Elasticsearch server | Outcome |
| --- | --- | --- |
| ES 9 variant (`gem 9.x` + plugin `6.0.0`) | 9.x | supported |
| ES 8 image (`gem 8.18` + plugin `5.4.4`) | 9.x | works, but unsupported: the plugin has no ES 9 awareness (no compatibility headers, no version handling) |
| ES 8 image | 8.x | supported |
| ES 9 variant | 8.x | **hard failure**: `400 media_type_header_exception … Accept version must be either version 8 or 7, but found 9`, then `retry_forever` |

Consequences: the ES 8 image may stay in place while Elasticsearch restarts (the buffer covers the
window), but the image must be flipped **after** ES is healthy. Never deploy the new image first.

Procedure:

1. Record the baseline and take an on-demand snapshot.

```bash
ES=https://efk-es-http.elastic.svc:9200
# operator terminal only; agent sessions must use scripts/k8s-secret.py (ADR 0013)
ES_PW=$(kubectl -n elastic get secret efk-es-elastic-user -o jsonpath='{.data.elastic}' | base64 --decode)
curl -sk -u "elastic:$ES_PW" "$ES/_cluster/health?filter_path=status,unassigned_primary_shards"
curl -sk -u "elastic:$ES_PW" "$ES/_cat/indices/fluentd-*?v&h=index,docs.count&s=index"
curl -sk -u "elastic:$ES_PW" "$ES/_data_stream/logs-generic.otel-default?filter_path=data_streams.name,data_streams.indices"
curl -sk -u "elastic:$ES_PW" -X POST "$ES/_snapshot/k3s-elastic-snapshots/pre-upgrade-$(date +%Y%m%d%H%M)"
```

2. Bump the CRs first (ES and Kibana must stay on the same version). Do not touch the image yet.

```bash
kubectl -n elastic get elasticsearch efk -o jsonpath='{.spec.version} {.status.health}{"\n"}'
# commit spec.version in kubernetes/platform/elastic-stack/app/base/{elasticsearch,kibana}.yaml, push,
# then:
flux reconcile kustomization flux-system -n flux-system --with-source
flux reconcile kustomization elastic-stack-app --with-source
```

Expect: ES pod restarts once, `Ready` in ~2 min, health **RED → YELLOW → GREEN** within ~30 s while
indices recover; Kibana red for ~30 s during its saved-object migration, then green. Measured total on
a single node: **≈2.5 min**.

3. Verify data before touching the image.

```bash
curl -sk -u "elastic:$ES_PW" "$ES/_cat/indices/fluentd-*?v&h=index,docs.count"
curl -sk -u "elastic:$ES_PW" "$ES/_data_stream/logs-generic.otel-default?filter_path=data_streams.name,data_streams.indices"
curl -sk -u "elastic:$ES_PW" "$ES/_cluster/health?filter_path=status,unassigned_primary_shards"
```

4. Flip the aggregator image to the variant matching the new major, then confirm ingestion.

```bash
kubectl -n fluent get deploy fluentd -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
kubectl -n fluent logs deploy/fluentd --tail=200 | grep -E "media_type_header_exception|Accept version|is created for the index"
kubectl -n otel logs deploy/otel-collector --tail=200 | grep "Connected to Elasticsearch"
```

The collector's startup line must read the new version (`"version":"9.6.0"`). The aggregator must show
no media-type errors and keep creating aliases/ILM policies.

5. Post-checks: `ELASTIC-001` health, ILM (`_ilm/explain`), templates, the exporter scrape, and a
   marker through **both** paths (Fluent Bit → Fluentd, and OTLP → collector).

Rollback / caveats:

- **There is no in-place downgrade.** Once 9.x has written, 8.x cannot read the indices. The rollback
  is: scale the aggregator to 0, delete the Elasticsearch CR **and** its PVC, redeploy the previous
  version, restore the pre-upgrade snapshot (`ELASTIC-001`), repin the ES 8 image, unpark the
  aggregator. Deleting the CR alone is not enough: ECK retains the volume
  (`DeleteOnScaledownOnly`), and the new pod would mount 9.x data and fail to start.
- ECK refuses a **version downgrade on an existing CR** (`spec.version: Forbidden: Version downgrades
  are not supported`) — the CRs must be deleted and recreated, they cannot be edited back.
- Expect **duplicate log lines** across the window: both buffers are at-least-once and replay the last
  chunks (observed: baseline markers doubled). Do not treat that as data loss or corruption.
- An `elastic` **superuser cannot delete restricted (system) Kibana indices** (`403 … is unauthorized
  for user [elastic] … on restricted indices`). Recovery goes through Kibana's own migrations, not by
  deleting `.kibana*`.
- A Kibana pod that survives an Elasticsearch **data wipe** will report `green` while its saved-object
  alias is missing; the data-view API then fails with `Saved object index alias [.kibana_8.x.y] not
  found`. Restart Kibana after any restore/wipe and confirm the alias before trusting its health.
- ECK's readiness probe for Elasticsearch checks `:8080`, served with the internal
  `elastic-internal-probe` file-realm user. Disabling `xpack.security` removes that endpoint and the
  pod never becomes Ready — do not disable security to "simplify" an upgrade.
- Any step that recreates the Elasticsearch pod can leave a mount whose fsGroup walk fails with
  `bad message`. If the pod hangs in `Init`, follow `ELASTIC-001` → "Volume stuck after a pod
  recreate" (detach/attach) before considering an `fsck`.
- The snapshot carries data and index metadata, not ILM state or system indices (`.security`,
  `.kibana`); users/roles and Kibana objects are provisioned from Terraform.

Related runbooks: `ELASTIC-001` (health/restore), `ELASTIC-003` (ingestion failure), `OBS-006`
(Prometheus capacity, for the memory change).

## ELASTIC-006 Elasticsearch Native-Realm User Password Rotation

<a id="runbook-elastic-006"></a>
Runbook ID: `ELASTIC-006`
Owner: Platform
Severity: `Maintenance` or `SEV-2`

Objective: Rotate a Terraform-managed Elasticsearch native-realm user password from Vault without breaking the consumer.

Preconditions:
- Elasticsearch is healthy; a current snapshot exists (`ELASTIC-001`/snapshot checks).
- Vault and `config-elastic` Terraform CR are healthy; Vault path is `elastic/<user>`.
- User is declared in `terraform/elastic/resources/users/<user>.json`; its password is applied only when `password_wo_version` changes.
- Know the consumers:

| Vault path | User / consumer |
| --- | --- |
| `elastic/admin` | ES native `admin` user (manual/admin use) |
| `elastic/fluentd` | Fluentd/Fluent Bit and Fluentd external secret consumers |
| `elastic/grafana` | Grafana Elasticsearch datasource |
| `elastic/otel` | OpenTelemetry Collector Elasticsearch exporter |
| `elastic/prometheus` | Prometheus Elasticsearch exporter |

The ECK-generated `elastic` superuser (`efk-es-elastic-user`) and the `s3/elastic` snapshot S3 key are separate credentials and are not changed by this runbook.

Procedure:

1. Identify the target user JSON and all ExternalSecrets consuming its Vault path; notify users of the maintenance window.
2. Rotate `elastic/<user>` in Vault through its owner (`terraform/vault`; do not use a bare `vault kv put` against a Terraform-managed path without reconciling state).
3. Increment `password_wo_version` for that user in `terraform/elastic/resources/users/<user>.json` (for example `1` → `2`) in Git. This is required: changing Vault alone does not update the Elasticsearch user password.
4. Commit/merge the Git change and reconcile the Elastic stack config Kustomization:

```bash
flux --context picluster-prod reconcile kustomization elastic-stack-config -n flux-system --with-source
kubectl --context picluster-prod -n flux-system get terraform config-elastic
```

   Wait for `config-elastic` to apply the new password to Elasticsearch.
5. Force ESO sync for the affected consumers and restart the pods that read credentials at startup:
   - Fluentd deployment and Fluent Bit DaemonSet (`fluent` namespace).
   - OTel Collector (`otel` namespace).
   - Prometheus Elasticsearch exporter (`elastic` namespace).
   - Grafana (`grafana` namespace) only if its datasource did not refresh or Grafana reports auth errors; the Grafana operator can update the datasource from its secret ref.
6. Verify Elasticsearch authenticates the user with the new password, consumers recover without `security_exception`/`401`, and ESO reports `SecretSynced=True`.

Verify:
- `config-elastic` is `Ready=True` and applies with no auth error.
- Fluentd/Fluent Bit, OTel collector, Prometheus exporter and Grafana Elasticsearch queries succeed; logs show no authentication failures.
- Old password no longer authenticates.

Rollback:
1. Restore the previous `elastic/<user>` value through the Vault owner and increment `password_wo_version` again in Git.
2. Reconcile `elastic-stack-config`, force ESO sync, and restart the affected consumers. Never assume the old ES password remains valid after the first update.

References:
- `terraform/elastic/users.tf`, `terraform/elastic/resources/users/*.json`
- `kubernetes/platform/fluent/`, `kubernetes/platform/opentelemetry-collector/`, `kubernetes/platform/grafana/`, `kubernetes/platform/elastic-stack/`
- `design/secrets-rotation-spike.md` — Elasticsearch native-user rotation caveat

