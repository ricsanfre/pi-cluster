# ADR 0015: RustFS Observability via OTLP Push and Host Log Tail

Date: 2026-12-08

## Status

Proposed

> **Decision updated 2026-12-08:** option 3 (**host-local relay on node1**) is selected instead of the
> original direct push to the in-cluster collector. RustFS is the backup backend and must not depend on
> the cluster for availability; the relay talks to RustFS over `localhost` and buffers to disk while the
> cluster is down. The direct push remains the fallback if the relay is too heavy.
>
> **Spike update 2026-12-08:** the Phase 2 verification spike ran (RustFS 1.0.7 → relay 0.166.0,
> host-local PoC). Series inventory, queue/replay and fail-open are verified and the alert metric names
> were corrected — see [Spike results](#spike-results-2026-12-08-rustfs-107). Still open: node1 (ARM64)
> footprint, the LAN-only collector exposure, and the `host_name` label promotion.

## Context

### Problem

On 2026-12-06, `node1` ran at ~98 % CPU for nine hours. The consumer was `rustfs` 1.0.4 at **380 % CPU
with zero disk and network I/O** — the scanner hot loop. It also starved Longhorn's `backup ls` calls
(S3 timeouts), so `BackupTarget/default` stayed `available=false` for seven days while Velero backups
kept running `PartiallyFailed`. The failure was found by inspection, **not by an alert**. The 1.0.7
upgrade fixed the loop (`MINIO-005`), but the observability gap remains.

Today the only RustFS signals are:

- node-level CPU/load/disk from `node-exporter` — the symptom, not the cause;
- `/var/log/rustfs/rustfs.log`, which did capture `Scanner periodic checkpoint save failed` every
  ~60 s before the upgrade — but nobody reads it.

### Current state (measured 2026-12-06, RustFS 1.0.7; re-checked 2026-12-08)

| Aspect | State |
| --- | --- |
| Version / unit | 1.0.7, `rustfs.service`, binary `/usr/local/bin/rustfs`, data `/storage/rustfs` |
| Scrape endpoint | **None.** `/metrics` → 403, `/minio/v2/metrics/*` → 403, `/v3/metrics` → 400 |
| Upstream position | Prometheus scrape rejected in rustfs/rustfs **#3082**; OTLP push is the supported path |
| Env file | `/etc/rustfs/rustfs.conf`; `RUSTFS_OBS_LOGGER_LEVEL=error`, `RUSTFS_OBS_LOG_DIRECTORY=/var/log/rustfs/`; **no `RUSTFS_OBS_ENDPOINT`** |
| Logs | `/var/log/rustfs/rustfs.log` (~1.2 MB, JSON lines, hourly rotation, 30 files, 2 GiB budget); journald has almost nothing |
| Host log agent | `fluent-bit.service` on node1 (root), inputs from `ansible/host_vars/node1.yml`, forwards to fluentd |
| OTel collector | `otel/otel-collector`, ClusterIP, 4317/4318/8888; metrics pipeline already `otlp → otlp_http/prometheus → kube-prometheus-stack-prometheus`; logs to Loki/Elasticsearch |
| Prometheus receiver | OTLP receiver already enabled (`open-telemetry-receiver` component, `enableOTLPReceiver: true`) |
| Existing repo task | `ansible/tasks/create_rustfs_bearer_token.yml` is a documented **no-op** — there is no bearer token to generate |

The backend path is almost complete. The missing pieces are (a) the **host-local relay** and
`RUSTFS_OBS_ENDPOINT` pointing at it, (b) a network path from the relay to the collector, (c) the log
tail, (d) rules and a dashboard. The published `docs/_docs/rustfs-baremetal.md` already describes the
OTLP variables but the endpoint is not set in this cluster — the docs read as if enabled.

### Requirements

- Detect a scanner loop, readiness degradation, restart loops, heal backlog and capacity pressure from
  RustFS itself, not only from host CPU.
- Ship the RustFS error log into Loki/Elasticsearch with a stable host/service label.
- Every change in Git and Ansible; no live edits on node1.
- Small footprint on a 4 GB Pi that also runs BIND and PXE.

### Non-goals

- A direct Prometheus scrape endpoint (does not exist; upstream declined it).
- An S3 access/audit-log pipeline or per-request tracing.
- Replacing node-exporter or duplicating its host metrics.

### Decision

Adopt **option 3 (host-local relay)**: a small `otelcol-contrib` service on node1 receives RustFS's
OTLP on `127.0.0.1:4318`, **buffers it on local disk**, and forwards it to the in-cluster collector over
a LAN-only exposure. RustFS therefore depends only on `localhost`, never on the cluster; the host
**fluent-bit** tails `/var/log/rustfs/rustfs.log` into the existing fluentd → Loki/Elasticsearch path as
before. No direct Prometheus scrape. Roll out in three phases: logs (no cluster change), metrics (local
relay + in-cluster exposure), then alerts/dashboard once the series are verified.

Option 1 (RustFS → in-cluster collector directly) is **rejected as the primary path**: RustFS is the
backup backend, and the cluster depends on it, not the reverse. It remains the fallback if the local
relay proves too heavy for the 4 GB node1.

## Options Considered

### Option 1: OTLP direct push + host log tail (fallback)

- **Pros:** reuses the existing collector → Prometheus/Loki pipeline; one exposure change plus one env
  var; covered logs and metrics; keeps every change in Git/Ansible.
- **Cons:** makes the **backup backend depend on a cluster service**; during a cluster outage RustFS
  would still send to an unreachable endpoint (fail-open, but telemetry is lost exactly when the cluster
  is unhealthy). Keep only as the fallback if a local relay is too heavy.

### Option 2: OTLP only

- **Pros:** least moving parts.
- **Cons:** no log coverage — the log line is what identified the scanner bug; metrics alone would
  have shown 380 % CPU but not why.

### Option 3: Host-local collector relay on node1 (selected)

- **Pros:** RustFS depends only on `localhost`; a cluster outage cannot affect the backup backend, and
  the relay buffers on local disk through it (telemetry survives and replays after recovery); reuses the
  same collector image/config family as the cluster.
- **Cons:** another systemd service on a 4 GB Pi (measure ~50–100 MB RSS); the relay still needs the
  LAN-only path to the in-cluster collector; a bounded queue means a long outage eventually drops the
  oldest telemetry.

### Option 4: Direct Prometheus scrape

Not possible: there is no scrape endpoint and upstream declined one (#3082).

### Option 5: Status quo (host CPU only)

Rejected: this is exactly how the nine-hour incident happened.

## Design

### Metrics — RustFS to the host-local relay, relay to the cluster

RustFS points at the **host-local relay**; the relay forwards to the in-cluster collector. The role
exposes `rustfs_server_env_extra`, appended verbatim to `/etc/rustfs/rustfs.conf`:

```yaml
rustfs_server_env_extra: |
  RUSTFS_OBS_ENDPOINT=http://127.0.0.1:4318
  RUSTFS_OBS_SERVICE_NAME=rustfs
  RUSTFS_OBS_ENVIRONMENT=production
  RUSTFS_OBS_METER_INTERVAL=60
  RUSTFS_OBS_METRICS_EXPORT_ENABLED=true
  RUSTFS_OBS_LOGS_EXPORT_ENABLED=false
  RUSTFS_OBS_TRACES_EXPORT_ENABLED=false
```

`RUSTFS_OBS_LOGS_EXPORT_ENABLED=false` is deliberate: logs travel through fluent-bit → fluentd →
Loki/Elasticsearch, so OTLP logs would duplicate them. Traces stay off until there is a consumer.

**Host-local relay** — `otelcol-contrib` `0.166.0` (same version as the in-cluster image), arm64, as a
systemd unit on node1. Receivers bind to `127.0.0.1` only; the exporter targets the in-cluster collector
and keeps a **persistent, bounded queue** so a cluster outage does not lose data and never blocks RustFS:

```yaml
receivers:
  otlp:
    protocols:
      grpc: {endpoint: 127.0.0.1:4317}
      http: {endpoint: 127.0.0.1:4318}
processors:
  memory_limiter: {check_interval: 1s, limit_mib: 96}
  filter/rustfs_keep:            # allowlist — see "Metric allowlist and volume" below
    metrics:
      include:
        match_type: strict
        metric_names: [...]
  batch: {}
extensions:
  file_storage:
    directory: /var/lib/otelcol/queue
exporters:
  otlphttp:
    endpoint: http://<collector-lb>:4318
    timeout: 5s
    retry_on_failure: {enabled: true, max_elapsed_time: 0}
    sending_queue:
      enabled: true
      queue_size: 5000          # batches; bounded — a very long outage drops the oldest
      storage: file_storage
service:
  extensions: [file_storage]
  pipelines:
    metrics:
      receivers: [otlp]
      processors: [memory_limiter, filter/rustfs_keep, batch]
      exporters: [otlphttp]
```

### Metric allowlist and volume

RustFS 1.0.7 exports **564 metric names = ~2 215 time series per instance** (histogram buckets and
bounded enum labels: `path`, `outcome`, `stage`, `count_mode`). Roughly 96 % of that is per-request /
per-stage instrumentation plus allocator and ILM detail that no rule or dashboard needs — the four
largest groups alone are `io_get_*` 614 series, `s3_list_*` 239, `internal_stage_*` 180 and
`http_server_*` 113. The relay therefore **drops everything except an explicit allowlist** before the
queue, with three benefits:

- Prometheus ingestion is ~67 series instead of ~2 215 (+0.02 % of the current ~439 k head series
  instead of +0.5 %);
- the outage queue shrinks from ~4 MB to ~100 KB per 10 min, extending the replay window;
- no request-level detail leaves node1.

The trade-off is that a new panel needs a Git change to the allowlist. The inventory is cheap to repeat:
run a second `otelcol-contrib` with the `debug` exporter and list the names.

```yaml
filter/rustfs_keep:
  metrics:
    include:
      match_type: strict
      metric_names:
        # readiness / lifecycle
        - rustfs_runtime_readiness_ready
        - rustfs_start_total
        - rustfs_process_cpu_percent
        - rustfs_process_memory_bytes
        - rustfs_process_uptime_seconds
        # scanner
        - rustfs_scanner_runtime_active
        - rustfs_scanner_cycles_total
        - rustfs_scanner_completed_cycles
        - rustfs_scanner_failed_cycles_total
        - rustfs_scanner_partial_cycles_total
        - rustfs_scanner_last_cycle_result
        - rustfs_scanner_cycle_attempts_total
        - rustfs_scanner_cycle_duration_seconds
        - rustfs_scanner_cycle_last_progress_age
        - rustfs_scanner_current_cycle_age_seconds
        - rustfs_scanner_current_cycle_objects_scanned
        - rustfs_scanner_current_cycle_objects_per_second
        - rustfs_scanner_last_cycle_duration_seconds
        - rustfs_scanner_last_activity_seconds
        - rustfs_scanner_objects_scanned_total
        - rustfs_scanner_directories_scanned_total
        - rustfs_scanner_versions_scanned_total
        # capacity / drives
        - rustfs_cluster_capacity_used_bytes
        - rustfs_cluster_capacity_usable_total_bytes
        - rustfs_cluster_usage_objects_count
        - rustfs_cluster_usage_objects_total_bytes
        - rustfs_cluster_usage_objects_buckets_count
        - rustfs_system_drive_health
        - rustfs_system_drive_runtime_state
        - rustfs_system_drive_used_bytes
        - rustfs_system_drive_free_bytes
        - rustfs_system_drive_total_bytes
        - rustfs_system_drive_online_count
        - rustfs_system_drive_offline_count
        # heal
        - rustfs_heal_mrf_queue_depth
        - rustfs_heal_mrf_queue_bytes
        - rustfs_heal_mrf_unverified_legacy_oldest_age_seconds
        - rustfs_heal_resume_gc_inspected_total
        - rustfs_heal_resume_gc_inspect_errors_total
        # request health (histogram: 16 buckets + count/sum)
        - rustfs_http_server_requests_total
        - rustfs_http_server_active_requests
        - rustfs_http_server_request_duration_seconds
```

That is **42 names ≈ 67 series** with the current label sets; dropping the latency histogram saves 18 of
them. The in-cluster collector stays generic — the allowlist lives with the relay, next to the rules.

No scrape job is added; Prometheus's OTLP receiver promotes `service.name` and `service.instance.id`
to labels.

### Failure independence — the telemetry path must be fail-open

RustFS is the **backup backend**: the cluster depends on RustFS, not the other way round. The OTLP path
must never be able to affect RustFS availability:

- **Measured (2026-12-08, RustFS 1.0.7):** started with
  `RUSTFS_OBS_ENDPOINT=http://10.255.255.1:4318` (unroutable): `/health` stayed `200`, the container
  stayed running with **0 restarts** for ~40 s, no exporter panic. The Rust `opentelemetry` exporters are
  asynchronous (`PeriodicReader`); building the exporter does not connect, and export failures are
  network errors that are dropped/retried — not fatal.
- **Phase 2 gate (relay path):** in the dev spike, stop the **in-cluster** collector for ≥10 min and
  confirm the relay queues to `file_storage` (RustFS unaffected); restart the collector and confirm the
  buffered metrics replay. Separately, stop the **relay** and confirm RustFS stays healthy (connection
  refused is fail-open). The only effect of either outage must be delayed/lost telemetry, never a RustFS
  data-path impact.
- **Buffer ownership (measured 2026-12-08):** only the **relay** buffers durably. RustFS's
  `PeriodicReader` drops the interval when the local relay refuses the connection and logs
  `PeriodicReader.ExportError … HTTP export failed: network error` once per meter interval at
  `RUSTFS_OBS_LOGGER_LEVEL=error`. A relay-down window is therefore **lost telemetry**, and that log
  line is the only local trace of it; a cluster-down window is buffered by the relay and replayed.
- **Host identity:** RustFS 1.0.7 sets `service.name=rustfs`, `service.instance.id=<server IP>`,
  `rustfs.node=<server IP>` and `network.local.address`, but **no `host.name`**. Prometheus only
  promotes the resource attributes listed in `promoteResourceAttributes`
  (`kube-prometheus-stack/app/components/open-telemetry-receiver/values.yaml`), which does not include
  `host.name`. To get the `host_name="node1"` label promised by this ADR, the relay must add it with a
  `resource` processor and Prometheus must promote it; otherwise use `service_instance_id`.
- Set a short exporter timeout (`RUSTFS_OBS_METRIC_TIMEOUT_MILLIS`, and the trace/log equivalents) in
  RustFS, and `timeout: 5s` in the relay, so retries do not accumulate.
- The selected design already removes the cluster dependency from RustFS. If RustFS ever degrades when
  the local relay is down, treat it as a RustFS exporter bug: keep the relay local and fail-open, or fall
  back to logs-only (option 2) with no OTLP.
- Known upstream issue rustfs/rustfs **#8364** (a `PeriodicReader` panic reported on 1.0.1) must be
  re-checked on the pinned **1.0.7** before Phase 2; pin the version and re-verify on every upgrade.
- **Outage observability:** with the relay, RustFS telemetry is buffered during a cluster outage and
  replayed (bounded queue); the in-cluster collector still cannot report the cluster's own health during
  that outage. The local `/var/log/rustfs/rustfs.log` remains the source of truth; fluent-bit buffers and
  forwards when fluentd returns.

### Logs — host fluent-bit tail

Add a second input in `ansible/host_vars/node1.yml` (applied by the monitoring-agent play). Use its own
DB file; two `tail` inputs must not share `/run/fluentbit-state.db`:

```ini
[INPUT]
    Name tail
    Tag rustfs.*
    DB /run/fluentbit-rustfs.db
    Path /var/log/rustfs/rustfs.log
    Parser json
    Time_Key timestamp
    Time_Format %Y-%m-%dT%H:%M:%S.%L%z
```

The existing `[OUTPUT] forward Match *` already ships it; RustFS writes single-line JSON, so no
multiline parser is needed. The directory is `750 rustfs:rustfs`; fluent-bit runs as root today. If it
is hardened to a non-root user, grant group read.

### Reachability and exposure

The collector Service is `ClusterIP`; node1 is not a cluster node. **Only the host-local relay needs
this path** — RustFS talks to `127.0.0.1` and never to the cluster. In order of preference:

1. **Dedicated LoadBalancer Service** for OTLP only (Cilium LB-IPAM address in `10.0.0.0/24`) plus a
   `CiliumNetworkPolicy` allowing `10.0.0.11/32` → `4318` only.
2. **NodePort** (`30418`) with the same policy, if the LB pool is kept for gateways.
3. A TCP route through Envoy Gateway — **not** recommended: it publishes an unauthenticated OTLP
   receiver on a public name.

No public hostname, no TLS/mTLS in the first increment; that is a later decision.

### Alerts and dashboard

RustFS 1.0.7 exports scanner/readiness/heal metrics. **The names below were verified against the live
series in the 2026-12-08 spike** (see [Spike results](#spike-results-2026-12-08-rustfs-107)); two of the
original draft expressions used series that do not exist in 1.0.7, and the stall rule used the wrong
signal. Rules, next to the existing alerting component:

| Alert | Expression (verified) | Severity |
| --- | --- | --- |
| `RustFSNotReady` | `rustfs_runtime_readiness_ready == 0` for 5 m | critical |
| `RustFSScannerCycleErrors` | `increase(rustfs_scanner_cycles_total{result="error"}[15m]) > 0` | warning |
| `RustFSScannerStalled` | `rustfs_scanner_cycle_last_progress_age > 1800 and rustfs_scanner_runtime_active == 1` for 15 m | warning |
| `RustFSRestartLoop` | `increase(rustfs_start_total[1h]) > 1` | warning |
| `RustFSHealBacklog` | `max_over_time(rustfs_heal_mrf_queue_depth[15m]) > 1000` or `rustfs_heal_mrf_unverified_legacy_oldest_age_seconds > 300` | warning |
| `RustFSCapacity` | `rustfs_cluster_capacity_used_bytes / rustfs_cluster_capacity_usable_total_bytes{collection_scope="cluster"} > 0.8` | warning |
| `RustFSDriveUnhealthy` | `rustfs_system_drive_health{collection_scope="local"} == 0` for 5 m | critical |
| `RustFSScannerCheckpointFailing` (Loki) | Loki filter on `Scanner periodic checkpoint save failed` for `node1` | warning |

Do **not** express the scanner alert as `result!="success"`: a normal start-up emits
`rustfs_scanner_cycles_total{result="deferred"}` (observed on the first cycle of a fresh instance).
Target `result="error"` only, or use `rustfs_scanner_last_cycle_result` (0 unknown, 1 success,
2 error, 3 partial, 4 superseded, 5 deferred) if partial cycles must also page.

The log rule is deliberately independent of OTLP: it still fires if the collector or the receiver is
broken. A Grafana dashboard (readiness, scanner cycles/objects/duration, capacity, heal queue,
restarts) lives with the rules.

## Implementation

| File | Change |
| --- | --- |
| `ansible/vars/picluster.yml` or `ansible/host_vars/node1.yml` | `rustfs_server_env_extra` → `RUSTFS_OBS_ENDPOINT=http://127.0.0.1:4318` |
| `ansible/host_vars/node1.yml` | extra fluent-bit tail input |
| `ansible/roles/otelcol_host/` (new) | install `otelcol-contrib` 0.166.0 (arm64), config (localhost OTLP receiver + `file_storage` queue + `filter/rustfs_keep` allowlist + `resource` processor setting `host.name=node1` + `otlphttp` exporter), systemd unit, `/var/lib/otelcol/queue` |
| `kubernetes/platform/opentelemetry-collector/app/...` | OTLP Service exposure + `CiliumNetworkPolicy` restricted to node1 (for the relay) |
| `kubernetes/platform/kube-prometheus-stack/app/components/open-telemetry-receiver/values.yaml` | add `host.name` to `promoteResourceAttributes` so the relay's resource attribute becomes a label |
| `kubernetes/platform/kube-prometheus-stack/app/components/alerting/` (or a `rustfs-monitoring` component) | `PrometheusRule` + `GrafanaDashboard` |
| `ansible/tasks/create_rustfs_bearer_token.yml` | rename or delete the no-op task so it no longer implies a scrape path |
| `docs/_docs/rustfs-baremetal.md` | link this ADR; mark OTLP as not enabled yet |
| `runbooks/components/s3-storage.md` | add the symptom → signal mapping to `MINIO-005` |

### Phased rollout

1. **Phase 1 — logs (cheap, independent).** Add the fluent-bit input; confirm Loki/Elasticsearch
   receives the scanner lines. No cluster change, no exposure.
2. **Phase 2 — metrics.** Install the host-local relay on node1 and set
   `RUSTFS_OBS_ENDPOINT=http://127.0.0.1:4318`; expose the in-cluster collector to the relay only.
   Redeploy RustFS and verify `rustfs_*` in Prometheus through the relay.
3. **Phase 3 — alerting and dashboard.** Add the rules and dashboard after the series are confirmed;
   add the RustFS checklist to `MINIO-005` verification.

## Verification

- `rustfs_*` series present in Prometheus with `service_name="rustfs"` and `host_name="node1"` (the
  label requires the relay `resource` processor plus a Prometheus promotion entry — raw RustFS has no
  `host.name`, see the spike results below).
- Only allowlisted series arrive: `count({__name__=~"rustfs_.*"})` is ~67, and no `rustfs_io_get_*`,
  `rustfs_s3_list_*` or `rustfs_internal_stage_*` exists in Prometheus.
- Collector metrics pipeline healthy (`otelcol_exporter_send_failed_metric_points` flat).
- Logs visible in Loki/Elasticsearch for `{host="node1"}` with a `rustfs` tag; a test line appears
  within one flush interval.
- Freshness: collector scrape interval ~30 s and `RUSTFS_OBS_METER_INTERVAL=60`.
- Footprint on node1: RustFS RSS/CPU unchanged within noise; relay RSS/CPU measured (`systemctl status`,
  `ps`), target <100 MB RSS.
- `RUSTFS_OBS_ENDPOINT` is `http://127.0.0.1:4318`; the relay's receivers listen on `127.0.0.1` only.
- **Relay queue test (Phase 2 gate):** stop the **in-cluster** collector for ≥10 min; the relay queues to
  `file_storage`, RustFS `/health` stays 200 with no restarts and the data path is unaffected; restart
  the collector and confirm the buffered metrics replay. Separately stop the **relay** and confirm RustFS
  stays healthy (fail-open).
- Trigger one rule in a controlled way before trusting it (e.g. a bad endpoint and the missing-series
  behaviour).

### Spike results (2026-12-08, RustFS 1.0.7)

Run: host-local Docker PoC (x86_64 laptop) — `rustfs/rustfs:1.0.7` → relay
`otel/opentelemetry-collector-contrib:0.166.0` with the ADR config verbatim (receivers bound to
`0.0.0.0` inside the container instead of `127.0.0.1`) → stand-in collector (same image, `debug` +
`prometheus` exporters). **Not tested:** node1/ARM64 footprint, the LAN LoadBalancer / `CiliumNetworkPolicy`
exposure, and Prometheus's own OTLP ingestion (the collector's `prometheus` exporter plus the promotion
list were used instead). Nothing was deployed to the prod or dev cluster.

| Check | Result |
| --- | --- |
| Series inventory | **564 distinct `rustfs_*` series names (~2 200 data points per export once warm; 443 names on the first export)** — scanner, cluster/capacity, drive, heal, HTTP, background-window, ILM, memory-allocator, process |
| Allowlist | the 42-name filter above forwards **~67 series (97 % drop)**; `io_get_*`, `s3_list_*`, `internal_stage_*` and the allocator/ILM detail stay on node1 |
| Export cadence | one export per `RUSTFS_OBS_METER_INTERVAL=60`; first series visible ~60 s after RustFS start |
| Scanner semantics | `rustfs_scanner_cycles_total{result}` observed `success` and, on the first cycle, `deferred`; `rustfs_scanner_last_cycle_result` 1=success (2=error, 3=partial, 4=superseded, 5=deferred); `rustfs_scanner_objects_scanned_total` rises once objects exist |
| Collector outage ≥10 min | relay queued to `file_storage` (queue file 256 KiB → 4 MiB); RustFS `/health` 200, **0 restarts**, S3 put/head OK |
| Relay restart mid-outage | persisted queue survived the restart and was replayed |
| Replay | on collector restart the buffered batches arrived: **10 600 data points**, oldest timestamp 17:36:39Z vs restart 17:46:39Z; send failures stopped within one retry interval |
| Relay fail-open | relay stopped ~2 min: RustFS healthy, 0 restarts, S3 data path unaffected; RustFS logs `PeriodicReader.ExportError` once per interval |
| Relay footprint | **41–57 MiB RSS, ~0.2 % CPU** at ~2 200 points/min (x86; the <100 MB target holds with margin — Pi measurement still required) |
| Labels | collector `prometheus` exporter produced `job="rustfs"`, `instance="<ip>"`; resource attributes `service.name`, `service.instance.id`, `rustfs.node`, `deployment.environment.name` — **no `host.name`** |

Corrections applied above: `rustfs_heal_queue_delay_seconds` and `rustfs_capacity_current_bytes` do not
exist in 1.0.7 (heal is `rustfs_heal_mrf_*`; capacity is `rustfs_cluster_capacity_*` /
`rustfs_system_drive_*`), a normal start-up emits scanner `deferred`, and the `host_name` label needs the
relay `resource` processor plus a `promoteResourceAttributes` entry. Still open before Phase 2: measure
the relay on node1 (ARM64, 4 GB), implement and test the LAN-only collector exposure, and confirm the
full queue window (10 min was tested; the 5 000-batch bound was not reached).

## Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| Unauthenticated OTLP on the LAN | Relay receivers bind to `127.0.0.1`; the in-cluster exposure is NetworkPolicy-restricted to node1 (for the relay only); no public route; TLS/mTLS later |
| In-cluster collector outage | The relay keeps a persistent bounded queue and replays after recovery; RustFS is unaffected; the log path is independent |
| Relay daemon failure on node1 | The relay is local and restarts independently; RustFS stays healthy (fail-open); telemetry pauses until it returns |
| Queue growth during a long outage | `queue_size: 5000` batches on `file_storage`; the oldest are dropped after the bound; measured ~4 MiB of queue per 10 min of collector downtime at ~2 200 points/min — document the window |
| Relay outage loses that interval's telemetry | RustFS's reader does not buffer; each failed export is dropped and logged as `PeriodicReader.ExportError` at level `error`, which the log tail surfaces |
| Duplicate logs | `RUSTFS_OBS_LOGS_EXPORT_ENABLED=false` |
| Metric names change between releases | Pin rules to the 1.0.7 series and re-check on every RustFS upgrade (`MINIO-005`) |
| Allowlist hides a series a later panel needs | The inventory and list live in this ADR; widen the allowlist in Git and re-run the relay role (no cluster change) |
| Prometheus headroom | The allowlist keeps this addition at ~67 series; the existing ~439 k head series / 98 % memory limit is a separate, pre-existing capacity item (see cluster status) |
| Scanner-stall false positives on an idle store | Validate counter semantics first; prefer cycle errors and readiness |
| Node1 power/thermal constraints | The relay is a small static binary (<100 MB RSS, idle CPU) — measured in the spike; the in-cluster collector still runs on a worker |
| **Cluster/collector outage must not affect the backup backend** | RustFS now depends only on `localhost`; fail-open verified on 1.0.7 (unreachable endpoint → healthy, 0 restarts); the relay buffers the cluster path. If the relay proves too heavy, fall back to option 1 or logs-only |

## Rollback

- Remove `RUSTFS_OBS_ENDPOINT` from `rustfs_server_env_extra`, re-run `make deploy-rustfs`; RustFS stops
  exporting (add `absent()` guards or accept no-data alerts).
- Stop and remove the host-local relay (Ansible state absent), delete `/var/lib/otelcol/queue`.
- Remove the fluent-bit input and reload the service; delete the tail DB.
- Revert the Service exposure and `CiliumNetworkPolicy` through Flux.

## Consequences

### Positive

- RustFS failures become visible from RustFS's own signals, not only host CPU.
- The scanner log is searchable in Loki/Elasticsearch with a stable host/service label.
- **RustFS does not depend on the cluster:** it talks to `localhost`; the relay buffers and replays while
  the cluster is down, so telemetry survives a cluster outage (bounded by the queue).
- Reuses the existing collector and Fluent Bit paths; no new platform component in the cluster.

### Negative

- One more systemd service to run and monitor on the 4 GB node1 (relay footprint measured).
- One LAN-only, unauthenticated OTLP endpoint to keep restricted (for the relay).
- A second fluent-bit input, a relay config, and one more rule set to maintain across upgrades.

### Neutral

- Metrics arrive through the OTLP receiver rather than a scrape job; the in-cluster collector remains the
  aggregation point and the local relay is a buffer/forwarder.

## References

- `runbooks/components/s3-storage.md` — `MINIO-005` (RustFS upgrade and rollback)
- `docs/_docs/rustfs-baremetal.md` — OTLP variables and the RustFS setup
- rustfs/rustfs #3082 — `/metrics` endpoint declined; use OTLP
- `design/adr/0013-barman-cloud-plugin-migration.md`, `design/adr/0014-tempo-3-kafka-migration.md` —
  same ADR style for platform decisions
