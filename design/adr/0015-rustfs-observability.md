# ADR 0015: RustFS Observability via OTLP Push and Host Log Tail

Date: 2026-12-08

## Status

Proposed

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

The backend path is almost complete. The missing pieces are (a) `RUSTFS_OBS_ENDPOINT`, (b) a network
path from node1 to the collector, (c) the log tail, (d) rules and a dashboard. The published
`docs/_docs/rustfs-baremetal.md` already describes the OTLP variables but the endpoint is not set in
this cluster — the docs read as if enabled.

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

Adopt **option B**: RustFS pushes OTLP **metrics** to the in-cluster collector over a LAN-only
exposure, and the host **fluent-bit** tails `/var/log/rustfs/rustfs.log` into the existing
fluentd → Loki/Elasticsearch path. No direct Prometheus scrape. Roll out in three phases: logs (no
cluster change), metrics (exposure + endpoint), then alerts/dashboard once the series are verified.

## Options Considered

### Option 1: OTLP push + host log tail (selected)

- **Pros:** reuses the existing collector → Prometheus/Loki pipeline; one exposure change plus one env
  var; covered logs and metrics; keeps every change in Git/Ansible.
- **Cons:** requires exposing the collector's OTLP receiver to a non-cluster host; OTLP has no
  authentication here, so the exposure must be LAN-restricted.

### Option 2: OTLP only

- **Pros:** least moving parts.
- **Cons:** no log coverage — the log line is what identified the scanner bug; metrics alone would
  have shown 380 % CPU but not why.

### Option 3: Host-local collector agent on node1

- **Pros:** isolates node1's pipeline; RustFS only talks to `localhost`, so a cluster outage cannot
  affect the backup backend and the agent can buffer locally through it.
- **Cons:** another daemon on a 4 GB Pi, and it still needs a path to Prometheus/Loki; more to manage
  than a single restricted Service.

### Option 4: Direct Prometheus scrape

