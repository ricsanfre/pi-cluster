# ADR 0014: Secrets Rotation and Hot Reload Strategy

Date: 2026-12-24

## Status

Proposed

## Amendments

- **2026-12-24:** Dev PoC completed on k3d (prod untouched, cluster torn down
  afterwards). ESO `PushSecret` + `Password` generator rotated Vault KV on a 30s
  interval (metadata version increments) and `ExternalSecret` propagated it;
  Reloader `2.2.21` (app `v1.4.25`) with `--reload-strategy=annotations` rolled an
  annotated consumer (pod-template annotation, env unchanged); a simulated
  server-side apply did not remove the annotation (actual Flux reconciliation still
  to validate); CNPG 1.31 `DatabaseRole` `password.mode: generate` rotated via
  annotation (`PasswordRotated`) and on its timed schedule (`issuedAt` advanced).
  Initial consumer start raced the first PushSecret write (`CreateContainerConfigError`
  then recovery), so consumers must be ordered after the first sync. Details in
  `design/secrets-rotation-spike.md` §6.

## Context

### Problem

Vault KV v2 (`secret/`) is the source of truth for cluster credentials, and
External Secrets Operator (ESO) 3.0.0 synchronizes 56 `ExternalSecret` objects
into Kubernetes Secrets (all `SecretSynced=True` at review time). This pipeline
propagates values, but it does not rotate them or restart consumers:

- Vault OSS KV v2 has no scheduled rotation; its values are static and
  versioned. HashiCorp's automated credential rotation is a Vault Enterprise
  feature, and KV remains externally written.
- ESO updates the destination Kubernetes Secret every `refreshInterval`
  (mostly `1h`), but applications consuming it through environment variables
  keep the old value until the pod is replaced.
- Consumers are heterogeneous: Deployments, DaemonSets, operator CRDs
  (Strimzi `KafkaUser`, CloudNativePG managed roles, MongoDB Community,
  Valkey Operator, Keycloak, ECK), projected files, and external services
  outside Kubernetes (RustFS, Bind9, IONOS, Telegram, host backups).
- Several credentials have their own owner outside Vault: `terraform/vault`
  generates most KV values (`cas = 1`, `delete_all_versions = true`), Ansible
  stage 5 loads external keys, `terraform/keycloak` and `terraform/elastic`
  run as in-cluster Terraform CRs, and `terraform/minio` is run by Ansible.
  An ad-hoc Vault write can fight Terraform ownership and state.
- Known gaps found during the review are recorded in
  [`design/secrets-rotation-spike.md`](../secrets-rotation-spike.md):
  `KeycloakRealmImport` is create-only, `keycloak/admin` is a bootstrap
  credential, Elasticsearch uses write-only `password_wo_version`, RustFS
  users lack `update_secret`, CNPG inline roles need `cnpg.io/reload`, Kafka
  SCRAM has no dual-password overlap, Schema Registry caches its password
  file, and the Elasticsearch file-realm component is not wired into prod.

### Requirements

- Keep Vault as the source of truth for existing static credentials; do not
  add a second secret store.
- Preserve GitOps/Flux ownership of cluster state; no live `kubectl edit`.
- Support both static credentials and future dynamic credentials without
  replacing the existing 56 ESO objects unnecessarily.
- Make change propagation deterministic and observable; avoid cluster-wide
  automatic restarts of stateful operators.
- Respect hybrid ARM64/AMD64, 8–16 GB nodes, and the existing
  Prometheus/Loki/Tempo observability stack.
- Have a rollback/revert path for every layer.

### Constraints checked

- Vault runs outside the cluster on `node1`; the in-cluster Vault chart
  `0.35.0` deploys only `vault-agent-injector` (`1.8.0`), used by Prometheus.
- ESO `3.0.0` is live; Vault Secrets Operator (VSO), Secrets Store CSI driver
  and Stakater Reloader are not installed.
- ESO and `tf-runner` currently share a broad `readonly` Vault policy over
  `secret/*`; `tf-runner` also has `create-child-token`. No write-scoped
  rotation role exists.
- Vault root token and a single unseal key are stored together in
  `/etc/vault/unseal.json` on `node1`; the controller stores the root token
  in `~/.secrets/vault.env`.

## Decision

Adopt a **layered, per-credential-family strategy**:

1. **Keep ESO as the Vault-to-Kubernetes synchronization plane.**
   Continue using `ExternalSecret`/`ClusterSecretStore`, with one declared
   writer per Vault path. Use `force-sync` annotations for cutovers and tune
   `refreshInterval` only where needed; do not treat ESO as a rotator.
2. **Add Stakater Reloader, opt-in only, for environment-variable consumers.**
   Annotate selected Deployments/DaemonSets (not operator-managed StatefulSets)
   to roll when their referenced Kubernetes Secrets change. Use explicit
   `auto`/`search` annotations, disable `--auto-reload-all`, and use
   `--reload-strategy=annotations` (verify Flux drift stability in the dev PoC).
   The default env-var strategy mutates pod templates and may conflict with
   Flux server-side apply.
