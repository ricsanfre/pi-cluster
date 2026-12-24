# Secrets Rotation and Hot Reload Spike

Date: 2026-12-24

Question: What is the lowest-complexity, operable way to rotate the credentials this
cluster holds in Vault and deliver the new values to every consumer (Kubernetes
applications, operators/CRDs and external services) without breaking them?

Verdict: **adopt with conditions** — keep External Secrets Operator (ESO) as the
Vault-to-Kubernetes sync plane, add an opt-in rollout trigger for environment-variable
consumers, use each operator's native credential reconciliation for CRD consumers, and
build rotation as a staged, per-credential-family workflow. Do not replace ESO with
Vault Secrets Operator (VSO), the Secrets Store CSI driver or Vault Agent Injector, and
do not treat ESO's `PushSecret` generator as a universal rotation controller.

Revisit when: we decide to move PostgreSQL/MongoDB credentials to dynamic secrets, or
when the number of rotated static credentials or pods makes manual orchestration too
expensive.

Status: spike note with dev PoC completed on 2026-12-24 (dev k3d cluster only;
`picluster-prod` was not touched).

## 1. Current state (evidence)

### Issue and scope

- GitHub issue #445 (`pi-cluster secrets rotation`) is open and has **no comments**.
  Its body contains the original candidate list: Vault KV static rotation limitation,
  Vault dynamic secrets, Secrets Store CSI driver + Vault provider, Stakater Reloader,
  Vault Agent Injector, and mounted Secret volumes.
- This note covers both problems the issue mixes together:
  1. **Rotation**: producing a new credential and updating its authoritative store and
     every external service that validates/consumes it.
  2. **Propagation/reload**: getting the new value into running pods (env, file or CRD)
     without manual intervention.

### Vault and Kubernetes authentication

- Vault runs outside the cluster on `node1` (`ricsanfre.vault` Ansible role), single
  Raft node, `secret/` KV v2 mount, TLS. The in-cluster `vault` Helm release (chart
  `0.35.0`) deploys only `vault-agent-injector` (live pod
  `vault-agent-injector`, injector `1.8.0`); `global.externalVaultAddr` disables a
  Vault server in cluster.
- The only Kubernetes auth roles in `terraform/vault/resources/roles/` are:
  - `external-secrets` (namespace `external-secrets`, policy `readonly`),
  - `tf-runner` (namespace `flux-system`, policies `readonly`, `create-child-token`),
  - `prometheus` (namespace `kube-prom-stack`, policy `vault-metrics`).
- `readonly` is `read`/`list` on **`secret/*`** — both ESO and the Terraform runner
  can read every KV secret in the cluster. This is acceptable for a homelab bootstrap
  but is a real blast-radius issue once rotation automation gets write access.
- Vault root token is written to `/etc/vault/unseal.json` on `node1` and copied to the
  controller at `~/.secrets/vault.env`; `/etc/vault/unseal.json` also holds the single
  unseal key (`vault operator init -key-shares=1 -key-threshold=1` in the docs).
  No audit device is visible in `vault_custom_configuration` or the repo docs — verify
  on the host before relying on auditability.
- Vault OSS has **no scheduled rotation for KV static secrets**. The automated
  credential rotation features documented by HashiCorp are Vault Enterprise, and KV
  itself is still static (versioned) data. The issue's own note is correct: KV values
  must be replaced by an external actor (Terraform, ESO PushSecret, script/CI).
- Existing `vault-agent-injector` usage is limited to Prometheus:
  `kubernetes/platform/kube-prometheus-stack/app/components/vault-agent/values.yaml`
  injects a Vault token (`agent-inject-token`, `agent-init-first`, role `prometheus`)
  and Prometheus reads `/vault/secrets/token` from its scrape config. The sidecar
  renews the token; this is the one existing hot-rotation path in the cluster.

### ESO

- ESO chart `3.0.0` is live; `ClusterSecretStore/vault-backend` uses Kubernetes auth
  in prod (`role: external-secrets`).
- 56 `ExternalSecret` resources are live and all `SecretSynced=True` (checked with
  `kubectl --context picluster-prod get externalsecrets -A`); `refreshInterval` is
  mostly `1h` (some resources omit it and inherit the 1h default).
- ESO has no rollout/restart feature. A changed Kubernetes Secret does not restart
  pods that consumed it as an environment variable. A changed Secret mounted as a
  volume is eventually updated by kubelet, but only if the application re-reads it
  (and `subPath` mounts are an exception).
- `ExternalSecret` supports ad-hoc `force-sync`:
  `kubectl annotate externalsecret <name> -n <ns> force-sync=$(date +%s) --overwrite`.
- ESO `PushSecret` + `generators.external-secrets.io/v1alpha1` `Password` exists in
  the live CRDs (`pushsecrets`, `passwords.generators...`) and the docs describe
  rotating a generated value every `spec.refreshInterval`. It writes to a
  `SecretStore` (Vault) only; it does not update Keycloak, Kafka, Elasticsearch,
  RustFS or CNPG, and it does not trigger a workload rollout.

### Secret writers and owners (important inconsistency)

There is no single writer for Vault today:

| Source | Paths | Trigger |
| --- | --- | --- |
| `terraform/vault` (`random_password` + `vault_kv_secret_v2`, `cas = 1`, `delete_all_versions = true`) | Most `secret/*` generated values (S3 users, Kafka users, Keycloak clients/admin, Elastic users, OIDC clients, databases, e-commerce) | Manual `make configure-vault` / Ansible stage 2 |
| Ansible stage 5 (`load_external_services_keys.yml` + tasks) | `certmanager/ionos`, `bind9/ddns`, `flux/github-pat`, `alertmanager/telegram`, `ingress/basic-auth`; `ingress/admin` read at runtime | Manual `make load-external-services-keys` |
| External systems / operator | TLS certs (cert-manager), ECK `efk-es-elastic-user`, Vault root/unseal | Continuous / manual |

