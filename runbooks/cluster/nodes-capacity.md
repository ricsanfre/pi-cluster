# Nodes and Capacity Runbooks

## CLUSTER-010 Node Replacement Workflow

<a id="runbook-cluster-010"></a>
Runbook ID: `CLUSTER-010`
Owner: Platform
Severity: `SEV-2` or `Maintenance`

Objective: Replace failed/degraded node with minimal disruption.

Procedure:

1. Cordon and drain old node if still reachable.

```bash
kubectl cordon <old-node>
kubectl drain <old-node> --ignore-daemonsets --delete-emptydir-data --grace-period=60 --timeout=15m
```

2. Remove old node object if permanently retired.

```bash
kubectl delete node <old-node>
```

3. Provision replacement host (networking, OS baseline).
4. Join replacement node using standard cluster automation.
5. Validate workload redistribution and storage attachment behavior.

Verify:

```bash
kubectl get nodes -o wide
kubectl get pods -A -o wide
```

Rollback:

1. Keep workloads on remaining nodes if replacement join fails.
2. Re-attempt join after host/network fix.

## CLUSTER-011 Planned Node Drain and Maintenance

<a id="runbook-cluster-011"></a>
Runbook ID: `CLUSTER-011`
Owner: Platform
Severity: `Maintenance`

Objective: Safely perform node maintenance with minimal disruption.

Preconditions:

- Maintenance window approved.
- Workloads with PDB constraints reviewed.

Procedure:

1. Cordon node.

```bash
kubectl cordon <node-name>
```

2. Drain node.

```bash
kubectl drain <node-name> --ignore-daemonsets --delete-emptydir-data --grace-period=60 --timeout=10m
```

3. Perform host maintenance (kernel patch, reboot, disk ops, etc.).

> **Longhorn volumes (iSCSI) — do not restart the runtime with volumes attached.** Restarting
> `k3s-agent`/containerd (or rebooting) kills the node's Longhorn `instance-manager`/engine, which
> serves the volume's iSCSI target. The local consumer then blocks in I/O for the open-iscsi
> `replacement_timeout` (120 s) and the node can wedge (SSH banner timeout, kubelet `10250`
> refused). Drain and confirm the Longhorn volumes are detached before touching the runtime. If the
> node stalls, use the "Worker node hang: Longhorn iSCSI consumer stall" section in `CLUSTER-014`.
4. Bring node back and uncordon.

```bash
kubectl uncordon <node-name>
```

Verify:

```bash
kubectl get nodes
kubectl get pods -A -o wide | grep <node-name>
```

Rollback:

1. If drain is blocked by PDB, abort drain and re-open scheduling (`uncordon`).
2. If node unhealthy after maintenance, keep cordoned and migrate workloads.

## CLUSTER-012 Node Disk Pressure Response

<a id="runbook-cluster-012"></a>
Runbook ID: `CLUSTER-012`
Owner: Platform
Severity: `SEV-2`

Objective: Recover scheduling and workload health when nodes are tainted with disk pressure.

Procedure:

1. Identify impacted nodes and pods.

```bash
kubectl get nodes
kubectl describe node <node-name> | grep -i -E 'DiskPressure|taint'
kubectl get events -A | grep -i disk-pressure
```

2. Free disk space on affected nodes (logs, images, orphaned artifacts).
3. Verify kubelet and container runtime reclaim behavior.
4. If needed, drain and reboot node for cleanup.
5. Confirm taint removal and pod rescheduling.

Verify:

- Node condition `DiskPressure=False`.
- Pending pods are scheduled.
- Storage-related alerts clear.

Rollback:

1. If cleanup fails, cordon node and evacuate workloads.
2. Replace node using `CLUSTER-010` workflow.

## CLUSTER-014 Hung Node and etcd Quorum Loss Recovery

<a id="runbook-cluster-014"></a>
Runbook ID: `CLUSTER-014`
Owner: Platform
Severity: `SEV-1`

Objective: Recover the cluster API when one or more control-plane nodes hang while their kernels stay
alive, leaving etcd without quorum. The tell-tale sign is a node that answers at the network layer but
serves nothing, and an apiserver that answers `ServiceUnavailable` instead of refusing connections.

Preconditions:

- SSH access to the `gateway` host (OpenWrt, `10.0.0.1`) and to the cluster nodes.
- Physical access, or remote power control, for the hung nodes.
- You have not restarted the remaining healthy control-plane member.

> **Warning:** ICMP is not a liveness signal in this cluster. The `gateway` rejects WAN-to-LAN traffic
> by default and only forwards a whitelist, so `ping` from the home network fails even when every node
> is healthy. Read the next paragraph before drawing conclusions.

**Why the usual checks lie.** The `gateway` runs OpenWrt `fw4` with two zones: `lan` (the lab network)
and `wan` (your home network). All traffic from `lan` to `wan` is accepted; traffic from `wan` to `lan`
is rejected unless explicitly
allowed. The forwarding chain permits only:

| Direction | Destination | Port |
| --- | --- | --- |
| WAN → LAN | any lab host | TCP 22 |
| WAN → LAN | any lab host | TCP 80, 443 |
| WAN → LAN | `10.0.0.10` (kube-vip VIP) | TCP 6443 |
| WAN → LAN | `10.0.0.11` (node1) | TCP 8200 (Vault), 9091, 9092 (S3) |
| WAN → LAN | `10.0.0.69` | TCP 9094 (Kafka) |

Anything else reaches `jump reject_to_wan`. Consequences to keep in mind:

- **IPv4 ICMP echo is not forwarded.** A failing `ping` says nothing about node health. Only ICMPv6
  echo is accepted in the forward chain.
- **Only the VIP exposes `6443`.** `curl https://<node-ip>:6443` is blocked by the firewall, so it
  cannot be used to decide whether the apiserver is up.
- **Only `22` is open on every node.** SSH is the reliable per-node probe.

Confirm the live rule set rather than assuming it:

```bash
ssh gateway 'nft list chain inet fw4 forward_wan'
```

Procedure:

1. Confirm the lab interface is up on the gateway. `ping` is blocked, so check state, not reachability.

```bash
ssh gateway 'ip -o addr show br-lan; ip route'
```

Expect `inet 10.0.0.1/24` on `br-lan` and a `10.0.0.0/24` route. This distinguishes "the lab segment is
down" from "the cluster is down".

2. Probe every node over TCP 22 and classify the failure. The error text is the diagnosis:

