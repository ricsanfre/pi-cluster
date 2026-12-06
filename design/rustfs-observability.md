# RustFS Observability — Logs and OTLP

| Field | Value |
| --- | --- |
| **Date** | 2026-12-06 |
| **Status** | Working draft — not approved |
| **Scope** | RustFS on node1 (systemd, `/storage/rustfs`) and the telemetry path into the cluster |
| **Owner** | Platform Storage / Observability |
| **Related** | `runbooks/components/s3-storage.md` (`MINIO-005`), `operational-status/prod/cluster-status.md` (gotcha 77), `docs/_docs/rustfs-baremetal.md` (Observability) |

Working document. It records the problem, the measured constraints, and a proposed design to be
reviewed before any change. Nothing here is implemented yet.

## 1. Context and trigger

On 2026-12-06 node1 ran at ~98 % CPU for nine hours. The consumer was `rustfs` 1.0.4 at **380 % CPU
with zero disk and network I/O** — the scanner hot loop. It also starved Longhorn's `backup ls`
calls (S3 timeouts), so `BackupTarget/default` stayed `available=false` for seven days while Velero
backups kept running `PartiallyFailed`. It was found by inspection, not by an alert. The 1.0.7
upgrade fixed the loop (`MINIO-005`), but the observability gap remains.

Today the only RustFS signals are:

- node-level CPU/load/disk from `node-exporter` (detects the symptom, not the cause);
- `/var/log/rustfs/rustfs.log` on node1, which did capture `Scanner periodic checkpoint save failed`
  every ~60 s before the upgrade — but nobody reads it.

## 2. Current state (measured 2026-12-06, RustFS 1.0.7)

| Aspect | State |
| --- | --- |
| Version / unit | 1.0.7, `rustfs.service`, binary `/usr/local/bin/rustfs`, data `/storage/rustfs` |
| Scrape endpoint | **None.** `/metrics` → 403, `/minio/v2/metrics/*` → 403, `/v3/metrics` → 400 |
| Upstream position | Prometheus scrape rejected in rustfs/rustfs **#3082** (May 2026); OTLP push recommended |
| Env file | `/etc/rustfs/rustfs.conf`; has `RUSTFS_OBS_LOGGER_LEVEL=error`, `RUSTFS_OBS_LOG_DIRECTORY=/var/log/rustfs/`; **no `RUSTFS_OBS_ENDPOINT`** |
| Logs | `/var/log/rustfs/rustfs.log` (~1.2 MB, JSON lines, hourly rotation, 30 files, 2 GiB budget); journald has 7 lines in 2 days |
| Host log agent | `fluent-bit.service` on node1 (root), inputs from `ansible/host_vars/node1.yml` (auth.log, syslog), forward to fluentd |
| OTel collector | `otel/otel-collector`, ClusterIP, ports 4317/4318/8888; metrics pipeline **already** `otlp → otlp_http/prometheus → kube-prometheus-stack-prometheus:9090/api/v1/otlp`; logs pipelines to Loki and Elasticsearch |
| Prometheus receiver | OTLP receiver **already enabled** via `kube-prometheus-stack/app/components/open-telemetry-receiver` (`enableOTLPReceiver: true`, resource attributes promoted) |
| Existing repo task | `ansible/tasks/create_rustfs_bearer_token.yml` is a documented **no-op** — there is no bearer token to generate |

The backend path is therefore almost complete. The missing pieces are (a) `RUSTFS_OBS_ENDPOINT`,
(b) a network path from node1 to the collector, (c) the log tail, (d) rules and a dashboard.

## 3. Goals and non-goals

**Goals**

- Detect a scanner loop, readiness degradation, restart loops, heal backlog and capacity pressure
  from RustFS itself, not only from host CPU.
- Ship the RustFS error log into Loki/Elasticsearch with a stable host/service label.
- Keep every change in Git and Ansible; no live edits on node1.
- Keep the footprint small on a 4 GB Pi that also runs BIND and PXE.

**Non-goals**

- A direct Prometheus scrape endpoint (does not exist; upstream has declined it).
- An S3 access/audit-log pipeline or per-request tracing.
- Replacing node-exporter or duplicating its host metrics.

## 4. Options

| Option | Coverage | Effort | Notes |
| --- | --- | --- | --- |
| A. Direct Prometheus scrape | — | — | Not possible: no endpoint; upstream closed #3082 |
| B. **OTLP push to the in-cluster collector + host log tail** | Metrics + logs | Medium | Reuses the existing collector pipeline; one exposure change and one env var |
| C. OTLP only | Metrics | Medium | No log coverage; loses the evidence that identified the bug |
| D. Host-local collector agent on node1 | Metrics + logs | High | Another daemon to manage; still needs a path to Prometheus/Loki |
| E. Status quo | Host CPU only | None | The 9 h incident happened this way |

## 5. Proposed design (option B)

