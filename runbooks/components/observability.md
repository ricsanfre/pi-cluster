# Monitoring and Tracing Runbooks

## OBS-001 Prometheus Target Missing Triage

<a id="runbook-obs-001"></a>
Runbook ID: `OBS-001`
Owner: Observability Platform
Severity: `SEV-2`

Objective: Restore monitoring visibility when scrape targets disappear or are down.

Preconditions:
- `kubectl` with the `picluster-prod` context and `flux` installed.
- `kubectl --context picluster-prod` access to the `kube-prom-stack` namespace.

Procedure:

1. Identify missing targets in Prometheus UI and confirm namespace/workload impact.
2. Check ServiceMonitor/PodMonitor existence and selector alignment.

```bash
kubectl --context picluster-prod get servicemonitor,podmonitor -A | grep -i <target>
kubectl --context picluster-prod -n <ns> get svc,pods --show-labels
```

3. Validate scrape endpoint reachability and TLS/auth requirements.
4. Check Prometheus and operator logs.

```bash
kubectl --context picluster-prod -n kube-prom-stack logs deploy/kube-prometheus-stack-operator --tail=200
kubectl --context picluster-prod -n kube-prom-stack get pods
```

5. Fix labels/selectors/ports/certs in Git and reconcile.

Verify:

- Target appears as `UP` in Prometheus.
- Alert noise related to missing target clears.

Rollback:

1. Revert monitor changes to last known-good commit.
2. Reconcile monitoring Kustomization.

### Known failure: `vault` target down with `unable to read auth` after a cold boot

Symptom: `up{job="vault"}` is `0` and the Prometheus targets API shows the scrape error
`unable to read auth` for `https://vault.homelab.ricsanfre.com:8200/v1/sys/metrics`. Vault itself
answers `200` on `/v1/sys/health`.

Cause: `vault-agent-injector` has `failurePolicy: Ignore`. A Prometheus pod created during boot
before the injector was Ready is never mutated: it has no `vault-agent` sidecar and no
`/vault/secrets/token`, while the scrape config in
`kubernetes/platform/kube-prometheus-stack/app/components/vault-agent/values.yaml` references that
credentials file.

1. Confirm the missing injection on the pod.

```bash
kubectl --context picluster-prod -n kube-prom-stack get pod prometheus-kube-prometheus-stack-0 \
  -o jsonpath='{.spec.containers[*].name}{"\n"}{.spec.initContainers[*].name}{"\n"}'
kubectl --context picluster-prod -n vault get pods
```

Healthy: `vault-agent` is in `spec.containers` and `vault-agent-init` is in `spec.initContainers`;
the `vault-agent-injector` pod is `1/1`. If they are absent and the injector is now Ready, continue.

2. Recreate the Prometheus pod so the StatefulSet controller creates it again with the injector ready.

```bash
kubectl --context picluster-prod -n kube-prom-stack delete pod prometheus-kube-prometheus-stack-0
kubectl --context picluster-prod -n kube-prom-stack wait pod/prometheus-kube-prometheus-stack-0 \
  --for=condition=Ready --timeout=180s
```

3. Verify the target and Vault metrics.

```bash
kubectl --context picluster-prod get --raw \
  '/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query=up{job="vault"}'
kubectl --context picluster-prod get --raw \
  '/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query=vault_core_unsealed'
kubectl --context picluster-prod -n kube-prom-stack get pvc
```

Healthy: `up{job="vault"}` is `1`, `vault_core_unsealed` is `1`, and the Prometheus TSDB PVC remains
`Bound`. No manifest change is needed; the PVC is retained across the pod recreate. Rollback: the
StatefulSet recreates the pod; if it does not become Ready, inspect its events before taking further
action and do not delete the PVC.

## OBS-002 Alertmanager Notification Failures

<a id="runbook-obs-002"></a>
Runbook ID: `OBS-002`
Owner: Observability Platform
Severity: `SEV-2`

Objective: Restore delivery when Prometheus evaluates a rule and Alertmanager shows the alert, but no notification arrives at the receiver.

Preconditions:
- `kubectl --context picluster-prod` and `flux`
- `~/.secrets/telegram.ini` on the controller (token and chat ID). Never print or paste the token.

Procedure:

