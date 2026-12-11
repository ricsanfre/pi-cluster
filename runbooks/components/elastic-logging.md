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