3. **Use operator-native reconciliation for CRD consumers.**
   - CNPG: add `cnpg.io/reload: "true"` to ESO target templates for managed
     role secrets; evaluate `DatabaseRole` `mode: secret`/`generate` for future
     native rotation.
   - Strimzi: update the password Secret and wait for the User Operator to
     reconcile SCRAM credentials before restarting clients; plan a maintenance
     window because SCRAM has no dual-password overlap.
   - MongoDB Community: update the referenced Secret; the operator regenerates
     SCRAM credentials.
   - Valkey: use multiple password keys / ACL reload for overlap where the
     current manifest permits; otherwise a short restart window.
   - Keycloak: rotate DB password through the operator watch path; rotate the
     existing admin through the Keycloak Admin API, not by changing the
     bootstrap Secret alone. Treat `KeycloakRealmImport` as create-only until
     e-commerce clients/users move to a Terraform/API-managed path.
   - ECK: rotate native-realm users through `terraform/elastic` with
     `password_wo_version` increments; consider ECK 3.5+/ES 9.5+ file-based
     secure settings to avoid ES restarts.
4. **Implement rotation as staged workflows per credential family, not one
   global controller.** Each workflow: stage/update the external system
   (preserving old credential where the target supports overlap, otherwise a
   maintenance window) → update Vault through the declared writer → force ESO
   sync → reload/restart consumers → verify → revoke the old credential.
   Use Vault dynamic secrets / CNPG generated passwords where practical; keep
   ESO `PushSecret` + `Password` generator only for cluster-only secrets and
   only after the Terraform ownership conflict is removed.
5. **Keep TLS rotation on cert-manager** and keep Vault Agent Injector for the
   existing Prometheus token-renewal path. Do not expand Agent Injector or
   introduce CSI/VSO as a general replacement.

### Out of scope

- Migrating all static credentials to dynamic secrets (evaluate CNPG
  `DatabaseRole` generated passwords and Vault database engine for
  PostgreSQL/MongoDB/Elasticsearch after the delivery layer is proven).
- Replacing Vault with OpenBao; it remains a future licensing/exit-path
  option, not a rotation feature.
- Automated rotation for credentials without a safe target-side update path
  until a maintenance/overlap procedure is agreed (see spike note).

## Options Considered

### Option 1: Layered ESO + Reloader + operator-native + staged rotation (selected)

- **Pros:**
  - Reuses the live ESO 3.0.0 deployment and all existing ExternalSecrets.
  - Reloader is small, Apache-2.0, builds linux/amd64, linux/arm, linux/arm64,
    and is opt-in per workload.
  - Correctly handles CRD consumers through their own operators instead of
    forcing pod restarts.
  - Keeps Vault as source of truth and leaves room for dynamic secrets.
- **Cons:**
  - Requires explicit procedures and ownership cleanup before automation.
  - Reloader mutates pod templates; Flux drift behavior must be verified.
  - Some static credentials have no overlap and need maintenance windows.
  - Rotation orchestration is more than one controller; runbook automation
    must be maintained.

### Option 2: Replace ESO with Vault Secrets Operator (VSO 1.6.2)

- **Pros:** official HashiCorp operator; supports static/dynamic secrets,
  lease renewal, `rolloutRestartTargets`, ARM64 since v1.1.0.
- **Cons:** migration of 56 ESO objects; second operator footprint/CRDs;
  static KV rotation is still unresolved; no benefit for existing static
  secrets; would duplicate or replace established GitOps wiring.

### Option 3: Secrets Store CSI Driver + Vault provider

- **Pros:** tmpfs file mounts without Kubernetes Secrets; supports file-based
  secret delivery.
- **Cons:** auto-rotation is alpha (`--enable-secret-rotation`); applications
  must re-read files; env consumers still need Reloader; privileged DaemonSet;
  cannot drive CRDs (KafkaUser, CNPG, MongoDB, Valkey, KeycloakRealmImport).

### Option 4: Vault Agent Injector for all workloads

- **Pros:** already installed for Prometheus; sidecar renews tokens and renders
  templates.
- **Cons:** per-pod sidecar footprint on 8 GB nodes; template maintenance;
  no CRD support; not a GitOps Secret pipeline for 56 consumers; injector
  boot race (`failurePolicy: Ignore`) is an operational hazard.

### Option 5: ESO PushSecret + Password generator as the rotation controller

- **Pros:** native ESO 3.0 CRDs; can generate and write values to Vault on a
  refresh interval; no new controller.
- **Cons:** writes only to Vault; no update of Keycloak/Elasticsearch/Kafka/
  RustFS/CNPG; no rollout; requires write-capable Vault credentials; conflicts
  with `terraform/vault` ownership today. Suitable only as a building block
  for cluster-only secrets.