```bash
for h in node1 node2 node3 node4 node5 node-hp-1 node-hp-2 node-hp-3; do
  printf '%-10s ' "$h"
  timeout 10 ssh -o BatchMode=yes -o ConnectTimeout=5 \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "$h" 'true' 2>&1 | tail -1
  echo
done
```

| Result | Meaning |
| --- | --- |
| Silent success | Node healthy |
| `Connection timed out during banner exchange` | **TCP connects but userspace is hung** — kernel alive, no sshd. This runbook. |
| `Connection refused` | Host alive, sshd not running |
| `No route to host` / connect timeout | Host down, or the link/segment is down |
| SSH works, node `NotReady`, k3s log `x509: certificate … is not yet valid` | Host up but its **clock is behind** after a long power-off — see "Returning a node after hours of downtime" below |

3. Confirm quorum loss from a surviving control-plane node.

```bash
ssh node3 'sudo -n k3s kubectl get nodes --request-timeout=10s'
```

`ServiceUnavailable: the server is currently unable to handle the request` means the apiserver is
running but etcd has no quorum. `Unable to connect` means the apiserver itself is unreachable.

```bash
ssh node3 'sudo -n journalctl -u k3s --since "-30 min" --no-pager \
  | grep -iE "etcd|quorum|leader|raft" | tail -20'
```

Look for `failed to publish local member to cluster through raft`, `is starting a new election`, and
`dial tcp <peer>:2380: i/o timeout` for each hung peer.

4. Identify who holds the API VIP. A hung node can keep answering ARP for `10.0.0.10`, which blackholes
the VIP even before failover is possible.

```bash
kubectl -n kube-system get lease plndr-cp-lock -o jsonpath='{.spec.holderIdentity}{"\n"}'
ssh node3 'ip -o addr show | grep 10.0.0.10'
```

5. Check power and thermal state on every Raspberry Pi. Under-voltage is the most common cause of this
hang, and it is invisible from Kubernetes.

```bash
make get-pi-status
```

Or per node:

```bash
ssh node2 'sudo -n vcgencmd get_throttled'
```

Decode the bitmap: bit 0 under-voltage now, bit 2 throttled now, bit 16 under-voltage has occurred,
bit 18 throttling has occurred. `0x50005` means the node is under-voltage and throttled right now.

6. **Do not restart the healthy control-plane member.** With three etcd members you need two, and the
   survivor holds the newest raft log. Restarting it removes the only copy that can serve the election.
7. Hard power-cycle only the hung nodes. There is no graceful path once userspace is frozen and no
   listener remains.
8. As each node returns, confirm quorum is restored.

```bash
ssh <survivor> 'sudo -n k3s kubectl get nodes --request-timeout=15s'
```

9. Confirm the VIP is bound to a live node.

```bash
kubectl -n kube-system get lease plndr-cp-lock -o jsonpath='{.spec.holderIdentity}{"\n"}'
kubectl -n kube-system get pods -o wide | grep kube-vip
```

10. Let Flux re-converge. Do not force reconciles. Kustomizations are ordered by `dependsOn`, so a long
    `DependencyNotReady` cascade is normal for several minutes.

```bash
flux get kustomizations -A --status-selector ready=false
flux get helmreleases -A --status-selector ready=false
```

> **Note:** `Could not load chart: failed to download archive: context deadline exceeded` on many
> HelmReleases during the cascade are stale messages recorded while the API was unavailable — not a new
> fault. Confirm the sources are healthy before chasing them: `flux get sources all -A
> --status-selector ready=false` should return nothing.

Verify:

```bash
kubectl get nodes
flux get kustomizations -A --status-selector ready=false
flux get helmreleases -A --status-selector ready=false
kubectl -n databases get clusters.postgresql.cnpg.io
```

Healthy signals: every node `Ready`; both `flux get` commands return no rows; CNPG clusters report
`Cluster in healthy state`; `make get-pi-status` shows no `throttled=0x...` with the "now" bits set.

Rollback:

1. If a power-cycled node does not come back, treat it as failed hardware and follow `CLUSTER-010`.
2. If quorum cannot be restored because a member's data is suspect, restore from backup per
   `CLUSTER-002`. Never delete or re-initialise etcd data to force an election.
3. If under-voltage persists after the node is up, replace the power supply or cable before returning it
   to service. A throttled control-plane node will hang again under load.

### Returning a node after hours of downtime

**The Raspberry Pis have no RTC.** A node that was powered off for hours boots with its clock frozen at
the moment it lost power, and `k3s` starts before NTP has corrected it. The node then rejects every
peer certificate issued after that timestamp:

```
Failed to authenticate request from 10.0.0.20:42454: [… failed: x509: certificate has expired or is
not yet valid: current time 2026-12-12T15:24:09Z is before 2026-12-13T08:52:25Z]
"Unable to authenticate the request" err="[invalid bearer token, service account token is not valid yet]"
```

The node stays `NotReady` while the apiserver keeps answering 401. This is **not** a certificate
problem — do not rotate or delete certs.

1. Confirm the clock, do not assume it.

```bash
ssh <node> 'date -u; timedatectl | head -3; sudo -n chronyc tracking | head -4'
```

`System time` far in the past plus `Reference ID: 00000000` means "not synced yet", not "broken".

2. Wait for `chrony` to step it. The `ricsanfre.ntp` role renders `makestep 1 3` and the nodes sync to
   `10.0.0.1` (`/etc/chrony/chrony.conf`), so chrony steps the clock upward within ~2 minutes of
   receiving three good samples (observed: a 22.8 h step at the third poll). Watch
   `sudo -n chronyc sources` for `^*` against `gateway.homelab.ricsanfre.com`.

3. If it has not stepped after ~10 minutes, force it, then restart the unit if it gave up early.

```bash
ssh <node> 'sudo -n chronyc makestep && sudo -n systemctl restart k3s'
kubectl get node <node>
```

4. Expect a short burst of churn **after** the rejoin: the raft log catch-up raises `slow_apply`
   (72/min observed against a 1.3 baseline) and leader-elected controllers restart for ~30–90 s with
   `Failed to renew lease … context deadline exceeded` and
   `server is currently unable to handle the request`. Let it settle; do not chase the individual
   controller restarts and do not reconcile in that window.

```bash
ssh node3 'sudo -n journalctl -u k3s --since "-15 min" --no-pager | grep -c "sending buffer is full"'
kubectl get --raw '/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query=sum(rate(etcd_server_slow_apply_total%5B5m%5D))*60'
```

Do **not** "fix" a long absence by removing the etcd member or deleting the `Node` object: a removed
member cannot be re-added (it needs a full k3s reinstall), and the raft-buffer warnings disappear on
their own as soon as the node rejoins.

