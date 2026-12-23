# Operations and Governance Runbooks

## OPS-001 Incident Command Workflow

<a id="runbook-ops-001"></a>
Runbook ID: `OPS-001`
Owner: Platform
Severity: `SEV-1` or `SEV-2`

Objective: Standardize major incident handling, communication, and recovery tracking.

Procedure:

1. Declare incident and assign roles:
  - Incident Commander
  - Operations Lead
  - Communications Lead
  - Scribe
2. Open incident channel and start timeline log.
3. Define scope, impact, and immediate containment actions.
4. Execute technical runbooks relevant to the affected domain.
5. Provide periodic status updates until mitigation and recovery complete.

Communication checkpoints:

- T0: Incident declared.
- T+15m: Initial impact assessment.
- T+30m and recurring: Progress updates.
- Resolution: Recovery summary and next steps.

Verify:

- Services restored to agreed operational state.
- Stakeholders notified of closure.
- Follow-up actions captured.

Rollback:

1. If mitigation change worsens impact, revert to last known-good state immediately.
2. Reassess with smaller blast-radius action plan.

## OPS-002 Postmortem Template and Action Tracking

<a id="runbook-ops-002"></a>
Runbook ID: `OPS-002`
Owner: Platform
Severity: `Maintenance`

Objective: Standardize incident learning and ensure corrective actions are tracked to closure.

Procedure:

1. Within 24-72h of incident closure, schedule postmortem review.
2. Collect timeline, impact metrics, root cause, and contributing factors.
3. Define corrective and preventive actions with owners and due dates.
4. Classify actions by priority (`P0`, `P1`, `P2`).
5. Publish report and track action completion in project board.

Postmortem sections:

- Incident summary
- Detection and response timeline
- Impact assessment
- Root cause analysis
- What worked and what failed
- Action items and deadlines

Verify:

- Report is published.
- All actions have owners and target dates.
- Follow-up review date is scheduled.
- Vault returns to operational state.

## OPS-003 Platform Healthcheck and Status Refresh

<a id="runbook-ops-003"></a>
Runbook ID: `OPS-003`
Owner: Platform
Severity: `Maintenance`

Objective: Produce a repeatable, evidence-based cluster health snapshot, run the end-to-end
checks, and reconcile the live-issue handover so it reflects reality.

Preconditions:
- `kubectl` with the `picluster-prod` context and `flux` installed.
- Access to Prometheus, Loki, Tempo and Grafana through the Kubernetes API proxy.
- The rolling status file `operational-status/<cluster>/cluster-status.md` and the template
  `operational-status/TEMPLATE.md`. The status file and `incidents/` are untracked session context
  and must never be committed.

Procedure:

1. Load `operational-status/<cluster>/cluster-status.md` (on first run, copy
   `operational-status/TEMPLATE.md` to that path). List every open item with the command or value
   that proves it.
2. Run the layer sweep described in the `cluster-triage` skill: nodes, `kube-system`, Flux
   sources/Kustomizations, HelmReleases, workloads, storage, gateway/TLS/DNS, observability and
   external services. Record only abnormal results.
3. Run the end-to-end checks below, including the periodic-maintenance recency check: last deliberate
   OS patch per node for **all 7 cluster nodes and external `node1`** (`CLUSTER-017` for the cluster;
   `node1` in its own window), pending package count, running kernel and reboot-required flag.
4. Reconcile each open item:
   - Evidence no longer reproduces -> move it to Closed with the proof.
   - Evidence still reproduces -> update the value and timestamp.
   - Evidence is worse -> re-prioritise and add the next step.