`terraform/keycloak` and `terraform/elastic` run in-cluster via Flux `Terraform` CRs
(`config-keycloak`, `config-elastic`) every 30m; `terraform/minio` (RustFS IAM users)
is run by Ansible, not Flux. This split matters for rotation: an ad-hoc `vault kv put`
will drift from `terraform/vault` state, and `terraform/vault`'s `cas = 1` /
`delete_all_versions = true` makes repeated external writes risky. The issue and the
existing runbooks do not yet define ownership per secret.

### Consumption mechanisms present in the repo

- **Environment/envFrom from a Kubernetes Secret**: almost all workloads
  (e-commerce services, Loki, Tempo, Fluentd/Fluent Bit, Grafana, Kafbat UI, Kiali,
  external-dns, Prometheus/Alertmanager OIDC via Envoy, etc.). Requires pod restart
  after the Secret changes.
- **Operator / CRD reconciliation**:
  - Strimzi `KafkaUser` SCRAM users (`admin`, e-commerce services, `schema-registry`,
    `tempo`, `kafbat-ui`).
  - CloudNativePG `Cluster.spec.managed.roles` / `DatabaseRole` (e-commerce and
    Keycloak PostgreSQL roles, Barman S3 ObjectStore credentials).
  - MongoDB Community Operator `MongoDBCommunity.spec.users[].passwordSecretRef`.
  - Valkey Operator v0.10.0 `ValkeyCluster.spec.acl.users` (password Secret; supports
    multiple password keys for rotation in current docs; live operator v0.10.0).
  - Keycloak Operator `Keycloak.spec.db`/`bootstrapAdmin`; `KeycloakRealmImport` for
    the e-commerce realm.
  - ECK `Elasticsearch.spec.secureSettings` and (dormant) file-realm secrets.
  - Grafana Operator `Grafana` env + `GrafanaDatasource.valuesFrom`.
- **Mounted files**:
  - `schema-registry`: projected Secret (`schema-registry-passwords`) mounted at
    `/etc/auth`; the runbook (`KAFKA-003`) already documents that Jetty caches the
    password file and a pod restart is required.
  - Elasticsearch file-realm component exists in Git
    (`elastic-stack/app/components/authentication/`), but **no overlay includes it**
    (confirmed with `rg components/authentication` and live ESO list). Prod Elastic
    users are actually native-realm users managed by `terraform/elastic`; the file
    realm ESOs are dormant/unwired. If wired later, Elasticsearch checks file-realm
    files periodically (`resource.reload.interval.high`, ~5s default), unlike a
    one-shot read.
- **External services outside Kubernetes**:
  - RustFS on `node1`: root credentials from Vault `s3/rustfsadmin` at Ansible deploy
    time; IAM users from `terraform/minio` reading Vault; `s3/*` keys consumed by ESO
    and by host `restic` backups.
  - Bind9 TSIG key, IONOS DNS API credentials, Telegram bot token, GitHub PAT, k3s
    cluster token, Vault root/unseal keys.
  - `terraform/minio` currently does **not** set `update_secret` / write-only secret
    version on `minio_iam_user`; rotating the Vault value alone is not guaranteed to
    rotate the RustFS IAM user secret. The provider supports `update_secret` and
    `secret_wo`/`secret_wo_version` in newer versions; this module needs updating
    before S3 rotation can be automated.
  - `terraform/elastic` uses write-only `password_wo` with
    `password_wo_version = try(each.value.password_wo_version, 1)`; changing Vault
    alone does **not** change the Elasticsearch user password until the version in
    the user JSON is bumped (or the resource is replaced).
  - `terraform/keycloak` reads Vault with non-ephemeral
    `data "vault_kv_secret_v2"` (client/user secrets); it only reacts when Terraform
    re-plans/reconciles.
  - `KeycloakRealmImport` only creates a realm; Keycloak docs state it does not
    update/delete existing realms. E-commerce realm client secrets/user passwords are
    therefore **not** rotatable through the current manifest alone.

### Existing documentation gaps found while reviewing

- `runbooks/components/keycloak.md` `KEYCLOAK-004` says update `keycloak/admin` in
  Vault and reconcile `keycloak-config`. `keycloak/admin` is the **bootstrap** admin
  secret; Keycloak ignores bootstrap variables once the master realm admin exists, so
  the actual admin password in Keycloak must be changed through the Admin API/console
  first. Changing only Vault/secret would leave Keycloak's old password valid.
- `KEYCLOAK-005` lists `oauth2-proxy/oauth2`, but the actual Vault paths are
  `alertmanager/oauth2`, `prometheus/oauth2`, `hubble/oauth2`, `kafbat-ui/oauth2`,
  `kiali/oauth2`, `longhorn/oauth2`, `grafana/oauth2` (plus e-commerce clients,
  which are not Terraform-managed).
- `VAULT-005` describes rotating unseal keys with `vault operator rotate`.
  `vault operator rotate` rotates the encryption key ring; unseal keys are rotated
  with `vault operator rekey`. The runbook should be split/corrected.
- No runbook covers rotating S3/IAM keys (`s3/*`), Elasticsearch native users
  (`password_wo_version`), Kafka SCRAM users (Strimzi ordering), MongoDB/Valkey/Schema
  Registry passwords, Vault root/unseal keys, or the RustFS root credential.
- `ingress/admin` / `ingress/basic-auth` and the Elasticsearch file-realm ESOs appear
  to be legacy/unreferenced; confirm and either remove or document before automating.

## 2. Evaluation of candidate mechanisms

Shortlist and desk-research scores (1–5, weighted for this cluster; no PoC measurements
were taken, so resource-footprint scores are estimates):

