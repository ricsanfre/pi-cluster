# Schema Registry 8.x + Kafbat UI Migration Plan

Status: **Implemented** (2026-12-13)
Date: 2026-12-13
Supersedes: the repository-root draft `schema-registry-8-kafbat-ui-migration.md` (untracked, not to be committed)
Scope: `kubernetes/platform/kafka/{schema-registry,kafdrop,kafbat-ui}`, `terraform/{keycloak,vault}`,
Flux wiring in `kubernetes/clusters/`, docs and runbooks.

Two independent changes are bundled because they share a maintenance window and the same
Schema Registry credential path:

1. **A** — upgrade `confluentinc/cp-schema-registry` **7.9.11 → 8.4.1**.
2. **B** — replace **Kafdrop 4.3.1** (unmaintained upstream) with **Kafbat UI** (chart `kafka-ui`
   1.6.6 / app `v1.5.1`), application-level Keycloak OIDC + Kafbat RBAC.

---

## 1. Current state (verified in the live cluster and the repo)

| Item | Observed value | Evidence |
| --- | --- | --- |
| Schema Registry image | `docker.io/confluentinc/cp-schema-registry:7.9.11` (not 7.9.2) | `kubectl -n kafka get deploy schema-registry -o jsonpath='{.spec.template.spec.containers[0].image}'` |
| Kafka | Strimzi operator chart `1.3.1`, Kafka `4.3.0`, `strimzi.io/kraft: enabled`, 3 dual-role brokers | `kubectl -n kafka get kafka cluster -o jsonpath=…`, pods |
| SR → Kafka | `SASL_PLAINTEXT://cluster-kafka-bootstrap:9092`, SCRAM-SHA-512, topic `confluent-schemas` | `components/kafka-security/*` |
| SR REST security | BASIC auth (Jetty JAAS `PropertyFileLoginModule`) in **prod only**; dev overlay has no security and no route | `overlays/prod/kustomization.yaml`, `components/rest-api-security/` |
| SR exposure | `HTTPRoute schema-registry.${CLUSTER_DOMAIN}` → `schema-registry:8081`, **no** Envoy `SecurityPolicy` | `components/route/httproute.yaml` |
| Kafdrop | `obsidiandynamics/kafdrop:4.3.1`, SCRAM user with read-only ACLs, SR basic-auth user `kafdrop`, **Envoy Gateway `SecurityPolicy` OIDC** on `kafdrop.${CLUSTER_DOMAIN}` | `kubernetes/platform/kafka/kafdrop/**` |
| Keycloak Terraform | realm + clients + **client** roles + groups + users + scopes. **No realm-role support** | `terraform/keycloak/*.tf` |
| Vault Terraform | secrets declared as JSON; `kafdrop/oauth2`, `kafka/kafdrop` exist | `terraform/vault/resources/secrets/` |
| Flux wiring | 4 Kustomizations in `kubernetes/clusters/prod/infra/kafka-app.yaml`; dev equivalent in `kubernetes/clusters/dev/profiles/messaging.yaml`; **no** `platform/kafka/kustomization.yaml` | |
| SR consumers | e-commerce apps do **not** use Schema Registry; only test clients + the UI | `kubernetes/apps/**` (no SR config) |
| Test clients | `confluent-kafka[avro,schemaregistry]` 2.11.1, SR user `client` | `test/kafka/clients/` |
| Open automation | Renovate PR **#2125** (cp-schema-registry v8), deferred in `operational-status/prod/cluster-status.md` for "Kafka 4.3.0 compatibility untested" | |

`${CLUSTER_DOMAIN}` = `homelab.ricsanfre.com` (prod) / `picluster.local.test` (dev).
`kafka.${CLUSTER_DOMAIN}` is unused today (only `kafka-bootstrap.` and `kafka-broker-N.` exist).

---

## 2. Corrections to the initial analysis

The draft is directionally right but has five errors and three gaps that would break the rollout.

