# ADR 0014: Migrate Tempo to 3.x with Kafka Ingest

Date: 2026-12-08

## Status

Proposed

## Context

### Problem

Tempo **3.0** replaces the ingester-based write path with a Kafka-backed one. For microservices
(distributed) deployments this is a breaking change: distributors write spans to Kafka, block-builders
build blocks for object storage, live-stores serve recent-data queries, and a backend-scheduler/worker
pair replaces the compactor. Ingester, compactor and scalable-single-binary mode are removed. A
Kafka-compatible broker becomes a hard dependency of the tracing pipeline.

This repository runs the **distributed** chart, so it is on the affected path:

| Item | Value (verified 2026-12-08) |
| --- | --- |
| Chart | `tempo-distributed` **1.61.3**, appVersion **2.9.0** |
| Chart repository | `https://grafana.github.io/helm-charts` |
| Image | `grafana/tempo:2.9.0` (distributor, ingester, querier, query-frontend, compactor, metrics-generator) |
| Namespace | `tempo` |
| Storage | RustFS S3 (`k3s-tempo` bucket), memcached cache |
| Block retention | 48 h (`compactor.compaction.block_retention`) |
| Ingest volume | ~24 spans/s, ~15 KB/s (1 h average) → ~1.3 GB/day raw |
| Kafka | Strimzi 3-broker dual-role KRaft **4.3.0**, 5 Gi/broker on `node-hp-1/2/3` |
| Mixin pin | `v2.10.10` (**already ahead** of the 2.9.0 appVersion, from #1995) |

Two concrete triggers:

1. **The chart source moved.** Grafana's Tempo charts now live in
   `grafana-community/helm-charts`: `tempo-distributed` **4.4.1** (appVersion **3.1.1**). The old
   `grafana.github.io/helm-charts` index still serves the 2.x charts (latest 1.61.3 on 2.9.0), and the
   community index also carries 1.61.3, so the repository switch can be separated from the version bump.
2. **Renovate is already trying to move it, unsafely.** PR #2001 bumped only the mixin pin to
   `v3.1.1` while the runtime stayed on 2.9.0; it was closed. The pin drift from #1995 shows the same
   failure mode at a smaller scale: dashboards and rules built for a version we do not run.

Tempo 2.9 is not end-of-life and no security advisory forces the move today. The migration is a
**planned** change driven by the source move and the new architecture, not an emergency.

### Requirements

- Keep historical traces queryable before, during and after the cutover (they live in S3, not in the
  pods).
- Accept a short ingest gap; a homelab does not need a zero-downtime parallel run.
- Deploy only through Flux; no imperative bootstrap beyond a one-off `KafkaTopic`.
- Keep images multi-arch (`amd64`/`arm64`); Tempo publishes both.
- Keep the tracing failure mode explicit: traces are best-effort telemetry, and Kafka becomes part of
  the path.
- Preserve a viable rollback until the 2.x deployment is decommissioned.
- Observability must cover the new components and Kafka consumer lag, not just the old ingester ring.

### Decision

Adopt **`tempo-distributed` 4.x (appVersion 3.1.1) from `grafana-community/helm-charts`**, using the
existing Strimzi Kafka cluster, in a **stop/start cutover** inside the `tempo` namespace, with the
write block format pinned to **vParquet4** during the transition.

## Options Considered

### Option 1: Distributed 3.x + Kafka (selected)

Keep the distributed architecture and add Kafka to the write path.

- **Pros:**
  - Smallest architectural delta: namespace, release name, storage and per-component resource limits
    carry over.
  - Uses infrastructure that already exists and is healthy (3-broker KRaft Kafka with `KafkaTopic`
    CRs, RF 3, min.insync.replicas 2).
  - Keeps independent scaling and limits for distributor / querier / query-frontend — useful on a
    mixed node pool where the current values were tuned against real incidents (ingester 1 Gi limit,
    compactor `GOMEMLIMIT`/`max_block_bytes`).
  - Matches upstream's supported deployment and the mixin v3 (dashboards and alerts for live-store,
    block-builder, backend-scheduler, Kafka).
- **Cons:**
  - Kafka becomes a dependency of tracing: if the brokers are down, new traces are not ingested (and
    recent-data queries fail).
  - New components to size and monitor (live-store, block-builder, backend-scheduler/worker).
  - Broker configuration change for large record batches (`message.max.bytes`,
    `replica.fetch.max.bytes` ≥ 16 MB) requires a rolling restart of the Kafka brokers.
  - Kafka 4.3.0 client compatibility with Tempo 3.1.1 is plausible but not yet verified here.

### Option 2: Monolith 3.x (no Kafka)