| Criterion | Weight | ESO + Reloader | VSO | ESO PushSecret + generator | Secrets Store CSI + Vault | Vault Agent Injector |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Requirement fit (sync + change awareness + rotation) | 25% | 5 | 4 | 3 | 3 | 3 |
| Maturity and activity | 15% | 5 | 5 | 3 | 4 | 4 |
| ARM64 support (verified/desk) | 10% | 5 | 4 (since v1.1.0) | 5 | 4 | 5 |
| Operational complexity | 10% | 4 | 3 | 2 | 2 | 4 |
| Resource footprint | 10% | 4 (ESO live, Reloader light; estimate) | 3 (extra operator; unmeasured) | 4 | 2 (DaemonSet) | 2 (sidecar per pod) |
| GitOps friendliness | 10% | 4 (Reloader mutates pod templates — verify) | 4 | 4 | 3 | 3 |
| Security posture | 10% | 4 (needs scoped Vault policies) | 4 | 3 (write access to Vault) | 3 | 4 |
| Integration fit (Vault/ESO/Keycloak/observability) | 5% | 5 | 3 | 3 | 3 | 3 |
| Exit path | 5% | 5 | 3 | 3 | 2 | 3 |
| **Weighted score** | **100%** | **~4.7** | **~3.7** | **~3.2** | **~3.0** | **~3.3** |

Hard constraints/notes:

- **Reloader** (chart `2.2.21`, app `v1.4.25`; workflow builds `linux/amd64`,
  `linux/arm`, `linux/arm64`; Apache-2.0): watches Secrets/ConfigMaps and rolls
  annotated Deployments/StatefulSets/DaemonSets. It is not a rotation tool and only
  reacts to Kubernetes Secret changes. Default strategy mutates pod templates; for
  GitOps/Flux verify `--reload-strategy=annotations` and periodic Flux reconciliation
  (or test in dev) before enabling on many workloads. Use opt-in
  (`reloader.stakater.com/auto` / `search` + `match`), never `--auto-reload-all`.
- **VSO** (`v1.6.2`, Oct 2026; ARM64 added in `v1.1.0`; official HashiCorp): supports
  `VaultStaticSecret`, `VaultDynamicSecret` lease renewal, and built-in
  `rolloutRestartTargets`. It still does not schedule rotation of static KV values;
  replacing 56 ESO objects and adding a second operator is a large migration with no
  benefit for existing static secrets. Best considered later as the dynamic-secret
  delivery plane (and only then as a replacement for ESO, not side-by-side).
- **ESO PushSecret + Password generator** (present in ESO 3.0.0): useful building
  block for cluster-only or Vault-only secrets, but it has no notion of Keycloak,
  Kafka, Elasticsearch or RustFS and no rollout trigger. It would also require
  write-capable Vault credentials (current ESO policy is read-only) and a single
  writer per path (today `terraform/vault` owns the paths). Not a general solution.
- **Secrets Store CSI Driver** (`v1.6.2`; Vault provider) + Vault: mounts secrets as
  tmpfs files; auto-rotation (`--enable-secret-rotation`) is explicitly **alpha**,
  still requires apps to re-read files, needs Reloader for env consumers, and adds a
  privileged DaemonSet; cannot target operator CRDs (KafkaUser, CNPG, MongoDB,
  Valkey, KeycloakRealmImport). Reject for this cluster.
- **Vault Agent Injector**: already installed and useful for the Prometheus Vault
  token; per-pod sidecar memory and template maintenance make it a poor fit for all
  56 ESO consumers; it does not integrate with CRDs or GitOps-managed Kubernetes
  Secrets. Keep it for the existing token-use case (and future apps that read Vault
  directly), do not standardize on it.
- **Vault Enterprise automated rotation**: licensing/cost disqualifying for this
  homelab; KV static secrets remain static anyway.
- **Other OSS operators** found in desk search (`vals-operator`,
  `dynamic-secret-operator`, `internal-secrets-operator`, `k8s-secret-rotation-operator`,
  Bank-Vaults, different SaaS operators): small/young projects, target-specific or
  not Vault/Kubernetes-ecosystem-proven; none covers the heterogeneous credential
  targets in this cluster. `OpenBao` is a credible MPL-2.0 Vault fork/exit path and
  ESO already has an OpenBao provider, but it does not itself solve static rotation.
- **Dynamic secrets**:
  - Vault database secrets engine supports PostgreSQL, MongoDB and Elasticsearch
    (Elasticsearch via `hashicorp/vault-plugin-database-elasticsearch`; verify
    compatibility with ES 9.6 and maintenance before adopting).
  - No official Vault dynamic engine for Kafka (Strimzi SCRAM), Keycloak clients,
    RustFS S3 IAM keys or Vault root/unseal keys.
  - CNPG 1.31 (live operator) has `DatabaseRole.spec.password.mode: generate` with
    `duration`/`renewBefore` and manual `cnpg.io/rotatePassword`; this is a native
    rotation path for PostgreSQL and should be evaluated for a future migration.
- **cert-manager** is already the correct rotation mechanism for TLS certificates
  (auto-renewal); it is not part of KV rotation. The internal CA (`root-secret`) and
  CA trust distribution still need a separate procedure.

## 3. Recommended architecture

1. **Keep Vault KV v2 as the source of truth for static credentials that Vault
   already owns**, and keep **ESO** as the single Vault→Kubernetes sync plane.
   Each secret path must have exactly one writer:
   - Terraform/rotation job owns Vault-generated paths;
   - Ansible owns externally-sourced keys loaded into Vault;
   - never let ESO PushSecret and `terraform/vault` write the same path.
2. **Add Stakater Reloader, opt-in only**, for Deployments/DaemonSets that consume
   Secrets via environment variables or `envFrom` (e-commerce services, Loki, Tempo,
   Fluentd/Fluent Bit, Grafana, Kafbat UI, Kiali, external-dns, Velero, OTel collector).
   Use explicit annotations; exclude stateful/operator-managed pods (Kafka, ES,
   Keycloak, CNPG, MongoDB, Valkey) from generic auto-restarts. Verify in dev whether
   `--reload-strategy=annotations` avoids Flux drift before enabling; the default
   env-var strategy mutates pod templates.
