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

