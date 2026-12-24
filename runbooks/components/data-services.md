# Kafka and Data Services Runbooks

Operational procedures for the data services running in the cluster.

## VALKEY-001 Valkey Cluster Stuck in Reconciling (Stale Node IPs)

<a id="runbook-valkey-001"></a>
Runbook ID: `VALKEY-001`
Owner: Platform
Severity: `SEV-2`

Objective: Recover a `ValkeyCluster` that stays in `Reconciling` after its pods restart
with new IPs, because `nodes.conf` on the PVC still holds stale addresses.

Preconditions:
- `kubectl` access to the `databases` namespace.
- Ability to `exec` into the `server` container of the Valkey pods.
- `jq` for the automated recovery script.

Symptoms:

```shell
$ kubectl get valkeycluster -n databases
NAME     STATE          REASON         SHARDS   READY SHARDS   AGE
valkey   Reconciling    Reconciling    1        0              2d
```

- `Ready` condition `False`, message `"Waiting for replicas to sync with primary"`.
- Operator logs repeat `"replica not yet in sync, requeue.."`.
- Replica logs show connection failures to a stale primary IP.

Root cause: on restart, each pod gets a new CNI IP, but `nodes.conf` is persisted on the
PVC with the previous addresses. The operator detects the mismatch but, especially on
clusters created with older operator versions (v0.1.0), does not issue corrective
`CLUSTER MEET` / `CLUSTER FORGET` commands. Operator v0.2.0 and later inject
`--cluster-announce-ip $(POD_IP)` and fix self-IP staleness; **peer** IPs on pre-existing
PVCs can still be stale.

Procedure:

1. Verify the stale IP condition.

```shell
kubectl get pods -n databases -l valkey.io/cluster=valkey -o wide

kubectl exec -n databases valkey-valkey-0-0-0 -c server -- valkey-cli INFO replication
kubectl exec -n databases valkey-valkey-0-1-0 -c server -- valkey-cli INFO replication

kubectl exec -n databases valkey-valkey-0-0-0 -c server -- cat /data/nodes.conf
kubectl exec -n databases valkey-valkey-0-1-0 -c server -- cat /data/nodes.conf
```

2. Fix the topology at runtime.

```shell
PRIMARY_IP=$(kubectl get pod -n databases valkey-valkey-0-0-0 -o jsonpath='{.status.podIP}')
REPLICA_IP=$(kubectl get pod -n databases valkey-valkey-0-1-0 -o jsonpath='{.status.podIP}')

kubectl exec -n databases valkey-valkey-0-0-0 -c server -- valkey-cli CONFIG SET cluster-announce-ip "$PRIMARY_IP"
kubectl exec -n databases valkey-valkey-0-1-0 -c server -- valkey-cli CONFIG SET cluster-announce-ip "$REPLICA_IP"

kubectl exec -n databases valkey-valkey-0-0-0 -c server -- valkey-cli CLUSTER MEET "$REPLICA_IP" 6379
```

3. Or use the automated, idempotent recovery script (checks both self-IPs and peer-IPs):

```shell
bash scripts/recover-valkey-stale-ip.sh --namespace databases --cluster valkey
```

4. Apply the permanent fix when the cluster is healthy: recreate the `ValkeyCluster`
   (or its PVCs) after upgrading the operator, so `nodes.conf` starts with correct
   addresses.

Verify:
- `kubectl get valkeycluster -n databases valkey` shows `STATE=Ready`,
  `READY SHARDS=1`.
- `INFO replication` shows `connected_slaves:1` on the primary and
  `master_link_status:up` on the replica.
- `scripts/recover-valkey-stale-ip.sh` exits with a no-op on a healthy cluster.

Rollback:
1. The `CONFIG SET` and `CLUSTER MEET` changes are runtime-only; a pod restart returns
   the cluster to its previous (broken) topology.
2. No data is deleted by this procedure. The permanent fix recreates the PVCs, so take
   a backup first if the data matters.

