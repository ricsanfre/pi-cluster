---
name: cluster-healthcheck
description: Use to run a cluster healthcheck and refresh the operational status — run the layer sweep plus end-to-end checks (metrics, logs, traces, SSO, data services), reconcile every open issue against fresh evidence, review dependency PRs pending merge, and update `operational-status/<cluster>/cluster-status.md`. Load at the start of a session, after a batch of fixes, or for a periodic health review.
---

# Cluster Healthcheck

Run the cluster health sweep and refresh the operational status so it reflects reality.

The rolling status file is `operational-status/<cluster>/cluster-status.md`; `operational-status/README.md`
defines the convention and `operational-status/TEMPLATE.md` is the first-run template. The status file
and `incidents/` are **untracked session context**. Never commit them. The canonical procedure and
commands are `OPS-003`; this skill is the agent orchestration.

## Procedure

1. **Load the current status.** Read `operational-status/<cluster>/cluster-status.md`; on first run,
   copy `operational-status/TEMPLATE.md` to that path. List its open items and the command/value that
   proves each one.
2. **Sweep.** Follow the `cluster-triage` skill for the layer order and healthy signals. Do not
   restate it; record only abnormal results.
3. **End-to-end checks.** Use the commands in `OPS-003`:
   - metrics: firing alerts and scrape targets;
   - control plane: `slow_apply`, CP `MemAvailable`, k3s process restarts (`CLUSTER-019`); if a
     cascade is active, stop and report — do not reconcile or merge in that window;
   - observability: `up{job="vault"}` and the Prometheus pod's `vault-agent` sidecar (`OBS-001`
     cold-boot injector race);
   - logs: Loki targets, fluentd queue/retry and `BufferOverflow`, per-host ingestion;
   - traces: Tempo ingester restarts and the `lastState.terminated.reason` (OOM vs liveness);
   - SSO: Keycloak OIDC discovery and the Grafana login form for `client_id=grafana`;
   - data services: CNPG, MongoDB, Valkey, Kafka;
   - storage/gateway/TLS/DNS: PVCs, Longhorn volumes, certificates, ExternalSecrets;
   - periodic maintenance: OS patch recency for **all 7 cluster nodes and external `node1`** — last
     deliberate apt upgrade (not `unattended-upgrades`), running kernel, pending package count and
     the reboot-required flag from the host apt history; refresh the §4.x periodic-maintenance table
     in the status file (last run / next due per scope, `CLUSTER-017`).
4. **Assess the open dependency PRs every run (mandatory).** `gh pr list --state open --json
   number,title,labels,files`. Classify each PR by the **runtime surface it changes**, never by its
   title or Renovate label. Read the file paths; for `ansible/vars/picluster.yml` map the bumped
   version variable to the consumer:
   - **repo / runner-only** — `.mise.toml`, `ansible-runner/Dockerfile`, `ansible/pyproject.toml`,
     `ansible/requirements.yml`, `.python-version`: no effect until the runner is rebuilt or Ansible
     is re-run.
   - **external-service server / node tooling** — `vault_version`, `rustfs_server_version`,
     `restic_version` in `ansible/vars/picluster.yml`, and `dev/external-services/compose.yaml`:
     these stop and restart the external Vault/RustFS service or change the node backup agent.
     Applied by Ansible (`make external-services`, `make configure-os-backup`), **not** Flux; each
     needs its own window with verification and rollback. A PR under `ansible/` is not automatically
     "just Ansible" — check which variable it bumps.
   - **client-only tooling** — `rustfs_cli_version`: the `ricsanfre.rustfs` role installs the
     `rustfs-cli` binary (`install_client.yml`) and leaves `rustfs.service` untouched when
     `rustfs_server_version` is unchanged. No service interruption: assert the CLI version, no window.
   - **in-cluster chart** — `kubernetes/**` HelmRelease / CRD / image: rolled by Flux. For CRD-bearing
     operators set `upgrade.crds: CreateReplace` (Helm's default `Skip` leaves CRDs stale and can wedge
     the operator).
   - **control-plane / major** — `k3s_version`, `system-upgrade` plans, and majors: defer to a
     maintenance window.
   Write this assessment into §10 of `operational-status/<cluster>/cluster-status.md` **every run** —
   the per-surface table and the blocked table with the current unblock verdict. Flag ordering
   violations (two CRD-bearing operators in one reconcile, a chart change without its CRD policy, a
   format-breaking major).
   **Assess the blocked PRs too:** for every `blocked` PR, determine the blocker (manual label,
   Renovate package rule, or a coordinated-version requirement such as moving a tool in both
   `.mise.toml` and the runner Dockerfile) and state whether it can be unblocked and the safe
   batch/order. Never merge or unblock anything here — report the assessment and wait for an explicit
   request.
5. **Reconcile the issue list.** For every open item, re-run its proof:
   - resolved -> move it to Closed with the evidence (PR/commit/command);
   - unchanged -> update the value and timestamp;
   - worse -> reprioritise and add the next step.
   Add new findings as open items with evidence and a proposed next step.
6. **Update the rolling status.** Snapshot, timeline, closed table, open items (including the §4.x
   periodic-maintenance table: last run / next due for the OS patch routine on every node), watch
   list, gotchas, suggested first moves and the backlog plan. Update it in place; there is no dated
   file per day. Historical incident narratives go under `operational-status/<cluster>/incidents/`.
7. **Report the delta** — what changed since the previous handover, not the whole document.

## Rules

- Read-only. If a fix is needed, propose it and wait for approval; then follow the matching
  runbook and change Git, not live resources.
- Never claim a check you did not run. If a tool is unavailable, say so and mark the check as not
  run.
- Never commit the status file or `incidents/`, and never copy secret values into them.
- A healthcheck never merges, closes or rebases a pull request. It reports what is pending, which batch
  it belongs to, and why; merging is a separate, explicitly requested action.
- A run that only reports "N PRs pending" is **incomplete**: the per-PR runtime-surface classification
  and the blocked-PR assessment (step 4) are required on every run.
- A run that omits the §4.x periodic-maintenance check is **incomplete**: measure the OS patch last-run
  date on every node scope (cluster nodes + external `node1`) and refresh last run / next due. Do not
  count `unattended-upgrades` as the periodic patch.
- If the procedure changes, update `OPS-003` and this skill together.