Switch to the `tempo` chart (3.2.1, appVersion 3.1.1) and run a single-binary deployment.

- **Pros:**
  - No Kafka dependency and no new components.
  - One workload; simplest upgrade path (config rewrite plus binary bump).
- **Cons:**
  - Discards the current distributed tuning and the per-component resource budgets that came out of
    the ingester/compactor incidents.
  - Single pod is a single point of failure for both ingest and query; a restart loses the recent
    window.
  - Bigger change to the Flux layout and values than the version bump this ADR is about.
  - Still not free of the block-format and mixin constraints.

Kept as a **fallback** if Kafka proves unreliable in the PoC, not as the plan.

### Option 3: Stay on 2.9.x and defer

- **Pros:**
  - Zero risk today; 2.9 is supported and the old chart repo still serves it.
  - Avoids adding Kafka to the tracing path.
- **Cons:**
  - The source move means Renovate noise and eventual unsupported state; #2001 shows the drift risk
    is already materialising.
  - Postpones the Kafka topic and broker tuning work without removing it.
  - Every month on 2.x widens the gap to the mixin and to upstream documentation.

Rejected as the plan, accepted as the current state until Phase C lands.

| Criterion | Option 1 (distributed + Kafka) | Option 2 (monolith) | Option 3 (defer) |
| --- | --- | --- | --- |
| Requirement fit (current architecture) | High | Medium | Low |
| Operational complexity | Medium (Kafka + 2 new components) | Low | Low |
| Availability of recent-data queries | Medium (RF1 by design) | Low (single pod) | Medium (current ingester) |
| Adds a dependency | Kafka | none | none |
| Rollback effort | Low before decommission | Low | n/a |
| Uses existing infrastructure | Yes | Yes | Yes |

## Target design

### Components and values

| 2.x | 3.x |
| --- | --- |
| `ingester` | removed → `liveStore` + `blockBuilder` |
| `compactor` | removed → `backendScheduler` + `backendWorker` |
| distributor → ingester (gRPC) | distributor → Kafka (`ingest.kafka`) |
| metrics-generator (gRPC + `local_blocks`) | metrics-generator consumes Kafka; `local_blocks` removed |
| `overrides…processors: [local-blocks]` | removed |

`tempo-cli migrate config --kafka-address=… --kafka-topic=… tempo.yaml` produces the baseline; the
values rewrite is manual.

### Kafka topic (created as a `KafkaTopic` CR, not auto-created)

| Setting | Value | Why |
| --- | --- | --- |
| name | `tempo-traces` | chart default, used by the docs examples |
| partitions | **3** | one per broker; pre-provisioned, extra partitions stay idle until live-stores activate them |
| replication.factor | **3** | matches cluster default; Kafka is the durability layer for RF1 Tempo |
| min.insync.replicas | **2** | same as every other topic on this cluster |
| cleanup.policy | `delete` | trace retention is time-based |
| retention.ms | **86400000** (24 h) | far beyond the 30–60 min live-store window; ~1.3 GB/day ÷ broker |
| max.message.bytes | **16000000** | Tempo can produce record batches up to 16 MB |

Broker-side, `message.max.bytes` and `replica.fetch.max.bytes` must allow 16 MB for the topic limit
to be usable (`Kafka.spec.kafka.config` — rolling restart of the three brokers).

### Tempo configuration

- `ingest.kafka.address` → Strimzi bootstrap service; `topic: tempo-traces`;
  `auto_create_topic_enabled: false`.
- `liveStore.replicas: 1` and `blockBuilder.replicas: 1` initially (one active partition is enough for
  ~15 KB/s); scale both together when ingest grows.
- Pin `storage.trace.block.version: vParquet4` during the transition. Tempo 3.1 writes **vParquet5 by
  default**, and a 2.x rollback can only read vParquet4-era blocks.
- Carry over S3 endpoint/credentials, memcached cache, `block_retention` (now enforced by
  backend-worker) and the metrics-generator overrides.
- Health: `live-store` readiness can take up to `readiness_max_wait` (30 min) on a fresh deployment
  with no traffic; expect it once, during the cutover.

### Observability

- Mixin pinned to the **chart appVersion (3.1.1)**, dashboards and rules regenerated and committed.
- New signals: `tempo_live_store_ready`, `tempo_block_builder_fetch_errors_total`,
  `tempo_distributor_kafka_write_bytes_total`, `tempo_ingest_group_partition_lag_seconds`, plus the
  `TempoDistributorKafkaProduceFailing` alert shipped in 3.1.
- Kafka broker/topic metrics already scrape through the existing exporter; add topic-level panels.

## Migration plan

### Phase A — chart source and pin hygiene (no runtime change)