References:
- `scripts/recover-valkey-stale-ip.sh` - automated detection and recovery.
- `docs/_docs/databases.md` - Valkey operator configuration and generic troubleshooting.
- Upstream: <https://github.com/valkey-io/valkey-operator>

## KAFKA-003 Schema Registry Major Upgrade and Rollback

<a id="runbook-kafka-003"></a>
Runbook ID: `KAFKA-003`
Owner: Platform
Severity: `Maintenance`

Objective: upgrade Confluent Schema Registry across a major version (for example 7.9.x to 8.x) without
losing schemas, and roll back if the new pod does not become healthy.

Preconditions:
- Kafka brokers are healthy and Schema Registry uses the Kafka store
  (`SCHEMA_REGISTRY_KAFKASTORE_BOOTSTRAP_SERVERS`); ZooKeeper is not involved.
- The target image is pinned and multi-architecture (`amd64`/`arm64`).
- Vault and External Secrets are healthy; in prod the REST API uses Basic authentication.
- You can read the Schema Registry state through `scripts/k8s-secret.py` with a valid REST user.

Procedure:

1. Take a baseline through the public endpoint (no values printed):

   ```shell
   scripts/k8s-secret.py run picluster-prod kafka schema-registry-auth-secret \
     password=SR_PASS --output=redacted -- \
     sh -c 'curl -sk -u "client:$SR_PASS" https://schema-registry.${CLUSTER_DOMAIN}/subjects; echo; \
            curl -sk -u "client:$SR_PASS" https://schema-registry.${CLUSTER_DOMAIN}/config'
   ```

2. Prepare the configuration changes in Git (`kubernetes/platform/kafka/schema-registry/`):
   - `SCHEMA_REGISTRY_MASTER_ELIGIBILITY` → `SCHEMA_REGISTRY_LEADER_ELIGIBILITY`
     (`leader.eligibility` is the documented property since 7.x).
   - JAAS login module: `org.eclipse.jetty.jaas.spi.PropertyFileLoginModule` →
     `org.eclipse.jetty.security.jaas.spi.PropertyFileLoginModule`. Confluent Platform 8.x embeds
     Jetty 12 and the old class name breaks Basic authentication.
   - Readiness probe: 8.x images (UBI9 minimal) do not ship `curl` or `wget`. Use the bash
     `/dev/tcp` probe that authenticates as `probe` and requires an HTTP 200.
   - Bump the image tag and keep the `confluent-schemas` topic configuration unchanged.

3. Merge and reconcile `schema-registry-app`; watch the rollout:

   ```shell
   kubectl --context picluster-prod -n kafka rollout status deploy/schema-registry --timeout=10m
   ```

   A stalled rollout is a safe failure: the old pod keeps serving. Do not delete it.

4. Confirm the new version and authentication:

   ```shell
   kubectl --context picluster-prod -n kafka logs deploy/schema-registry --tail=50 | grep "Schema Registry version"
   ```

   The readiness probe authenticates as `probe`, so a Ready pod proves that the password file and the
   JAAS class are valid.

5. Compare with the baseline (`/subjects`, `/config`, `/schemas/ids/<id>`) and run the Avro clients in
   `test/kafka/clients/` against a scratch topic to prove registration, serialization and
   deserialization.

Reloading the REST password file:
- The password file is a projected Secret (`schema-registry-passwords`). Changing it does not restart
  the pod, and the Jetty JAAS realm keeps the old file in memory.
- `kubectl rollout restart` is reverted by Flux on the next apply because the annotation is not in Git.
  Restart the pod instead and let the ReplicaSet recreate it with the current Secret:

  ```shell
  kubectl --context picluster-prod -n kafka delete pod -l app.kubernetes.io/name=schema-registry
  ```

- Verify the auth matrix after the restart: removed users must return `401`, remaining users `200`.

Verify:
- The pod is Ready and the log shows the expected `Schema Registry version`.
- `/subjects`, `/config` and schema IDs match the baseline; the Avro producer/consumer round-trip works.
- The old and new REST users authenticate as expected.