### Option 6: Vault Enterprise automated credential rotation

- **Pros:** centralized rotation policies and scheduled credential rotation.
- **Cons:** Enterprise license/cost not acceptable for this homelab; KV static
  values still need an external writer.

### Option 7: Other OSS rotation operators (vals-operator, dynamic-secret-operator, etc.)

- **Pros:** some support dynamic credentials or rotation schedules.
- **Cons:** small/young projects, limited target coverage, not proven in this
  cluster's Vault/Flux/operator stack; adopting a new operator adds more risk
  than the per-family workflow for the same outcome.

## Consequences

### Positive

- No migration of existing ExternalSecrets; the delivery path remains ESO.
- Stateless/env workloads can pick up rotated values automatically after an
  opt-in Reloader annotation.
- CRD consumers use their native reconciliation and avoid unsafe generic
  restarts.
- Rotation ownership becomes explicit; gaps in Terraform/operator behavior
  are documented and testable before automation.
- Dynamic/native rotation can be added incrementally without re-architecting
  the sync layer.

### Negative

- Reloader annotations are a small, explicit addition to each workload; some
  workloads will still require manual rollouts.
- Several credential families require maintenance windows until overlap is
  implemented (Kafka SCRAM, S3 IAM, Schema Registry Basic auth, e-commerce
  Keycloak realm import).
- A rotation job/runbook automation must be built and maintained per family;
  ESO alone cannot complete rotation.
- Reloader can mutate pod templates; Flux server-side apply behavior must be
  validated and, if necessary, Reloader disabled for affected workloads.

### Neutral

- Vault Agent Injector remains for Prometheus only.
- cert-manager remains the TLS rotation mechanism; internal CA trust rotation
  is still a separate procedure.
- Vault policy scoping, audit logging and root/unseal rotation are tracked as
  security prerequisites rather than part of this ADR's delivery change.

## Residual risks

- **GitOps drift:** Reloader modifies pod templates; Flux may revert them on
  the next reconcile. The dev PoC confirmed `--reload-strategy=annotations`
  produces only a pod-template annotation and survives a simulated server-side
  apply, but real Flux reconciliation must still be tested in a branch
  validation before enabling it broadly; if it is unstable, scope Reloader to
  workloads whose Flux reconciliation does not overwrite annotations or use an
  operator-native alternative.
- **Ordering races:** ESO sync, external-system reconciliation and pod restart
  are asynchronous. Credentials without overlap can fail briefly during a
  rotation; maintenance windows or target-side overlap are required.
- **Privilege escalation:** ESO's current `readonly` policy covers all
  `secret/*`; any rotation writer needs a separate least-privilege role.
- **Terraform/state drift:** `terraform/vault` still owns generated paths;
  rotation automation must not write paths Terraform manages unless ownership
  is migrated.
- **Secret copies:** rotated values may persist in backups/snapshots; incident
  response must revoke old credentials and consider backup exposure.

## Implementation phases

1. Documentation/ownership baseline (fix `VAULT-005`, `KEYCLOAK-004`,
   `KEYCLOAK-005`; add rotation ownership table and missing runbooks).
2. Delivery safety: dev PoC of ESO + Reloader with annotations; opt-in
   annotations; CNPG reload labels; force-sync convention.
3. Rotation pilots in dev: ESO PushSecret + Password generator for a
   cluster-only secret; one external target rotation (RustFS/Elastic/CNPG).
4. Scheduler/automation decision based on PoC results; policy scoping and
   audit hardening.

## References

- [`design/secrets-rotation-spike.md`](../secrets-rotation-spike.md) — full
  analysis, candidate scores and per-service matrix.
- Issue #445 — original candidate list (no comments at review time).
- [`kubernetes/platform/external-secrets/`](../../kubernetes/platform/external-secrets/)
- [`kubernetes/platform/vault/`](../../kubernetes/platform/vault/)
- [`terraform/vault/main.tf`](../../terraform/vault/main.tf)
- [`terraform/elastic/users.tf`](../../terraform/elastic/users.tf)
- [`terraform/keycloak/clients.tf`](../../terraform/keycloak/clients.tf)
- [`terraform/minio/main.tf`](../../terraform/minio/main.tf)
- [`runbooks/components/vault.md`](../../runbooks/components/vault.md),
  [`keycloak.md`](../../runbooks/components/keycloak.md),
  [`data-services.md`](../../runbooks/components/data-services.md)
- External documentation: ESO 3.0 PushSecret/rotation, VSO v1.6.2, Stakater
  Reloader v1.4.25/chart 2.2.21, Secrets Store CSI Driver v1.6.2, CloudNativePG
  1.31 declarative role management, Valkey Operator v0.10.0, Keycloak Operator
  26.8.4, ECK managed credentials, Envoy Gateway v1.10.