3. **Use operator-native mechanisms for CRDs, not Reloader**:
   - CNPG: add `cnpg.io/reload: "true"` label to ESO target templates for
     `users-db-secret`, `orders-db-secret`, `keycloak-db-secret` (inline managed roles
     otherwise only notice at reconciliation); apply new password before restarting
     consumers. Consider `DatabaseRole` `mode: secret`/`generate` later.
   - Strimzi: update the password Secret and wait for the User Operator to reconcile
     SCRAM credentials before restarting clients; there is no dual-password support
     for SCRAM, so plan a maintenance window or migrate to OAuth (Keycloak) later.
   - MongoDB Community: update the same Secret; operator regenerates SCRAM credentials
     (official docs); then restart apps via Reloader.
   - Valkey: v0.10.0 supports multiple password keys / ACL reload; currently only one
     key (`CART_SERVICE_VALKEY_PASSWORD`) is wired. To get overlap, add old+new keys
     and update `spec.acl.users[].password.secret.keys`, then restart `cart-service`.
   - Keycloak: `Keycloak` operator watches DB secret and rolls Keycloak; e-commerce
     realm import is creation-only — move e-commerce clients/users to a Terraform/API
     rotation path before claiming OIDC rotation there.
   - ECK: snapshot `secureSettings` rotation currently changes the keystore and ECK
     restarts ES pods; optionally use ECK 3.5+/ES 9.5+ file-based settings delivery
     to avoid restarts. Native-realm user rotation goes through `terraform/elastic`
     `password_wo_version` bumps. Do not enable the dormant file-realm component
     without deciding ownership.