| Draft statement | Reality | Consequence |
| --- | --- | --- |
| Upgrade from `7.9.2`, Kafka `4.1.1` | Running `7.9.11`, Kafka `4.3.0` | Cosmetic, but the Kafka broker version must be part of the compatibility check |
| "CP 8.0 removes `master.eligibility`" | `master.eligibility` is **already absent from the 7.9 config reference**; `leader.eligibility` is documented in 7.9 and 8.x | It is a stale setting, not an 8.0 break. Replace, don't "migrate" |
| Jetty 12 enforces strict SNI on **all** HTTPS connections | True for HTTPS listeners (Jetty 9 → 12); our SR listener is **plain HTTP** and TLS terminates at Envoy | No action needed; keep the `confluent.http.server.sni.host.check.enabled=false` escape hatch documented |
| Client upgrades forced (`guid`/`ts`/`deleted` fields) | Those fields are returned **only** when the request sends `Confluent-Accept-Unknown-Properties: true`; official clients send it | No forced client upgrade. Verify with the existing `confluent-kafka` 2.11.1 tests |
| `rbac` actions `VIEW`, `MESSAGES_READ` and resource `applicationconfig` | Actions are case-insensitive **but** the names are `view`, `messages_read`, `all`, …; resources also include `audit`; `acl` has only `view`/`edit` | Draft RBAC would silently deny actions |
| — (**missed**) JAAS login-module class | CP 8.x moved it: `org.eclipse.jetty.jaas.spi.PropertyFileLoginModule` → **`org.eclipse.jetty.security.jaas.spi.PropertyFileLoginModule`** (verified against the 7.9 vs 8.x docs) | Without the rename, BASIC auth fails, the readiness probe (`probe` user) fails, and the rollout stalls |
| — (**missed**) SR basic-auth user | The password file has `kafdrop`, `probe`, `client`, `user`, `developer` — **no `kafbat`**; the Vault `username` key (`sruser`) is not in the file at all | Kafbat cannot authenticate to SR until a user is added |
| — (**missed**) Kafdrop auth model | Kafdrop is protected by an Envoy `SecurityPolicy`; Kafbat needs the OIDC token itself for RBAC | The new route must **not** reuse gateway OIDC |
| — (**missed**) chart pinning & TF support | `version: ">=1.0.0"` violates repo policy; the Keycloak module has no flat-claim client-role mapper | Must pin `1.6.6` and extend `clients.tf` |

Verified externally for this plan:

- `cp-schema-registry:8.4.1` is multi-arch (`8.4.1.arm64`, `8.4.1.amd64` tags).
- Kafbat chart `kafka-ui` 1.6.6 → appVersion `v1.5.1`; `ghcr.io/kafbat/kafka-ui:v1.5.1` is
  `linux/amd64` + `linux/arm64`.