References:

- `docs/_docs/openwrt.md#firewall` — gateway zones and the WAN-to-LAN whitelist.
- `ansible/group_vars/all.yml` — `default_gateway: 10.0.0.1` and `dns_server: 10.0.0.1`.
- `Makefile` — `get-pi-status` target.
- `CLUSTER-018` — post-boot ambient enrolment and pod health check.

**Incident record (2026-11-01).** `node2` and `node4` hung at the userspace level within minutes of
each other. Both answered ICMP but returned no SSH banner and did not answer etcd on `2380`, leaving
`node3` as the only member of three. The apiserver returned `ServiceUnavailable`, the VIP stayed ARP-answered by hung `node4`, and the
whole cluster appeared unreachable. `node3` reported `throttled=0x50005`; after recovery `node2`,
`node3` and `node4` all showed under-voltage history while `node5` was clean. Power-cycling `node2` and
`node4` while leaving `node3` running restored quorum and the VIP moved to `node3`. Flux re-converged
unaided. Follow-up: power delivery on the three control-plane Pis.

### Worker node hang: Longhorn iSCSI consumer stall

This is a **different** failure from the control-plane/etcd hang above: the API and quorum are
healthy, but a **worker** node with an attached Longhorn volume stalls when its local
`instance-manager`/engine (the iSCSI target) restarts.