4. **Rotation orchestration (don't force one controller)**:
   - Use **dynamic/native rotation where the target supports it**: CNPG
     `DatabaseRole` generated passwords, Valkey grace-period keys, ECK/secure-settings
     file reload, cert-manager TLS; evaluate Vault database engine for PostgreSQL/
     MongoDB/Elasticsearch only after measuring app restart/lease impact.
   - For static credentials, implement a **staged rotation workflow per credential
     family** (runbook automation, e.g. an Ansible/Make target or an in-cluster
     CronJob with a dedicated Vault Kubernetes-auth role):
     1. generate/stage new credential and update the external issuer/service
        (Keycloak client/user, Kafka SCRAM user, ES user, RustFS user, DB role) —
        preserve old credential if the target supports overlap, otherwise maintenance
        window;
     2. update Vault KV (through the declared owner — Terraform state/taint or a
        dedicated rotator, not an unmanaged `vault kv put`);
     3. force ESO sync (`force-sync` annotation or short `refreshInterval`) and wait
        for all relevant namespaces/consumers;
     4. restart/reload consumers (Reloader or operator-native) and verify;
     5. revoke/retire the old credential and update docs/runbooks.
   - Use ESO `PushSecret` + `Password` generator only for **cluster-only secrets**
     where both writer and consumer are ESO/Kubernetes (for example a future
     e-commerce `AUTH_SECRET` after removing `terraform/vault` ownership); it is not
     a substitute for external-service rotation.
5. **Security hardening prerequisites**:
   - Split broad `readonly` Vault policies into per-namespace/per-service paths and
     give any rotation writer its own write-scoped role; do not broaden ESO to write.
   - Add Vault audit logging (verify current config) and document root/unseal key
     custody; fix `VAULT-005` (`rekey`, not `rotate`) and Keycloak admin procedure.
   - Make `terraform/vault` values owners explicit; stop Terraform from overwriting
     rotated values (`cas`/state handling) or move rotating paths out of its ownership.
   - Rotate/retire old credentials in backups/snapshots as part of incident response
     (Velero/Longhorn/RustFS snapshots may contain old Kubernetes Secrets/Vault data).

## 4. Per-service applicability

Legend: **ESO** = Vault→Kubernetes Secret; **Reloader** = opt-in rollout trigger;
**operator** = CRD/operator reconciliation.

### Platform services

| Service / component | Secret(s) and Vault path (names only) | Current consumption | Rotation / reload path and caveats |
| --- | --- | --- | --- |
| External Secrets Operator | Vault K8s auth (`external-secrets` role); no static Vault token in prod | K8s auth with projected SA token; role token TTL 1h/24h | No app secret to rotate; rotate role/policy via `VAULT-002`. Scope `readonly` policy; ESO re-auths automatically. `force-sync` annotation after Vault update. |
| Vault Agent Injector / Prometheus | `prometheus` role; `vault.hashicorp.com/agent-inject-token` | Sidecar renders `/vault/secrets/token`; Prometheus reads it | Token auto-renewed by Vault Agent (no pod restart). Keep; if adding workloads, create per-workload Vault roles and account for sidecar footprint/failurePolicy. |
| tofu-controller (`tf-runner`) | Vault K8s auth role `tf-runner`; Terraform state | K8s auth projected token | Role/token auto-renew; policy is broad (`readonly` + `create-child-token`). Rotating Terraform-managed credentials requires a Terraform plan (see Elastic/Keycloak below), not just Vault. |
| cert-manager | `certmanager/ionos` (IONOS API); `root-secret` internal CA; TLS Certificates | ESO for `ionos-secret`; cert-manager issues/renews certs | TLS certs auto-renew; IONOS secret can be rotated at IONOS then update Vault/Ansible + ESO; verify webhook picks new secret (restart if cached). Internal CA `root-secret` trust rotation is manual and not covered by ESO. |
| external-dns | `bind9/ddns` TSIG | ESO → env `EXTERNAL_DNS_RFC2136_TSIG_SECRET` | Update BIND key + Ansible task + Vault; ESO sync; restart Deployment via Reloader. No overlap; DNS updates may fail during cutover. |
| Cilium / Hubble | `hubble/oauth2` OIDC client | Envoy Gateway SecurityPolicy references `hubble-oauth2-externalsecret` | Keycloak client is Terraform-managed; update Vault + reconcile `config-keycloak` + ESO; Envoy Gateway reads SecurityPolicy Secret (verify secret watch/reconcile); no Cilium pod restart. Cilium internal certs are separate. |
| Istio / Envoy Gateway / core networking | No Vault KV credentials (mesh TLS, Gateway TLS `pi-cluster-tls` via cert-manager) | cert-manager/istio internal | TLS auto-renewal; CA/mesh cert rotation is separate from Vault. |
| kube-prometheus-stack (Prometheus/Alertmanager) | `alertmanager/telegram`; `alertmanager/oauth2`, `prometheus/oauth2`; Vault token via Agent | AlertmanagerConfig reads Telegram Secret; Envoy SecurityPolicy reads OAuth2 Secrets; Prometheus token via sidecar | Telegram: rotate via BotFather → `~/.secrets/telegram.ini` → `make load-external-services-keys` → force ESO → Alertmanager reload (see OBS-002). OAuth2: Terraform Keycloak + Vault + ESO + Envoy reconcile. Vault token: agent-renewed. |
| Grafana | `grafana/admin`, `elastic/grafana`, `grafana/oauth2` | Env `GF_SECURITY_ADMIN_*`, OIDC env; `GrafanaDatasource` `valuesFrom` secret refs | Grafana operator does **not** roll the Deployment on referenced Secret change (known operator issue); add Reloader to restart Grafana Deployment for admin/OIDC env. `GrafanaDatasource` controller watches secret refs and updates the datasource; verify. Admin password semantics: test reset via Grafana API/restart. |
| Loki | `s3/loki` | Env `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` on write/backend/read | Rotate RustFS IAM user first (Terraform + `update_secret`/write-only) and Vault; ESO sync; restart write/backend/read via Reloader. No dual S3 key — maintenance window. |
| Tempo | `s3/tempo`; `kafka/tempo`; KafkaUser `tempo` | Env S3 + Kafka `existingSecret` via chart; KafkaUser in `kafka` ns | Rotate RustFS IAM and Vault; rotate KafkaUser Secret/Vault; force both ESOs; restart Tempo components via Reloader/rollout. Kafka SCRAM has no overlap; coordinate with Strimzi. |
| OpenTelemetry Collector | `elastic/otel` (ES exporter) | Env `ELASTIC_USER`/`ELASTIC_PASSWORD` | Rotate ES native user via Vault + `terraform/elastic` version bump; ESO; restart collector via Reloader. |
| Fluentd / Fluent Bit | `fluent/shared-key`, `elastic/fluentd` | Env in Fluentd Deployment; env in Fluent Bit DaemonSet (`forwarding`/`aggregator`) | Shared key must change on both sides together: update Vault, force both ESOs, restart Fluentd + Fluent Bit (rolling DaemonSet). ES password same as ES user rotation; Fluentd buffers tolerate brief ES auth errors. |
| Elasticsearch / Kibana (ECK) | `elastic/*` native users via Terraform; `s3/elastic` snapshot secure settings; ECK `efk-es-elastic-user`; dormant file-realm ESOs | Terraform `elasticstack` users; ECK `secureSettings`; file-realm component not wired | Native users: update Vault + bump `password_wo_version` in `terraform/elastic/resources/users/*.json` + reconcile `config-elastic`; then ESO + restart consumers. Snapshot S3: update RustFS user + Vault/ESO; ECK restarts ES to load keystore (or enable file-based secure settings for ES 9.5+/ECK 3.5+ to avoid restart); re-verify repository. `efk-es-elastic-user` is ECK-generated, not Vault — decide whether to adopt/retire. Dormant file realm: wire explicitly only if needed; ES file realm polls file changes. |
| Kafka / Strimzi | `kafka/admin`, `kafka/schema-registry`, `kafka/tempo`, `kafka/kafbat-ui`, e-commerce `kafka/*`; KafkaUser CRs | ESO → Secrets → `KafkaUser.spec.authentication.password.valueFrom.secretKeyRef`; apps read own namespace copies | Strimzi User Operator watches Secrets and updates SCRAM credentials; clients do not get dual passwords, so update/restart clients in a maintenance window. Rotate `kafka/admin` similarly (no app pod; KafkaUser). Schema Registry/Tempo/Kafbat clients have their own ordering below. |
| Schema Registry | `kafka/schema-registry` (SCRAM); `schema-registry/basic-auth` (REST Basic) | JAAS env; projected password file `/etc/auth/passwords`; readiness probe uses `probe` env | SCRAM: Vault → ESO, Strimzi user update, restart deployment so JAAS env refreshes. Basic auth: one Vault password feeds `kafbat`, `probe`, `client`; update Vault/ESO then **restart pod** — Jetty JAAS realm caches file (see KAFKA-003). No overlap; plan restart. |
| Kafbat UI | `kafka/kafbat-ui`, `kafbat-ui/oauth2`, `schema-registry/basic-auth` | Helm `envs.secretMappings` env | Update Keycloak client via Terraform + Vault/ESO; KafkaUser SCRAM; schema-registry Basic; restart Deployment via Reloader. Keycloak/SCRAM/SR credentials all coupled; maintenance window. |
| Keycloak | `keycloak/admin` (bootstrap + TF provider), `keycloak/database/keycloak-db`, platform OAuth2 secrets, e-commerce realm secrets | `Keycloak` CR `bootstrapAdmin`/`db`; Terraform provider; `KeycloakRealmImport` placeholders; ESO | DB: CNPG secret + `cnpg.io/reload` label + Keycloak operator watch/roll. Admin: **bootstrap secret alone does not change existing Keycloak admin** — rotate in Keycloak Admin API first, then update Vault/owner; fix runbook. Platform OIDC clients: Terraform `config-keycloak` updates Keycloak; Vault/ESO → consumers; restart/reconcile relying apps. E-commerce clients/users: `KeycloakRealmImport` is create-only — move to Terraform/API before automating; otherwise manual Admin API rotation and app restart. |
| Databases — CloudNativePG | `e-commerce/databases/postgresql/*`, `keycloak/database/keycloak-db`, `s3/barman` (CNPG Barman plugin) | CNPG `managed.roles` `passwordSecret`; Barman `ObjectStore` secret | Add `cnpg.io/reload: "true"` to ESO target templates; update Vault/ESO; CNPG updates role password; then restart apps. CNPG 1.31 `DatabaseRole` `mode: generate` is a candidate for native scheduled rotation (requires distribution to app namespaces). Barman S3 secret: rotate RustFS user + Vault/ESO; restart/reconcile Barman sidecar? verify backups. |
| Databases — MongoDB Community | `e-commerce/databases/mongodb/{products,reviews,notifications,prometheus}` | `MongoDBCommunity.spec.users[].passwordSecretRef`; app `MONGODB_URI` templates; exporter secret | Update same Secret (Vault→ESO); operator regenerates SCRAM credentials per docs; then restart product/reviews/notification apps via Reloader and exporter. URI includes password; coordinate to avoid auth window. |
| Databases — Valkey | `e-commerce/databases/valkey/cart-service` key `CART_SERVICE_VALKEY_PASSWORD` | `ValkeyCluster.spec.acl.users[].password.secret`; `cart-service` env | v0.10 operator supports multiple password keys/grace rotation; current manifest has one key. To get zero-gap rotation: introduce old/new keys in Vault/ESO and CR keys, update Secret, let operator ACL LOAD, restart cart-service, then remove old key. Without overlap: update Secret, ACL reload, restart app; brief auth errors. |
| Longhorn | `s3/longhorn`; `longhorn/oauth2` | BackupTarget credential Secret; Envoy SecurityPolicy OIDC Secret | Rotate RustFS user + Vault/ESO; Longhorn reads credential Secret by name; verify whether manager picks up changed secret (otherwise reconcile/restart Longhorn manager) and test a backup. OIDC: Terraform Keycloak + Vault/ESO + Envoy. |
| Velero | `s3/velero` | Helm `credentials.existingSecret: velero-secret` (AWS credentials file) | Rotate RustFS user + Vault/ESO; restart Velero Deployment via Reloader; verify BackupStorageLocation; backups fail until restarted. |
| Kiali | `kiali/oauth2` | Mounted `kiali` Secret file `/kiali-secret/oidc-secret` | Kiali reads the file at startup; operator does not automatically roll for secret change. Update Terraform Keycloak + Vault/ESO; restart Kiali pod/Reloader. |
| Flux / flux-operator | GitHub PAT (only if `git_private_repo=true`; Vault `flux/github-pat`), no Vault KV otherwise | Ansible creates `flux-system` Secret from Vault at bootstrap | PAT rotation: rotate at GitHub, update `~/.secrets/github-pat.ini` + Vault, re-apply/update `flux-system` Secret, reconcile source. Not currently ESO-managed; record as manual runbook. Repo is public in this setup, so PAT path may be unused. |
| System components (coredns, kube-vip, metrics-server, descheduler, system-upgrade, CSI snapshotter) | No Vault KV secrets | Native / cert-manager | No action for secret rotation; infrastructure certs auto-managed separately. |
| e-commerce app services (7 Deployments) | OAuth client secrets, DB passwords, Mongo URIs, Valkey password, Kafka passwords, `AUTH_SECRET`, Keycloak web client secret | env/envFrom from ESO Secrets | Restart via Reloader after ESO sync; coordinate upstream credential rotation (Keycloak/CNPG/Mongo/Valkey/Kafka) first. `product-service` seed Job is one-shot; not a live consumer. E-commerce Keycloak client secrets/users are a rotation gap until moved off create-only `KeycloakRealmImport`. |
| e-commerce config (Kafka users, Keycloak realm, databases, monitoring) | `kafka/*`, `e-commerce/keycloak/*`, `e-commerce/databases/*`, `s3/barman`, Mongo monitor secrets | CRs/ExternalSecrets; see rows above | Follow each target procedure. Ensure both namespaces (e.g. `kafka` KafkaUser secret and `e-commerce` app secret) are force-synced from the same Vault path before testing. |
| TLS consumers (Kafka external listener, Envoy Gateway, Fluentd) | cert-manager `Certificate` Secrets (`kafka-tls`, `pi-cluster-tls`, `fluentd-tls`) | Mounted by Strimzi/Envoy/Fluentd | cert-manager auto-renews; verify Strimzi/Envoy reload on cert Secret change (Strimzi/Envoy watch/reconcile; test in dev). CA mount/trust distribution still manual. |

### External services

| Service | Secret(s) | Rotation / procedure caveats |
| --- | --- | --- |
| Vault server (`node1`) | root token, unseal key(s), TLS cert, Raft storage | Highest-risk static credentials: `/etc/vault/unseal.json` holds single unseal key + root token; controller copies root token to `~/.secrets/vault.env`. Correct unseal-key rotation is `vault operator rekey` (fix `VAULT-005`); root token rotation requires creating a new root/orphan token and revoking old + updating controller files/Terraform/Ansible; back up and verify. Add/verify audit device; scope policies. |
| RustFS | root `s3/rustfsadmin`; IAM users `s3/{restic,longhorn,velero,loki,tempo,barman,elastic}`; TLS cert | Root creds are injected by Ansible at deploy time (`deploy_rustfs.yml`); rotate in coordination with Vault + restart RustFS. IAM users: `terraform/minio` reads Vault; set `update_secret`/write-only version and test `tofu apply`; consumers (`s3/*`) need ESO sync + restarts. No dual-key support: maintenance window; verify backups/Longhorn after. |
| Host `restic` backups (`configure-os-backup`) | `s3/restic` | Ansible fetches from Vault at play time; rotate RustFS IAM user + Vault, then rerun `make configure-os-backup` on all nodes; ensure running timers use new env. |
| Bind9 authoritative DNS | `bind9/ddns` TSIG | Key generated/stored on `node1`; Ansible's `load_ddns_key_into_vault` only reads existing key. Rotation requires generating a new TSIG key in BIND, updating both BIND and Vault, and restarting/reconciling external-dns; currently manual and not covered by ESO. |
| IONOS DNS API / certbot | `certmanager/ionos`; `~/.secrets/ionos-credentials.ini` | Rotate at IONOS, update controller file, update Vault via `make load-external-services-keys`; ESO syncs `ionos-secret`; cert-manager webhook/RustFS certbot must use new credentials. Verify webhook cache/restart. |
| Telegram alerting | `alertmanager/telegram`; `~/.secrets/telegram.ini` | Rotate at @BotFather, update file + Vault stage 5, force ESO sync, reload Alertmanager; follow OBS-002. |
| GitHub PAT (if private repo) | `flux/github-pat`; `~/.secrets/github-pat.ini` | Rotate at GitHub, update file + Vault, update `flux-system` source Secret (not ESO-managed), reconcile source. |
| k3s cluster token | `cluster/k3s` (`token`) | Fetched by Ansible `k3s_install.yml`; rotating requires changing token file on all nodes and restarting k3s; separate from app rotation, document before touching. |
| Ingress HTTP basic auth | `ingress/admin`, `ingress/basic-auth` | Appears legacy/unreferenced in current Kubernetes manifests; verify before investing in rotation; remove or document. |

## 5. Phased implementation plan (once approved)

1. **Documentation and ownership baseline**
   - Fix `VAULT-005` (rekey vs rotate), `KEYCLOAK-004` (admin password via Admin API),
     `KEYCLOAK-005` (actual OAuth2 paths), and add runbooks for S3/IAM, ES native
     users, Kafka SCRAM, Mongo/Valkey/Schema Registry, Vault root/unseal, RustFS root.
   - Add a rotation-ownership table (path → writer → consumers → reload mechanism →
     overlap strategy).
2. **Delivery safety (no prod mutation without approval)**
   - Define opt-in Reloader annotations per workload and verify Flux + Reloader drift
     behavior in dev (`--reload-strategy=annotations` vs env-vars).
   - Add `cnpg.io/reload: "true"` to CNPG ESO target templates (dev first).
   - Add `force-sync` / refresh-interval convention for rotation cutovers.
3. **Rotation pilots in dev**
   - One cluster-only secret with ESO `PushSecret` + Password generator (after
     removing Terraform ownership of that path).
   - One S3 IAM user rotation through `terraform/minio` with `update_secret` /
     write-only secret version.
   - One Elasticsearch user rotation using `password_wo_version`.
   - One CNPG role rotation with `cnpg.io/reload` (and evaluate `DatabaseRole`
     `mode: generate` if the app can consume the generated Secret).
4. **Automation**
   - Only after the pilots, choose the scheduler: ESO/CNPG native where possible;
     otherwise a GitOps-managed CronJob or Ansible/Make rotation target with a
     dedicated least-privilege Vault role. Schedule by credential family, not one
     global “rotate everything” job.
5. **Security hardening**
   - Scope Vault policies/roles per service/namespace; add audit device verification;
     reduce root-token reliance; backup/restore drill after rotation changes.
   - Review dormant/unused secrets and components (`ingress/*`, Elastic file realm).

## 6. Dev PoC results (2026-12-24)

Environment: k3d dev cluster (`k3s v1.37.2+k3s1` on amd64), `VAULT=1`, dev
profiles `cert-manager`, `ingress`, `cnpg`; ESO `3.0.0` installed from the dev
manifest; Stakater Reloader chart `2.2.21` / app `v1.4.25` installed in a
throwaway `reloader` namespace with `--reload-strategy=annotations`,
`--auto-reload-all=false`, scoped to `spike-secrets`. Vault is the dev dev-mode
container (`2.2.3`). Everything below was in `spike-secrets` and was torn down
with `make -C dev dev-down`.

### Test 1 — ESO `PushSecret` + `Password` generator (Vault KV rotation)

- Objects: `Password` generator `spike-password`, `PushSecret` `spike-auto-rotate`
  (`refreshInterval: 30s`, Vault path `secret/spike/auto`, property `password`),
  `ExternalSecret` `spike-auto` (`refreshInterval: 30s`) and a consumer Deployment
  reading `spike-auto/password` as an env var.
- Result: `PushSecret` reached `Synced`; `ExternalSecret` reached `SecretSynced`;
  Vault metadata `current_version` advanced at ~30s intervals (observed 3 → 4 → 5
  with corresponding `updated_time` changes). This confirms ESO 3.0 can generate
  and write a rotating value to Vault KV.
- Race observed: the consumer pod was created before the first push and entered
  `CreateContainerConfigError` (`secret "spike-auto" not found`), while the
  `ExternalSecret` briefly reported `could not get secret data from provider`.
  It recovered after the first push. A rotation workflow must create/populate the
  secret before starting consumers (or tolerate/retry the initial sync).
- Caveat confirmed: PushSecret rotated only Vault; it did not update any
  external service (Keycloak, Kafka, Elasticsearch, RustFS, database). This is a
  cluster-only building block, not a general rotator.

### Test 2 — Reloader change propagation and GitOps drift simulation

- Reloader watched `spike-secrets`; the Deployment had
  `reloader.stakater.com/auto: "true"` and consumed the Secret via env.
- Result: after each ESO sync, Reloader logged
  `Changes detected in 'spike-auto' ... updated 'spike-consumer'` and the
  Deployment generation/pods rolled (events `Reloaded`). With
  `--reload-strategy=annotations`, the pod template received
  `reloader.stakater.com/last-reloaded-from` (hash/timestamp JSON) while the
  container env list was unchanged.
- Simulated Flux-style server-side apply (`kubectl apply --server-side
  --field-manager=kustomize-controller --force-conflicts`) did **not** remove the
  Reloader annotation. Actual Flux reconciliation was not exercised because the
  dev Flux instance tracks `master`; run the branch-validation workflow before
  enabling Reloader on production manifests.
- Resource footprint was not measured; run `kubectl top` in a follow-up if needed.

### Test 3 — CloudNativePG `DatabaseRole` generated password rotation

- Created a throwaway `Cluster` `spike-pg` (CNPG `1.31.0`, local-path) and a
  `DatabaseRole` `spike-role` with `password.mode: generate`, `duration: 2m`,
  `renewBefore: 1m`.
- Result: operator created `Secret/spike-role-password`; `status.applied=true`;
  manual `kubectl annotate databaserole spike-role cnpg.io/rotatePassword=true`
  produced `PasswordRotated` and moved `issuedAt` from `11:04:58` to `11:05:49`
  (expiration `11:07:49`); the timed rotation then moved `issuedAt` to
  `11:06:49` (`appliedExpiration` updated) without manual action.
- Caveat: the generated Secret lives in the CNPG namespace; distributing it to
  application namespaces (or pushing it to Vault) still needs a design decision.
  No application connection was made to the rotated role in this PoC.

### Test 4 — CNPG `DatabaseRole` migration with external Secrets (`mode: secret`)

- Environment: dev k3d, CNPG `1.31.0`, ESO `3.0.0`, Vault dev; throwaway namespace.
- ESO target Secret used `type: kubernetes.io/basic-auth`, label
  `cnpg.io/reload: "true"`, and explicit `username`/`password` from Vault;
  `ExternalSecret` reached `Ready=True`.
- An inline `Cluster.spec.managed.roles` role `spike_role` reconciled and
  authenticated with a test Job (`spike_role|1`).
- Adding a `DatabaseRole` while the inline role still existed produced
  `applied=false` with message
  `database role is already managed by the CNPG cluster`, as expected.
- Removing the inline `managed.roles` entry made the `DatabaseRole` take over:
  `applied=true`, `observedGeneration=1`, and the auth Job still succeeded.
- Rotating the Vault value externally and forcing ESO sync changed the
  `PasswordSecretChange` condition (`3637` → `4888`) with `applied=true`; the
  auth Job succeeded with the new Secret (`spike_role|1`).
- One test detail: connecting to the default `postgres` database failed with
  `permission denied for database "postgres"` (`CONNECT` privilege); creating a
  `Database` owned by `spike_role` fixed the test. This was not a password failure.
- The production migration used existing target Secrets that remain `Opaque`
  (Kubernetes Secret `type` is immutable); CNPG successfully read their
  `username`/`password` keys, and after the two-step rollout all three prod
  `DatabaseRole` objects reached `applied=true`.

#### Options for managing rotation secrets in CNPG

1. **External ownership with `password.mode: secret` — current option.**
   - Vault/ESO remains the password owner and rotator; CNPG reads the Secret in
     the `databases` namespace. `cnpg.io/reload: "true"` applies changes promptly.
   - App namespaces keep their own ESO-synced Secrets, so no cross-namespace
     Secret distribution is needed.
   - Does not give CNPG auto-rotation; app pods still need restart/reload after
     rotation. Fits the existing Vault/ESO architecture.
2. **CNPG ownership with `password.mode: generate` — future option.**
   - CNPG generates and rotates the password with `duration`/`renewBefore` (or
     manual `cnpg.io/rotatePassword`), and owns the generated
     `<databaseRole-name>-password` Secret in the CNPG namespace.
   - Native rotation, but the generated Secret must be distributed to
     application namespaces (or pushed to Vault); PostgreSQL has a single
     password per role, so rotation invalidates the old password immediately.
   - Requires monitoring `status.password` expiration and a distribution design.

### Teardown

`make -C dev dev-down` stopped RustFS/Vault and deleted the k3d cluster; kubectl
context was restored to `picluster-prod`; no production resources were changed
and no spike objects remain.

## 7. Open questions / decisions needed

- Which system is the owner of each credential family after rotation: Vault/Terraform,
  the external service's operator, or a future rotation job? (This is the main
  blocker to automation.)