- Chart service port **80** → container **8080** (the draft's `backendRefs port: 80` is correct).
- Kafbat OAuth2 redirect path is `/login/oauth2/code/<provider>` (provider = `keycloak`).

---

## 3. Confirmed decisions (2026-12-13)

| # | Decision | Chosen | Consequence |
| --- | --- | --- | --- |
| D1 | Kafbat hostname | **`kafka.${CLUSTER_DOMAIN}`** | New HTTPRoute + Keycloak redirect URI `https://kafka.${CLUSTER_DOMAIN}/*`; `kafdrop.${CLUSTER_DOMAIN}` keeps working until Phase 4, then its DNS record disappears |
| D2 | Kafka ACLs for the shared UI user | **Admin-capable** (cluster Describe/Alter, topic `*` read/write/create/delete/alter, group `*` read/describe/delete) | Topic administration from the UI works; all UI users share this credential, so Kafbat RBAC is the only gate |
| D3 | Keycloak role model | **Client roles on `kafbat-ui`** (`kafka-admin`, `kafka-viewer`) | No realm-role support needed. Reuses `client_roles.tf`, `groups.tf` and a flat-claim **client-role** mapper; `groups/admin.json` gets `"kafbat-ui": ["kafka-admin"]` |

D2 note: Kafdrop today is read-only. "Viewer" in Kafbat is a **UI** restriction, not a Kafka-level one.
That is accepted: the UI credential is shared and the cluster is a homelab. Narrow the ACL set later by
dropping `Create`/`Delete`/`Alter` from the `kafka-admin` role if that changes.

D3 note: Kafbat's `roles-field` reads a **flat** claim. Keycloak's default client-role claim is nested
(`resource_access.kafbat-ui.roles`), so a mapper with `claim_name: roles` is required. The provider's
`client_id_for_role_mappings` argument (the Keycloak **clientId** string, `kafbat-ui`) keeps the claim
scoped to this client. Verify the claim in the ID token before asserting RBAC; if the argument behaves
unexpectedly, drop it — Grafana's roles are `admin`/`editor`/`viewer` and cannot collide with
`kafka-admin`/`kafka-viewer`.

---

## 4. Target state

```
                    ┌──────────────────────────────┐
 kafka.${DOMAIN} ──►│ Envoy public-gateway (TLS)   │──► HTTPRoute kafbat-ui ──► Service :80 ──► Kafbat :8080
                    └──────────────────────────────┘                                 │
                                                                                     │ OIDC (app-level)
                                                        Keycloak iam.${DOMAIN} ◄─────┘
                                                                                     │ SCRAM + ACL
                                                        Kafka cluster-kafka-bootstrap:9092
                                                                                     │ BASIC auth
                                                        schema-registry:8081 ◄───────┘

 schema-registry.${DOMAIN} ──► Envoy ──► Service :8081   (unchanged, no gateway auth)
```

- Kafdrop resources are pruned; the `kafdrop.` DNS record disappears with the HTTPRoute.
- No Kafka broker changes, no SR data migration: schemas live in the `confluent-schemas` topic.

---

## 5. Phase 0 — Pre-flight (read-only, no changes)

Run from the repository root, context `picluster-prod`.

```bash
# 1. Confirm KRaft + broker version
kubectl --context picluster-prod -n kafka get kafka cluster \
  -o jsonpath='{.spec.kafka.version}{" metadataVersion="}{.spec.kafka.metadataVersion}{"\n"}'
kubectl --context picluster-prod -n kafka get kafka cluster \
  -o jsonpath='{.metadata.annotations.strimzi\.io/kraft}{"\n"}'

# 2. Confirm SR wiring and image
kubectl --context picluster-prod -n kafka get deploy schema-registry \
  -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
kubectl --context picluster-prod -n kafka get kafkausers,kafkatopics

# 3. Snapshot the SR API before the upgrade (compare afterwards)
scripts/k8s-secret.py run picluster-prod kafka schema-registry-auth-secret \
  password=SR_PASS --output=redacted -- \
  sh -c 'curl -sk -u "kafdrop:$SR_PASS" https://schema-registry.homelab.ricsanfre.com/subjects \
         | tee /tmp/sr-subjects-before.json; echo; \
         curl -sk -u "kafdrop:$SR_PASS" https://schema-registry.homelab.ricsanfre.com/config'

# 4. Render checks (must pass before touching anything)
timeout 60 kubectl kustomize kubernetes/platform/kafka/schema-registry/overlays/prod >/dev/null && echo OK
timeout 60 kubectl kustomize kubernetes/platform/kafka/schema-registry/overlays/dev  >/dev/null && echo OK
./dev/render.sh
```

Gates:

- [ ] CP 8.4 release notes confirm Kafka 4.x broker compatibility (Strimzi 4.3.0 = Kafka 4.3.0).
      The dev cluster runs the same Strimzi version, so this is also exercised in Phase 3.
- [ ] `curl` exists in `cp-schema-registry:8.4.1` (UBI9 minimal). The readiness probe depends on it.
      Check the pod after the first rollout; safe failure mode is a stalled rollout (old pod keeps
      serving, `maxUnavailable` rounds to 0 and `maxSurge` to 1 for a 1-replica Deployment).
- [ ] Confirm `confluent-schemas` topic has 3 replicas and is `Ready` (rollback safety).
- [ ] Renovate #2125: the manual bump supersedes it; leave it for Renovate to close or close it by hand.

## 6. Phase 1 (PR-A) — Vault prerequisite, no runtime change

Goal: make `kafbat-ui/oauth2` and `kafka/kafbat-ui` exist in Vault **before** the Keycloak module
starts reading them (`terraform/keycloak` reads client secrets with `data "vault_kv_secret_v2"` and is
applied automatically by the tofu-controller with `approvePlan: auto`).

Files:

| File | Change |
| --- | --- |
| `terraform/vault/resources/secrets/kafbat-ui.json` | new: `oauth2` → `client-id: kafbat-ui`, `secret_name: client-secret` (same shape as `grafana.json`) |
| `terraform/vault/resources/secrets/kafka.json` | add `kafbat-ui` entry: `secret_name: password`, `username: kafbat-ui`, `service: kafka_kafbat_ui` |

Steps:

1. Merge PR-A (no cluster effect; `terraform/vault` is not Flux-managed).
2. **Approval required:** run `make configure-vault` (it runs `tofu apply` for `terraform/vault` via
   the Ansible runner). The agent must not run it.
3. Verify the TF runner can read the new path by running the keycloak plan path later (Phase 3); no
   need to print any secret.

Rollback: revert the JSON and run `make configure-vault` again (deletes the Vault path).

## 7. Phase 2 (PR-B) — Schema Registry 7.9.11 → 8.4.1

Files:

| File | Change |
| --- | --- |
| `kubernetes/platform/kafka/schema-registry/base/deployment.yaml` | `image: docker.io/confluentinc/cp-schema-registry:8.4.1`; replace `SCHEMA_REGISTRY_MASTER_ELIGIBILITY` with `SCHEMA_REGISTRY_LEADER_ELIGIBILITY: "true"` |
| `kubernetes/platform/kafka/schema-registry/components/rest-api-security/registry-jaas.conf` | `org.eclipse.jetty.jaas.spi.PropertyFileLoginModule` → `org.eclipse.jetty.security.jaas.spi.PropertyFileLoginModule` |
| `kubernetes/platform/kafka/schema-registry/components/rest-api-security/external-secret.yaml` | add `kafbat: {{ .password }}, user, developer` to the generated `passwords` file (keep `kafdrop` until Phase 4) |
| `docs/_docs/kafka.md` | version reference, `leader.eligibility`, JAAS class, note on Jetty 12 / SNI scope |

Deliberately unchanged: `SCHEMA_REGISTRY_SCHEMA_COMPATIBILITY_LEVEL`, listeners (still plain HTTP),
`kafkastore.*`, resources (watch for OOMKill; the JVM defaults to a RAM-percentage heap, 768Mi limit
may be tight for 8.x — raise to 1Gi only if observed).

Procedure:

1. PR-B → validate on a feature branch (AGENTS FluxCD workflow: set
   `flux-operator/instance/overlays/prod/values.yaml` `instance.sync.ref`, patch the in-cluster
   GitRepository, reconcile). Branch validation **is** the prod rollout — schedule the window.
2. Watch the rollout: `kubectl -n kafka rollout status deploy/schema-registry --timeout=10m`.
   The new pod must become Ready (readiness probe authenticates as `probe` through the password file,
   so it validates the JAAS class rename).
3. Compare the API snapshot: `/subjects`, `/config`, `/schemas/ids/<id>` must be identical.
4. Re-run the Avro test producer/consumer (`test/kafka/clients`, user `client`) to prove registration
   and lookup still work end to end.
5. Confirm Kafdrop still lists subjects (it is the rollback witness until Phase 4).
6. Revert `instance.sync.ref` to `refs/heads/master`, patch the GitRepository back, reconcile, merge.

Rollback: revert the PR (or point `instance.sync.ref` back to `master`). The image tag and JAAS class
revert together; the SR topic format is unchanged, so downgrading is expected to work. Confluent does
not formally support downgrade — if the 8.x pod wrote anything unexpected, restore the topic from the
Velero/Longhorn backup instead of guessing.

Risk notes:

- Single replica → the SR REST API is unavailable for ~30–60 s during the pod replace. Producers and
  consumers with cached schema IDs keep working; new registrations fail.
- If the rollout stalls (probe/curl/JAAS), the old pod keeps serving. Do not `kubectl delete` it.
- If the pod crash-loops on the read-only root filesystem (8.x writes somewhere new), the minimal
  change is `readOnlyRootFilesystem: false` for this container — do it in Git, not live.

## 8. Phase 3 (PR-C) — Kafbat UI next to Kafdrop

### 8.1 Keycloak + Vault (Terraform)

| File | Change |
| --- | --- |
| `terraform/keycloak/resources/clients/kafbat-ui.json` | new client: `vault_secret_ref: kafbat-ui/oauth2`, redirect `https://kafka.${CLUSTER_DOMAIN}/*`, standard flow, **no** implicit flow, **no** direct grants; add a `client_role_mappers` block (see below) |
| `terraform/keycloak/resources/client_roles/kafbat-ui.json` | new: client roles `kafka-admin`, `kafka-viewer` (picked up by `client_roles.tf`) |
| `terraform/keycloak/clients.tf` | add `keycloak_openid_user_client_role_protocol_mapper` for_each over `client_role_mappers`, attached with `client_id = keycloak_openid_client.clients[key].id` |
| `terraform/keycloak/resources/groups/admin.json` | add `"kafbat-ui": ["kafka-admin"]` to `client_roles` (`groups.tf` needs no change) |

```json
"client_role_mappers": {
  "flat-roles": {
    "name": "flat client roles",
    "claim_name": "roles",
    "client_id_for_role_mappings": "kafbat-ui",
    "multivalued": true,
    "add_to_id_token": true,
    "add_to_access_token": true,
    "add_to_userinfo": true
  }
}
```

The mapper is attached to the client (not a client scope) so the claim stays scoped to `kafbat-ui`.
`kafka-viewer` ships unassigned; assigning it is a Keycloak group membership operation documented in
`docs/_docs/kafka.md`.

### 8.2 Kafbat UI manifests

Layout follows the `kafka` tree (which has no `app/` level): `kubernetes/platform/kafka/kafbat-ui/`.

```
kafbat-ui/
├── base/
│   ├── helm.yaml             # HelmRepository (https://kafbat.github.io/helm-charts) + HelmRelease
│   ├── values.yaml           # chart values: image pin, resources, securityContext, cluster (plain)
│   ├── kustomization.yaml    # configMapGenerator kafbat-ui-helm-values
│   └── kustomizeconfig.yaml  # nameReference for spec/valuesFrom/name
├── components/
│   ├── kafka-access/         # ExternalSecret (SCRAM + sasl.jaas.config) + KafkaUser
│   ├── oidc/                 # ExternalSecret (kafbat-ui/oauth2 client-secret)
│   ├── schema-registry/      # ExternalSecret (username kafbat + Vault password)
│   └── route/                # HTTPRoute kafka.${CLUSTER_DOMAIN} -> kafbat-ui:80
└── overlays/
    ├── dev/                  # base only: auth disabled, no SASL, no route
    └── prod/                 # base + all four components + overlay-values.yaml + helm-patch
```

`base/helm.yaml` (abridged):

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: HelmRepository
metadata:
  name: kafbat
spec:
  url: https://kafbat.github.io/helm-charts
  interval: 1h
---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: kafbat-ui
spec:
  interval: 30m
  chart:
    spec:
      chart: kafka-ui
      version: 1.6.6            # pinned
      sourceRef: {kind: HelmRepository, name: kafbat}
  releaseName: kafbat-ui
  targetNamespace: kafka
  install: {remediation: {retries: 3}}
  upgrade: {cleanupOnFail: true, remediation: {strategy: rollback, retries: 3}}
  valuesFrom:
    - kind: ConfigMap
      name: kafbat-ui-helm-values
      valuesKey: base-values.yaml
```

`base/values.yaml` (abridged) — dev-safe defaults:

```yaml
replicaCount: 1
image:
  registry: ghcr.io
  repository: kafbat/kafka-ui
  tag: "v1.5.1"            # pinned, matches chart 1.6.6 appVersion
resources:
  requests: {cpu: 100m, memory: 256Mi}
  limits: {memory: 768Mi}
podSecurityContext: {fsGroup: 2000}
securityContext:
  allowPrivilegeEscalation: false
  capabilities: {drop: [ALL]}
  readOnlyRootFilesystem: false   # chart default; harden later only if verified
  runAsNonRoot: true
  runAsUser: 1000
  runAsGroup: 2000
  seccompProfile: {type: RuntimeDefault}
service: {type: ClusterIP, port: 80}
env:
  - {name: DYNAMIC_CONFIG_ENABLED, value: "false"}
yamlApplicationConfig:
  auth: {type: disabled}
  kafka:
    clusters:
      - name: pi-cluster
        bootstrapServers: cluster-kafka-bootstrap:9092
        schemaRegistry: http://schema-registry:8081
  management:
    health: {ldap: {enabled: false}}
```

`overlays/prod/values.yaml` (abridged) — Helm merges maps but **replaces lists**, so repeat the
cluster entry:

```yaml
yamlApplicationConfig:
  auth:
    type: OAUTH2
    oauth2:
      client:
        keycloak:
          clientId: kafbat-ui
          scope: openid profile email
          issuer-uri: https://iam.${CLUSTER_DOMAIN}/realms/picluster
          user-name-attribute: preferred_username
          client-name: Keycloak
          provider: keycloak
          custom-params: {type: oauth, roles-field: roles}
  rbac:
    roles:
      - name: kafka-admin
        clusters: [pi-cluster]
        subjects: [{provider: oauth, type: role, value: kafka-admin}]
        permissions:
          - {resource: applicationconfig, actions: [all]}
          - {resource: clusterconfig, actions: [all]}
          - {resource: topic, value: ".*", actions: [all]}
          - {resource: consumer, value: ".*", actions: [all]}
          - {resource: schema, value: ".*", actions: [all]}
          - {resource: acl, actions: [all]}
      - name: kafka-viewer
        clusters: [pi-cluster]
        subjects: [{provider: oauth, type: role, value: kafka-viewer}]
        permissions:
          - {resource: clusterconfig, actions: [view]}
          - {resource: topic, value: ".*", actions: [view, messages_read]}
          - {resource: consumer, value: ".*", actions: [view]}
          - {resource: schema, value: ".*", actions: [view]}
  kafka:
    clusters:
      - name: pi-cluster
        bootstrapServers: cluster-kafka-bootstrap:9092
        schemaRegistry: http://schema-registry:8081
        properties:
          security.protocol: SASL_PLAINTEXT
          sasl.mechanism: SCRAM-SHA-512
envs:
  secretMappings:
    KAFKA_CLUSTERS_0_PROPERTIES_SASL_JAAS_CONFIG:
      {name: kafbat-ui-kafka, keyName: sasl.jaas.config}
    KAFKA_CLUSTERS_0_SCHEMAREGISTRYAUTH_USERNAME:
      {name: kafbat-ui-schema-registry, keyName: username}
    KAFKA_CLUSTERS_0_SCHEMAREGISTRYAUTH_PASSWORD:
      {name: kafbat-ui-schema-registry, keyName: password}
    AUTH_OAUTH2_CLIENT_KEYCLOAK_CLIENTSECRET:
      {name: kafbat-ui-oidc, keyName: client-secret}
```

Overlay mechanics (same pattern as `platform/loki`): `overlays/prod/kustomization.yaml` declares
`resources: [../../base]`, the four components, a `configMapGenerator` with
`behavior: merge` for `overlay-values.yaml=values.yaml`, and a `patches` entry applying
`helm-patch.yaml` to the HelmRelease:

```yaml
- op: add
  path: /spec/valuesFrom/-
  value: {kind: ConfigMap, name: kafbat-ui-helm-values, valuesKey: overlay-values.yaml}
```

`${CLUSTER_DOMAIN}` inside the generated ConfigMap is replaced by the Flux Kustomization
`postBuild.substituteFrom: cluster-settings` (precedent: `kube-prometheus-stack` values).

`components/kafka-access/` — one ExternalSecret that yields both the KafkaUser password and the JAAS
string (single source of truth):

```yaml
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata: {name: kafbat-ui-kafka}
spec:
  secretStoreRef: {name: vault-backend, kind: ClusterSecretStore}
  target:
    name: kafbat-ui-kafka
    template:
      engineVersion: v2
      data:
        username: "{{ .username }}"
        password: "{{ .password }}"
        sasl.jaas.config: >-
          org.apache.kafka.common.security.scram.ScramLoginModule required
          username={{ .username | toString }} password={{ .password | toString }};
  data:
    - {secretKey: username, remoteRef: {key: kafka/kafbat-ui, property: username}}
    - {secretKey: password, remoteRef: {key: kafka/kafbat-ui, property: password}}
---
apiVersion: kafka.strimzi.io/v1
kind: KafkaUser
metadata:
  name: kafbat-ui
  labels: {strimzi.io/cluster: cluster}
spec:
  authentication:
    type: scram-sha-512
    password: {valueFrom: {secretKeyRef: {name: kafbat-ui-kafka, key: password}}}
  authorization:
    type: simple
    acls:
      - resource: {type: cluster}
        operations: [Describe, DescribeConfigs, Alter, AlterConfigs]
      - resource: {type: topic, name: "*", patternType: literal}
        operations: [Read, Write, Create, Delete, Describe, DescribeConfigs, Alter, AlterConfigs]
      - resource: {type: group, name: "*", patternType: literal}
        operations: [Read, Describe, Delete]
      - resource: {type: transactionalId, name: "*", patternType: literal}
        operations: [Read, Describe]
```

(`patternType: literal` + name `*` is the Kafka wildcard; same as the current Kafdrop user. Narrow it
if D2 chooses read-only.)

`components/route/` — HTTPRoute only, **no `SecurityPolicy`** (the app owns the OIDC flow so it can
read the `roles` claim):

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata: {name: kafbat-ui}
spec:
  hostnames: ["kafka.${CLUSTER_DOMAIN}"]
  parentRefs:
    - {group: gateway.networking.k8s.io, kind: Gateway, name: public-gateway, namespace: envoy-gateway-system}
  rules:
    - matches: [{path: {type: PathPrefix, value: /}}]
      backendRefs: [{name: kafbat-ui, port: 80}]
```

TLS: the existing wildcard `*.${CLUSTER_DOMAIN}` certificate covers the host; ExternalDNS publishes
the hostname from the HTTPRoute (`gateway-httproute` source is enabled).

### 8.3 Flux wiring

| File | Change |
| --- | --- |
| `kubernetes/clusters/prod/infra/kafka-app.yaml` | append `kafbat-ui-app` (targetNamespace `kafka`, `path: ./kubernetes/platform/kafka/kafbat-ui/overlays/prod`, `dependsOn: kafka-cluster-app, schema-registry-app, external-secrets-config`, `prune: true`, `wait: true`, `postBuild.substituteFrom: cluster-settings`) |
| `kubernetes/clusters/dev/profiles/messaging.yaml` | append `kafbat-ui-app` → `overlays/dev` (dependsOn `kafka-cluster-app`, no ESO dependency) |
| `kubernetes/clusters/dev/profiles/kustomization.yaml` | comment: "Strimzi, schema-registry and kafbat-ui" |
| `dev/render.sh` | add `kubernetes/platform/kafka/kafbat-ui/overlays/dev` |

### 8.4 Validation

Dev (no auth, no SASL, plain HTTP):

```bash
kubectl --context k3d-picluster kustomize kubernetes/platform/kafka/kafbat-ui/overlays/dev >/dev/null
kubectl --context k3d-picluster -n kafka get pods
kubectl --context k3d-picluster -n kafka logs deploy/kafbat-ui --tail=50
```

Prod (branch validation):

1. `kubectl kustomize` the prod overlay; confirm the ConfigMap carries the substituted issuer URL.
2. Reconcile `kafbat-ui-app`; `helmrelease` Ready; pod Ready.
3. `https://kafka.${CLUSTER_DOMAIN}` → redirect to Keycloak → login as `pi-admin` →
   clusters/topics visible, **Schema Registry tab lists the subjects from the Phase 0 snapshot**.
4. Admin capability: create a scratch topic and delete it (only if D2 = admin).
5. Viewer capability: assign `kafka-viewer` to a test user/group, confirm no create/delete buttons and
   that `messages_produce` is denied.
6. Confirm `kafdrop.${CLUSTER_DOMAIN}` still works (both UIs coexist).
7. Check logs for OAuth2 errors (`AUTH_OAUTH2_…` wiring, invalid redirect URI).

Rollback: revert the PR (Flux prunes every kafbat-ui resource) and let the tofu-controller destroy the
Keycloak client/roles. Kafdrop is untouched, so the UI keeps working.

## 9. Phase 4 (PR-D) — Decommission Kafdrop

Only after Kafbat has served ≥1 week of normal use.

| File | Change |
| --- | --- |
| `kubernetes/platform/kafka/kafdrop/**` | delete |
| `kubernetes/clusters/prod/infra/kafka-app.yaml` | remove the `kafdrop-app` document |
| `kubernetes/clusters/dev/profiles/messaging.yaml` | remove the `kafdrop-app` document |
| `dev/render.sh` | remove the kafdrop overlay path |
| `kubernetes/platform/kafka/schema-registry/components/rest-api-security/external-secret.yaml` | remove the `kafdrop` line from the password file (second SR restart) |
| `terraform/vault/resources/secrets/kafdrop.json` | delete (`kafdrop/oauth2`) |
| `terraform/vault/resources/secrets/kafka.json` | remove the `kafdrop` entry |
| `terraform/keycloak/resources/clients/kafdrop.json` | delete (tofu-controller destroys the client) |
| `design/internal-services-terraform-configuration.md` | `clients/kafdrop.json` → `clients/kafbat-ui.json`, document the client-role mapper |

Ordering: merge the Terraform deletions **before** running `make configure-vault` again (the Keycloak
module no longer reads `kafdrop/oauth2`, so the client destroy and the Vault path deletion cannot race).

Verify afterwards:

```bash
kubectl --context picluster-prod -n kafka get httproute,securitypolicy,kafkauser
kubectl --context picluster-prod -n kafka get externalsecret | grep -i kafdrop   # must be empty
kubectl --context picluster-prod -n kafka get pods | grep kafdrop                # must be empty
```

ExternalDNS removes `kafdrop.${CLUSTER_DOMAIN}` when the HTTPRoute is pruned.
Rollback: revert the PR; Kafdrop is redeployed from Git (the Keycloak client must be re-created by the
controller, and the Vault secret re-added + `make configure-vault`).

## 10. Documentation and runbooks (ship with each PR)

| File | Update |
| --- | --- |
| `docs/_docs/kafka.md` | SR image/version, `leader.eligibility`, JAAS class, Jetty 12/SNI scope; replace the "Kafka UI (Kafdrop)" chapter (~L2388–2811) with a Kafbat chapter: chart, values, OIDC + RBAC, SR auth, route, how to assign `kafka-viewer`; update curl examples (`-u kafbat:…`) |
| `docs/_docs/sso.md` | move Kafka UI from the gateway-`SecurityPolicy` list (L37, L1064, L1097) to the app-level OIDC list; note the RBAC/roles claim |
| `docs/_docs/envoy-gateway.md` | drop `kafdrop` from client/callback examples (L448, L483, L539); Kafbat is not a gateway-OIDC app |
| `docs/_docs/dev.md` | messaging profile contents (L129) |
| `runbooks/components/data-services.md` | new `KAFKA-003` "Schema Registry Major Upgrade and Rollback" (preconditions, snapshot, rollout, verify, rollback) |
| `runbooks/README.md` | catalog entry for `KAFKA-003` |
| `operational-status/prod/cluster-status.md` | data-services row; remove #2125 from the deferral list (superseded); note Kafbat and the Kafdrop removal |

## 11. Verification matrix

| Area | Check |
| --- | --- |
| YAML | `make lint-ci` |
| Kustomize | `kubectl kustomize` on every changed overlay; `./dev/render.sh` |
| Terraform | `tofu init -backend=false && tofu validate && tofu fmt -check` for `terraform/keycloak` and `terraform/vault` (inside the runner) |
| Docs | `cd docs && bundle exec jekyll build` |
| Runbook | catalog link resolves to `#runbook-kafka-003` |
| Dev deploy | k3d `messaging` profile: pod Ready, UI loads, cluster/topics visible |
| Prod SR | `/subjects`, `/config`, `/schemas/ids/1` unchanged; Avro producer/consumer pass |
| Prod Kafbat | OIDC login (admin + viewer), SR subjects visible, message deserialization, RBAC denials |
| Cleanup | no `kafdrop` resources, no `kafdrop.` DNS record, no `kafdrop` Vault path |

## 12. Risk register

| ID | Risk | L | I | Mitigation / detection |
| --- | --- | --- | --- | --- |
| R1 | JAAS class rename missed → BASIC auth broken | M | H | Fixed in PR-B; readiness probe uses `probe` credentials, so a broken auth config prevents the pod from becoming Ready (old pod keeps serving) |
| R2 | CP 8.4.1 ↔ Kafka 4.3.0 protocol mismatch | L | H | Validate on the dev cluster (same Strimzi/Kafka version) before prod; check release notes |
| R3 | `curl` absent from UBI9-minimal → probe fails, rollout stalls | L | M | Verify at rollout; fallback `tcpSocket` probe in Git |
| R4 | Read-only root filesystem incompatible with 8.x | L | M | Set `false` for this container in Git if the pod crash-loops |
| R5 | Kafbat OIDC env binding (`AUTH_OAUTH2_CLIENT_KEYCLOAK_CLIENTSECRET`) not picked up | M | M | Verify login; fallback `yamlApplicationConfigSecret` for the client secret |
| R6 | `roles` claim missing / wrong shape → RBAC denies admin | M | M | Inspect the ID token before rollout; mapper configured for ID token + access token + userinfo |
| R7 | Keycloak client created before the Vault secret exists → TF plan errors | M | L | PR-A first + `make configure-vault` before PR-C |
| R8 | SR OOMKill at 768Mi | L | M | Observe; raise to 1Gi in Git |
| R9 | Two UIs share one SR password; `kafdrop` line left behind | L | L | Phase 4 removes it (second SR restart) |
| R10 | `sruser` in `schema-registry-auth-secret` is not a valid BASIC user today | — | L | Out of scope; note as follow-up (either add the user or stop publishing the username key) |

## 13. Approval gates

- **Phase 1**: merge PR-A is safe; `make configure-vault` runs `tofu apply` → explicit approval.
- **Phase 2**: branch validation applies changes to prod (the upgrade itself) → explicit approval and a
  scheduled window; revert `instance.sync.ref` to `master` afterwards.
- **Phase 3**: prod wiring of a new service → explicit approval (the plan itself is not approval).
- **Phase 4**: destructive (resource deletion + TF destroy) → explicit approval.
- The agent never runs `tofu apply`, `kubectl delete`, or the shutdown/reset targets.

## 14. Out of scope / follow-ups

- Schema Registry HA (2 replicas) and a PodDisruptionBudget.
- Migration of the remaining placeholder basic-auth users (`client`, `user`, `developer`) or the
  `sruser` inconsistency.
- Kafbat metrics (`/actuator/prometheus`) + PodMonitor + Grafana dashboard — add after the migration
  once the endpoint is verified.
- Keycloak: assigning `kafka-viewer` to a real group (currently unassigned by design).
- ADR for the UI choice, if the decision needs a permanent record (take the next free number; 0014 is
  referenced by the Tempo deferral in `cluster-status.md`).

## 15. Outcome (2026-12-13)

The migration shipped in eight PRs. The plan's core sequence held; the extra PRs are fixes for issues
found while validating each step.

| PR | Change |
| --- | --- |
| #2144 | Vault prerequisite: `kafbat-ui/oauth2`, `kafka/kafbat-ui` (plus this design note) |
| #2145 | Schema Registry 7.9.11 → 8.4.1, `leader.eligibility`, Jetty 12 JAAS class, `kafbat` REST user |
| #2146 | Readiness probe: bash `/dev/tcp` (CP 8.x images have no `curl`) |
| #2148 | Kafka gateway `PeerAuthentication` PERMISSIVE on 9094 (Istio ambient STRICT blocked external clients) |
| #2149 | Kafbat UI: chart 1.6.6, Keycloak client/roles, ExternalSecrets, HTTPRoute, docs |
| #2150 | Kafbat config: cluster via `KAFKA_CLUSTERS_0_*`, `fullnameOverride: kafbat-ui` |
| #2151 | Kafbat OIDC scopes as a list |
| #2152 | Decommission Kafdrop (manifests, Flux, Keycloak, Vault, SR user, docs) |

Deviations from the plan:

- **D3 chose client roles** (`kafka-admin`, `kafka-viewer` on `kafbat-ui`) instead of realm roles, so the
  Terraform change is one flat-claim mapper in `clients.tf` rather than a realm-role resource type.
- **Phase 2 was merge-then-reconcile**, not branch validation, at the user's direction: no application
  consumes Schema Registry, only the test clients.
- **The external-listener fix (#2148) was not planned.** The Avro test could not reach Kafka because the
  `kafka` namespace's namespace-wide `STRICT` `PeerAuthentication` rejected the plaintext TLS
  passthrough at the gateway proxy. The listener config was already correct.

Operational lessons worth keeping:

- CP 8.x images are UBI9 minimal: no `curl`/`wget`. A bash `/dev/tcp` probe keeps the authenticated
  readiness check.
- Spring Boot **replaces** a list defined in several sources. Mixing `KAFKA_CLUSTERS_0_*` secret
  variables with a YAML `kafka.clusters` entry drops the YAML fields; define the cluster in one place.
- The chart's fullname includes the chart name (`<release>-kafka-ui`); `fullnameOverride` keeps the
  Service name stable for the route.
- Spring Security requires `scope` as a list, not a space-separated string.
- A Schema Registry password-file change needs a pod restart: the projected Secret updates but the JAAS
  realm caches the file, and `kubectl rollout restart` is reverted by Flux. Delete the pod instead.
- In an Istio ambient namespace with a namespace-wide `STRICT` policy, any non-mesh plaintext ingress to
  a pod (here the TCP passthrough gateway) needs a workload-scoped `PERMISSIVE` exception.

Verification evidence: Schema Registry 8.4.1 with a successful Avro producer/consumer round-trip
(`Alice/42/blue`, `Bob/7/green`, `Carol/9/red`) and the same records decoded in Kafbat; `kafdrop` REST
user returns `401`; `kafdrop.${CLUSTER_DOMAIN}` no longer resolves; Vault holds 55 secrets with no
`kafdrop` paths.

Remaining follow-ups are in [section 14](#14-out-of-scope--follow-ups).
