# Vault Runbooks

## VAULT-001 Vault Outage Triage and Unseal Workflow

<a id="runbook-vault-001"></a>
Runbook ID: `VAULT-001`
Owner: Security and Platform
Severity: `SEV-1`

Objective: Restore Vault availability and dependent secret consumers.

Preconditions:

- Access to Vault host(s).
- Unseal keys and root/admin recovery method available.

Procedure:

1. Check Vault service and seal status.

```bash
vault status
systemctl status vault
```

2. If sealed, unseal Vault.

```bash
vault operator unseal <key1>
vault operator unseal <key2>
vault operator unseal <key3>
```

3. Validate auth and secret read path from operator context.

```bash
vault token lookup
vault kv get secret/keycloak/admin
```

4. Reconcile dependent components (for example, external-secrets and tofu-backed config).

```bash
flux reconcile kustomization external-secrets-config -n flux-system --with-source
flux reconcile kustomization keycloak-config -n flux-system --with-source
```

Verify:

- Vault unsealed and responding.
- Secret consumers recover without auth errors.

Rollback:

1. If unseal fails, escalate to recovery key holders and DR process.
2. Keep dependent kustomizations suspended to avoid noisy failure loops until Vault is stable.

## VAULT-002 Vault Token, Policy, and Role Rotation

<a id="runbook-vault-002"></a>
Runbook ID: `VAULT-002`
Owner: Security and Platform
Severity: `Maintenance` or `SEV-2`

Objective: Rotate Vault tokens, policies, and auth roles without breaking dependent workloads.

Preconditions:

- Root/admin capability available for Vault.
- Inventory of consumers for each token/role is documented.

Procedure:

1. Export current policy and role definitions for backup.
2. Create new policy/role versions (or update existing definitions) in Terraform/Git.
3. Generate replacement credentials and distribute to consumers.
4. Reconcile dependent components and monitor auth failures.
5. Revoke old tokens/secret IDs after successful cutover.

Suggested commands:

```bash
vault policy list
vault token lookup
flux reconcile source git flux-system -n flux-system
flux reconcile kustomization keycloak-config -n flux-system --with-source
```

Verify:

- New credentials authenticate successfully.
- No persistent auth errors in dependent controllers/apps.

Rollback:

1. Temporarily restore previous policy/role definitions.
2. Re-enable old credential only if business impact is critical and approved.

## VAULT-003 Vault Backup and Restore

<a id="runbook-vault-003"></a>
Runbook ID: `VAULT-003`
Owner: Security and Platform
Severity: `SEV-1` or `Maintenance`

Objective: Safely back up Vault state and restore in recovery scenarios.

Preconditions:

- Backup destination and encryption controls validated.
- Access to unseal/recovery keys documented.

Procedure:

1. Execute backup according to Vault storage backend guidance.
2. Validate backup artifact integrity and metadata.
3. Perform periodic restore drill in isolated environment.
4. On real recovery, restore backend data and unseal Vault.
5. Validate auth methods, policies, and critical secrets.

Suggested validation checks:

```bash
vault status
vault auth list
vault policy list
vault kv get secret/keycloak/admin
```

Verify:

- Vault returns to operational state.
- Critical secrets and auth paths are functional.
- Dependent systems recover after reconcile.

Rollback:

1. If restore point is invalid, move to previous backup generation.
2. Keep dependent reconciliations suspended until Vault is stable.

## VAULT-004 Vault Auth Backend Troubleshooting (Kubernetes, AppRole)

<a id="runbook-vault-004"></a>
Runbook ID: `VAULT-004`
Owner: Security and Platform
Severity: `SEV-2` or `Maintenance`

Objective: Diagnose and recover Vault authentication failures for Kubernetes and AppRole backends.

Preconditions:
- Access to Vault admin/root token.
- Access to affected cluster and Vault logs.
- Knowledge of expected auth backend configuration (Kubernetes service account, AppRole role/ID).

Procedure:
1. Identify affected auth backend and error symptoms.
   - Review Vault logs for auth errors (`vault server logs`, `kubectl logs deploy/vault`).
   - Check error messages in consumer pods (external-secrets, tofu-controller, etc).