Not possible: there is no scrape endpoint and upstream declined one (#3082).

### Option 5: Status quo (host CPU only)

Rejected: this is exactly how the nine-hour incident happened.

## Design

### Metrics — RustFS to the collector

The role exposes `rustfs_server_env_extra`, appended verbatim to `/etc/rustfs/rustfs.conf`:

```yaml
rustfs_server_env_extra: |
  RUSTFS_OBS_ENDPOINT=http://<collector-otlp-ip>:4318
  RUSTFS_OBS_SERVICE_NAME=rustfs
  RUSTFS_OBS_ENVIRONMENT=production
  RUSTFS_OBS_METER_INTERVAL=60
  RUSTFS_OBS_METRICS_EXPORT_ENABLED=true
  RUSTFS_OBS_LOGS_EXPORT_ENABLED=false
  RUSTFS_OBS_TRACES_EXPORT_ENABLED=false
```

`RUSTFS_OBS_LOGS_EXPORT_ENABLED=false` is deliberate: logs travel through fluent-bit → fluentd →
Loki/Elasticsearch, so OTLP logs would duplicate them. Traces stay off until there is a consumer.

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
- **Phase 2 gate:** in the dev spike, stop the collector for ≥10 min and confirm RustFS stays healthy,
  the data path is unaffected and CPU stays bounded; the only effect must be missing telemetry.
- Set a short exporter timeout (`RUSTFS_OBS_METRIC_TIMEOUT_MILLIS`, and the trace/log equivalents) so
  retries do not accumulate.
- **If RustFS ever fails or degrades on an unreachable exporter, do not ship option B** — switch to the
  host-local collector (option 3) or logs-only (option 2).
- Known upstream issue rustfs/rustfs **#8364** (a `PeriodicReader` panic reported on 1.0.1) must be
  re-checked on the pinned **1.0.7** before Phase 2; pin the version and re-verify on every upgrade.
- **Blind spot during a cluster outage:** an in-cluster collector is exactly what you cannot observe
  when the cluster is down. The local `/var/log/rustfs/rustfs.log` remains the evidence path; fluent-bit
  buffers and forwards when fluentd returns. If telemetry during cluster outages is required, option 3 is
  the robust design and option B should not be chosen.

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

The collector Service is `ClusterIP`; node1 is not a cluster node. In order of preference:

1. **Dedicated LoadBalancer Service** for OTLP only (Cilium LB-IPAM address in `10.0.0.0/24`) plus a
   `CiliumNetworkPolicy` allowing `10.0.0.11/32` → `4318` only.
2. **NodePort** (`30418`) with the same policy, if the LB pool is kept for gateways.
3. A TCP route through Envoy Gateway — **not** recommended: it publishes an unauthenticated OTLP
   receiver on a public name.

No public hostname, no TLS/mTLS in the first increment; that is a later decision.

### Alerts and dashboard

RustFS 1.0.7 exports scanner/readiness/heal metrics. Verify the names against the live series before
committing rules. Draft rules, next to the existing alerting component:

| Alert | Expression (draft) | Severity |
| --- | --- | --- |
| `RustFSNotReady` | `rustfs_runtime_readiness_ready == 0` for 5 m | critical |
| `RustFSScannerCycleErrors` | `increase(rustfs_scanner_cycles_total{result="error"}[15m]) > 0` | warning |
| `RustFSScannerStalled` | no increase in `rustfs_scanner_objects_scanned_total` for 30 m while ready | warning |
| `RustFSRestartLoop` | `increase(rustfs_start_total[1h]) > 1` | warning |
| `RustFSHealBacklog` | p95 `rustfs_heal_queue_delay_seconds` > 5 m for 15 m | warning |
| `RustFSCapacity` | `rustfs_capacity_current_bytes / node_filesystem_size_bytes{mountpoint="/storage"} > 0.8` | warning |
| `RustFSScannerCheckpointFailing` (Loki) | Loki filter on `Scanner periodic checkpoint save failed` for `node1` | warning |

The log rule is deliberately independent of OTLP: it still fires if the collector or the receiver is
broken. A Grafana dashboard (readiness, scanner cycles/objects/duration, capacity, heal queue,
restarts) lives with the rules.

## Implementation

| File | Change |
| --- | --- |
| `ansible/vars/picluster.yml` or `ansible/host_vars/node1.yml` | `rustfs_server_env_extra` |
| `ansible/host_vars/node1.yml` | extra fluent-bit tail input |
| `kubernetes/platform/opentelemetry-collector/app/...` | OTLP Service exposure + `CiliumNetworkPolicy` restricted to node1 |
| `kubernetes/platform/kube-prometheus-stack/app/components/alerting/` (or a `rustfs-monitoring` component) | `PrometheusRule` + `GrafanaDashboard` |
| `ansible/tasks/create_rustfs_bearer_token.yml` | rename or delete the no-op task so it no longer implies a scrape path |
| `docs/_docs/rustfs-baremetal.md` | link this ADR; mark OTLP as not enabled yet |
| `runbooks/components/s3-storage.md` | add the symptom → signal mapping to `MINIO-005` |

### Phased rollout

1. **Phase 1 — logs (cheap, independent).** Add the fluent-bit input; confirm Loki/Elasticsearch
   receives the scanner lines. No cluster change, no exposure.
2. **Phase 2 — metrics.** Expose the collector's OTLP receiver to node1, set `RUSTFS_OBS_ENDPOINT`,
   redeploy RustFS, verify `rustfs_*` in Prometheus.
3. **Phase 3 — alerting and dashboard.** Add the rules and dashboard after the series are confirmed;
   add the RustFS checklist to `MINIO-005` verification.

## Verification

- `rustfs_*` series present in Prometheus with `service_name="rustfs"`, `host_name="node1"`.
- Collector metrics pipeline healthy (`otelcol_exporter_send_failed_metric_points` flat).
- Logs visible in Loki/Elasticsearch for `{host="node1"}` with a `rustfs` tag; a test line appears
  within one flush interval.
- Freshness: collector scrape interval ~30 s and `RUSTFS_OBS_METER_INTERVAL=60`.
- Footprint on node1: RustFS RSS/CPU unchanged within noise.
- **Collector-down test (Phase 2 gate):** stop the collector for ≥10 min; RustFS `/health` stays 200,
  the data path is unaffected, CPU stays bounded, no restarts; only telemetry is missing.
- Trigger one rule in a controlled way before trusting it (e.g. a bad endpoint and the missing-series
  behaviour).

## Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| Unauthenticated OTLP on the LAN | NetworkPolicy restricted to node1; no public route; TLS/mTLS later |
| Collector restart loses in-flight telemetry | Batch/retry in the collector; RustFS keeps running; the log path is independent |
| Duplicate logs | `RUSTFS_OBS_LOGS_EXPORT_ENABLED=false` |
| Metric names change between releases | Pin rules to the 1.0.7 series and re-check on every RustFS upgrade (`MINIO-005`) |
| Scanner-stall false positives on an idle store | Validate counter semantics first; prefer cycle errors and readiness |
| Node1 power/thermal constraints | Only the OTLP send and the tail are added; the collector already runs on a worker |
| **Cluster/collector outage must not affect the backup backend** | Fail-open verified on 1.0.7 (unreachable endpoint → healthy, 0 restarts); Phase 2 requires the collector-down test, short exporter timeouts, and a fallback to option 3 or logs-only if RustFS ever degrades |

## Rollback

- Remove `RUSTFS_OBS_ENDPOINT` from `rustfs_server_env_extra`, re-run `make deploy-rustfs`; RustFS stops
  exporting (add `absent()` guards or accept no-data alerts).
- Remove the fluent-bit input and reload the service; delete the tail DB.
- Revert the Service exposure and `CiliumNetworkPolicy` through Flux.

## Consequences

### Positive

- RustFS failures become visible from RustFS's own signals, not only host CPU.
- The scanner log is searchable in Loki/Elasticsearch with a stable host/service label.
- Reuses the existing collector and Fluent Bit paths; no new platform component.

### Negative

- One LAN-only, unauthenticated OTLP endpoint to keep restricted.
- A second fluent-bit input and one more rule set to maintain across RustFS upgrades.

### Neutral

- Metrics arrive through the OTLP receiver rather than a scrape job; the collector remains the single
  ingestion point.

## References

- `runbooks/components/s3-storage.md` — `MINIO-005` (RustFS upgrade and rollback)
- `docs/_docs/rustfs-baremetal.md` — OTLP variables and the RustFS setup
- rustfs/rustfs #3082 — `/metrics` endpoint declined; use OTLP
- `design/adr/0013-barman-cloud-plugin-migration.md`, `design/adr/0014-tempo-3-kafka-migration.md` —
  same ADR style for platform decisions
