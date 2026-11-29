---
title: Distributed Tracing (Tempo)
permalink: /docs/tracing/
description: How to deploy a distributed tracing solution based on Grafana Tempo.
last_modified_at: "29-11-2026"
---


Distributed tracing solution for Kubernetes cluster is based on [Grafana Tempo](https://grafana.com/oss/tempo/).

![tracing-architecture](/assets/img/tracing-architecture.png)


Grafana Tempo is used as traces backend and Grafana as front-end. Tempo, integrates a [Open Telemetry collector](https://opentelemetry.io/docs/collector/) enabling the ingestion of traces generated with common open source tracing protocols like Jaeger, Zipkin, and OpenTelemetry.

Tempo requires only an object storage backend to operate, and is integrated with Grafana, Prometheus, and Loki. An S3 Object Store will be used as Tempo backend.

Instead of using embedded Tempo's collector, Pi Cluster uses the same OpenTelemetry Collector deployed in the cluster for receiving and processing telemetry from applications and platform components. That allows to centralize telemetry processing and exporting in a single component, while supporting multiple backends (Prometheus for metrics, Elasticsearch for logs, Tempo for traces) and multiple collection paths (OTLP for instrumented workloads, Prometheus scraping and Fluent Bit collection for non-instrumented workloads).

See details in [Observability solution documentation](/docs/observability/) and instructions on how to configure OpenTelemetry Collector for Tempo in [OpenTelemetry Collector documentation](/docs/opentelemetry-collector/#configure-opentelemetry-collector-for-tempo).



## Tempo architecture

Tempo architecture is displayed in the following picture (source: [Grafana documentation](https://grafana.com/docs/tempo/latest/operations/architecture/)):

![Tempo-Architecture](/assets/img/tempo_arch.png)

Tempo architecture is quite similar to Loki's.

- Distributor: responsible for collect traces in different formats (Jaeger, Zipkin, OpenTelemetry)
- Ingester: responsible for batching trace into blocks and storing them in S3 backend
- Query Frontend: responsible for sharding the search space for an incoming query and distributed the sharded query to querier component
- Querier: responsible for finding the requested trace id in either the ingesters or the backend storage
- Compactor: responsible for compacting trace blocks in the backend.

All Tempo components are included within a single binary (docker image) that  supports two different deployments modes (helm installation) where the above components can be started in different PODs:

- Monolithic mode

  In this mode, all Tempo components are running in a single process (container).

- Microservices mode

  In microservices mode, components are deployed in distinct processes. Scaling and HA is specified by microservice.


Further details in Tempo architecture documentation: [Tempo Architecture](https://grafana.com/docs/tempo/latest/operations/architecture/) and [Tempo deployment](https://grafana.com/docs/tempo/latest/setup/deployment/)

Tempo will be installed using microservices mode configuring an S3 Object Storage Server as backend.

## Configure S3 Server

The S3 storage server is used as Tempo long-term data storage. 

Grafana Tempo needs to store two different types of data: chunks and indexes. Both of them can be stored in an S3-compatible server.

{{site.data.alerts.note}}

Tempo helm chart is able to install an S3 service as a subchart, but its installation will be disabled and the S3 Storage Service already deployed in the cluster will be used as Tempo's backend. 

As part of the S3 Storage Service installation, Tempo's S3 bucket, policy and user is already configured.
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

## Tempo Installation

- Step 1: Add the Grafana repository:
  ```shell
  helm repo add grafana https://grafana.github.io/helm-charts
  ```
- Step2: Fetch the latest charts from the repository:
  ```shell
  helm repo update
  ```
- Step 3: Create namespace
  ```shell
  kubectl create namespace tempo
  ```
- Step 4: Create file `tempo-values.yml`

  ```yml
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
    opencensus:
      enabled: true

  # Configure S3 backend
  storage:
    trace:
      backend: s3
      s3:
        bucket: k3s-tempo
        endpoint: <s3_endpoint>
        region: eu-west-1
        access_key: <s3_tempo_user>
        secret_key: <s3_tempo_key>
        insecure: false

  # Configure distributor
  distributor:
    config:
      log_received_spans:
        enabled: true

  # Enable metrics-generator so TraceQL metrics queries such as rate() work
  metricsGenerator:
    enabled: true
    config:
      processor:
        local_blocks:
          filter_server_spans: false
          flush_to_storage: true

  # Disable built-in S3 server subchart
  minio:
    enabled: false
  ```

  This configuration:

  - Enable S3 as storage backend, providing S3 credentials and bucket.

  - Enable traces ingestion of different protocols.

  - Enable Tempo search streaming for Grafana (`streamOverHTTPEnabled: true`).

  - Enable the metrics-generator so TraceQL metrics queries can use a live ring.

  - Disable minio server installation (`minio.enabled`)

- Step 3: Install Tempo in `tempo` namespace
  ```shell
  helm install tempo grafana/tempo-distributed -f tempo-values.yml --namespace tempo
  ```
- Step 4: Check status of Loki pods
  ```shell
  kubectl get pods -l app.kubernetes.io/name=tempo -n tempo
  ```

### GitOps installation

As an alternative, for GitOps deployments, instead of hardcoding S3 credentials within Helm chart values, a external secret can be configured leveraging [Tempo's capability of using environment variables in config file](https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration).

The following secret need to be created:
```yml
apiVersion: v1
kind: Secret
metadata:
  name: tempo-s3-secret
  namespace: tempo
type: Opaque
data:
  S3_ACCESS_KEY_ID: < minio_tempo_user | b64encode >
  S3_SECRET_ACCESS_KEY: < minio_tempo_key | b64encode >
```

And the following Helm values has to be provided:

```yml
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
  opencensus:
    enabled: true

# Configure S3 backend
storage:
  trace:
    backend: s3
    s3:
      bucket: k3s-tempo
      endpoint: "${S3_SERVER}:9091"
      region: eu-west-1
      access_key: ${S3_ACCESS_KEY_ID}
      secret_key: ${S3_SECRET_ACCESS_KEY}
      insecure: false

# Configure distributor
distributor:
  config:
    log_received_spans:
      enabled: true
  # Enable environment variables in config file
  # https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration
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
# Configure ingester
ingester:
  # Enable environment variables in config file
  # https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration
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
# Configure compactor
compactor:
  # Enable environment variables in config file
  # https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration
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
# Configure querier
querier:
  # Enable environment variables in config file
  # https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration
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
# Configure query-frontend
queryFrontend:
  # Enable environment variables in config file
  # https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration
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

# Enable metrics-generator so TraceQL metrics queries such as rate() work
metricsGenerator:
  enabled: true
  config:
    processor:
      local_blocks:
        filter_server_spans: false
        flush_to_storage: true
  # Enable environment variables in config file
  # https://grafana.com/docs/tempo/latest/configuration/#use-environment-variables-in-the-configuration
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

# Disable built-in S3 server subchart
minio:
  enabled: false
```

As tempo is running in distributed mode, extra arguments for each of the services that will be connecting to S3 storage service has to be configured. This means that we have to apply the configuration to the following services:
-   distributor
-   compactor
-   ingester
-   metrics-generator
-   querier
-   query-frontend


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
They are the only way to see the ingester internals — live traces, WAL and block flushes, the Go heap
— which cAdvisor and pod logs cannot show.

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

This emits one `ServiceMonitor` per component — `compactor`, `distributor`, `ingester`,
`metrics-generator`, `querier`, `query-frontend` and `memcached` — all on the `http-metrics` port of
the `tempo` namespace. Without the component nothing scrapes Tempo: the namespace has no
`ServiceMonitor` and no `PodMonitor`, which is why the ingester memory question of the 2026-11
incidents could only be argued from `container_memory_working_set_bytes`.

No extra labels are needed. Prometheus runs with `serviceMonitorSelector: {}`, the
`cluster-relabeling` scrape class sets `cluster=pi-cluster` on every scraped metric, and the
`ServiceMonitor` discovery adds `namespace=tempo` — which is exactly what the bundled dashboards'
`cluster` and `namespace` variables query.

Verify the scrape:

```shell
kubectl --context picluster-prod -n tempo get servicemonitors
kubectl --context picluster-prod -n tempo get pod tempo-ingester-0 \
  -o jsonpath='{.status.containerStatuses[0].restartCount}{"\n"}'
```

```shell
PROM='kubectl --context picluster-prod get --raw /api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query'
# one row per scraped component
$PROM?query=count%20by%20(job)%20(up%7Bnamespace%3D%22tempo%22%7D)
# ingester internals: live traces, blocks flushed, failed flushes
$PROM?query=tempo_ingester_live_traces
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

Five dashboards are generated from the compiled bundle
(`operations/tempo-mixin-compiled/dashboards`, because several of them only exist as `.libsonnet`
sources under `tempo-mixin/dashboards`), together with the mixin's alerting and recording rules:

- `Tempo / Reads`
- `Tempo / Writes`
- `Tempo / Resources`
- `Tempo Operational`
- `Rollout progress`

Three are deliberately skipped, and `src/generate.sh` holds the list:

| Skipped | Reason |
| --- | --- |
| `tempo-block-builder` | Kafka ingest path; this cluster runs no Kafka backends |
| `tempo-tenants` | Single-tenant deployment through `overrides.defaults` |
| `tempo-backendwork` | Compaction depth, already covered by Writes and Operational |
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
TEMPO_VERSION=v2.9.0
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

`Tempo / Resources` is the dashboard to open when the ingester is suspected of approaching its
memory limit: it puts the Go heap next to the container working set, which separates heap growth from
allocator and page-cache behaviour. `OPS-003` checks the same failure from the other side, through the
restart count and `lastState.terminated.reason`.

### Alerting

Tempo's mixin ships alerting and recording rules in the same release, and the same build that produces
the dashboards wraps them into two `PrometheusRule` resources in the `tempo` namespace:

| Resource | Content |
| --- | --- |
| `tempo-alerts` | 27 alerts in the `tempo_alerts` group — ring health, compaction, ingester flushes, polling, tenant index, blocklist growth, overrides reload |
| `tempo-rules` | 6 recording rules in the `tempo_rules` group (`cluster_namespace_job_route:tempo_request_duration_seconds:*`), consumed by the alerts |
{: .table .border-dark }

They are picked up without further wiring: Prometheus runs with `ruleSelector: {}` and
`ruleNamespaceSelector: {}`, so a `PrometheusRule` in any namespace is loaded. The upstream
[runbook](https://github.com/grafana/tempo/blob/main/operations/tempo-mixin/runbook.md) that the
`runbook_url` annotations point at describes what to do for each alert.

Several of the shipped alerts target components this cluster does not run — `TempoBlockBuilder*`
(Kafka ingest path), `TempoBackendScheduler*` / `TempoBackendWorker*`, `TempoVulture*` and
`TempoMetricsGeneratorPartitionLagCritical` (partition lag over Kafka). Their expressions select
series that do not exist here, and none of them uses `absent()`, so they stay silent instead of
firing on missing data. They are kept rather than filtered so the set stays identical to upstream and
a future feature adoption needs no change to the skips list.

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