2. Validate backend configuration:
   - For Kubernetes: Check service account token, Vault role mapping, and API address.
     ```bash
     vault read auth/kubernetes/config
     vault read auth/kubernetes/role/<role-name>
     kubectl get serviceaccount -n <ns> <sa>
     kubectl get secret -n <ns> | grep <sa>
     ```
   - For AppRole: Check role, secret ID, and policy mapping.
     ```bash
     vault read auth/approle/role/<role-name>
     vault read auth/approle/role/<role-name>/role-id
     vault read auth/approle/role/<role-name>/secret-id
     ```
3. Test authentication manually:
   - For Kubernetes:
     ```bash
     vault write auth/kubernetes/login role=<role-name> jwt=<service-account-token>
     ```
   - For AppRole:
     ```bash
     vault write auth/approle/login role_id=<role-id> secret_id=<secret-id>
     ```
4. Reconcile backend configuration in Git/Terraform if drift is detected.
5. Restart/reconcile affected consumers after backend fix.

Verify:
- Vault auth backend returns valid token for test login.
- Consumers recover and authenticate successfully.
- No persistent auth errors in Vault logs or consumer pods.

Rollback:
1. Restore previous backend configuration from Git/Terraform.
2. Revert consumer configuration to last known working state.

References:
- `terraform/vault/main.tf` — Kubernetes auth backend/config and service account token
- `terraform/vault/resources/roles/*.json`
- `terraform/vault/resources/policies/*.yaml`

## VAULT-005 Vault Key Rotation and Seal Migration

<a id="runbook-vault-005"></a>
Runbook ID: `VAULT-005`
Owner: Security and Platform
Severity: `SEV-1` or `Maintenance`

Objective: Safely rotate Vault's storage encryption key ring, rotate Shamir unseal keys, or migrate the seal mechanism with minimal disruption.

Preconditions:
- Access to Vault admin/root token and the current unseal keys (`/etc/vault/unseal.json` on `node1`; controller copy in `~/.secrets/vault.env`).
- Vault snapshot taken per `VAULT-003`.
- Maintenance window approved; `/etc/vault/unseal.json` and `vault-unseal.service` reachable on `node1`.
- The current deployment is single-node Vault with Shamir unseal (`ricsanfre.vault` role; `vault-unseal.service` reads `/etc/vault/unseal.json`).

Key distinction:
- `vault operator rotate` rotates the **storage encryption key ring**. It is online and does **not** change unseal keys.
- `vault operator rekey` generates **new Shamir unseal key shares** (and a new root key). It does not rotate the storage encryption key ring.

Procedure:

1. Record current status and confirm no rekey is in progress.

```bash
vault status
vault operator rekey -status
```

2. Rotate the storage encryption key ring (optional, separate from unseal keys).

```bash
vault operator rotate
```

3. Rotate Shamir unseal keys, if required. Do not use `vault operator rotate` for this.

```bash
vault operator rekey -init -key-shares=<shares> -key-threshold=<threshold>
# Record the nonce printed by -init, then complete the rekey with the current key(s):
vault operator rekey -nonce=<nonce> <current-unseal-key>
```

   - For the current single-share setup, provide the one current key from
     `/etc/vault/unseal.json`. Vault prints the new unseal key(s); distribute them
     securely to the key holders.
   - Update `/etc/vault/unseal.json` on `node1`: replace the `.keys` array with the
     new unseal key(s) and preserve the existing `.root_token` value (the file is
     the JSON returned by `/v1/sys/init`; the unseal service reads `.keys[]`). Keep
     the role's ownership/permissions. Do not paste key material into tickets or
     chat.
   - Confirm `systemctl is-enabled vault-unseal` is `enabled`; the oneshot service
     reads the updated file on the next Vault start.

4. If migrating the seal mechanism (for example, Shamir to auto-unseal):
   - This is a future migration, not a configuration file present in this repo
     today. The seal configuration is owned by the `ricsanfre.vault` Ansible role
     and `ansible/deploy_vault.yml`, with variables in `ansible/vars/picluster.yml`.
   - Change the role/template/config in Git, take a snapshot, and follow the
     seal-migration procedure in the Vault documentation for the chosen seal type.
     A seal migration requires a Vault restart and unseal; do not do it in the same
     step as an unseal-key rekey without a verified snapshot.

