#!/bin/sh
#
# Build the Tempo mixin dashboards from a pinned Tempo release.
#
# Runs inside the build image (see ../../build/Dockerfile). Produces, in /out, the dashboards
# that `../../dashboards` tracks, with this repository's three local modifications applied.
#
# Usage: ./generate.sh <tempo-version>   (e.g. v2.9.0)

set -eu

TEMPO_VERSION="${1:?usage: generate.sh <tempo-version>}"
TEMPO_REPO="https://github.com/grafana/tempo.git"
WORKDIR="/tmp/tempo"
OUT="/out"

# Dashboards this cluster ships. Tempo 3.x runs block-builder and live-store, so both are included.
# Left out on purpose:
#   tempo-tenants.json        single-tenant deployment (overrides.defaults)
#   tempo-backendwork.json    compaction depth, covered by writes + operational
#   tempo-service-graph.json  needs the metrics-generator service-graphs processor (disabled;
#                             span metrics come from the OTel collector spanmetrics connector)
SHIPPED="tempo-reads tempo-writes tempo-resources tempo-operational tempo-rollout-progress tempo-block-builder tempo-livestore"

echo "==> fetching grafana/tempo ${TEMPO_VERSION}"
git clone --quiet --depth 1 --branch "${TEMPO_VERSION}" "${TEMPO_REPO}" "${WORKDIR}"

# Build with upstream's own Makefile so their jsonnetfile.lock.json stays authoritative: the
# mixin pins grafana/jsonnet-libs at `master` in jsonnetfile.json and only the lock file
# resolves it to a commit.
echo "==> building the mixin (upstream Makefile: install + dashboards)"
make -s -C "${WORKDIR}/operations/tempo-mixin" install dashboards

mkdir -p "${OUT}"

for dashboard in ${SHIPPED}; do
  src="${WORKDIR}/operations/tempo-mixin-compiled/dashboards/${dashboard}.json"
  if [ ! -f "${src}" ]; then
    echo "ERROR: ${dashboard}.json is missing from the compiled mixin at ${TEMPO_VERSION}" >&2
    echo "       the release may have renamed or removed it - check the mixin before bumping" >&2
    exit 1
  fi

  # Local modifications, all three because the mixin assumes the maintainers' environment:
  #   1. the data source variable defaults to "default" and the logs one to "loki-ops";
  #      this cluster's Grafana exposes the Prometheus UID `prometheus` and the Loki UID `loki`
  #   2. `cluster` / `namespace` default to the maintainers' own cluster and namespace;
  #      this cluster applies the `cluster-relabeling` scrape class and a single namespace
  jq --indent 2 '
    .templating.list |= map(
      if (.name == "datasource" or .name == "ds") then
        .current = {"selected": true, "text": "prometheus", "value": "prometheus"}
      elif .name == "logsds" then
        .current = {"selected": true, "text": "loki", "value": "loki"}
      elif (.name == "cluster" or .name == "namespace") then
        .current = {"selected": true, "text": "All", "value": "$__all"}
        | .includeAll = true
        | .multi = true
      else . end)' "${src}" > "${OUT}/${dashboard}.json"
done

echo "==> generated $(echo "${SHIPPED}" | wc -w) dashboards from ${TEMPO_VERSION}"

# ---- alerting and recording rules -------------------------------------------------------------
# Upstream wraps both in std.manifestYamlDoc, so evaluate the objects directly instead of running
# alerts.jsonnet/rules.jsonnet: that yields JSON, which jq can wrap into a PrometheusRule and
# gojsontoyaml can render back to YAML.

cd "${WORKDIR}/operations/tempo-mixin"

jsonnet -J vendor -e '(import "mixin.libsonnet").prometheusAlerts' > /tmp/alerts.json
jsonnet -J vendor -e '(import "mixin.libsonnet").prometheusRules' > /tmp/rules.json

mkdir -p "${OUT}/rules"

for kind in alerts rules; do
  jq --arg name "tempo-${kind}" '
    {
      apiVersion: "monitoring.coreos.com/v1",
      kind: "PrometheusRule",
      metadata: {
        name: $name,
        labels: {"app.kubernetes.io/part-of": "tempo"}
      },
      spec: {groups: .groups}
    }' "/tmp/${kind}.json" | gojsontoyaml > "${OUT}/rules/tempo-${kind}.yaml"

  groups=$(jq '.groups | length' "/tmp/${kind}.json")
  rules=$(jq '[.groups[].rules[]] | length' "/tmp/${kind}.json")
  echo "==> tempo-${kind}: ${groups} group(s), ${rules} rule(s)"
done
