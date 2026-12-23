---
title: Distributed Tracing (Tempo)
permalink: /docs/tracing/
description: How to deploy a distributed tracing solution based on Grafana Tempo.
last_modified_at: "23-12-2026"
---


Distributed tracing solution for Kubernetes cluster is based on [Grafana Tempo](https://grafana.com/oss/tempo/).

![tracing-architecture](/assets/img/tracing-architecture.png)


Grafana Tempo is used as traces backend and Grafana as front-end. Tempo integrates an [Open Telemetry collector](https://opentelemetry.io/docs/collector/) enabling the ingestion of traces generated with common open source tracing protocols like Jaeger, Zipkin, and OpenTelemetry.

In microservices mode Tempo 3.x needs an object storage backend and a Kafka-compatible broker: trace spans are written to Kafka and the block-builder and live-store components consume them from there. Pi Cluster uses the existing Strimzi Kafka cluster and an S3 Object Store (RustFS) as Tempo backend. Tempo is integrated with Grafana, Prometheus, and Loki.

Instead of using embedded Tempo's collector, Pi Cluster uses the same OpenTelemetry Collector deployed in the cluster for receiving and processing telemetry from applications and platform components. That allows to centralize telemetry processing and exporting in a single component, while supporting multiple backends (Prometheus for metrics, Elasticsearch for logs, Tempo for traces) and multiple collection paths (OTLP for instrumented workloads, Prometheus scraping and Fluent Bit collection for non-instrumented workloads).

See details in [Observability solution documentation](/docs/observability/) and instructions on how to configure OpenTelemetry Collector for Tempo in [OpenTelemetry Collector documentation](/docs/opentelemetry-collector/#configure-opentelemetry-collector-for-tempo).



## Tempo architecture

Tempo runs in microservices mode using `tempo-distributed` chart **4.4.1** (Tempo **3.1.1**). Tempo 3.0 replaced the ingester write path with a Kafka-backed architecture:

- **Distributor**: receives traces (OTLP gRPC/HTTP, Jaeger, Zipkin) and writes them to Kafka.
- **Kafka (Strimzi)**: durable queue for all trace data. A single `tempo-traces` topic is defined by a `KafkaTopic` CR (1 partition, replication factor 3, 24 h retention, `max.message.bytes` 16 MB, `cleanup.policy: delete`). Tempo authenticates with SCRAM-SHA-512 using the `tempo` `KafkaUser`.
- **Block-builder**: consumes Kafka and writes **vParquet4** blocks with replication factor 1 to the S3 backend.
- **Live-store**: consumes Kafka and serves recent-data queries (typically the last 30–60 minutes).
- **Backend-scheduler** and **Backend-worker**: schedule and run block compaction and retention jobs, replacing the 2.x compactor.
- **Query-frontend** and **Querier**: query API; the querier reads recent traces from live-stores and historical blocks from S3.
- **Metrics-generator**: disabled. Its former `local_blocks` processor was removed in Tempo 3.0; TraceQL metrics queries read the RF1 blocks written by the block-builder, and span metrics are produced by the OpenTelemetry Collector `spanmetrics` connector.

Ingester and compactor components from Tempo 2.x no longer exist, and scalable monolithic (SSB) mode was removed. All Tempo components are part of the same binary and can run in monolithic mode (single process, no Kafka) or microservices mode (one process per component, Kafka required); Pi Cluster uses microservices mode.

The Kafka topic, the `tempo` KafkaUser and the ExternalSecret that feeds both the KafkaUser and the Tempo client are managed in `kubernetes/platform/tempo/config/`. The topic is pre-created and `auto_create_topic_enabled` is `false` on purpose: Tempo's auto-creation changes the broker-wide `num.partitions` default, which would affect every other topic on the cluster.

The `tempo` namespace is enrolled in the Istio ambient mesh (`components/istio` in the prod overlay) because the `kafka` namespace enforces STRICT mTLS (`kafka-strict`). ztunnel wraps Tempo's Kafka connections in mTLS while Tempo keeps using the internal plain listener with SASL/SCRAM, matching the `e-commerce` namespace. See [Istio](/docs/istio/) and [Kafka](/docs/kafka/).

The block format is pinned to `vParquet4` (`storage.trace.block.version`) instead of Tempo 3.1's default `vParquet5`, so a rollback to Tempo 2.9 can still read blocks written after the migration.

Further details: [Tempo architecture](https://grafana.com/docs/tempo/latest/introduction/architecture/) and [Migrate from Tempo 2.x to 3.0](https://grafana.com/docs/tempo/latest/set-up-for-tracing/setup-tempo/migrate-to-3/).

## Configure S3 Server

The S3 storage server is used as Tempo long-term data storage. 

Grafana Tempo needs to store two different types of data: chunks and indexes. Both of them can be stored in an S3-compatible server.

{{site.data.alerts.note}}

The `tempo-distributed` chart no longer bundles a MinIO subchart (removed in the 4.x chart). Tempo requires an externally managed S3-compatible object store; Pi Cluster uses the RustFS service already deployed in the cluster, where Tempo's `k3s-tempo` bucket, policy and user are already configured.
See documentation: ["PiCluster - S3 Backup Backend"](/docs/rustfs/).

{{site.data.alerts.end}}

### Create S3 user and bucket

Use RustFS CLI (`rc`) to create the Tempo bucket and user:

```shell
rc mb <s3_alias>/k3s-tempo 
rc admin user add <s3_alias> tempo <user_password>
```
{{site.data.alerts.note}}

As the [Tempo's documentation states](https://grafana.com/docs/tempo/latest/configuration/s3/#amazon-s3-permissions), when using S3 as object storage, the following permissions are needed:

- s3:ListBucket
- s3:PutObject
- s3:GetObject
- s3:DeleteObject
- s3:GetObjectTagging
- s3:PutObjectTagging

Over the resources: arn:aws:s3:::<bucket_name>, arn:aws:s3:::<bucket_name>/*

{{site.data.alerts.end}}

Apply policy to user `tempo` so it has the proper persmissions on `k3s-tempo` bucket.

```shell
  rc admin policy create <s3_alias> tempo user_policy.json
  rc admin policy attach <s3_alias> tempo tempo
```

Where `user_policy.json`, contains the following AWS access policies definition:

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "TempoPermissions",
            "Effect": "Allow",
            "Action": [
                "s3:PutObject",
                "s3:GetObject",
                "s3:ListBucket",
                "s3:DeleteObject",
                "s3:GetObjectTagging",
                "s3:PutObjectTagging"
            ],
            "Resource": [
                "arn:aws:s3:::k3s-tempo/*",
                "arn:aws:s3:::k3s-tempo"
            ]
        }
    ]
}
```

## Configure Kafka

Tempo 3.x writes spans to Kafka before the block-builder and live-store consume them. Pi Cluster reuses the Strimzi Kafka cluster in the `kafka` namespace; the Strimzi operator and Kafka cluster installation are described in [Kafka](/docs/kafka/), see [Strimzi Operator installation procedure using Helm](/docs/kafka/#strimzi-operator-installation-procedure-using-helm) and [Deploy Kafka cluster](/docs/kafka/#deploy-kafka-cluster).

Create the `tempo-traces` topic with one partition (matching one block-builder and one live-store replica) in `tempo-traces-topic.yaml`:

```yaml
apiVersion: kafka.strimzi.io/v1
kind: KafkaTopic
metadata:
  name: tempo-traces
  namespace: kafka
  labels:
    strimzi.io/cluster: cluster
spec:
  topicName: tempo-traces
  partitions: 1
  replicas: 3
  config:
    cleanup.policy: delete
    retention.ms: "86400000"
    max.message.bytes: "16000000"
    min.insync.replicas: "2"
```

Create the `tempo` KafkaUser with SCRAM-SHA-512 authentication and ACLs for the `tempo-traces` topic, the `block-builder` consumer group and `tempo-` group prefix, and cluster `Describe`/`IdempotentWrite` in `tempo-kafka-user.yaml`:

```yaml
apiVersion: kafka.strimzi.io/v1
kind: KafkaUser
metadata:
  name: tempo
  namespace: kafka
  labels:
    strimzi.io/cluster: cluster
spec:
  authentication:
    type: scram-sha-512
    password:
      valueFrom:
        secretKeyRef:
          name: tempo-kafka-secret
          key: password
  authorization:
    type: simple
    acls:
      - resource:
          type: cluster
          name: kafka-cluster
          patternType: literal
        operations:
          - Describe
          - IdempotentWrite
        host: "*"
      - resource:
          type: topic
          name: tempo-traces
          patternType: literal
        operations:
          - Read
          - Write
          - Describe
        host: "*"
      - resource:
          type: group
          name: block-builder
          patternType: literal
        operations:
          - Read
          - Describe
        host: "*"
      - resource:
          type: group
          name: tempo-
          patternType: prefix
        operations:
          - Read
          - Describe
        host: "*"
```

The KafkaUser and the Tempo client both read the `tempo-kafka-secret` Secret in their own namespace. Create it with the same random password in `kafka` and `tempo` (in Pi Cluster these are synced from Vault path `kafka/tempo` by External Secrets):

```shell
kubectl -n kafka create secret generic tempo-kafka-secret \
  --from-literal=username=tempo --from-literal=password='<tempo_password>'
kubectl -n tempo create secret generic tempo-kafka-secret \
  --from-literal=username=tempo --from-literal=password='<tempo_password>'
```

Apply the `KafkaTopic` and `KafkaUser` manifests:

```shell
kubectl apply -f tempo-traces-topic.yaml
kubectl apply -f tempo-kafka-user.yaml
kubectl -n kafka get kafkatopic tempo-traces kafkauser tempo
```

{{site.data.alerts.note}}
Pi Cluster manages these manifests in `kubernetes/platform/tempo/config/`; the dev overlay uses `replicas: 1` and `min.insync.replicas: "1"` for the single-broker dev Kafka.
{{site.data.alerts.end}}

## Tempo Installation

Installation from the Helm chart `tempo-distributed` (from `grafana-community/helm-charts`), which ships Tempo 3.x. Pi Cluster deploys it using the `tempo-distributed` chart in microservices mode with Kafka ingest and S3 storage.

- Step 1: Add the Grafana community Helm repository:
  ```shell
  helm repo add grafana-community https://grafana-community.github.io/helm-charts
  ```
- Step 2: Fetch the latest charts from the repository:
  ```shell
  helm repo update
  ```
- Step 3: Create the `tempo` namespace:
  ```shell
  kubectl create namespace tempo
  ```
- Step 4: If the cluster runs Istio ambient with strict mTLS in the `kafka` namespace (as Pi Cluster does), enroll the `tempo` namespace so ztunnel encrypts the Kafka connection:

  ```shell
  kubectl label namespace tempo istio.io/dataplane-mode=ambient
  ```

- Step 5: Create the file `tempo-values.yml`:

  ```yml
  tempo:
    image:
      tag: "3.1.1"

  streamOverHTTPEnabled: true

  # Enable trace ingestion
  traces:
    otlp:
      grpc:
        enabled: true
      http:
        enabled: true
    zipkin:
      enabled: true
    jaeger:
      thriftCompact:
        enabled: true
      thriftHttp:
        enabled: true

  # Configure distributor
  distributor:
    config:
      log_received_spans:
        enabled: true

  # Kafka ingest path (Tempo 3.x microservices mode)
  ingest:
    kafka:
      address: cluster-kafka-bootstrap.kafka.svc.cluster.local:9092
      topic: tempo-traces
      auto_create_topic_enabled: false
      auto_create_topic_default_partitions: 1
      sasl:
        mechanism: SCRAM-SHA-512
        existingSecret: tempo-kafka-secret
        usernameKey: username
        passwordKey: password

  # Configure S3 backend and pin the block format so Tempo 2.9 can still read it on rollback
  storage:
    trace:
      backend: s3
      block:
        version: vParquet4
      s3:
        bucket: k3s-tempo
        endpoint: <s3_endpoint>
        region: eu-west-1
        access_key: <s3_tempo_user>
        secret_key: <s3_tempo_key>
        insecure: false

  # One Kafka partition: block-builder and live-store replicas must match the partition count
  backendScheduler:
    enabled: true
  backendWorker:
    replicas: 1
  blockBuilder:
    enabled: true
    replicas: 1
  liveStore:
    enabled: true
    replicas: 1

  # Removed in Tempo 3.0 (local_blocks processor); disabled here
  metricsGenerator:
    enabled: false
  ```

  This configuration:

  - Enables the Kafka ingest path and SCRAM authentication.
  - Enables S3 as storage backend and pins the `vParquet4` block format.
  - Sets one block-builder and one live-store replica to match the single `tempo-traces` partition.
  - Enables trace ingestion of OTLP, Jaeger and Zipkin protocols.
  - Enables Tempo search streaming for Grafana (`streamOverHTTPEnabled: true`).

- Step 6: Install Tempo in the `tempo` namespace:
  ```shell
  helm install tempo grafana-community/tempo-distributed --version 4.4.1 -f tempo-values.yml --namespace tempo
  ```
- Step 7: Check the status of the Tempo pods:
  ```shell
  kubectl get pods -l app.kubernetes.io/name=tempo -n tempo
  ```

### GitOps installation

As an alternative, for GitOps deployments, instead of hardcoding S3 credentials within Helm chart values, an ExternalSecret can be configured leveraging [Tempo's capability of using environment variables in config file](https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration).

The following secrets need to be created (synced from Vault in Pi Cluster: `s3/tempo` and `kafka/tempo`):

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: tempo-s3-secret
  namespace: tempo
type: Opaque
data:
  S3_ACCESS_KEY_ID: < s3_tempo_user | b64encode >
  S3_SECRET_ACCESS_KEY: < s3_tempo_key | b64encode >
---
apiVersion: v1
kind: Secret
metadata:
  name: tempo-kafka-secret
  namespace: tempo
type: Opaque
data:
  username: < tempo | b64encode >
  password: < tempo_password | b64encode >
```

And the following Helm values have to be provided:

```yml
tempo:
  image:
    tag: "3.1.1"

streamOverHTTPEnabled: true

# Enable trace ingestion
traces:
  otlp:
    grpc:
      enabled: true
    http:
      enabled: true
  zipkin:
    enabled: true
  jaeger:
    thriftCompact:
      enabled: true
    thriftHttp:
      enabled: true

# Configure distributor
distributor:
  config:
    log_received_spans:
      enabled: true

# Kafka ingest path (Tempo 3.x microservices mode)
ingest:
  kafka:
    address: cluster-kafka-bootstrap.kafka.svc.cluster.local:9092
    topic: tempo-traces
    auto_create_topic_enabled: false
    auto_create_topic_default_partitions: 1
    sasl:
      mechanism: SCRAM-SHA-512
      existingSecret: tempo-kafka-secret
      usernameKey: username
      passwordKey: password

# Configure S3 backend and pin the block format so Tempo 2.9 can still read it on rollback
storage:
  trace:
    backend: s3
    block:
      version: vParquet4
    s3:
      bucket: k3s-tempo
      endpoint: "${S3_SERVER}:9091"
      region: eu-west-1
      access_key: $${S3_ACCESS_KEY_ID}
      secret_key: $${S3_SECRET_ACCESS_KEY}
      insecure: false

# Every Tempo component expands the S3 credentials from the environment
defaults:
  extraArgs:
    - '-config.expand-env=true'
  extraEnv:
    - name: S3_ACCESS_KEY_ID
      valueFrom:
        secretKeyRef:
          name: tempo-s3-secret
          key: S3_ACCESS_KEY_ID
    - name: S3_SECRET_ACCESS_KEY
      valueFrom:
        secretKeyRef:
          name: tempo-s3-secret
          key: S3_SECRET_ACCESS_KEY

backendScheduler:
  enabled: true
backendWorker:
  replicas: 1
blockBuilder:
  enabled: true
  replicas: 1
liveStore:
  enabled: true
  replicas: 1

metricsGenerator:
  enabled: false
```

{{site.data.alerts.note}}
The S3 placeholders are written as `$${...}` so Flux post-build variable substitution leaves `${...}` for Tempo's `-config.expand-env=true`; the chart injects `GOMEMLIMIT` from each component's memory limit.
{{site.data.alerts.end}}

Pi Cluster manages the resources under `kubernetes/platform/tempo/`:

```text
kubernetes/platform/tempo/
├── app/
│   ├── base/
│   │   ├── helm.yaml          # HelmRelease (chart 4.4.1) + HelmRepository grafana-community
│   │   └── values.yaml        # shared values: Kafka ingest, SCRAM, vParquet4, receivers
│   ├── overlays/dev/          # local storage, single replicas
│   ├── overlays/prod/         # S3 backend, resources, memcached sizing, S3 env
│   └── components/
│       ├── s3-backend/        # ExternalSecret s3/tempo -> tempo-s3-secret
│       ├── kafka/             # ExternalSecret kafka/tempo -> tempo-kafka-secret (SCRAM)
│       ├── istio/             # Namespace label istio.io/dataplane-mode: ambient (prod only)
│       └── monitoring/        # ServiceMonitors, GrafanaDashboards, PrometheusRules
└── config/
    └── base/                  # KafkaTopic tempo-traces, KafkaUser tempo, ExternalSecret
```

- `terraform/vault/resources/secrets/kafka.json` defines the `kafka/tempo` Vault secret; `make configure-vault` creates it before the credentials can sync.
- `components/kafka` syncs the SCRAM username/password into the `tempo` namespace; `config/base/kafka-topic.yaml` and `config/base/kafka-user.yaml` manage the topic and the KafkaUser in the `kafka` namespace.
- `tempo-config` Flux Kustomization depends on `kafka-cluster-app` and `external-secrets-config`; `tempo-app` depends on `external-secrets-config`, `longhorn-app`, `kafka-cluster-app` and `tempo-config`.
- The `tempo` namespace is labelled `istio.io/dataplane-mode: ambient` in prod so ztunnel encrypts the Kafka connection to the STRICT `kafka` namespace; dev does not enable Istio.


## Tempo Configuration


### Grafana Configuration

See [Grafana Operator - Provisioning Data Sources](/docs/grafana-operator/#provisioning-data-sources) for the general `GrafanaDatasource` provisioning pattern used by Grafana Operator.

Tempo need to be added to Grafana as DataSource. In Tempo distributed mode, the endpoint to be used is the `query-frontend` service.

Tempo search streaming requires the Tempo Helm chart to enable `streamOverHTTPEnabled: true`, which maps to Tempo's `stream_over_http_enabled: true` setting. The full request path between Grafana and Tempo must still preserve HTTP/2 correctly. Otherwise Grafana can emit gRPC preface errors when opening traces from Loki links.

In this repository, the Tempo Helm values should include:

```yml
streamOverHTTPEnabled: true
```

This can be done automatically when installing kube-prometheus-stack providing the following additional helm chart configuration:

```yml
grafana:
  # Additional data source
  additionalDataSources:
  - name: Tempo
    type: tempo
    uid: tempo
    access: proxy
    url: http://tempo-query-frontend.tempo.svc.cluster.local:3200
    jsonData:
      streamingEnabled:
        search: true
```

If Grafana is deployed with Grafana Operator, the same configuration is defined through a `GrafanaDatasource` resource instead of Helm values:

```yaml
apiVersion: grafana.integreatly.org/v1beta1
kind: GrafanaDatasource
metadata:
  name: tempo
spec:
  instanceSelector:
    matchLabels:
      dashboards: grafana
  datasource:
    name: Tempo
    uid: tempo
    type: tempo
    access: proxy
    url: http://tempo-query-frontend.tempo.svc.cluster.local:3200
    basicAuth: false
    jsonData:
      streamingEnabled:
        search: true
```

#### Loki and Tempo integration

##### Logs to Traces correlation

Grafana's Loki data source can be configured to detect traceID automatically and providing a link in grafana to automatically opening the corresponding trace information from Tempo.

See [Loki data source - derived Fields](https://grafana.com/docs/grafana/latest/datasources/loki/#derived-fields).

Loki Data source configuration needs to be updated to include Tempo as a derived field datasource, and the regex pattern to detect traceID in log messages.

![loki-derived-fields](/assets/img/loki-derivedfields.png)


This can be done automatically when installing kube-prometheus-stack providing the following helm chart configuration:

```yml
grafana
  additionalDataSources:
  - name: Loki
    type: loki
    uid: loki
    access: proxy
    url: http://loki-read-headless.loki.svc.cluster.local
    jsonData:
      derivedFields:
        - datasourceUid: tempo
          matcherRegex: trace_id
          matcherType: label
          name: TraceID
          url: "$S{__value.raw}"
  - name: Tempo
    uid: tempo
    type: tempo
    access: proxy
    url: http://tempo-query-frontend.tempo.svc.cluster.local:3200
    jsonData:
      streamingEnabled:
        search: true
```

{{site.data.alerts.note}}
`$` character need to be escaped as `$$` in Grafana datasource configuration. Otherwise, Grafana will try to resolve it as a template variable and the query will not work as expected.
{{site.data.alerts.end}}

A derived field `TraceID` is added to logs whose message containing label `trace_id`. Envoy-Gateway access logs contains this label as part of the log record generated by OpenTelemetry.

When clicking on the `TraceID` link, Grafana will automatically search for that trace ID in Tempo and display the corresponding trace information.

If Grafana is deployed with Grafana Operator, the Loki and Tempo integration can be configured declaratively with `GrafanaDatasource` resources:

```yaml
apiVersion: grafana.integreatly.org/v1beta1
kind: GrafanaDatasource
metadata:
  name: loki
spec:
  instanceSelector:
    matchLabels:
      dashboards: grafana
  datasource:
    name: Loki
    uid: loki
    type: loki
    access: proxy
    url: http://loki-read-headless.loki.svc.cluster.local:3100
    jsonData:
      derivedFields:
        - datasourceUid: tempo
          matcherRegex: trace_id
          matcherType: label
          name: TraceID
          url: $${__value.raw}
```


### Traces to Logs correlation

Grafana Tempo can be configured to include links to Loki Explore when displaying trace information. This allows users to easily navigate from a trace to the corresponding logs in Loki.

Tempo datasource need to be updated to include the following custom query configuration

![tempo-traces-to-log](/assets/img/tempo-traces-to-log.png)

This can be done automatically when installing kube-prometheus-stack providing the following helm chart configuration:

```yml
grafana:
  additionalDataSources:
  - name: Tempo
    uid: tempo
    type: tempo
    access: proxy
    url: http://tempo-query-frontend.tempo.svc.cluster.local:3200
    jsonData:
      streamingEnabled:
        search: true
      tracesToLogsV2:
        datasourceUid: 'loki'
        spanStartTimeShift: '-1h'
        spanEndTimeShift: '1h'
        filterByTraceID: false
        filterBySpanID: false
        customQuery: true
        query: '{$${__tags}} | trace_id="$${__span.traceId}"'
``` 

With Grafana Operator, the same correlation is configured in `GrafanaDatasource.spec.datasource.jsonData.tracesToLogsV2`, as shown in the combined Loki and Tempo example above.

Grafana Tempo's `tracesToLogsV2` configuration allows to specify a custom query that will be used to search for logs in Loki when clicking on the "Logs" link from a trace. In the above configuration, the query is set to search for logs that have a label `trace_id` matching the trace ID of the selected span.

{{site.data.alerts.note}}
`$` character need to be escaped as `$$` in Grafana datasource configuration. Otherwise, Grafana will try to resolve it as a template variable and the query will not work as expected.
{{site.data.alerts.end}}

If Grafana is deployed with Grafana Operator, the Loki and Tempo integration can be configured declaratively with `GrafanaDatasource` resources:


```yaml
---
apiVersion: grafana.integreatly.org/v1beta1
kind: GrafanaDatasource
metadata:
  name: tempo
spec:
  instanceSelector:
    matchLabels:
      dashboards: grafana
  datasource:
    name: Tempo
    uid: tempo
    type: tempo
    access: proxy
    url: http://tempo-query-frontend.tempo.svc.cluster.local:3200
    basicAuth: false
    jsonData:
      tracesToLogsV2:
        datasourceUid: loki
        spanStartTimeShift: -1h
        spanEndTimeShift: 1h
        filterByTraceID: false
        filterBySpanID: false
        customQuery: true
        query: '{$${__tags}} | trace_id="$${__span.traceId}"'
      serviceMap:
        datasourceUid: prometheus
      nodeGraph:
        enabled: true
      search:
        hide: false
      traceQuery:
        timeShiftEnabled: true
        spanStartTimeShift: -1h
        spanEndTimeShift: 1h
      spanBar:
        type: Tag
        tag: http.path
      streamingEnabled:
        search: true
```

## Observability

### Metrics

Tempo exposes its own metrics in Prometheus format on the `http-metrics` port of every component.
They are the only way to see the Kafka ingest path (distributor produce, consumer lag), live-store
readiness, block-builder flushes and the Go heap — which cAdvisor and pod logs cannot show.

#### Prometheus Integration

The Tempo chart ships the `ServiceMonitor` bundle behind `metaMonitoring`. In this repository it is
environment-specific, so it lives in a kustomization component that only the prod overlay loads:

```
kubernetes/platform/tempo/app/components/monitoring/
├── kustomization.yaml      # kind: Component - ConfigMap generators + HelmRelease patch
├── helm-patch.yaml         # appends monitoring-values.yaml to spec.valuesFrom
├── values.yaml
├── grafana-dashboards.yaml # GrafanaDashboard resources
└── dashboards/             # vendored mixin dashboards
```

The overlay references it, so no other environment inherits it:

```yml
components:
  - ../../components/s3-backend
  - ../../components/monitoring
```

The values it provides:

```yml
metaMonitoring:
  serviceMonitor:
    enabled: true
```

This emits one `ServiceMonitor` per Tempo component — `distributor`, `querier`, `query-frontend`,
`backend-scheduler`, `backend-worker`, `block-builder` and `live-store` — all on the `http-metrics`
port of the `tempo` namespace. Without the component nothing scrapes Tempo: the namespace has no
`ServiceMonitor` and no `PodMonitor`.

No extra labels are needed. Prometheus runs with `serviceMonitorSelector: {}`, the
`cluster-relabeling` scrape class sets `cluster=pi-cluster` on every scraped metric, and the
`ServiceMonitor` discovery adds `namespace=tempo` — which is exactly what the bundled dashboards'
`cluster` and `namespace` variables query.

Verify the scrape:

```shell
kubectl --context picluster-prod -n tempo get servicemonitors
kubectl --context picluster-prod -n tempo get pod tempo-live-store-0 \
  -o jsonpath='{.status.containerStatuses[0].restartCount}{"\n"}'
```

```shell
PROM='kubectl --context picluster-prod get --raw /api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query'
# one row per scraped component
$PROM?query=count%20by%20(job)%20(up%7Bnamespace%3D%22tempo%22%7D)
# Kafka ingest path: distributor writes, live-store readiness and consumer lag
$PROM?query=sum(rate(tempo_distributor_kafka_write_bytes_total%5B5m%5D))
$PROM?query=tempo_live_store_ready
$PROM?query=tempo_ingest_group_partition_lag_seconds
```

#### Grafana Dashboards

The dashboards come from the upstream Tempo [mixin](https://github.com/grafana/tempo/tree/main/operations/tempo-mixin),
which is built into the same release as the server and verified by Tempo's own CI (`make check`
in `operations/tempo-mixin` fails when the compiled output is stale). They are **generated, not
hand-copied**: the generated JSON is committed so that the cluster stays declarative and every
dashboard change is reviewable in a diff.

```
kubernetes/platform/tempo/app/components/monitoring/
├── build/
│   ├── Dockerfile          # jsonnet + jsonnet-bundler + jq, builds from the pin
│   ├── Makefile            # tempo-mixins / tempo-mixins-check
│   └── src/
│       ├── pin.env         # TEMPO_VERSION - the only thing a bump changes
│       └── generate.sh     # clone the tag, build the mixin, apply the local modifications
├── dashboards/             # generated, committed
└── grafana-dashboards.yaml # GrafanaDashboard resources
```

Seven dashboards are generated from the compiled bundle
(`operations/tempo-mixin-compiled/dashboards`, because several of them only exist as `.libsonnet`
sources under `tempo-mixin/dashboards`), together with the mixin's alerting and recording rules:

- `Tempo / Reads`
- `Tempo / Writes`
- `Tempo / Resources`
- `Tempo Operational`
- `Rollout progress`
- `Tempo / Block builder`
- `Tempo / Livestore`

Three are deliberately skipped, and `src/generate.sh` holds the list:

| Skipped | Reason |
| --- | --- |
| `tempo-tenants` | Single-tenant deployment through `overrides.defaults` |
| `tempo-backendwork` | Compaction depth, already covered by Writes and Operational |
| `tempo-service-graph` | Needs the metrics-generator service-graphs processor (disabled); span metrics come from the OTel Collector spanmetrics connector |
{: .table .border-dark }

Three local modifications are applied by `src/generate.sh` while generating, because the mixin
assumes the maintainers' environment — a data source named `default`, a Loki data source named
`loki-ops`, and their own cluster and namespace:

1. `datasource` / `ds` → the `prometheus` UID
2. `logsds` → the `loki` UID
3. `cluster` / `namespace` → `$__all`, with `includeAll` and `multi` enabled

The JSON is mounted by a `configMapGenerator` into the `tempo-dashboards` ConfigMap, with the
name-suffix hash disabled so the references stay stable. Each dashboard is wired with a
`GrafanaDashboard` resource pointing at its ConfigMap key, the same shape used for Loki and the
other services in this cluster:

```yml
apiVersion: grafana.integreatly.org/v1beta1
kind: GrafanaDashboard
metadata:
  name: tempo-resources
spec:
  allowCrossNamespaceImport: true
  instanceSelector:
    matchLabels:
      dashboards: grafana
  folder: Tempo
  configMapRef:
    name: tempo-dashboards
    key: tempo-resources.json
```

##### Keeping the generated files up to date

The version lives in one place, `build/src/pin.env`, annotated for Renovate:

```bash
# renovate: datasource=github-tags depName=grafana/tempo
TEMPO_VERSION=v3.1.1
```

Three things keep it honest:

- **Renovate** bumps the pin, and the `Tempo` group in `.github/renovate/groups.json5` puts it in the
  same PR as the `tempo-distributed` chart, because the mixin ships inside the release the chart
  deploys. Chart and dashboards cannot drift apart.
- **CI** runs `.github/workflows/tempo-mixins.yml` on any change under the Tempo monitoring
  component or the workflow itself: it regenerates from the pin and fails when the committed JSON
  differs, so a stale dashboard cannot be merged.
- **The PR diff is the review.** A bump arrives as a dashboard diff, not as a blind tag update.

To do it by hand — for a bump or after editing the modifications in `generate.sh`:

```shell
cd kubernetes/platform/tempo/app/components/monitoring/build
make tempo-mixins          # regenerate ../dashboards and ../rules
make tempo-mixins-check    # regenerate and fail if the result is not committed
```

`build/out/` is staging and ignored by Git, exactly like the k3s-mixins build directory. The
toolchain is pinned in the Dockerfile (`go-jsonnet` and `jsonnet-bundler` versions) so that a new
upstream jsonnet release cannot silently change the generated output and turn every build into a
dashboard diff nobody made. Note that `TEMPO_VERSION` must stay equal to the Helm chart's
`appVersion`; when they disagree, the scrape targets the dashboards query
(`job=~"$namespace/<component>"`, which the chart's ServiceMonitor relabeling produces) can change
shape.

`Tempo / Resources` is the dashboard to open when a Tempo component is suspected of approaching
its memory limit: it puts the Go heap next to the container working set, which separates heap growth
from allocator and page-cache behaviour. `OPS-003` checks the same failure from the other side,
through the restart count and `lastState.terminated.reason`.

### Alerting

Tempo's mixin ships alerting and recording rules in the same release, and the same build that produces
the dashboards wraps them into two `PrometheusRule` resources in the `tempo` namespace:

| Resource | Content |
| --- | --- |
| `tempo-alerts` | 33 alerts in the `tempo_alerts` group — ring health, Kafka ingest groups and partition lag, block-builder/live-store, compaction jobs, polling, tenant index, blocklist growth, overrides reload, distributor Kafka produce failures |
| `tempo-rules` | 6 recording rules in the `tempo_rules` group (`cluster_namespace_job_route:tempo_request_duration_seconds:*`), consumed by the alerts |
{: .table .border-dark }

They are picked up without further wiring: Prometheus runs with `ruleSelector: {}` and
`ruleNamespaceSelector: {}`, so a `PrometheusRule` in any namespace is loaded. The upstream
[runbook](https://github.com/grafana/tempo/blob/main/operations/tempo-mixin/runbook.md) that the
`runbook_url` annotations point at describes what to do for each alert.

Several of the shipped alerts target components this cluster does not run — the metrics-generator
(disabled) and Tempo Vulture (not deployed), plus zone-aware live-store alerts (zone-aware
replication is off). Their expressions select series that do not exist here, and none of them uses
`absent()`, so they stay silent instead of firing on missing data. They are kept rather than
filtered so the set stays identical to upstream and a future feature adoption needs no change to the
skips list. The Kafka ingest and backend-scheduler/worker alerts are now relevant because those
components run in this cluster.

Verify and tune:

```shell
# rules loaded by Prometheus
kubectl --context picluster-prod -n tempo get prometheusrules
kubectl --context picluster-prod get --raw \
  "/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/rules" \
  | jq -r '.data.groups[] | select(.name|startswith("tempo")) | "\(.name) \(.rules|length) rules"'

# anything Tempo-related firing
# query=ALERTS{alertname=~"Tempo.*"}
```

Thresholds live in the mixin's `config.libsonnet` (`_config.alerts`, e.g.
`p99_request_threshold_seconds`, `flushes_per_hour_failed`, `outstanding_blocks_warning`). The build
here evaluates upstream's own `alerts.jsonnet`, so overriding a threshold means adding a small jsonnet
wrapper in `build/src/` that imports the mixin and merges `_config+::` — or patching the value in
`generate.sh`. Either way it belongs next to the dashboard modifications in that script, so the
divergence from upstream is visible in one place.