5. Verify.

```bash
vault status
vault operator rekey -status
```

- `vault status` shows `Sealed: false` and the expected `Seal Type`, `Total Shares`, and `Threshold`.
- No rekey is in progress.
- `/v1/sys/health` returns `200` for the active node.
- If a maintenance restart is part of the window, confirm `vault-unseal.service` unseals Vault and all ExternalSecrets return to `SecretSynced`.
- Confirm dependent consumers have no new auth or seal errors.

Rollback:

1. Encryption key-ring rotation does not change unseal keys; no rollback is required. Keep the snapshot as the recovery point.
2. After a completed rekey, old unseal keys are no longer valid. If lockout occurs, restore the pre-change snapshot (`VAULT-003`) and unseal with the keys that match that snapshot; do not assume the old keys still work.
3. If a seal migration fails, revert the Ansible role/config change, restart Vault, and unseal with the keys valid for the current storage state. Do not edit the seal stanza directly on the host.

References:
- `ansible/deploy_vault.yml`, `ansible/vars/picluster.yml` (`vault_unseal*`, `vault_version`)
- `docs/_docs/vault.md` — initialization, unseal and Vault configuration
- `runbooks/components/vault.md#runbook-vault-003` — backup and restore
- Vault docs: https://developer.hashicorp.com/vault/docs/commands/operator/rekey
- Vault docs: https://developer.hashicorp.com/vault/docs/commands/operator/rotate
- Vault docs: https://developer.hashicorp.com/vault/docs/seal

## VAULT-006 Vault Server Upgrade and Unseal

<a id="runbook-vault-006"></a>
Runbook ID: `VAULT-006`
Owner: Security and Platform
Severity: `Maintenance`

Objective: Upgrade the Vault **server binary** on `node1` (`vault_version`) and bring it back to an
unsealed state without manual key entry.

The `ricsanfre.vault` role supports this directly: it compares `vault -version` with `vault_version`,
reinstalls the binary when they differ, and notifies `Restart vault`. Two details decide whether the
upgrade succeeds:

- `initialize_vault` is skipped unless `/v1/sys/health` returns **501**, so an upgrade restart (503,
  sealed but initialised) never re-initialises the cluster.
- The in-playbook unseal in `unseal_vault.yml` is gated on `vault_keys is defined`, which is only set
  during initial creation — so on an upgrade it **silently skips**. The unseal is actually performed by
  **`vault-unseal.service`** (`vault_unseal_service: true`), which is enabled, marked `PartOf=vault.service`,
  and unseals from `/etc/vault/unseal.json`.

Preconditions:
- `~/.secrets/vault.env` present with a token that can read the S3 and other bootstrap secrets.
- `/etc/vault/unseal.json` exists on `node1` and `systemctl is-enabled vault-unseal` is `enabled`. **If the
  unseal service is disabled, the upgrade leaves Vault sealed with no automatic recovery** — enable it
  first or plan a manual unseal with the keys.
- Maintenance window: every ExternalSecret, the Vault agent injector and the two Terraform CRs read Vault.

Procedure:

1. Record the current state.

```bash
./ansible-runner/ansible-runner.sh ansible vault -i inventory.yml -b -m shell \
  -a "vault -version; systemctl is-enabled vault-unseal"
curl -sk -o /dev/null -w '%{http_code}\n' https://vault.homelab.ricsanfre.com:8200/v1/sys/health   # 200
kubectl --context picluster-prod get externalsecrets -A -o json \
  | jq -r '[.items[]|select([.status.conditions[]?|select(.type=="Ready")|.status]|join(""))=="True"]|"\(length)/\(.items|length) synced"'
```

2. Take a Vault snapshot (see `VAULT-003`) and keep the unseal keys accessible outside the host.

3. Bump `vault_version` in `ansible/vars/picluster.yml` and deploy.

```bash
make deploy-vault
```