Rollback:
1. Revert the image and configuration commit and reconcile. The image tag and JAAS class revert
   together; the Kafka topic format is unchanged.
2. Confluent does not formally support downgrades. If the new version wrote anything unexpected,
   restore the `confluent-schemas` topic from the Longhorn/Velero backup instead of guessing.
3. If the rollout stalls, reverting Git restores the previous pod template; never delete the serving pod
   as a first step.

References:
- `docs/_docs/kafka.md` - Schema Registry deployment and configuration.
- `kubernetes/platform/kafka/schema-registry/` - Deployment, Kafka security and REST security components.
- `test/kafka/clients/` - Avro producer/consumer validation.
- Upstream: <https://docs.confluent.io/platform/current/schema-registry/installation/upgrade.html>

## KAFKA-004 KafkaUser SCRAM Password Rotation

<a id="runbook-kafka-004"></a>
Runbook ID: `KAFKA-004`
Owner: Platform
Severity: `Maintenance` or `SEV-2`

Objective: Rotate a Strimzi `KafkaUser` SCRAM-SHA-512 password from Vault/ESO and update clients without a dual-password overlap.

Preconditions:
- Kafka cluster and Entity/User Operator are healthy; `KafkaUser` objects are `Ready`.
- Vault path is `kafka/<user>` (generated by `terraform/vault`); the same path feeds the `KafkaUser` password Secret in `kafka` namespace and any app-namespace copy.
- Maintenance window: Kafka SCRAM has no dual password; the old password stops working when Strimzi updates the credential.
- Identify `KafkaUser`s: `admin`, `schema-registry`, `tempo`, `kafbat-ui`, and e-commerce `order-service`/`notification-service`/`cart-service`. Client copies live in `kafka`, `tempo`, `e-commerce`, and `kafka` (Kafbat UI) namespaces as applicable.

Procedure:

1. Identify the target `KafkaUser`, its Vault path, all ExternalSecrets syncing that path, and all client workloads/consumers. Do not rotate a shared credential without all clients in the window.
2. Rotate `kafka/<user>` in Vault through its owner (`terraform/vault`; reconcile Terraform state/drift).
3. Force ESO sync for every ExternalSecret for the target user, including the `kafka` namespace KafkaUser secret and app/tool namespace copies:

```bash
kubectl --context picluster-prod -n <namespace> annotate externalsecret <name> \
  force-sync=$(date +%s) --overwrite
```

4. Wait for the Strimzi User Operator to reconcile the `KafkaUser` SCRAM credential:

```bash
kubectl --context picluster-prod -n kafka get kafkauser <user> -o wide
```

5. Restart the clients promptly so they read the new password: e-commerce Deployment pods (`kubectl --context picluster-prod -n e-commerce delete pod -l app.kubernetes.io/name=<service>`), Tempo components for `tempo`, Schema Registry and Kafbat UI for their KafkaUser credentials (Schema Registry REST Basic auth is separate; see `KAFKA-005`). Expect brief auth failures until all clients restart.
6. Verify clients authenticate and produce/consume as expected; check `KafkaUser` status, app logs, Schema Registry/Tempo/Kafbat health.

Verify:
- `KafkaUser` is Ready and no SCRAM authentication errors remain in client logs.
- Produce/consume checks succeed; e-commerce and observability pipelines are healthy.
- Old password no longer authenticates.

Rollback:
1. Restore the previous `kafka/<user>` value through its owner and force ESO sync again; wait for the User Operator and restart all clients.
2. Treat rollback as another rotation: the previous password is invalid after the first update and brief client failures are expected.

References:
- `kubernetes/platform/kafka/cluster/components/superuser/`
- `kubernetes/platform/kafka/schema-registry/components/kafka-security/`
- `kubernetes/platform/kafka/kafbat-ui/components/kafka-access/`
- `kubernetes/platform/tempo/config/base/kafka-user.yaml`
- `kubernetes/apps/e-commerce/config/kafka/base/kafka-users.yaml`, `external-secrets.yaml`
- `design/secrets-rotation-spike.md` — Kafka SCRAM no-overlap caveat