1. Confirm the alert reached Alertmanager, not just Prometheus.

```bash
kubectl --context picluster-prod get --raw \
  "/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/alerts" \
  | jq -r '.data.alerts[] | "\(.labels.alertname) \(.state)"'
kubectl --context picluster-prod -n kube-prom-stack port-forward svc/kube-prometheus-stack-alertmanager 19093:9093
curl -s http://127.0.0.1:19093/api/v2/alerts | jq -r '.[] | "\(.labels.alertname) ns=\(.labels.namespace // "-") state=\(.status.state) inhibited=\(.status.inhibitedBy|length)"'
```

2. Confirm a receiver exists. The chart ships none: the generated config has only `receivers: - name: "null"` and every alert is dropped.

```bash
kubectl --context picluster-prod -n kube-prom-stack get alertmanagerconfig,externalsecret
kubectl --context picluster-prod get --raw \
  "/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-alertmanager:9093/proxy/api/v2/status" \
  | jq -r '.config.original' | grep -E '^receivers:|^- name:'
```

3. Check the **namespace matcher trap** (the most common cause after a receiver is added). With the default `OnNamespace` strategy the operator injects `namespace="<config-namespace>"` into the first-level route, so alerts from any other namespace fall through to `null`.

```bash
kubectl --context picluster-prod get --raw \
  "/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-alertmanager:9093/proxy/api/v2/status" \
  | jq -r '.config.original' | sed -n '/^route:/,/^receivers:/p' | grep -E 'receiver:|namespace='
```

Fix in Git: `alertmanagerSpec.alertmanagerConfigMatcherStrategy.type` =
`OnNamespaceExceptForAlertmanagerNamespace` when the `AlertmanagerConfig` is in the
Alertmanager's namespace (the prod setup), or `None` for a config in another namespace.
Reconcile `kube-prometheus-stack-app`; no pod restart is needed.

4. Check the secret sync, and do not confuse it with the startup race. The operator rejects an
   `AlertmanagerConfig` whose secret does not exist yet:

```bash
kubectl --context picluster-prod -n kube-prom-stack get externalsecret alertmanager-telegram   # SecretSynced / True
kubectl --context picluster-prod -n kube-prom-stack logs deploy/kube-prometheus-stack-operator --since=10m \
  | grep -E 'skipping alertmanagerconfig|sync alertmanager'
```

A single `unable to get secret "alertmanager-telegram"` right after the first apply is the race;
the operator retries on its resync (~5 min). Persistent warnings mean the ExternalSecret is failing.

5. Prove the token/chat pair independently of Alertmanager. Run on the controller; do not paste the
   token into a ticket or chat:

```bash
source <(grep -E '^(bot_token|chat_id)' ~/.secrets/telegram.ini | sed 's/ *= */=/')
curl -s -X POST "https://api.telegram.org/bot${bot_token}/sendMessage" \
  -d "chat_id=${chat_id}" -d "text=alert delivery test"
```

6. Send a synthetic alert through Alertmanager and read the counters:

```bash
printf '[{"labels":{"alertname":"DeliveryTest","severity":"info","namespace":"kube-prom-stack"},"annotations":{"summary":"delivery test"},"startsAt":"%s","endsAt":"%s"}]\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(date -u -d '+3 min' +%Y-%m-%dT%H:%M:%SZ)" > /tmp/alert.json
curl -s -X POST -H 'Content-Type: application/json' --data @/tmp/alert.json http://127.0.0.1:19093/api/v2/alerts
```

Then check `alertmanager_notifications_total{integration="telegram"}` increments and
`alertmanager_notifications_failed_total{integration="telegram"}` stays 0 (through the Prometheus
service proxy).

7. Rotate the token only when it is suspected compromised: `@BotFather` `/revoke`, update
   `~/.secrets/telegram.ini`, run `make load-external-services-keys`, then force the
   `ExternalSecret` refresh (it polls hourly).