The role detects the version mismatch, downloads the zip from `releases.hashicorp.com` with
SHA256SUMS verification, copies the binary and restarts the unit through its `Restart vault` handler.
It then installs and starts `vault-unseal.service`, which waits for the API and unseals from
`/etc/vault/unseal.json`.

It does **not** re-apply the Terraform configuration. `deploy_vault.yml` has no Terraform play, and the
role's `Run configuration tasks` step is gated on `vault_kv_secrets is defined`, so it is skipped on an
upgrade. The in-cluster `Terraform` CRs (`flux-system/config-elastic` and
`flux-system/config-keycloak`) re-plan on their own 30 min interval and normally stay `Ready` across
the short restart — check them, but do not expect the playbook to have run them.

4. Watch the unseal happen. The service waits for the API, then unseals from `/etc/vault/unseal.json`:

```bash
./ansible-runner/ansible-runner.sh ansible vault -i inventory.yml -b -m shell \
  -a "journalctl -u vault-unseal -n 40 --no-pager"
```

Verify:

- `/v1/sys/health` returns **200** (initialised, unsealed, active) and `vault status` shows the new version.
- The `vault-unseal` journal shows `Vault unsealed`. It is a `oneshot` unit (`RemainAfterExit=false`), so
  `systemctl is-active vault-unseal` reading `inactive` afterwards is expected — check `is-enabled`, which
  must stay `enabled`, not `is-active`.
- All ExternalSecrets are `SecretSynced` again (55/55 at the time of writing).
- `kubectl --context picluster-prod -n flux-system get terraforms` — `config-elastic` and
  `config-keycloak` stay `Ready` (the playbook does not run them); confirm their next reconcile
  reports no drift.
- Grafana SSO and the five OIDC consoles still answer `302` (the gateway resolves the issuer from Vault).

Rollback:

1. Reinstall the previous binary: `./ansible-runner/ansible-runner.sh ansible-playbook deploy_vault.yml -e vault_version=<previous>`
   — the role detects the mismatch and reinstalls, then restarts.
2. If Vault does not unseal, unseal manually with the keys and investigate `vault-unseal.service`:

```bash
vault operator unseal <key>
```
3. If data is damaged, restore the snapshot taken in step 2 (see `VAULT-003`).

References:
- `ansible/deploy_vault.yml`, `ansible/vars/picluster.yml` (`vault_version`, `vault_unseal*`)
- `ansible/requirements.yml` (`ricsanfre.vault`)
- `runbooks/components/vault.md#runbook-vault-003` (backup and restore)

## VAULT-007 Vault Root Token Rotation

<a id="runbook-vault-007"></a>
Runbook ID: `VAULT-007`
Owner: Security and Platform
Severity: `Maintenance` or `SEV-1`

Objective: Replace the Vault root token used by controller-side automation and revoke the old token without breaking Vault consumers.