5. Add new findings from the sweep as open items with evidence and a proposed next step.
6. Assess the open dependency PRs and reconcile the backlog plan (mandatory every run). Classify each
   PR by the **runtime surface it changes** — read the files; for `ansible/vars/picluster.yml` map the
   bumped version variable to its consumer — not by title or Renovate label:
   - repo / runner-only: `.mise.toml`, `ansible-runner/Dockerfile`, `ansible/requirements.yml`,
     `ansible/pyproject.toml`, `.python-version`;
   - external-service **server** / node tooling: `vault_version`, `rustfs_server_version`,
     `restic_version` in `ansible/vars/picluster.yml`, and `dev/external-services/compose.yaml`
     (Ansible-applied; stops and restarts the external Vault/RustFS service or changes the node backup
     agent, so it needs its own window: snapshot/backup -> apply -> verify -> rollback, not a blind
     batch merge);
   - **client-only** tooling: `rustfs_cli_version`, installed by the `ricsanfre.rustfs` role through
     `install_client.yml`. It replaces the `rustfs-cli` binary only; `install_server` sees the same
     `rustfs_server_version` and does not restart `rustfs.service`, so there is no service interruption
     — apply it with `make deploy-rustfs` and assert the CLI version, no maintenance window;
   - in-cluster chart: `kubernetes/**` HelmRelease/CRD/image (Flux; CRD-bearing operators need
     `upgrade.crds: CreateReplace`);
   - control-plane / major: `k3s_version`, `system-upgrade` plans, majors — defer.
   Move merged PRs into their batch, add new ones, drop closed ones. Flag ordering violations. For
   every `blocked` PR, determine the blocker (manual label, Renovate package rule, or a
   coordinated-version requirement) and record **in §10 of the rolling status file** whether it can
   be unblocked and what the current condition is. Do not merge or unblock anything here.
7. Update the rolling status in place: snapshot, timeline, closed table, open items (including the
   §4.x periodic-maintenance table — last run / next due for the OS patch routine on every node,
   cluster and `node1`), watch list, suggested moves and the backlog plan. There is no dated file per
   day; historical incident narratives go under `operational-status/<cluster>/incidents/`.
8. Report only the deltas since the previous handover.

Commands:

```bash
CTX="--context picluster-prod"

# Layer sweep
flux get kustomizations -A $CTX | awk 'NR==1 || $5!="True"'
flux get helmreleases -A $CTX | awk 'NR==1 || $5!="True"'
# Completed pods (finished Jobs, e.g. the mongo seed Job) are healthy — exclude them or every
# sweep reports them as a problem.
kubectl $CTX get pods -A --no-headers | awk '{split($3,a,"/"); if (a[1]!=a[2] || ($4!="Running" && $4!="Completed")) print}'
kubectl $CTX get events -A --field-selector type=Warning --sort-by=.lastTimestamp | tail -20

# Open PRs — classify by runtime surface, never by title/label
gh pr list --state open --json number,title,labels,files \
  --jq '.[]|"#\(.number) [\([.labels[].name]|join(","))] \(.title)\n  \([.files[].path]|join(", "))"'
# Map each pin to its consumer: server binaries restart the service, rustfs_cli_version is client-only
grep -nE '^(vault_version|rustfs_server_version|rustfs_cli_version|restic_version):' ansible/vars/picluster.yml
# Blocked-PR provenance (manual label vs automation):
gh api repos/ricsanfre/pi-cluster/issues/<n>/timeline \
  --jq '.[]|select(.event=="labeled")|"\(.label.name) by \(.actor.login)"'

# Metrics and alerts
PROM='kubectl --context picluster-prod get --raw /api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query'
$PROM?query=ALERTS%7Balertstate%3D%22firing%22%7D
$PROM?query=count(up%7Bjob%3D~%22loki.*%22%7D)%20by%20(job)

# Control plane / boot-order checks (CLUSTER-019, OBS-001)
PROM_PROXY='/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query'
kubectl --context picluster-prod get --raw "${PROM_PROXY}?query=sum(rate(etcd_server_slow_apply_total%5B5m%5D))*60"
kubectl --context picluster-prod get --raw "${PROM_PROXY}?query=node_memory_MemAvailable_bytes%7Binstance%3D~%2210.0.0.(12%7C13%7C14):9100%22%7D"
kubectl $CTX -n kube-prom-stack get pod prometheus-kube-prometheus-stack-0 \
  -o jsonpath='{.spec.containers[*].name}{"\n"}{.spec.initContainers[*].name}{"\n"}'
kubectl --context picluster-prod get --raw "${PROM_PROXY}?query=up%7Bjob%3D%22vault%22%7D"

# Logs
kubectl $CTX -n loki get servicemonitors,grafanadashboards
kubectl $CTX -n fluent logs deploy/fluentd --since=15m | grep -E 'BufferOverflow|skip invalid event|overflow_action'
$PROM?query=fluentd_output_status_buffer_queue_length
$PROM?query=fluentd_output_status_retry_count

# Traces (restart reason distinguishes OOM from a liveness loop)
kubectl $CTX -n tempo get pods -o jsonpath='{range .items[*]}{.metadata.name}{" restarts="}{.status.containerStatuses[0].restartCount}{" last="}{.status.containerStatuses[0].lastState.terminated.reason}{"\n"}{end}' 

# SSO: OIDC discovery and the Grafana login form for client_id=grafana (realm is picluster, not homelab)
kubectl $CTX -n keycloak get pods
curl -s -o /dev/null -w '%{http_code}\n' https://iam.homelab.ricsanfre.com/realms/picluster/.well-known/openid-configuration
curl -s -o /dev/null -w '%{http_code}\n' https://grafana.homelab.ricsanfre.com/login/generic_oauth   # 302
curl -sk -L https://grafana.homelab.ricsanfre.com/login/generic_oauth | grep -o 'kc-form-login\|<title>Sign in to picluster'  # both expected

# Data services
kubectl $CTX -n databases get clusters.postgresql.cnpg.io,mongodbcommunity,valkeyclusters
kubectl $CTX -n kafka get kafka

# Node filesystem and storage
kubectl $CTX get --raw "/api/v1/nodes/<node>/proxy/stats/summary"
kubectl $CTX -n longhorn-system get volumes.longhorn.io
kubectl $CTX get pvc -A | grep -v Bound

# Periodic maintenance: OS patch recency on all 7 cluster nodes + external node1 (feeds §4.x)
# Last deliberate apt upgrade (unattended-upgrades does NOT count), kernel, reboot flag, pending count
for n in node1 node2 node3 node4 node5 node-hp-1 node-hp-2 node-hp-3; do
  echo "== $n"
  ssh -o BatchMode=yes "$n" '
    ( for f in /var/log/apt/history.log*; do zcat -f "$f" 2>/dev/null; done ) \
      | grep -E "^(Start-Date|Commandline):" | paste - - | sort \
      | grep -v unattended-upgrade | grep -E "upgrade" | tail -1
    uname -r
    test -e /var/run/reboot-required && echo "reboot-required=yes" || echo "reboot-required=no"
    apt-get -s -qq upgrade 2>/dev/null | grep -c "^Inst "'
done

# Status file
cat operational-status/prod/cluster-status.md

# Dependency PRs pending merge (backlog plan): number, title and blast radius
gh pr list --state open --limit 100 --json number,title,files \
  --jq '.[] | "\(.number)\t\(.title)\t\([.files[].path] | join(","))"'
```