- Is zero-downtime rotation required for credentials with no dual-credential support
  (Kafka SCRAM, S3 IAM secrets, Schema Registry Basic auth, Keycloak realm import)?
  If yes, we need either target-side overlap (Valkey keys, new user/client) or a
  planned maintenance window; for Kafka, evaluate Strimzi OAuth (Keycloak).
- Should PostgreSQL move to CNPG generated `DatabaseRole` passwords (authoritative in
  CNPG) or stay Vault-owned with ESO? Same question for MongoDB/Elasticsearch dynamic
  credentials (Vault database engine).
- Do we want to keep `terraform/vault` generating all static passwords? If yes, it
  becomes the rotation writer and needs `time_rotating`/state-safe rotation semantics;
  if no, paths must be removed from its ownership before ESO/rotation jobs write them.
- The dev PoC validated ESO PushSecret/generator, Reloader `annotations` propagation
  and CNPG `DatabaseRole` rotation. Still to validate before production: actual Flux
  server-side apply for Reloader annotations, and one external-service rotation
  (RustFS IAM, Elasticsearch user or Keycloak client).

## 8. References

- Issue #445 body (candidate list); no comments.
- `kubernetes/platform/external-secrets/`, `kubernetes/platform/external-secrets/config/`
- `kubernetes/platform/vault/app/base/values.yaml`,
  `kubernetes/platform/kube-prometheus-stack/app/components/vault-agent/values.yaml`
- `terraform/vault/main.tf`, `terraform/vault/resources/`
- `terraform/elastic/users.tf`, `resources/users/*.json`, `snapshot.tf`
- `terraform/keycloak/clients.tf`, `users.tf`, `main.tf`
- `terraform/minio/main.tf`, `provider.tf`
- `runbooks/components/vault.md`, `keycloak.md`, `data-services.md`,
  `elastic-logging.md`, `observability.md`, `s3-storage.md`
- External docs inspected: ESO PushSecret/Rotate Secrets (v3 docs), VSO v1.6.2
  release/docs, Stakater Reloader v1.4.25/chart 2.2.21, Secrets Store CSI Driver
  v1.6.2 auto-rotation docs, CNPG 1.31 declarative role management/External Secrets,
  Valkey operator v0.10.0 docs, Keycloak operator bootstrap/realm-import docs, ECK
  managed credentials/file-based auth docs, Envoy Gateway v1.10 release notes,
  MongoDB Community v0.13.0 users docs, aminueza/minio provider docs.
