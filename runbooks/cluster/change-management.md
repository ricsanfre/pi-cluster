# Upgrades and Change Management Runbooks

## CHANGE-001 Pre-Change Go/No-Go Checklist

<a id="runbook-change-001"></a>
Runbook ID: `CHANGE-001`
Owner: Platform
Severity: `Maintenance`

Objective: Prevent risky production changes by validating prerequisites before execution.

Checklist:

1. Scope and rollback documented.
2. Maintenance window approved and communicated.
3. Backup and restore point validated for impacted stateful services.
4. Current cluster and Flux health green.

```bash
kubectl get nodes
flux get kustomizations -n flux-system
```

5. Required credentials and access tested.
6. Observability and alert routing confirmed.
7. Change owner and incident channel assigned.

Decision:

- `GO` only if all checks pass.
- `NO-GO` if rollback path or backup verification is missing.

## CHANGE-002 Post-Change Validation Checklist

<a id="runbook-change-002"></a>
Runbook ID: `CHANGE-002`
Owner: Platform
Severity: `Maintenance`

Objective: Confirm change success and detect regressions quickly.

Procedure:

1. Validate control plane and node health.

```bash
kubectl get nodes
kubectl get pods -A
```

2. Validate Flux reconciliation health.

```bash
flux get sources git -n flux-system
flux get kustomizations -n flux-system
```

3. Validate impacted component SLO/smoke tests.
4. Review warning/error logs for involved controllers for 15-30 minutes.
5. Close maintenance communication with status and findings.

Rollback trigger:

- If critical regressions appear and cannot be mitigated quickly, execute defined rollback immediately.

## CHANGE-003 K3s Version Upgrade (System Upgrade Controller)

<a id="runbook-change-003"></a>
Runbook ID: `CHANGE-003`
Owner: Platform
Severity: `Maintenance`

Objective: Upgrade k3s across every node in a controlled, one-node-at-a-time rollout, with a valid etcd
restore point and a clear verification/rollback path.

Preconditions:

- [CHANGE-001](#runbook-change-001) go/no-go passed; maintenance window agreed.
- A PR (or equivalent change) bumps the **same** version in:
  - `ansible/vars/picluster.yml` (`k3s_version`) — for reinstalls/bootstrap;
  - `kubernetes/platform/system-upgrade/config/base/k3s-server.yaml` and `k3s-agent.yaml` (`spec.version`)
    — what the system-upgrade-controller rolls.
- SSH access to a control-plane node (for the etcd snapshot), and `kubectl`/`flux` access.
- Cluster is green: 7/7 nodes Ready, 62/62 Kustomizations, 36/36 HelmReleases, 0 firing alerts, no
  active control-plane incident (see the `CLUSTER-014` history before starting).
- Know the plan invariants:
  - `k3s-server` and `k3s-agent` both use `concurrency: 1`; the agent plan's `prepare` step waits for
    `k3s-server` to finish, so the control plane rolls first.
  - **Do not edit the `k3s-server` plan for tuning.** Any spec change alters the plan hash and marks
    every server due for upgrade; `jobActiveDeadlineSecs` lives on the server plan for that reason.

Procedure:

1. Confirm the target version and current state:

   ```bash
   kubectl get nodes -o custom-columns=NAME:.metadata.name,VERSION:.status.nodeInfo.kubeletVersion
   kubectl -n system-upgrade get plans
   ```

2. Take an on-demand etcd snapshot on a control-plane node (the automatic 12 h snapshots are not enough
   right before a control-plane roll):

   ```bash
   ssh node2 'sudo k3s etcd-snapshot save --name pre-k3s-<version>-<yyyymmdd>'
   ssh node2 'sudo k3s etcd-snapshot list | tail -5'
   ```

   Record the snapshot name. This is the restore point if a server fails to come back.

3. Merge the version PR. Flux applies `system-upgrade-app`; reconcile it to start immediately:

   ```bash
   flux reconcile source git flux-system -n flux-system
   flux reconcile kustomization system-upgrade-app -n flux-system --with-source
   ```

4. Watch the **server** plan. It cordons, drains, installs and restarts k3s on one control-plane node at
   a time (~2 min per node), then uncordons it:

   ```bash
   watch -n 10 'kubectl -n system-upgrade get plans,jobs; \
                kubectl get nodes -o custom-columns=NAME:.metadata.name,READY:.status.conditions[-1].type,VERSION:.status.nodeInfo.kubeletVersion'
   ```

   Expect during each server restart:
   - the API VIP may be briefly unreachable (`no route to host`); retry after ~30 s; the VIP answers
     `401` on `/readyz` when the API is back;
   - etcd is quorate at 2/3;
   - `etcdHighNumberOfLeaderChanges` fires and clears once the window passes;
   - upgrade job pods can end as `Unknown` when their node restarts (cosmetic).

5. Watch the **agent** plan. It starts when the server plan completes and rolls the workers one at a time
   (node-hp-* and node5).

6. Verify (CHANGE-002 plus the version-specific signals):

   ```bash
   kubectl get nodes -o custom-columns=NAME:.metadata.name,READY:.status.conditions[-1].type,UNSCHEDULABLE:.spec.unschedulable,VERSION:.status.nodeInfo.kubeletVersion
   kubectl -n system-upgrade get plans
   flux get kustomizations -A
   flux get helmreleases -A
   kubectl -n databases get clusters.postgresql.cnpg.io
   kubectl -n longhorn-system get volumes.longhorn.io
   ```

   Pass criteria: every node on the target version, `Ready`, **not** cordoned; both plans show
   `Complete=True` and nothing applying; 62/62 + 36/36; both CNPG clusters 2/2; 19/19 Longhorn volumes
   healthy; 0 firing alerts.

7. Housekeeping: once both plans are complete and nothing is applying, remove the leftover upgrade jobs
   (their pods can end `Unknown` when the node restarts):

   ```bash
   kubectl -n system-upgrade get jobs
   kubectl -n system-upgrade delete job --all
   ```

8. Record the rollout in the rolling status (`operational-status/<cluster>/cluster-status.md`) and, if the
   procedure changed, update this runbook.

Rollback:

- **Prefer roll-forward.** k3s does not officially support downgrades; reverting the version would make
  the controller attempt one. Only do it if the new version is broken and a previous-version reinstall
  has been tested.
- If a node does not come back after its restart: treat it as a hung node — `CLUSTER-014` (hung node and
  etcd quorum), `CLUSTER-017` (live OS patch) and `CLUSTER-002` (disaster recovery) are the fallbacks.
- If etcd data is corrupted on a server, restore from the snapshot taken in step 2 with the k3s etcd
  restore procedure before re-running the plan.
- If the plan wedges, suspend `system-upgrade-app` (GITOPS-004), resolve the node manually, then resume.

References:

- `kubernetes/platform/system-upgrade/config/base/k3s-server.yaml`, `k3s-agent.yaml` — plans and invariants
- `ansible/vars/picluster.yml` — `k3s_version` (reinstall/bootstrap path)
- k3s release notes: <https://github.com/k3s-io/k3s/releases>
- `CHANGE-001`, `CHANGE-002`, `CLUSTER-002`, `CLUSTER-014`, `CLUSTER-017`, `GITOPS-004`
- 2026-12-08 rollout (1.37.2 → 1.37.3): servers node2→node3→node4, agents node-hp-2→node-hp-3→node-hp-1→node5;
  one transient API VIP blip during node3, etcd 2/3 throughout, alert cleared, all 7 nodes on 1.37.3.