1. Add a `grafana-community` `HelmRepository` used by Tempo only (Loki keeps the old repo).
2. Repoint `tempo-distributed` at it, still **1.61.3** (the community index serves it).
3. Regenerate the mixin at **v2.9.0** to match appVersion, restoring the documented invariant.
4. Add a `renovate.json` package rule ignoring `grafana/tempo` **majors** until this ADR's issue lands.

Verify: 61/61 Kustomizations, 35/35 HelmReleases, 0 firing alerts, dashboards unchanged.

### Phase B — prepare and prove (dev only)

1. Apply the `KafkaTopic` CR and the broker batch-size settings; verify `kafka-topics --describe`.
2. Rewrite the Helm values for 3.x; run `tempo-cli migrate config` to check the generated config.
3. PoC on k3d with a single-broker Kafka: ingest through OTLP, query back, verify Vulture,
   live-store readiness and metrics-generator output. Measure idle memory of live-store and
   block-builder.
4. Confirm the Kafka 4.3.0 client path (franz-go) works against the PoC broker version.

### Phase C — prod cutover window (short ingest gap accepted)

1. Suspend the tempo Kustomization; let the 2.x ingesters flush (`tempo_ingester_live_traces` → 0).
2. Deploy 3.x with vParquet4 pinned; wait for the distributor/block-builder/live-store to be ready.
3. Verify a historical trace-by-ID against the S3 bucket, then point the OTel collector at the 3.x
   distributor and confirm `tempo_distributor_kafka_write_bytes_total` and live-store processing.
4. Run Vulture for 10–15 min; confirm zero trace errors.

### Phase D — decommission and follow-up

1. Remove the 2.x release; keep the S3 bucket untouched.
2. After a stable period, optionally lift the vParquet4 pin so 3.x writes its default format.
3. Update `docs/_docs/` tracing page and the Tempo runbook; close the tracking issue.

## Risks and mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Kafka unavailable | Tracing ingest stops; recent-data queries fail | 3-broker KRaft, RF3/minISR2; `TempoDistributorKafkaProduceFailing` + lag alerts; traces remain best-effort |
| Kafka 4.3 client incompatibility | Cutover blocked | Phase B PoC against the same broker version before the window |
| 16 MB batch limit not raised on brokers | `MESSAGE_TOO_LARGE`, dropped traces | Topic + broker `message.max.bytes`/`replica.fetch.max.bytes`; rolling restart in the window |
| vParquet5 default breaks rollback | 2.x cannot read new blocks | Pin vParquet4 until 2.x is decommissioned |
| Resource pressure on `node-hp-*` | Scheduling/CPU contention | Small requests for live-store/block-builder; measure in the PoC; node-hp-3 was already near 84% of CPU requests |
| Legacy overrides rejected | Tempo refuses to start | `tempo-cli migrate overrides-config`; validate in Phase B |
| Mixin/runtime mismatch (the #2001 failure) | Wrong or silent dashboards/alerts | Pin equals chart appVersion in every bump; CI regenerates from the pin |

## Consequences

### Positive

- Tracing stays on the upstream-supported architecture and chart source.
- Existing Kafka investment is reused; Tempo loses ingester replication complexity by design (RF1).
- Dashboards and alerts line up with the running version again.

### Negative

- One more consumer on the shared Kafka cluster; broker batch-size change requires a rolling restart.
- Recent-data query availability depends on live-store readiness during restarts.
- A visible (short) ingest gap during the cutover.

### Neutral

- Historical traces remain in S3 and readable by both versions while the format stays vParquet4.
- The old and new charts coexist in separate indexes during Phase A.

## Open questions for the PoC

- Tempo 3.1.1 against Strimzi Kafka 4.3.0: produce/consume and record-batch limits.
- Single live-store replica: acceptable recent-data availability, or start with two?
- Exact idle footprint of live-store, block-builder and backend-worker on `node-hp-*`.

## References

- [Migrate from Tempo 2.x to 3.0](https://grafana.com/docs/tempo/latest/set-up-for-tracing/setup-tempo/migrate-to-3)
  (parallel deployment, `compaction_disabled`, RF1 blocks, no in-place downgrade)
- [Configure a Kafka-compatible backend](https://grafana.com/docs/tempo/latest/set-up-for-tracing/setup-tempo/configure-kafka)
  (topic settings, 16 MB batches, partition sizing)
- `tempo-distributed` chart `UPGRADE.md` (v2.x → v3.0)
- `grafana-community/helm-charts` — `tempo-distributed` 4.4.1 (appVersion 3.1.1)
- Tracking issue #2065; closed Renovate PR #2001; pin-drift commit from #1995