- **Mechanism:** Longhorn v1 attaches the engine on the consumer's node; the engine's `tgtd` runs in
  the `instance-manager` pod (pod IP). When that pod/engine restarts, the target IP changes and the
  open-iscsi initiator cannot reconnect; it blocks I/O for `node.session.timeo.replacement_timeout`
  (120 s, open-iscsi default — **not** managed by Longhorn; see longhorn/longhorn#8382). The node
  stalls until the initiator gives up (observed 9–17 min) or is power-cycled.
- **Detection:** node `NotReady`; SSH banner timeout or commands hang; kubelet `10250` refused;
  `journalctl -k | grep -E 'session recovery|I/O error|iscsi'` shows `session recovery timed out
  after 120 secs`; `iscsid` connect failures to `:3260`; the node's `instance-manager` pod was
  recreated (new age) and the volume engine is `stopped`. Rule out memory pressure first
  (`node_memory_MemAvailable` healthy); this is an I/O stall, not OOM.
- **Recovery:** wait; do **not** power-cycle immediately. If it does not thaw after ~20–30 min,
  power-cycle. After the thaw, verify the `instance-manager`, the volume (`attached`/`healthy`) and
  the consumer pod; if the volume is corrupt, use the component runbook (`ELASTIC-001` for ES,
  `KEYCLOAK-008` for CNPG).
- **Prevention:** never restart `k3s-agent`/containerd (or otherwise restart the instance-manager)
  on a node with attached Longhorn volumes — stop/detach the consumers first, per `CLUSTER-011`.
  A k3s/containerd restart is a trigger (the 2026-12-11 and 2026-12-20 incidents also involved the
  embedded-registry/Spegel path: k3s #15029 — if `--server`/VIP is unreachable at k3s start, the
  P2P bootstrap is cancelled and the tracker loop leaks goroutines. Embedded-registry is disabled
  again until k3s #15174 ships in a release).
  Long-term: Longhorn v2 data engine or the upstream #8382 fix.

## CLUSTER-015 Raspberry Pi Under-Voltage and Power Triage

<a id="runbook-cluster-015"></a>
Runbook ID: `CLUSTER-015`
Owner: Platform
Severity: `SEV-3` (degraded node) or `SEV-2` when it affects a control-plane node

Objective: Confirm whether a Raspberry Pi node is running outside its power envelope, find which
cable, port or supply is responsible, and prove the fix with metrics instead of SSH sampling.

Preconditions:

- The `rpi_*` metrics are deployed (see [monitoring](../../docs/_docs/monitoring.md#raspberry-pi-power-monitoring)).
  Without them, step 1 falls back to `make get-pi-status`.
- Physical access to the chargers and the current port map in
  [hardware](../../docs/_docs/hardware.md#power-supply).
- The node is not a control-plane member that is already degraded; see `CLUSTER-014` first.

Procedure:

1. Read the signal per node. The kernel alarm is authoritative; a set bit in `get_throttled` whose
   "now" flag already cleared can still mean the rail was out of spec seconds ago.

```bash
PROM='kubectl -n kube-prom-stack get --raw /api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query'
$PROM?query=rpi_under_voltage_alarm
$PROM?query=rpi_arm_clock_hz
$PROM?query=rpi_throttled_bits
```

2. Interpret. `rpi_under_voltage_alarm: 1` means under-voltage is active right now and the firmware is
   capping the clock. Confirm the cap: a Pi 4 should reach 1.5-1.8 GHz under load and will sit at
   600 MHz while capped. `rpi_throttled_bits` in the 0x50000 range means the event is historical
   (occurred, not active) - typical after a cold boot, worth watching but not an incident.

3. Map the node to its charger and port in [hardware](../../docs/_docs/hardware.md#power-supply). Note
   the per-port rating: 3 A on ANIDEES ports 2-6, 2.4 A on the ANKER.

4. A/B the cable. Swap the suspect node's cable with a known-good node's cable that sits on a 3 A port,
   and re-read step 1 after ~10 minutes of normal load.

   - Flag follows the cable -> replace the cable.
   - Flag stays with the node -> continue.

5. A/B the port. Move the node to a free 3 A port on the other charger and repeat the measurement.

6. If a node still drops out on a known-good cable and a 3 A port, stop moving cables: use a dedicated
   official 5.1 V/3 A supply for it. The +0.1 V absorbs cable drop; 5.0 V supplies have no headroom.
   A node that still trips on a dedicated supply is suspect hardware (`CLUSTER-010`).

7. Do not restart the k3s service on a control-plane node while its alarm is active. Under-voltage is
   the mechanism behind the hangs in `CLUSTER-014`: the node answers TCP but never completes userspace
   startup.

Verify:

- `rpi_under_voltage_alarm` is `0` for 24 h on the affected nodes and `RaspberryPiUnderVoltage` is not
  firing.
- `rpi_arm_clock_hz` reaches its normal range under load, not a sustained 600 MHz.
- `make get-pi-status` reports `0x0`, or only the "occurred" bits after a boot.
- No new `RaspberryPiPowerMetricsMissing` or `NodeExporterScrapeFailing` alerts.

Rollback:

1. Cable and port changes are physical: reconnect the previous cable/port and re-measure.
2. If moving a control-plane node drops it out of etcd, follow `CLUSTER-014`. Restore quorum before
   continuing the triage.

References:

- [monitoring](../../docs/_docs/monitoring.md#raspberry-pi-power-monitoring) - collector, metrics, alerts.
- [hardware](../../docs/_docs/hardware.md#power-supply) - charger topology and port assignment.
- `Makefile` - `get-pi-status` target; `make get-pi-status`.
- `ansible/roles/rpi_metrics/` - the collector installed on the nodes.

**Incident record (2026-11-15).** After the 2026-11-14 shutdown, `node3` and `node4` reported
`throttled=0x50005` with `in0_lcrit_alarm=1` and were pinned at 600 MHz; they sat on ports rated 2.4 A
and 3 A respectively. The cluster was rewired with 50 cm pigtails (the inline ON/OFF switches were the
prime suspect) and `node2`-`node5` were moved to ANIDEES 3 A ports. After the rewiring all four nodes
read `0x0` with no kernel alarm and clocks of 1.4-1.8 GHz; `node5` recorded a single `0x50000` event
during cold boot, which is the expected inrush window.

## CLUSTER-016 Node Image Cache and Disk Headroom

<a id="runbook-cluster-016"></a>
Runbook ID: `CLUSTER-016`
Owner: Platform
Severity: `SEV-3` (proactive) or `SEV-2` when `nodefs.available` is below 10 % or `DiskPressure=True`

Objective: Reclaim node root-filesystem space from the container image cache **safely** — without
removing images a workload still needs, without breaking peer image distribution (Spegel), and
without losing images that cannot be re-pulled.

Preconditions:
- Node access through an ephemeral debug pod (or the Ansible runner):

```bash
kubectl debug node/<node> --image=busybox:1.36.1 --profile=sysadmin --attach=false -- sleep 3600
kubectl exec <debug-pod> -- chroot /host <command>
kubectl delete pod <debug-pod>
```

- `k3s crictl` and `k3s ctr` are available on the host (`/usr/local/bin`), and K3s points kubelet at
  `/etc/rancher/k3s/kubelet.config`.
- Confirm **which** filesystem is short. Longhorn data lives on the `/storage` LV on the x86 nodes;
  the pressure in this runbook is on the filesystem holding `/`.

Key facts:
- **Kubelet image GC is the supported mechanism.** Every 5 minutes, when usage reaches
  `imageGCHighThresholdPercent` (85), it removes least-recently-used unused images down to
  `imageGCLowThresholdPercent` (80), and only touches images unused for at least
  `imageMinimumGCAge` (2m). It skips images used by a container and images labelled
  `io.cri-containerd.pinned=pinned`. Kubernetes explicitly warns against external GC tools.
- **Spegel has no garbage collection.** The K3s embedded registry mirror (`embedded-registry: true`,
  local registry `:6443`, P2P `:5001`) depends entirely on kubelet GC. It only makes a cache miss
  cheaper: another node, or the upstream registry, serves the image. It is **not** a safe-delete API.
- **`crictl rmi --prune` ignores the pinned label** (containerd issue #9793). Never use it on a node
  that holds pinned images.
- Node-exporter labels the node as **`kubernetes_node`**, not `node` (in-cluster targets).

Procedure:

1. Measure and split the usage. The kubelet summary API and configz are read-only:

```bash
kubectl get --raw "/api/v1/nodes/<node>/proxy/stats/summary" \
  | jq '.node | {fs: .fs, imageFs: .runtime.imageFs}'
kubectl get --raw "/api/v1/nodes/<node>/proxy/configz" \
  | jq '.kubeletconfig | {imageGCHighThresholdPercent,imageGCLowThresholdPercent,imageMinimumGCAge,imageMaximumGCAge}'
kubectl get node <node> -o jsonpath='{range .status.conditions[*]}{.type}={.status} {end}{"\n"}'
```

`imageFs.usedBytes` is the image cache. If pod logs (`pods[].containers[].logs.usedBytes`) and
writable layers (`rootfs`) are small, images are the target.

2. **Preferred fix: let kubelet GC keep headroom, and pin what must survive.** Add the GC fields to
   the existing `k3s_kubelet_config` block in `ansible/vars/picluster.yml` (the `k3s` role writes it
   to `/etc/rancher/k3s/kubelet.config`), keeping the existing `shutdownGracePeriod*` fields, then
   roll the node per `CLUSTER-011`:

```yaml
k3s_kubelet_config: |
  apiVersion: kubelet.config.k8s.io/v1beta1
  kind: KubeletConfiguration
  shutdownGracePeriod: 30s
  shutdownGracePeriodCriticalPods: 10s
  imageGCHighThresholdPercent: 75
  imageGCLowThresholdPercent: 70
  # optional: also drop images unused for 7 days, regardless of disk usage
  imageMaximumGCAge: 168h
```

   **In Git since 2026-12-11** with these values, after the nodes reached 78-81 % (hp-1..3) and
   node5 67 %. They are written to `/etc/rancher/k3s/kubelet.config` by the k3s role and only read
   when `k3s-agent` starts, so they are **not live** until a node is rolled — and the OS patch
   playbook deliberately does not do that (it stays in the package/reboot domain). Treat a change
   here as its own node-by-node operation, `CLUSTER-011` ordering (workers first), because cycling
   the agent with Longhorn volumes attached is the iSCSI hazard this runbook is about:

   ```bash
   # per node, one at a time
   kubectl cordon <node>
   kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --timeout=10m
   # copy the k3s_kubelet_config block from ansible/vars/picluster.yml to
   # /etc/rancher/k3s/kubelet.config on the node, then:
   ssh <node> sudo systemctl restart k3s-agent
   kubectl wait --for=condition=Ready node/<node>
   kubectl uncordon <node>
   ```

   Prove the live values with:

   ```bash
   kubectl get --raw "/api/v1/nodes/<node>/proxy/configz" \
     | jq '.kubeletconfig | {imageGCHighThresholdPercent,imageGCLowThresholdPercent,imageMaximumGCAge}'
   ```

   Until that is done, the one-off `crictl rmi --prune` used on 2026-12-11 is the only reclaim — do
   not schedule it: on a node holding pinned images it removes them (see Key facts).

Kubelet then prunes on its own schedule and honours pins and in-use images.

3. Pin images that must never be pruned. Rollback and air-gapped images are the usual case:

```bash
# on the node
k3s ctr -n k8s.io images label <repo:tag> io.cri-containerd.pinned=pinned
k3s crictl inspecti <repo:tag> -o json | jq .status.pinned    # must print true
```

Remove a pin with `io.cri-containerd.pinned-` (trailing dash). Importing a tar with
`k3s ctr -n k8s.io images import <tar>` also pins it. Record the pinned set here or in the service
doc, because a pin is invisible in Git.

Known image to pin: `docker.io/ricsanfre/fluentd-aggregator:v1.18-debian-1` — the logging rollback
tag, no longer published on Docker Hub.

4. **Break-glass manual reclaim** — only when GC cannot run yet (for example, the config change is
   deferred). Build the list from **all** containers on the node (`crictl ps -a` includes exited
   ones), never from tags alone:

```bash
k3s crictl ps -a -o json      # imageRef / image  -> in use
k3s crictl images -o json     # candidates
```

Remove only images that are:
- not referenced by any container on the node (running **or** exited), and
- not pinned, and
- either present on another node (Spegel can serve it) or pullable from upstream.

Remove them individually, with a timeout above crictl's 2 s default:

```bash
k3s crictl --timeout 3m rmi <image-id>
```

Never use `crictl rmi --prune` on a node that holds pinned images. Spegel caveat: `crictl rmi`
removes the image reference and its unpacked snapshots; the compressed blobs can remain in
containerd's content store until GC, so a peer may still serve them briefly. Removing a per-node
duplicate is safe for in-use or public images; removing the **last** copy of a non-pullable image is
unrecoverable.

5. Decide what is safe. Be explicit about the limits:
- "Unused" only means "not referenced by a container on this node". The runtime cannot know about
  rollback tags, scaled-to-zero workloads, or images a future Job will need; pin those or keep them
  in a registry.
- There is no per-image cluster map. An image used by a workload is present on the node running it,
  and Spegel serves it from there. Check one node with `k3s crictl images | grep <ref>`; check a
  specific image on every node only when it matters.
- Spegel's metrics (`spegel_advertised_content_digests`) are aggregate counts, not a per-image node
  index.

Verify:
- `df -B1 /` shows the recovered free space; `node.fs` and `imageFs` in the summary dropped.
- Node is `Ready` with `DiskPressure=False`.
- No `Failed` / `ErrImagePull` / `ImagePullBackOff` events, and new pods on the node start (they may
  pull via Spegel).
- Spegel still advertises content:
  `kubectl get --raw "/api/v1/nodes/<node>/proxy/metrics" | grep spegel_advertised`.

Rollback:
1. Removed images are re-pulled on demand from a peer (Spegel) or upstream.
2. There is no undo for the last copy of an unpublished image. Restore it from the registry or
   backup, `k3s ctr -n k8s.io images import` it, and pin it (step 3).

See also:
- `CLUSTER-012` for active disk pressure and eviction.
- `CLUSTER-011` to drain a node before changing kubelet GC settings.

References:
- Kubernetes garbage collection: <https://kubernetes.io/docs/concepts/architecture/garbage-collection>
- Spegel FAQ (no built-in GC): <https://spegel.dev/docs/faq>
- K3s embedded registry mirror: <https://docs.k3s.io/installation/registry-mirror>
- containerd pinned images ignored by `crictl rmi --prune`: <https://github.com/containerd/containerd/issues/9793>

## CLUSTER-017 Live-Cluster OS Patch (Rolling)

<a id="runbook-cluster-017"></a>
Runbook ID: `CLUSTER-017`
Owner: Platform
Severity: `Maintenance`

Objective: Patch Ubuntu packages (including kernel and `linux-firmware`) on a **running** cluster
without ever taking etcd below quorum — one node at a time, workers before the control plane.

Preconditions:
- Cluster healthy: every node `Ready`, `flux get kustomizations -A` all `True`, 0 firing alerts.
- etcd 3/3 voters (`EtcdIsVoter=True` on node2/3/4).
- A maintenance window that avoids 02:30–04:00 UTC (CNPG barman 02:30/02:45 → restic 03:00 →
  Velero 04:00).
- The Ansible runner has `kubectl` and the prod kubeconfig (`~/.kube/config` inside the runner).
- `node1` (Vault/RustFS/DNS) is **out of scope** — a reboot re-seals Vault; use `VAULT-006`/`MINIO-005`
  in its own window. Its OS patch date is still tracked alongside the cluster nodes in the rolling
  status (`operational-status/prod/cluster-status.md` §4.x periodic maintenance).

Procedure:

1. If you want to validate on a single host first, canary the least critical worker:

   ```bash
   ./ansible-runner/ansible-runner.sh ansible-playbook os_patch_cluster.yml --limit node5
   ```

2. Run the rolling patch for the whole cluster:

   ```bash
   make os-patch-cluster
   ```

   The playbook (`ansible/os_patch_cluster.yml`) does, per node (`serial: 1`):
   - cordon the node (stops new scheduling);
   - `apt` refresh + `apt upgrade` (**no removals**);
   - drain **only if** `/var/run/reboot-required` exists, then reboot; k3s bundles kubelet and
     containerd, so a reboot-free apt upgrade cannot disrupt the pod runtime and the pods stay in place;
   - **headroom gate** after the drain (before rebooting) and again after the node returns and is
     uncordoned (before the next node): `tasks/os_patch_headroom_check.yml` waits for the rescheduled
     pods to start (60 s settle, then polls up to 10 min) and fails the run unless every node is
     `Ready`, no pod is `Pending`, and every worker other than the one being patched is below
     **90 % CPU / 85 % memory** (`kubectl top nodes`, actual usage). This exists because on
     2026-12-22 the drained x86 workloads (Elasticsearch, a Kafka broker, a CNPG instance) all
     landed on `node5` — a 4-core Pi already running the Longhorn instance-manager — pinning it at
     98 % CPU while the rollout continued. The node is left drained and cordoned, not rebooted, and
     the next node is untouched. Thresholds are the `os_patch_headroom_*` play vars in
     `os_patch_cluster.yml`; raise them only deliberately;
   - `kubectl wait --for=condition=Ready` then uncordon before the next node;
   - prune old kernels: keep the running kernel and its predecessor, purge the rest
     (`ansible/tasks/prune_old_kernels.yml`, flavour-aware, never the running one). Ubuntu leaves
     kernels behind — node5 had 11 versions (2.3 GB) on 2026-12-11 because unattended-upgrades
     stopped removing them in May and `apt-get autoremove` ignores manually-installed ones.

   Control-plane nodes get an extra pre-check: it **refuses to reboot a member unless the other two
   are `Ready`**, so etcd stays at 2/3 throughout. `any_errors_fatal` stops the run on the first
   failure — it never proceeds to the next node.

3. Do **not** use `make os-upgrade` on a live cluster: it upgrades and reboots all hosts in parallel.
   The guard in `update.yml` refuses it when a k3s service is active (override only with
   `make os-upgrade FORCE=1`).

4. Record the run in the rolling status (`operational-status/prod/cluster-status.md` §4.x periodic
   maintenance) — for every node patched: date, kernel before/after, pending package count. The next
   `OPS-003` healthcheck re-measures the dates from the host apt history
   (`/var/log/apt/history.log*`, last non-`unattended-upgrade` `apt-get … upgrade`).

Verify (per node, and again at the end):
- Node `Ready`; `kubectl get nodes` shows 3/3 control-plane members.
- `flux get kustomizations -A` returns to all `True`; 0 firing alerts.
- After a reboot, `uname -r` on the node matches the newly installed kernel.
- Longhorn 19/19 volumes `attached`/`healthy`.
- The headroom gate passed after every drained node: no `Pending` pods, workers under 90 % CPU /
  85 % memory (`kubectl top nodes` and `kubectl get pods -A --field-selector=status.phase=Pending`).
- Rolling status §4.x periodic-maintenance table updated with the run date and per-node result.

Rollback:
1. Package upgrades are not atomically reversible. apt keeps the previous kernel, so a node that fails
   to boot can be recovered by selecting the prior kernel in GRUB (`/boot/firmware`) or by reimaging
   with `make k3s-install`.
2. If a node does not return `Ready`, the run aborts and does not touch the next node. The node is
   left cordoned; uncordon it after fixing the cause. Follow `CLUSTER-014` before resuming; do not
   restart a healthy control-plane member to "unstick" it.
3. If the **headroom gate** aborts: the node is drained but not rebooted and left cordoned, and the
   next node is untouched. Do not raise the thresholds to get past it — let the cluster load settle
   or move load off the saturated node, then `kubectl uncordon <node>` (restores scheduling) and
   re-run the rollout when `kubectl top nodes` shows the workers under the thresholds again.

References:
- `ansible/os_patch_cluster.yml` — the rolling playbook; `ansible/tasks/os_patch_node.yml` — per-node steps.
- `ansible/tasks/os_patch_headroom_check.yml` — post-drain / post-reboot headroom gate.
- `ansible/update.yml` — provisioning-only updater (refuses on a live cluster).
- `CLUSTER-011` — cordon/drain procedure reused here.
- `VAULT-006`, `MINIO-005` — the node1 external-services maintenance window.
- `OPS-003` — tracks the OS patch last-run/next-due date for every node in the rolling status §4.x.

## CLUSTER-018 Post-Boot Ambient Enrolment and Pod Health

<a id="runbook-cluster-018"></a>
Runbook ID: `CLUSTER-018`
Owner: Platform
Severity: `SEV-2` (degraded services after a boot; `SEV-1` when PostgreSQL or Keycloak are down)

Objective: after a cold boot (whole cluster or one node), find pods that survived the reboot without
ambient redirection — or whose container never restarted cleanly — and recover them by recreating the
affected pods. The nodes report `Ready` throughout; the damage is at the pod/mesh layer.

Preconditions:

- `kubectl` with the `picluster-prod` context and `flux`.
- Every node `Ready` and the API serving. If not, use `CLUSTER-014` first.
- Do **not** restart `k3s-agent`/containerd on a node with attached Longhorn volumes (`CLUSTER-011`).

**Why this happens.** In ambient mode, istio-cni writes the in-pod rules when the pod sandbox is
created and reconciles existing sandboxes after it starts. On a cold boot the agent can start after
kubelet has already recreated the sandboxes; it then logs
`failed to reconcile inpod rules ... can't find netns for pod ... ns=<ns> name=<pod>`. A pod whose
sandbox survived the reboot can be left without redirection: its traffic is plaintext and the
destination ztunnel rejects it with
`connection closed due to policy rejection: explicitly denied by: istio-system/istio_converted_static_strict`.
A pod recreated after the agent started is configured by the CNI plugin and is fine.

Procedure:

1. Take the baseline and list the unhealthy pods.

```bash
kubectl get nodes
kubectl get pods -A --no-headers | awk '{split($3,a,"/"); if (a[1]!=a[2] || ($4!="Running" && $4!="Completed")) print}'
```

2. Scan every istio-cni agent for pods it could not reconcile since the boot.

```bash
for p in $(kubectl -n istio-system get pods -l k8s-app=istio-cni-node -o name); do
  kubectl -n istio-system logs "$p" --since=30m 2>&1 \
    | grep 'failed to reconcile inpod rules' \
    | sed -E "s#^.*ns=([^ ]+) name=([^ ]+).*#${p##*/}: \1/\2#"
done
```

The output is a **shortlist**, not a kill list. Restart only the pods that also show a symptom below.

3. Confirm the symptom. A shortlisted pod is broken when ztunnel shows its traffic denied, or shows no
   access at all for a pod that should be serving.

```bash
kubectl -n istio-system logs -l app=ztunnel --since=15m 2>&1 \
  | grep -E 'explicitly denied by|no healthy upstream'
```

| Signal | Meaning | Action |
| --- | --- | --- |
| `explicitly denied by: istio-system/istio_converted_static_strict` with the pod as source or destination | plaintext traffic from an un-enrolled pod | recreate the pod |
| no ztunnel access entry for a pod that should serve traffic | inbound redirection missing | recreate the pod |
| `no healthy upstream` for its service | the service has no ready endpoint | recreate the pod |
| access entries carrying `src.identity`/`dst.identity` | already in the mesh | leave it |

Service-level checks:

- CloudNativePG: `kubectl -n databases get clusters.postgresql.cnpg.io` shows `Ready=False`, the
  operator logs `while querying plugin identity: ... authentication handshake failed: EOF`, and no
  `postgres-*` instance pods exist.
- Keycloak: the pod can be `Ready` while the gateway gets `connection refused` on the destination
  ztunnel port `:15008`; OIDC returns 503.
- A pod outside the mesh (for example `otel`): the container runs but emits an empty log and fails its
  liveness port after a short run; recreate it.

4. Recreate the affected pods, one at a time, through the owning controller.

```bash
kubectl -n <ns> rollout restart deployment/<name>
kubectl -n <ns> rollout restart statefulset/<name>
kubectl -n <ns> delete pod <pod>            # only when no controller owns it
```

Recovery examples from 2026-12-12:

```bash
kubectl -n databases rollout restart deployment/cloudnative-pg
kubectl -n keycloak  rollout restart statefulset/keycloak
kubectl -n otel      delete pod -l app.kubernetes.io/name=opentelemetry-collector
```

Do not restart `k3s-agent`/containerd to force the CNI to re-read a netns on a node with attached
Longhorn volumes; that is the iSCSI stall trigger (`CLUSTER-011`, `CLUSTER-014`).

5. Let the dependants follow. CNPG recreates the instances on the existing PVCs and runs the missed
   barman backups; Keycloak reforms the Infinispan cluster; the Flux Kustomizations that were blocked
   on health checks (`keycloak-database`, `keycloak-app`, `keycloak-config`, `e-commerce-*`) return to
   `True` as their dependencies recover.

Verify:

```bash
kubectl -n databases get clusters.postgresql.cnpg.io
kubectl -n databases logs deploy/cloudnative-pg --since=5m | grep -c 'authentication handshake failed'
kubectl -n keycloak get pods
curl -sk -o /dev/null -w '%{http_code}\n' --resolve iam.homelab.ricsanfre.com:443:10.0.0.68 \
  https://iam.homelab.ricsanfre.com/realms/picluster/.well-known/openid-configuration
kubectl -n otel logs -l app.kubernetes.io/name=opentelemetry-collector --tail=5
flux get kustomizations -A --status-selector ready=false
```

Healthy: both CNPG clusters `Cluster in healthy state`; the handshake count is `0`; Keycloak 2/2 and
OIDC `200`; otel logs non-empty; `flux get` returns no rows; no `KubePodNotReady` /
`KubePodCrashLooping` for the affected pods.

Rollback:

1. There is no manifest change: the pods are recreated by their controllers. If a stateful pod does
   not return, follow `KEYCLOAK-006`/`KEYCLOAK-008` (Keycloak) or the component runbook for the
   affected database, and check the PVC/volume before recreating it again.
2. If the CNI agent itself is unhealthy (restarts, `Ready=False`), treat it as a node problem and use
   `CLUSTER-014`. Do not restart the node's runtime while Longhorn volumes are attached.

References:

- `CLUSTER-011` — planned drain/maintenance; do not restart the runtime with attached volumes.
- `CLUSTER-014` — node/API recovery and the Longhorn iSCSI caveat.
- `CLUSTER-015` — under-voltage triage (a power dip is a common boot trigger).
- `KEYCLOAK-006`, `KEYCLOAK-008` — Keycloak Flux and CNPG checks.
- `OPS-003` — full healthcheck sweep.

**Incident record (2026-12-11/12).** Two cold boots produced the same pattern. On 12-12 the CNI agent
started ~4 min after kubelet recreated the sandboxes and logged the failure for `cloudnative-pg`,
`keycloak-1` and several Kafka/Mongo pods. The CNPG operator's egress was plaintext, the barman-cloud
plugin's ztunnel rejected it, and both PostgreSQL clusters went `Ready=False` with the instance pods
absent; Keycloak lost its ztunnel inbound and returned OIDC 503. Separately, `otel-collector` (outside
the mesh) had a stale sandbox: 0-byte log and a dead `:13133`. Restarting `deploy/cloudnative-pg` and
the `keycloak` StatefulSet, and recreating the otel pod, restored all three. The rest of the shortlist
(Kafka entity operator/exporter, MongoDB) was already healthy and was left alone.

**Upstream note.** The ordering race is in the CNI agent's post-boot reconciliation, not in this
repository. It is fixed upstream by istio/istio#61183 (merged 2026-11-20), backported in #62923
(release-1.31) and #62924 (release-1.32) and shipped in Istio 1.32.1; tracking issue #60882 was
closed 2026-12-03. The CNI agent now re-checks an enrolled pod's network namespace when its IPs
change and re-enrols it on a mismatch. This cluster runs Istio 1.32.2, so the fix is deployed; keep
this check in the post-boot routine until the next cold boot confirms it. Two residual cases stay
watch-only: `AMBIENT_RECONCILE_ENROLLMENT_INTERVAL` (disabled by default) covers a same-IP netns
replacement or an add that never reached the agent, and istio/istio#63237 (same-IP sandbox
recreation) is still open upstream.

## CLUSTER-019 Control-Plane k3s Self-Restart Cascade

<a id="runbook-cluster-019"></a>
Runbook ID: `CLUSTER-019`
Owner: Platform
Severity: `SEV-1`

Objective: Recognise and safely ride out the 4 GB control-plane memory-pressure cascade where one
or more k3s servers exit with status 1 after controller lease renewals time out under an etcd
slow-apply storm, and systemd restarts them automatically.

Preconditions:
- SSH access to `node2`, `node3`, `node4` and `kubectl --context picluster-prod`.
- A Longhorn/etcd backup or the incident timeline is not required to recover: the expected path is
  automatic recovery by systemd.
- Do **not** remove an etcd member, delete a `Node` object or etcd data, or deliberately restart the
  remaining healthy control-plane member during the window.

Procedure:

1. Confirm the nodes themselves are up (this is a k3s process restart, not a hung node or reboot).

```bash
for h in node2 node3 node4; do
  echo "== $h"
  ssh "$h" 'uptime; date -u; sudo -n vcgencmd get_throttled; ps -eo pid,lstart,etime,comm | grep k3s-server'
done
```

Expect unchanged node uptime, `throttled=0x0` (no active throttling), and a recent `k3s-server`
start time on the affected node(s). A node that accepts SSH but is stuck elsewhere is `CLUSTER-014`.

2. Confirm the cascade signature in the k3s journal: lease renewal failures followed by exit
   `status=1` and a systemd restart.

```bash
for h in node2 node3 node4; do
  echo "== $h"
  ssh "$h" 'sudo -n journalctl -u k3s --since "-20 min" --no-pager \
    | grep -E "Failed to renew lease|leaderelection lost|Main process exited|Starting k3s" | tail -20'
done
```

Signals: `Failed to renew lease ... context deadline exceeded` for `kube-controller-manager` or
`k3s-cloud-controller-manager`, `leaderelection lost/stopped`, `k3s.service: Main process exited,
code=exited, status=1/FAILURE`, then `Starting k3s`. `apply request took too long` warnings in the
same window confirm the etcd-side pressure.

3. Measure the pressure and watch the leader. Expect `slow_apply` far above the ~1.3/min baseline
   (hundreds to >1000/min observed), leader changes, high load and CP `MemAvailable` near or below
   ~1 GiB.

```bash
P='/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query='
kubectl --context picluster-prod get --raw "${P}sum(rate(etcd_server_slow_apply_total%5B5m%5D))*60"
kubectl --context picluster-prod get --raw "${P}etcd_server_is_leader"
kubectl --context picluster-prod get --raw "${P}increase(etcd_server_leader_changes_seen_total%5B15m%5D)"
kubectl --context picluster-prod get --raw "${P}node_load1%7Binstance%3D~%2210.0.0.(12%7C13%7C14):9100%22%7D"
kubectl --context picluster-prod get --raw "${P}node_memory_MemAvailable_bytes%7Binstance%3D~%2210.0.0.(12%7C13%7C14):9100%22%7D"
```

4. Let systemd finish the restarts. Do not run Flux reconciles, PR merges, pod rollouts or other
   API-heavy work while `slow_apply` is elevated; those add the load that keeps the cascade going.
   Poll lightly instead.

```bash
kubectl --context picluster-prod get nodes
kubectl --context picluster-prod get pods -A --no-headers \
  | awk '{split($3,a,"/"); if (a[1]!=a[2] && $4!="Completed") print}'
flux --context picluster-prod get kustomizations -A | awk 'NR==1 || $5!="True"'
```

5. Watch the decay once every k3s server has restarted fresh. `slow_apply` should fall to single
   digits per minute within a few minutes, the leader should stay put and loads should drop to the
   usual 1–4. The `etcdMemberCommunicationSlow` alerts are 5-minute-window residuals from the leader
   churn; let them clear before closing.

```bash
kubectl --context picluster-prod get --raw \
  '/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query=ALERTS{alertstate="firing"}'
```

6. If k3s restarts repeatedly on the same node, the API stays unavailable, or a node never returns,
   stop treating it as a self-limiting cascade: follow `CLUSTER-014` for quorum/API recovery or
   escalate. Before any manual intervention capture the evidence (per-process memory and the API
   request mix).

```bash
ssh <node> 'ps -eo pid,rss,etime,comm | grep k3s-server'
ssh <node> 'free -m; cat /proc/loadavg'
kubectl --context picluster-prod get --raw \
  '/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query=sum%20by%20(resource%2Cverb)%20(rate(apiserver_request_total%5B2m%5D))'
```

7. Do not merge or reconcile batches until the cascade signature is quiet: `slow_apply` is near
   baseline (well under ~10/min), there are no firing or pending cascade alerts
   (`etcdMemberCommunicationSlow`, `etcdHighCommitDurations`, `etcdMembersDown`,
   `KubeAPIErrorBudgetBurn`, `KubeClientErrors`), and there has been no k3s restart or etcd leader
   change in the last 15–30 minutes. Treat memory as a floor, not a per-node target: the 4 GB
   control planes run `k3s-server` at ~1.7–2.3 GiB RSS (`GOMEMLIMIT=2400MiB`), 24 h averages are
   ~0.9–1.4 GiB `MemAvailable` (minima ~0.6–0.7 GiB), and the node holding the
   kube-controller-manager/kube-scheduler/cloud-controller-manager leader leases normally sits at
   0.8–1.2 GiB. Require no CP node below ~0.8 GiB and no rapid drop (>~300 MiB in 15 min), and do not
   wait for every node to exceed 1.2 GiB — that is only the post-restart state. Then resume normal
   work one PR per settle cycle, and pause again if `slow_apply` rises above ~10/min, any CP drops
   under ~0.8 GiB, or pending cascade alerts return.

Verify:

```bash
kubectl --context picluster-prod get nodes
kubectl --context picluster-prod get --raw \
  '/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query=sum(rate(etcd_server_slow_apply_total%5B5m%5D))*60'
kubectl --context picluster-prod get --raw \
  '/api/v1/namespaces/kube-prom-stack/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query=etcd_server_has_leader'
```

Healthy: 7/7 nodes `Ready`; `slow_apply` near the ~1.3/min baseline (well under 10/min); etcd 3/3
`has_leader=1` with no leader changes over the last 15 minutes; no new k3s process start times; no
firing or pending cascade alerts; no CP node below ~0.8 GiB `MemAvailable` and no rapid decline (the
leader-lease node may sit at 0.8–1.2 GiB; >1.2 GiB is only expected right after a restart); all
Kustomizations `True`; the residual `etcdMemberCommunicationSlow` alerts cleared.

Rollback:

1. There is no manifest change; systemd (`Restart=always`) is the recovery mechanism. If k3s exits
   more than twice on a node in 10 minutes or the API is unavailable, switch to `CLUSTER-014` and
   escalate. Never delete etcd data or a member to force an election.
2. If a node does not return after systemd retries, treat it as a node/power problem
   (`CLUSTER-014`, `CLUSTER-015`), not as a k3s configuration problem.

References:

- `CLUSTER-014` — hung node, etcd quorum loss and the post-rejoin `slow_apply` burst.
- `CLUSTER-015` — under-voltage and throttling triage (rule out active power faults first).
- `OPS-003` — healthcheck sweep and CP/RSS measurements.
- `operational-status/prod/incidents/2026-12-07-k3s-self-restart-cascade.md` and
  `operational-status/prod/incidents/2026-12-19-k3s-self-restart-cascade.md` — incident records.

**Incident record (2026-12-07 and 2026-12-19).** The 4 GB control-plane Pis run embedded etcd,
apiserver and kubelet in one process on a USB-bridged SSD. Under post-boot or merge/reconcile load,
memory headroom fell to ~0.8 GiB, `slow_apply` spiked (72/min on 12-07; **1345/min on 12-19**), the
etcd warning-log flood added disk/CPU pressure, controller lease renewals timed out and k3s exited
`status=1`. On 12-19 node4 restarted 09:24:19, node2 exited 09:29:19 (systemd restart 09:29:24) and
node3 restarted 09:30:39; the leader moved node4→node2→node3→node2. Once all three were fresh,
`slow_apply` fell to ~5/min and loads 1.9–3.0 within minutes. No node rebooted; no throttling; no
data-bearing pods or the Elasticsearch pod restarted (some controllers did). The dominant memory
consumer is `k3s-server` (single Go process: apiserver + etcd + kubelet + controllers; ~1.7–2.3 GiB
RSS, heap in use ~0.8–1.6 GiB; the node holding the controller leader leases has the largest heap).
Capture per-process RSS on recurrence. Note: a k3s restart temporarily drops the process to ~0.2 GiB
RSS and pushes `MemAvailable` to 1.8–2.9 GiB; that post-restart state is not the steady state.