```
node1                                                        cluster
┌───────────────────────────────┐      OTLP/HTTP :4318     ┌──────────────────────────────┐
│ rustfs.service                │ ───────────────────────► │ otel-collector (otel ns)     │
│   RUSTFS_OBS_ENDPOINT         │                          │  receivers: otlp             │
│                               │                          │  exporters:                  │
│ /var/log/rustfs/rustfs.log    │                          │   otlp_http/prometheus       │
│   └─ fluent-bit (host, root)  │ ── forward :24224 ─────► │   otlp_http/loki, elastic    │
└───────────────────────────────┘                          └──────────────┬───────────────┘
                                                                          │ OTLP
                                                              ┌───────────▼───────────────┐
                                                              │ Prometheus (OTLP receiver)│
                                                              │ Loki / Elasticsearch      │
                                                              └───────────────────────────┘
```

### 5.1 Metrics — RustFS to the collector

The role exposes `rustfs_server_env_extra`, appended verbatim to `/etc/rustfs/rustfs.conf`. Set it in
`ansible/vars/picluster.yml` (or `ansible/host_vars/node1.yml` if it stays node-specific):

```yaml
rustfs_server_env_extra: |
  # Observability (see design/rustfs-observability.md)
  RUSTFS_OBS_ENDPOINT=http://<collector-otlp-ip>:4318
  RUSTFS_OBS_SERVICE_NAME=rustfs
  RUSTFS_OBS_ENVIRONMENT=production
  RUSTFS_OBS_METER_INTERVAL=60
  RUSTFS_OBS_METRICS_EXPORT_ENABLED=true
  RUSTFS_OBS_LOGS_EXPORT_ENABLED=false
  RUSTFS_OBS_TRACES_EXPORT_ENABLED=false
```

`RUSTFS_OBS_LOGS_EXPORT_ENABLED=false` is deliberate: logs travel through the existing fluent-bit →
fluentd → Loki/Elastic path (§5.2), so enabling OTLP logs would duplicate them. Traces are disabled
until there is a consumer for them.

The collector already exports the metrics pipeline to Prometheus's OTLP receiver, so **no scrape job
is added**. Prometheus applies `promoteResourceAttributes` from
`components/open-telemetry-receiver`, so `service.name` and `service.instance.id` become labels.

### 5.2 Logs — host fluent-bit tail

Append a second input to `fluentbit_inputs` in `ansible/host_vars/node1.yml` (the play
`ansible/deploy_monitoring_agent.yml` applies `ricsanfre.fluentbit` to node1). Use its own DB file:
two `tail` inputs must not share `/run/fluentbit-state.db`.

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

The existing `[OUTPUT] forward Match *` already forwards everything to fluentd, so no output change is
needed. RustFS writes single-line JSON, so no multiline parser is required. The directory
`/var/log/rustfs` is `750 rustfs:rustfs`; fluent-bit currently runs as root, which is what makes this
readable. If fluent-bit is ever hardened to a non-root user, grant it group read on the directory.

### 5.3 Reachability and exposure

The collector Service is `ClusterIP`; node1 is not a cluster node and cannot reach it. Options, in
order of preference:

1. **Dedicated LoadBalancer Service** for OTLP only (Cilium LB-IPAM assigns a `10.0.0.0/24` address)
   and a `CiliumNetworkPolicy` allowing `10.0.0.11/32` → `4318` only.
2. **NodePort** (`30418`) with the same policy, if the LB pool is to be kept for gateways.
3. A TCP route through Envoy Gateway — not recommended: it publishes an unauthenticated OTLP
   receiver on a public name.

OTLP has no authentication here. The receiver must stay LAN-only and restricted to node1; no public
hostname. TLS/mTLS is a possible later increment, not part of the first change.

### 5.4 Alerts and dashboard

RustFS 1.0.7 exports the scanner/readiness/heal metrics (names from the upstream metrics reference;
verify against the live series before committing the rules). Proposed rules, next to the existing
`components/alerting` in `kube-prometheus-stack`:

| Alert | Expression (draft) | Severity |
| --- | --- | --- |
| `RustFSNotReady` | `rustfs_runtime_readiness_ready == 0` for 5 m | critical |
| `RustFSScannerCycleErrors` | `increase(rustfs_scanner_cycles_total{result="error"}[15m]) > 0` | warning |
| `RustFSScannerStalled` | no increase in `rustfs_scanner_objects_scanned_total` for 30 m while ready | warning |
| `RustFSRestartLoop` | `increase(rustfs_start_total[1h]) > 1` | warning |
| `RustFSHealBacklog` | p95 of `rustfs_heal_queue_delay_seconds` > 5 m for 15 m | warning |
| `RustFSCapacity` | `rustfs_capacity_current_bytes / node_filesystem_size_bytes{mountpoint="/storage"} > 0.8` | warning |
| `RustFSScannerCheckpointFailing` (Loki) | Loki filter on the `Scanner periodic checkpoint save failed` line for host `node1` | warning |