8. Literal placeholders in the message body (`{{ $labels... }}`, `{{ $value }}`) are a **rule**
   problem, not an Alertmanager one: the `PrometheusRule` annotation still carries the Helm-escaped
   `{{`{{`}}` form. Check the live rule and fix the mixin generator (see #2029), not the receiver.

```bash
kubectl --context picluster-prod get prometheusrule -n kube-prom-stack node-exporter -o json \
  | jq -r '.spec.groups[].rules[] | select(.alert=="NodeCPUHighUsage") | .annotations.description'
```

Verify:
- The test message arrives at the chat.
- `alertmanager_notifications_total{integration="telegram"}` increases and `failed_total` does not.
- The generated route has no unexpected `namespace=` matcher.

Rollback:
1. Revert the values/component commit and reconcile `kube-prometheus-stack-app`.
2. Reverting to the `null` receiver stops delivery entirely — use it only to unblock a broken
   Alertmanager, then fix forward.

References:
- `kubernetes/platform/kube-prometheus-stack/app/components/alerting/`
- `docs/_docs/monitoring.md` (Alert delivery)
- `operational-status/prod/cluster-status.md` (alerting timeline and gotchas)

## OBS-004 Loki Ingestion and Retention Issues

<a id="runbook-obs-004"></a>
Runbook ID: `OBS-004`
Owner: Observability Platform
Severity: `SEV-2`

Objective: Restore Loki ingestion/query health and retention behavior.

Procedure:

1. Check Loki and agent pod health.

```bash
kubectl -n loki get pods
kubectl -n fluent get pods
```

2. Validate ingest path from Fluent Bit/Promtail to Loki endpoint.
3. Check object storage connectivity and auth for chunks/index.
4. Verify retention/compaction settings and available storage.
5. Reconcile observability stack config if drift is suspected.

Common cause: unbounded label cardinality.

`429 maximum active stream limit exceeded` and an OOM-looping ingester usually mean one label
value is unbounded, not that the ingester is undersized. `host` is the usual culprit: an upstream
parse failure puts a blob (often a full JSON log line) in `host`, and every distinct value becomes
a new stream.

```bash
# in-memory streams for the ingester (a healthy homelab is dozens, not thousands)
kubectl -n loki get --raw "/api/v1/namespaces/loki/pods/loki-write-0:3100/proxy/metrics" \
  | grep -E '^loki_ingester_memory_streams'
```

Fluentd drops records whose `host` is not a plain hostname before the Loki output
(`@OUTPUT_LOKI`); those records still reach Elasticsearch. If the count is still in the thousands,
the malformed streams are persisted in the ingester WAL and are replayed on every restart — check
`msg="Recovered from WAL segments"`. Clearing `/var/loki/wal` while the ingester is stopped
discards them, at the cost of the unflushed Loki copy (Elasticsearch keeps the full history).

Second common cause: **Fluent Bit ≥ 5.0.4 sending Forward protocol v1.5**. If `skip invalid event`
appears with `time=[..., {}]` and the fields themselves parse correctly, the agent is missing
`Retain_Metadata_In_Forward_Mode false` (`retain_metadata_in_forward_mode: false` in Helm values).
fluentd < 1.20 cannot decode that format and drops every event. See
[Fluent Bit upgrade notes](https://docs.fluentbit.io/manual/installation/upgrade-notes#forward-output-retain_metadata_in_forward_mode-default-changed-to-true).

Third common cause: **an output buffer overflow on the aggregator drops records for every sink.**
fluentd's `@type copy` is not isolated per store: `@OUTPUT_LOKI` and `@OUTPUT_ES` are stores of the
same `copy`, both with `retry_forever true`. When the Loki store cannot flush, its buffer fills and
the store throws (`BufferOverflowError`, `overflow_action=:throw_exception`), so the copy fails as a
unit and **Elasticsearch loses the same records**. This happened on 2026-11-20 between 14:39Z and
14:47Z while `loki-write` was OOM-looping.

Symptom: a gap in *both* sinks while the agents keep sending, with the output queue not draining:

```bash
kubectl -n fluent logs deploy/fluentd --since=15m | grep -E 'BufferOverflow|overflow_action'

# queue and retry counters are per store — check them before blaming the inputs
curl -sG "$PROM/api/v1/query" --data-urlencode 'query=fluentd_output_status_buffer_queue_length'
curl -sG "$PROM/api/v1/query" --data-urlencode 'query=fluentd_output_status_retry_count'
```

The fix is on the output side, not the input side: set `overflow_action` on the Loki store, or give
Loki its own `<match>` with a bounded buffer, so one jammed sink cannot starve the other.

As of 2026-11-21 both stores use a **file buffer** on a 1 GiB `emptyDir`
(`/var/log/fluent/buffer/{es,loki}`, `total_limit_size 400MB` each) with
`overflow_action drop_oldest_chunk`. Overflow now drops the oldest chunks of the jammed store only
and never raises `BufferOverflowError` into the shared `copy`, so a Loki outage no longer stalls
Elasticsearch (and vice versa). The trade-off is deliberate: under a long sink outage the oldest
records of *that* sink are dropped instead of the whole batch being lost. The buffer survives a
container restart but not a POD reschedule (the aggregator is a `Deployment` with an HPA).

**Confirming that one host is actually shipping**

`fluentd_input_status_num_records_total` is emitted by a `prometheus` filter **after** `in_forward`
accepts the event, and is labelled with the record's `hostname`. A sender whose events are rejected has
**no series at all**, so always compare per host — several agents emit the same `host.*` tags and a
cluster-wide total hides the missing one.

```bash
# accepted records per reporting host, last 15m
curl -sG "$PROM/api/v1/query" --data-urlencode 'query=sum by (hostname) (increase(fluentd_input_status_num_records_total{tag=~"host.*"}[15m]))'

# anything being rejected right now (one line per dropped event)
kubectl -n fluent logs deploy/fluentd --since=10m | grep -c 'skip invalid event'
```

Then confirm at the destination (`host="<name>"` in Loki, or the index in Elasticsearch): the input
counter proves the aggregator accepted the batch, not that it reached a sink.


Verify:

- New logs appear in Grafana Explore.
- Query latency/error rate returns to normal.
- Retention jobs complete without errors.

Rollback:

1. Revert recent Loki config/image changes.
2. Reconcile observability manifests and revalidate ingestion.

## OBS-005 Tempo Tracing Pipeline Outage

<a id="runbook-obs-005"></a>
Runbook ID: `OBS-005`
Owner: Observability Platform
Severity: `SEV-2`

Objective: Restore trace ingestion and querying when Grafana/Tempo shows no new traces or Tempo
components are not Ready. Tempo 3.x runs the Kafka ingest path: distributor -> `tempo-traces` ->
block-builder/live-store, with backend-scheduler/backend-worker for compaction. See
`/docs/tracing/` for the architecture.

Preconditions:
- `kubectl --context picluster-prod` and `flux` on the controller.
- Access to the `tempo`, `kafka` and `kube-prom-stack` namespaces.
- Git access to the Tempo 3.x migration commits for the rollback path.

Procedure:

1. Confirm the failing layer before changing anything.

```bash
flux --context picluster-prod get kustomizations -n flux-system | grep -E 'tempo|kafka'
flux --context picluster-prod get helmreleases -n tempo
kubectl --context picluster-prod -n tempo get pods -o wide
kubectl --context picluster-prod -n tempo get events --sort-by=.lastTimestamp | tail -20
kubectl --context picluster-prod -n tempo logs tempo-live-store-0 --tail=100
kubectl --context picluster-prod -n tempo logs tempo-block-builder-0 --tail=100
```

2. Check the Kafka prerequisite (topic, KafkaUser, SCRAM secret).

```bash
kubectl --context picluster-prod -n kafka get kafkatopic tempo-traces kafkauser tempo
kubectl --context picluster-prod -n tempo get externalsecret tempo-kafka-externalsecret
```

Healthy: `KafkaTopic/tempo-traces` `READY=True`, `KafkaUser/tempo` `READY=True`, and the
ExternalSecret `SecretSynced=True`. If the secret fails, check the Vault entry `kafka/tempo`
(`terraform/vault/resources/secrets/kafka.json`, applied with `make configure-vault`).

3. Check the mesh path. The `kafka` namespace enforces `kafka-strict` (STRICT mTLS); the non-mesh
   Tempo client is only allowed when the `tempo` namespace is enrolled in Istio ambient.

```bash
kubectl --context picluster-prod get ns tempo -o jsonpath='{.metadata.labels.istio\.io/dataplane-mode}{"\n"}'
```

Expected: `ambient`. If it is empty, reconcile `tempo-app` (the label comes from
`kubernetes/platform/tempo/app/components/istio`) and restart the Tempo pods so ztunnel captures
them. Symptom in `tempo-live-store-0` / `tempo-block-builder-0` logs:
`broker closed the connection immediately during api versions negotiation` or `is TLS missing?`.

4. Check ingest metrics and Kafka lag through the Prometheus proxy.

```bash
PROM='kubectl --context picluster-prod get --raw /api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query'
$PROM?query=sum%20(rate(tempo_distributor_kafka_write_bytes_total%5B5m%5D))
$PROM?query=tempo_live_store_ready
$PROM?query=max%20by%20(group,%20partition)%20(tempo_ingest_group_partition_lag_seconds)
$PROM?query=sum%20(rate(tempo_block_builder_flush_size_bytes_count%5B5m%5D))
```

Healthy: distributor writes > 0 while traces are flowing, `tempo_live_store_ready` = 1,
partition lag stays flat, and block-builder flushes blocks as data ages out of the live window.

5. Check the query path and S3 backend.

```bash
kubectl --context picluster-prod -n tempo get externalsecret tempo-externalsecret
kubectl --context picluster-prod get --raw "/api/v1/namespaces/tempo/services/tempo-query-frontend:3200/proxy/api/search?limit=1"
kubectl --context picluster-prod -n tempo logs deploy/tempo-querier --tail=100
```

Healthy: `SecretSynced=True`, the search API returns trace IDs, and querier logs show no S3
credential/endpoint errors.

6. Recover a failed Helm upgrade. Chart `1.64.0` -> `4.4.1` changed the memcached Service to
   headless and renamed the StatefulSet `serviceName`, both immutable. The rollout fails with
   `spec.clusterIPs[0]: ["None"] may not change once set` and `spec.serviceName ... field is
   immutable`. Recreate the old objects and let Flux retry:

```bash
flux --context picluster-prod suspend hr tempo -n tempo
helm --kube-context picluster-prod -n tempo history tempo --max 5
kubectl --context picluster-prod -n tempo delete statefulset tempo-memcached
kubectl --context picluster-prod -n tempo delete service tempo-memcached
flux --context picluster-prod resume hr tempo -n tempo
```

If the release is stuck in repeated rollbacks, complete a healthy revision first
(`helm --kube-context picluster-prod -n tempo rollback tempo <deployed-rev>`), delete the old
memcached objects again, then let Flux upgrade to 4.4.1.

Verify:

- `flux get kustomizations -n flux-system` and `flux get helmreleases -A` are all `Ready=True`;
  `HelmRelease/tempo` reports `Ready=True` with chart `4.4.1` and no `ConfigurationWarning`.
- All Tempo pods (`distributor`, `querier`, `query-frontend`, `backend-scheduler`,
  `backend-worker`, `block-builder`, `live-store`, `memcached`) are `Running`.
- New traces appear in Grafana/Tempo and the search API returns results; distributor Kafka writes
  increase and Kafka consumer lag is flat.
- No `TempoDistributorKafkaProduceFailing` or `TempoLiveStore*`/`TempoBlockBuilder*` alerts fire.

Rollback (back to Tempo 2.x):

Tempo 3.1 writes `vParquet5` blocks (`storage.trace.block.version: vParquet5`). Tempo 2.x can read
blocks written before that switch (`vParquet4` and older) but **cannot read `vParquet5` blocks**:
traces ingested after the `vParquet5` switch (and before reverting to 2.x) are not queryable after a
rollback. Kafka credentials/topic and the ambient namespace label can remain while 2.x runs; 2.x does
not use Kafka.

1. Suspend the HelmRelease so Flux does not fight the rollout: `flux --context picluster-prod
   suspend hr tempo -n tempo`.
2. Delete the `tempo-memcached` Service and StatefulSet once more: going back to chart `1.64.0`
   hits the same immutable fields in reverse (the 4.4.1 objects are headless with
   `serviceName: tempo-memcached`, 1.64.0 uses a ClusterIP Service with `serviceName: memcached`).
3. Revert the Tempo 3.x migration commit/PR through a new Git commit (never rewrite history) and
   merge it during the rollback window so `master` restores chart `1.64.0` and the 2.x values
   (ingester, compactor, `metrics-generator` local-blocks, S3 env wiring).
4. Reconcile source + root Kustomization and resume the HelmRelease; confirm 2.x pods
   (`ingester`, `compactor`, `distributor`, `querier`, `query-frontend`, `metrics-generator`,
   `memcached`) are Ready and historical queries work.
5. Keep the `tempo-traces` KafkaTopic/KafkaUser until 2.x is confirmed healthy; remove them later
   in a follow-up commit. Expect a short ingest gap during the cutover: traces not yet flushed by
   3.x live-stores/block-builders may need Kafka or a later replay, and clients retry while Tempo
   is unavailable.

References:
- `/docs/tracing/` — Tempo 3.x architecture, values and monitoring.
- Issue `#2065` — migration plan and decisions; upstream [Migrate to 3.0](https://grafana.com/docs/tempo/latest/set-up-for-tracing/setup-tempo/migrate-to-3/).
- `kubernetes/platform/tempo/` — app overlays, Kafka config, monitoring/dashboards.

## OBS-006 Prometheus TSDB Capacity and Cardinality

<a id="runbook-obs-006"></a>
Runbook ID: `OBS-006`
Owner: Observability Platform
Severity: `SEV-2`

Objective: bring `prometheus_tsdb_head_series`, process memory and PVC usage back under control
when Prometheus approaches its limit, without losing coverage.

Procedure:

1. Measure the pressure: head series, RSS against the container limit, and PVC usage.

```bash
PROM='kubectl --context picluster-prod get --raw /api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy'
$PROM/api/v1/query?query=sum(prometheus_tsdb_head_series)
$PROM/api/v1/query?query=topk(10,count%20by%20(job)(%7B__name__%3D~%22.%2B%22%7D))
$PROM/api/v1/query?query=kubelet_volume_stats_used_bytes{persistentvolumeclaim=~"prometheus-.*"}
```

2. Break the biggest job down by metric name, then check whether the repository actually reads those
   families (`grep` the k3s mixins, alert rules and dashboards).

```bash
$PROM/api/v1/query?query=topk(15,count%20by%20(__name__)(%7B__name__%3D~%22.%2B%22%7D))
```

3. Remember the k3s shape: `kubeApiServer`/`kubeEtcd` ServiceMonitors are disabled and the **kubelet
   endpoint serves the embedded control-plane metrics** (`apiserver_*` histograms, etcd client
   latency). Drop unused families in the `k3s` component
   (`platform/kube-prometheus-stack/app/components/k3s/values.yaml`), never by editing the cluster.
   Because `kubeApiServer` is disabled, its default `metricRelabelings` (the noisy apiserver bucket
   drop) do not run either: replicate them in the `kubelet` ServiceMonitor of the same component.
   That trims the `le` buckets of `apiserver_request_{,sli,slo_}duration_seconds_bucket` (measured
   ~37 k series) without dropping the families.

4. Keep `retentionSize` below the PVC: it counts TSDB blocks only, and the WAL adds ~1.4 GB. With a
   10 GiB PVC use `8GB`; raise it to `14GB` only when the PVC is expanded.

5. Merge, then reconcile source and the HelmRelease Kustomization (source first).

Verify:

- The instant series count for the job drops on the next scrape (`count({job="kubelet"})`), while
  `prometheus_tsdb_head_series` and RSS fall only at the next head garbage collection / block cut —
  the head keeps stale series until its minimum time passes their last sample (typically 2-3 h).
- The effective retention is `prometheus_tsdb_retention_limit_bytes` / `_seconds`. Prometheus 3.x reads
  retention from the generated config (`storage.tsdb.retention.*` in `/api/v1/status/config`), so
  `/api/v1/status/flags` can still show the old `--storage.tsdb.retention.size` value and must not be
  used alone to confirm the change.
- PVC usage falls only as blocks written before the change expire (≤ retention).
- The k3s apiserver dashboard and the operational etcd/API queries still work
  (`apiserver_request_duration_seconds_bucket`, `apiserver_request_sli_duration_seconds_bucket`,
  `etcd_server_*`, `etcd_disk_*` were kept).
- `prometheus_tsdb_compactions_failed_total` is flat and no `DiskFull` events appear.

Rollback:

1. Remove the `metricRelabelings` entries and reconcile; the series return on the next scrape.
2. Revert `retentionSize`; note that PVC growth itself is not reversible.