Verify:
- Every open item has a reproducible command and a value from this run.
- Every closed item names the PR/commit or command that proves it.
- No "firing" claim without a current `ALERTS` query.
- The snapshot values are from this run, not copied.
- Before proposing any change, confirm the control plane is not in a `CLUSTER-019` cascade
  (`slow_apply` elevated, firing/pending cascade alerts, recent k3s restart/leader change, or any CP
  `MemAvailable` below ~0.8 GiB): do not reconcile or merge in that window. The controller-leader
  node's steady state is 0.8–1.2 GiB; >1.2 GiB on every CP is only the post-restart state.
- Every open dependency PR appears in a batch in the backlog plan, no batch claims a merge that is not in
  the git history, and no parked or blocked PR has been folded into a batch.
- The §4.x periodic-maintenance table records a current OS patch last-run date and next-due date for
  **every** node scope (cluster rolling patch and `node1`), measured from the host apt history this run
  — not carried forward from the previous file.

Rollback:
1. The handover is untracked; restore the previous copy from editor history or a backup.
2. Nothing in the cluster is changed by this runbook. If a fix is needed, follow the matching
   runbook and open a PR; do not edit live resources.

References:
- `.opencode/skills/cluster-triage/SKILL.md` - sweep order and healthy signals.
- `.opencode/skills/cluster-healthcheck/SKILL.md` - agent orchestration of this runbook.
- `runbooks/components/observability.md` - `OBS-001`, `OBS-004`, `OBS-005`.
- `runbooks/cluster/nodes-capacity.md` - `CLUSTER-014`, `CLUSTER-017`, `CLUSTER-019`.
- `operational-status/README.md` - layout and rules for the rolling status files.
- `operational-status/<cluster>/cluster-status.md` - current state and work queue.