## KAFKA-005 Schema Registry REST Basic-Auth Password Rotation

<a id="runbook-kafka-005"></a>
Runbook ID: `KAFKA-005`
Owner: Platform
Severity: `Maintenance` or `SEV-2`

Objective: Rotate the Schema Registry REST Basic-auth password shared by `kafbat`, `probe`, and `client` users.

Preconditions:
- Vault path `schema-registry/basic-auth` (`username` + `password`) is healthy; ESO ExternalSecrets in `kafka` namespace are synced.
- Know that one Vault password feeds all three REST users through the projected `schema-registry-passwords` file and the readiness `probe`; Kafbat UI uses the same path via `kafbat-ui-schema-registry`.
- The password file is mounted at `/etc/auth/passwords`; Jetty caches it in memory, so a pod restart is mandatory.
- Maintenance window; no dual credential in the current manifest.

Procedure:

1. Rotate `schema-registry/basic-auth` in Vault through its owner (`terraform/vault`; reconcile Terraform state/drift).
2. Force ESO sync for `schema-registry-auth-externalsecret`, `schema-registry-passwords-externalsecret`, and `kafbat-ui-schema-registry` in `kafka` namespace.
3. Restart the Schema Registry pod so Jetty loads the new password file and readiness probe env:

```bash
kubectl --context picluster-prod -n kafka delete pod -l app.kubernetes.io/name=schema-registry
```

4. Restart Kafbat UI if it is deployed and consumes the same REST credential:

```bash
kubectl --context picluster-prod -n kafka delete pod -l app.kubernetes.io/name=kafka-ui
```

5. Verify readiness (the probe authenticates with `probe`), REST auth matrix, and `/subjects`/`/config` through an authenticated client (use `scripts/k8s-secret.py` rather than printing the password).

Verify:
- Schema Registry pod is Ready; readiness probe succeeds with the new `probe` password.
- New password authenticates for `kafbat`, `probe`, `client`; old password returns `401`.
- Kafbat UI schema-registry requests succeed; no `401` errors in logs.

Rollback:
1. Restore the previous `schema-registry/basic-auth` value through its owner, force ESO sync, and restart the Schema Registry and Kafbat UI pods again.
2. Re-check readiness and REST authentication.

References:
- `kubernetes/platform/kafka/schema-registry/components/rest-api-security/`
- `kubernetes/platform/kafka/kafbat-ui/components/schema-registry/`
- `runbooks/components/data-services.md#runbook-kafka-003` — Schema Registry upgrade and password-file reload note

## MONGO-002 MongoDB Community User Password Rotation

<a id="runbook-mongo-002"></a>
Runbook ID: `MONGO-002`
Owner: Platform
Severity: `Maintenance` or `SEV-2`

Objective: Rotate a MongoDB Community SCRAM user password (product/reviews/notification/prometheus) from Vault/ESO.

Preconditions:
- MongoDBCommunity `mongodb` is healthy; operator is running.
- Vault paths: `e-commerce/databases/mongodb/products`, `.../reviews`, `.../notifications`, `.../prometheus`.
- ESO secrets exist in `databases` (`mongodb-*-secret`, `mongodb-prometheus-secret`) and `e-commerce` (`product-service-mongodb-secret`, `reviews-service-mongodb-secret`); app `MONGODB_URI` templates embed the password.
- Maintenance window; MongoDB SCRAM has no dual-password overlap in this setup.

Procedure:

1. Identify the target MongoDBCommunity user (`products_owner`, `reviews_owner`, `notifications_owner`) or exporter user (`prometheus`), its Vault path, and all consuming ExternalSecrets.
2. Rotate the Vault path through its owner (`terraform/vault`; reconcile Terraform state/drift).
3. Force ESO sync for the affected ExternalSecrets in `databases` and `e-commerce`:

