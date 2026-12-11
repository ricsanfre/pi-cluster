# Elasticsearch snapshots to RustFS (S3)
#
# Credentials are deliberately not set here. Elasticsearch reads them from its
# keystore (s3.client.default.access_key / s3.client.default.secret_key), which
# ECK populates from the `es-s3-snapshot-settings` Secret. External Secrets
# syncs that Secret from Vault (secret/s3/elastic). See
# kubernetes/platform/elastic-stack/app/components/snapshots/.
#
# Without a repository, a corrupt volume or a bad mapping cannot be restored:
# the only recovery path is deleting the data (ELASTIC-001).

resource "elasticstack_elasticsearch_snapshot_repository" "k3s_snapshots" {
  name = var.snapshot_repository_name

  # Calls the ES verify API, which exercises the whole S3 client (endpoint,
  # keystore credentials, bucket policy). A misconfiguration fails the apply
  # instead of the first SLM run.
  #
  # endpoint is a full URL: the provider validates the scheme and Elasticsearch
  # only falls back to the `protocol` client setting when the endpoint is not a
  # proper http:// or https:// URI (S3ClientSettings).
  verify = true

  s3 {
    bucket            = var.snapshot_bucket
    base_path         = var.snapshot_base_path
    endpoint          = var.snapshot_endpoint
    path_style_access = true
  }
}

resource "elasticstack_elasticsearch_snapshot_lifecycle" "daily" {
  name       = var.snapshot_slm_policy
  repository = elasticstack_elasticsearch_snapshot_repository.k3s_snapshots.name

  # Elasticsearch cron (6 fields, UTC): daily at 02:30.
  schedule = "0 30 2 * * ?"

  # Date math keeps one snapshot per day when the policy name changes.
  snapshot_name = "<k3s-snap-{now/d}>"

  # Application indices only: fluentd/fluent-bit write plain indices
  # (fluentd-*, fluentbit-*), not hidden data-stream backing indices.
  # expand_wildcards is set explicitly because the SLM default is open,hidden,
  # which would drag in the system indices (.security, .kibana*, .ds-ilm-history*)
  # and make a blanket restore fail on feature states.
  indices              = ["*"]
  expand_wildcards     = "open"
  include_global_state = false

  expire_after = var.snapshot_expire_after
  min_count    = 7
  max_count    = 30
}