The log rule is deliberately independent of the OTLP path: it still fires if the collector or
Prometheus receiver is broken. A Grafana dashboard (readiness, scanner cycles/objects/duration,
capacity, heal queue, restarts) lives with the rules in the same component.

## 6. Implementation sketch

| File | Change |
| --- | --- |
| `ansible/vars/picluster.yml` or `ansible/host_vars/node1.yml` | `rustfs_server_env_extra` (§5.1) |
| `ansible/host_vars/node1.yml` | extra fluent-bit tail input (§5.2) |
| `kubernetes/platform/opentelemetry-collector/app/base/values.yaml` (or the prod overlay) | OTLP Service exposure (§5.3) |
| `kubernetes/platform/opentelemetry-collector/app/...` | `CiliumNetworkPolicy` restricted to node1 |
| `kubernetes/platform/kube-prometheus-stack/app/components/alerting/` (or a new `rustfs-monitoring` component) | `PrometheusRule` + `GrafanaDashboard` (§5.4) |
| `ansible/tasks/create_rustfs_bearer_token.yml` | rename or delete the no-op task so it no longer implies a scrape path |
| `docs/_docs/rustfs-baremetal.md` | link this design and the metric names |
| `runbooks/components/s3-storage.md` | add the symptom → signal mapping (readiness, scanner cycles, log line) |

## 7. Verification

- `rustfs_*` series present in Prometheus with `service_name="rustfs"`, `host_name="node1"`.
- Collector metrics pipeline healthy (`otelcol_exporter_send_failed_metric_points` flat).
- Logs visible in Loki/Elasticsearch for `{host="node1"}` with a `rustfs` tag; a test line appended
  to the file appears within one flush interval.
- Freshness: metric scrape interval by default 30 s (collector) and `RUSTFS_OBS_METER_INTERVAL=60`.
- Footprint on node1: RustFS RSS/CPU unchanged within noise; collector already runs on a worker.
- Trigger one rule in a controlled way before trusting it (e.g. set `RUSTFS_OBS_ENDPOINT` to a bad
  port and confirm the missing-series/`RustFSNotReady` behaviour is what is expected).

## 8. Risks and open questions

| Risk / question | Handling |
| --- | --- |
| Unauthenticated OTLP on the LAN | NetworkPolicy restricted to node1; no public route; TLS/mTLS as a later increment |
| Collector restart loses in-flight telemetry | Batch/retry in the collector; RustFS keeps running; log path independent |
| Duplicate logs (OTLP + file tail) | `RUSTFS_OBS_LOGS_EXPORT_ENABLED=false` |
| Log volume / rotation | Level is `error`; hourly rotation, 30 files, 2 GiB budget; tail DB persists across restarts |
| Metric names or labels change between releases | Pin rules to the 1.0.7 series and check on every RustFS upgrade (`MINIO-005`) |
| Scanner "stalled" false positives on an idle store | Validate the counter semantics on 1.0.7 before enabling; prefer cycle errors and readiness first |
| Node1 power/thermal already constrained | Metrics are already collected by the collector; the only new work is the OTLP send and the tail |
| `k8s_attributes` processor on external producers | Verify attributes survive; drop the processor for the RustFS pipeline if it rewrites them |

## 9. Phased plan

1. **Phase 1 — logs (cheap, independent).** Add the fluent-bit input; confirm Loki/Elastic receives
   the scanner lines. No cluster change, no exposure.
2. **Phase 2 — metrics.** Expose the collector's OTLP receiver to node1, set `RUSTFS_OBS_ENDPOINT`,
   redeploy RustFS, verify `rustfs_*` in Prometheus.
3. **Phase 3 — alerting and dashboard.** Add the rules and dashboard after the series are confirmed;
   add the RustFS checklist to `MINIO-005` verification.

## 10. Rollback

- Remove `RUSTFS_OBS_ENDPOINT` from `rustfs_server_env_extra` and re-run `make deploy-rustfs`; RustFS
  stops exporting and the rules go `absent`/no-data (add `absent()` guards or accept no-data alerts).
- Remove the fluent-bit input and reload `fluent-bit.service`; the tail DB can be deleted.
- Revert the Service exposure and `CiliumNetworkPolicy` through Flux (`kubectl kustomize` + reconcile).

## 11. References

- `docs.rustfs.com/operations/monitoring` — OTLP pipeline, metric names, suggested alerts
- `docs.rustfs.com/operations/observability` — environment variables and export toggles
- `docs.rustfs.com/reference/environment-variables` — `RUSTFS_OBS_*` and scanner settings
- rustfs/rustfs #3082 — `/metrics` endpoint declined; use OTLP
- `runbooks/components/s3-storage.md` — `MINIO-005` upgrade and rollback
- `operational-status/prod/cluster-status.md` — gotcha 77 (the incident this design follows)