```bash
kubectl --context picluster-prod -n <namespace> annotate externalsecret <name> \
  force-sync=$(date +%s) --overwrite
```

4. Wait for the MongoDB Community operator to regenerate the user's SCRAM credentials from the updated Secret (watch the `MongoDBCommunity` status and operator logs). Per upstream docs, updating the Secret with the same name triggers automatic credential regeneration.
5. Restart the affected service pods so they pick up the new `MONGODB_URI`/password:
   - `product-service`, `reviews-service`, `notification-service` in `e-commerce` (use `kubectl --context picluster-prod -n e-commerce delete pod -l app.kubernetes.io/name=<service>`).
   - `prometheus` exporter pod(s) if rotating the exporter credential.
   - The one-shot `mongo-products-seed` Job is not a live consumer; do not restart it for rotation.
6. Verify MongoDB authentication with the new credentials and service readiness; check for auth errors in logs.

Verify:
- ESO sync succeeds; MongoDBCommunity remains healthy; app services are Ready and can read/write their database.
- Old password no longer authenticates; no SCRAM auth errors remain.

Rollback:
1. Restore the previous Vault value through its owner, force ESO sync, wait for operator regeneration, and restart the affected service pods.
2. Re-verify MongoDB auth and application health.

References:
- `kubernetes/apps/e-commerce/config/databases/base/mongodb-community.yaml`, `mongodb-externalsecrets.yaml`
- `kubernetes/apps/e-commerce/{product,reviews,notification}-service/base/`
- `terraform/vault/resources/secrets/e-commerce.json`

## VALKEY-002 Valkey ACL User Password Rotation

<a id="runbook-valkey-002"></a>
Runbook ID: `VALKEY-002`
Owner: Platform
Severity: `Maintenance` or `SEV-2`

Objective: Rotate the Valkey `cart-service` ACL user password configured through `ValkeyCluster.spec.acl.users`.

Preconditions:
- Valkey cluster `valkey` is Ready; team plan has operator `0.10.x`.
- Vault path `e-commerce/databases/valkey/cart-service` (`CART_SERVICE_VALKEY_PASSWORD`); ESO target `valkey-passwords` in `databases` and `cart-service-valkey-secret` in `e-commerce`.
- Current manifest wires one password key (`CART_SERVICE_VALKEY_PASSWORD`), so there is no dual-password overlap unless a second key is added to Vault/ESO and `spec.acl.users[].password.secret.keys`.
- `cart-service` reads `VALKEY_PASSWORD` as an environment variable and needs a pod restart.

Procedure:

1. Rotate the Vault path through its owner (`terraform/vault`; reconcile Terraform state/drift).
2. Force ESO sync for `valkey-passwords-externalsecret` in `databases` and `cart-service-valkey-secret` in `e-commerce`.
3. Watch the Valkey operator reconcile the ACL file/`UsersApplied`/Ready condition for `valkey`; with the current single-key manifest, the old password is replaced rather than kept.
4. Restart `cart-service` so it reads the new environment variable:

```bash
kubectl --context picluster-prod -n e-commerce delete pod -l app.kubernetes.io/name=cart-service
```

5. Verify cart operations and Valkey auth; for a zero-gap rotation in a future change, add old+new keys to the Secret and `spec.acl.users[].password.secret.keys`, let the operator load both, restart the app, then remove the old key.

Verify:
- Valkey cluster remains Ready; ACL change applied; `cart-service` is Ready and cart read/write succeeds.
- Old password no longer authenticates once removed; no `NOAUTH`/`WRONGPASS` errors.

Rollback:
1. Restore the previous Vault value through its owner, force ESO sync, wait for the operator ACL update, and restart `cart-service`.
2. Re-verify cart operations.

References:
- `kubernetes/apps/e-commerce/config/databases/base/valkey-cluster.yaml`, `valkey-externalsecrets.yaml`
- `kubernetes/apps/e-commerce/cart-service/base/deployment.yaml`
- `design/secrets-rotation-spike.md` — Valkey multi-key/grace rotation note