Preconditions:
- Vault is unsealed and healthy; a current snapshot exists (`VAULT-003`).
- Access to `node1` (`/etc/vault/unseal.json`) and the controller (`~/.secrets/vault.env`).
- Maintenance window; know which controller-side scripts use `VAULT_TOKEN from `~/.secrets/vault.env`.
- Note: ESO (`external-secrets`), in-cluster Terraform CRs (`tf-runner`) and the Prometheus Vault Agent use Vault Kubernetes auth, not the root token.

Procedure:

1. Record current state and make sure the current root token works.

```bash
vault status
vault token lookup
```

2. Create a replacement orphan root token and store it securely without echoing it into logs or chat.

```bash
umask 077
vault token create -orphan -policy=root -format=json > /tmp/vault-root-token.json
```

3. Test the new token before changing the stored files.

```bash
NEW_TOKEN="$(jq -r '.auth.client_token' /tmp/vault-root-token.json)"
VAULT_TOKEN="$NEW_TOKEN" vault token lookup
```

4. Update the root-token storage in both places, preserving `/etc/vault/unseal.json`'s `.keys`:
   - `node1`: `/etc/vault/unseal.json` `.root_token` (file owned/readable only by the vault user/role).
   - controller: `~/.secrets/vault.env` `VAULT_TOKEN`.

   Do not print either token. Keep `/tmp/vault-root-token.json` only long enough to complete the cutover and remove it securely.

5. Reconcile/verify the automation paths that use the root token (Ansible/Terraform modules invoked from the controller). Vault Kubernetes-auth consumers do not need token changes; confirm they remain healthy:

```bash
kubectl --context picluster-prod get externalsecrets -A
kubectl --context picluster-prod -n flux-system get terraforms
```

6. Revoke the old token only after the new token and file updates are verified.

```bash
# Use the old root token value in the shell without printing it:
vault token revoke "$OLD_TOKEN"
```

Verify:
- New token `vault token lookup` succeeds; old token is rejected.
- `/etc/vault/unseal.json` still contains the valid unseal key(s), and `vault-unseal.service` remains enabled.
- ESO ExternalSecrets remain `SecretSynced=True`; Terraform CRs remain `Ready`; no Vault auth errors in controller logs.
- Ansible/Terraform controller operations using `~/.secrets/vault.env` authenticate successfully.

Rollback:

1. Before revoking the old token, restore the old `.root_token` and `VAULT_TOKEN` values if the new token fails validation.
2. If the old token was already revoked and access is lost, recover a new root token using the unseal keys (`vault operator generate-root`) or restore the Vault snapshot (`VAULT-003`), then update both files again.

References:
- `ansible/deploy_vault.yml` — writes `/etc/vault/unseal.json` and `~/.secrets/vault.env`
- `runbooks/components/vault.md#runbook-vault-002`, `#runbook-vault-003`, `#runbook-vault-005`
- Vault docs: https://developer.hashicorp.com/vault/docs/commands/operator/generate-root

## Credential Ownership and Rotation Baseline

Operational summary for rotation procedures; see
`design/adr/0014-secrets-rotation-and-hot-reload.md` and
`design/secrets-rotation-spike.md` for the full per-service matrix.

| Vault path / credential | Writer / owner | Consumer and reload note |
| --- | --- | --- |
| Most `secret/*` generated values (OAuth2, Kafka, S3 IAM, Elastic, database, e-commerce) | `terraform/vault` (`make configure-vault`); `cas = 1`, `delete_all_versions = true` | ESO syncs to Kubernetes Secrets; restart env consumers or use operator-native reconciliation. Do not use bare `vault kv put` against these paths without reconciling ownership/state. |
| `certmanager/ionos`, `bind9/ddns`, `flux/github-pat`, `alertmanager/telegram`, `ingress/basic-auth` | Ansible stage 5 (`make load-external-services-keys`, from controller secret files) | ESO/Flux consumers as applicable; rotate at the external issuer first, then reload the controller file and rerun the Ansible stage. |
| `s3/*` RustFS IAM user keys | Vault generated by `terraform/vault`; applied to RustFS by `terraform/minio` (`make configure-minio`) | `terraform/minio` currently lacks write-only/`update_secret` rotation wiring; a Vault change alone is not guaranteed to rotate the RustFS IAM key. Verify before rotating. |
| `keycloak/admin`, platform `keycloak` clients/users, `e-commerce/keycloak/*` | Vault generated by `terraform/vault`; platform clients/users applied by `terraform/keycloak` (`config-keycloak`) | `keycloak/admin` is bootstrap-only for Keycloak: change the existing admin in Keycloak; e-commerce realm is `KeycloakRealmImport` create-only — rotate via Admin API. See `KEYCLOAK-004`, `KEYCLOAK-005`. |
| `elastic/*` | Vault generated by `terraform/vault`; applied by `terraform/elastic` (`config-elastic`) | Bump `password_wo_version` in `terraform/elastic/resources/users/*.json` for the target user; ESO consumers need restart/reconcile. |
| TLS Certificates and internal CA | cert-manager (`Certificate` resources; internal CA `cert-manager/root-secret`) | Automatic certificate renewal; internal CA trust rotation is a separate manual procedure. |
| Vault root token / unseal keys | Host files `/etc/vault/unseal.json` (`node1`) and controller `~/.secrets/vault.env` | Manual rotation; see `VAULT-005` and `SEC-001`. `terraform/vault` and Ansible read the root token from the controller file. |

Related design record: `design/adr/0014-secrets-rotation-and-hot-reload.md` (Proposed).
