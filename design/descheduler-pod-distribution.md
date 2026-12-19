# Descheduler — Cluster Pod Distribution

Design and configuration of the Kubernetes descheduler in the Pi Cluster, including the metrics-server prerequisite changes required for reliable operation.

## Overview

The descheduler is a Kubernetes component that monitors node utilization and evicts pods from over-utilized nodes so they can be rescheduled onto under-utilized ones. It addresses a fundamental limitation of the default kube-scheduler: the scheduler makes a point-in-time decision at pod creation and never re-evaluates pod placement. Over time, workloads drift toward nodes that score higher by the scheduler's percentage-based ranking, creating hot spots.

### Why the scheduler alone isn't enough

The cluster has a **hybrid architecture** — three x86 nodes (16GB RAM each) and four ARM64 nodes (8GB each). The Kubernetes default scheduler uses `NodeResourcesLeastAllocated` scoring, which ranks nodes by *percentage* of free resources:

| Factor | x86 node (node-hp-2, 16GB) | ARM node (node5, 8GB) |
|--------|---------------------------|----------------------|
| Platform service baseline | ~5GB allocated | ~2GB allocated |
| Free memory (absolute) | ~11GB | ~6GB |
| Free memory (percent) | 68% | 74% |
| Scheduler score | **lower** | **higher** |

The ARM nodes carry less platform overhead so their *percentage* free is higher — even though x86 nodes have more absolute capacity. The scheduler preference for higher-percentage-free nodes, combined with a complete absence of spreading constraints, means workload pods pile onto ARM nodes until they melt, while x86 nodes sit nearly idle.

The descheduler fixes this by evicting pods off **overcommitted** nodes, measured as committed
resource requests rather than live usage, and letting the scheduler place them again. Requests, not
usage, is the signal that matters for placement pressure — see
[LowNodeUtilization](#lownodeutilization) for why that distinction is load-bearing here.

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    kube-scheduler                        │
│  Places pods initially (percentage-based scoring)        │
└────────────────────┬────────────────────────────────────┘
                     │ pods land on "best" node at creation
                     ▼
┌─────────────────────────────────────────────────────────┐
│                 Cluster Nodes                            │
│  node-hp-1/2/3 (x86, 16GB)  node5 (ARM64, 8GB)         │
│  node2/3/4 (ARM64, control-plane, tainted)              │
└────────┬────────────────────────┬───────────────────────┘
         │                        │
         │  kubelet metrics        │  evict pods
         │  (every 30s)            │
         ▼                        │
┌─────────────────────┐           │
│   metrics-server    │           │
│  (kube-system)      │──────────▶│
│  25s scrape timeout │  provides │
│  30s resolution     │  actual   │
└─────────────────────┘  metrics  │
                                  │
                         ┌────────┴──────────────┐
                         │     descheduler        │
                         │    (kube-system)       │
                         │  Deployment, 5m cycle  │
                         │                        │
                         │  LowNodeUtilization:   │
                         │   thresholds:   60%    │
                         │   targetThresh: 90%    │
                         │   (requests, not usage)│
                         │                        │
                         │  RemoveDuplicates      │
                         └────────────────────────┘
```

### Component relationship

1. **metrics-server** scrapes kubelet metrics from every node and exposes them via the `metrics.k8s.io/v1beta1` API
2. **descheduler** runs a balance cycle every 5 minutes and classifies each node from the pods' **requests** against allocatable (see [LowNodeUtilization](#lownodeutilization))
3. Descheduler compares each node's committed requests against the configured thresholds to classify nodes
4. Pods on overutilized nodes are evicted (respecting protections: system-critical, PVCs, DaemonSets)
5. kube-scheduler reschedules evicted pods onto valid nodes

## Metrics-server configuration

`metrics-server` is a cluster-wide prerequisite here (HPA CPU targets such as `fluentd`, `kubectl top`,
dashboards). The descheduler's own classification does not read it — it is request-based, see
[LowNodeUtilization](#lownodeutilization). The default metrics-server configuration was insufficient
for this cluster:

### Problem: stale metrics on busy nodes

When a node hits high CPU utilization (e.g., node6 at 99%), its kubelet becomes unresponsive to metrics scrape requests within the default 10-second timeout. The metrics-server logs:

```
E0613 09:56:58 scraper.go:147] "Failed to scrape node, timeout to access kubelet"
  node="node6" timeout="10s"
```

This creates a **death spiral**:

```
node6 CPU at 99%
  → kubelet can't respond within 10s
  → metrics-server returns stale metrics (e.g., 45% CPU instead of 99%)
  → descheduler classifies node6 as "appropriately utilized" (below 50%)
  → no pods evicted from node6
  → node6 stays at 99% CPU
  → repeat forever
```

Additionally, when the metrics-server blocks on timeout for one node, the scrape cycle backs up and other nodes' metrics go stale too — causing the descheduler to see phantom spikes on idle nodes.

### Fix: increased scrape timeout

**File:** `kubernetes/platform/metrics-server/app/base/values.yaml`

```yaml
args:
  - --kubelet-request-timeout=25s   # default 10s → 25s (gives busy kubelets time)
  - --kubelet-insecure-tls          # K3s kubelets use self-signed certs
  - --metric-resolution=30s         # must be strictly > kubelet-request-timeout
```

**Constraint:** metrics-server enforces `metric-resolution > kubelet-request-timeout`. Setting both to 30s causes a panic:

```
panic: metric-resolution should be larger than kubelet-request-timeout
```

**HelmRelease:** `kubernetes/platform/metrics-server/app/base/helm.yaml`
- Chart: `metrics-server` v3.13.0 from `https://kubernetes-sigs.github.io/metrics-server`
- Target namespace: `kube-system`

## Descheduler configuration

### Deployment

**Flux Kustomization:** `kubernetes/clusters/prod/infra/descheduler-app.yaml`
- Path: `./kubernetes/platform/descheduler/app/overlays/prod`
- Target namespace: `kube-system`
- Prune and wait enabled

**HelmRelease:** `kubernetes/platform/descheduler/app/base/helm.yaml`
- Chart: `descheduler` v0.37.0 from `https://kubernetes-sigs.github.io/descheduler`
- Mode: `Deployment` (continuous, not CronJob)
- Interval: every 5 minutes
- Leader election: enabled (required for Deployment mode)

### Descheduler policy

**File:** `kubernetes/platform/descheduler/app/base/values.yaml`

```yaml
deschedulerPolicyAPIVersion: descheduler/v1alpha2
deschedulerPolicy:
  maxNoOfPodsToEvictPerNode: 3
  profiles:
    - name: default
      pluginConfig:
        - name: DefaultEvictor
          args:
            nodeFit: true        # See "nodeFit and control-plane taints" below
            nodeSelector: "kubernetes.io/role=worker"  # fit-check only against workers
            minPodAge: 30m       # never re-evict a freshly recreated pod
            evictSystemCriticalPods: false
            evictLocalStoragePods: false
            podProtections:
              defaultDisabled:
              - PodsWithLocalStorage
              extraEnabled:
              - PodsWithPVC      # Don't evict pods with PersistentVolumeClaims
            namespaceLabelSelector:   # Never evict from cluster-critical namespaces
              matchExpressions:
              - key: kubernetes.io/metadata.name
                operator: NotIn
                values: [kube-system, cert-manager, flux-system, longhorn-system]
        - name: LowNodeUtilization
          args:
            thresholds:          # Node is "underutilized" below these values
              cpu: 80
              memory: 60
              pods: 50
            targetThresholds:     # Node is "overutilized" above these values
              cpu: 90
              memory: 70
              pods: 60
        - name: RemoveDuplicates
      plugins:
        balance:
          enabled:
          - RemoveDuplicates
          - LowNodeUtilization

### Strategies

#### LowNodeUtilization

Identifies overutilized and underutilized nodes, then evicts pods from overutilized nodes so they can
be rescheduled onto underutilized ones.

Utilization is computed from pod **resource requests**, not from live usage: the policy sets no
`metricsProviders`, so the descheduler defaults to the scheduler's own view of the node. This is the
right signal for placement pressure, but it means a node can be "overutilized" while idling — on
2026-11-21 `node-hp-1` sat at 81% of CPU requests but 38% of actual CPU.

| Parameter | Value | Meaning |
|-----------|-------|---------|
| `thresholds.cpu` | 80% | Node below 80% CPU requests → underutilized (eviction target) |
| `thresholds.memory` | 60% | Node below 60% memory requests → underutilized |
| `thresholds.pods` | 50% | Node below 50% pod capacity → underutilized |
| `targetThresholds.cpu` | 90% | Node above 90% CPU requests → overutilized (eviction source) |
| `targetThresholds.memory` | 70% | Node above 70% memory requests → overutilized |
| `targetThresholds.pods` | 60% | Node above 60% pod capacity → overutilized |

Nodes between the two sets are "appropriately utilized" and left alone. A node is overutilized when
**any** dimension exceeds its target and underutilized only when **every** dimension is below its
threshold.

`targetThresholds.cpu` was raised from 80% to 90% on 2026-11-21. At 80%, both x86 workers were
permanently over target (81% and 85-87% of CPU requests) while running at 38-43% actual CPU, so every
5-minute cycle evicted 3 pods from each of them — 195 evictions in four hours, including the
cert-manager webhook, the CNPG operator and `tempo-ingester` — and the scheduler placed them back on
the same nodes. Over-reservation is not pressure; do not lower the target back.

**2026-12-19 — the request-less eviction loop.** The descheduler was evicting the same six pods
every 5 minutes and never moving any load. Four things combined:

1. **Zero-request candidates win the sort.** `LowNodeUtilization` sorts removable pods by priority,
   then QoS. The worker pods with no resource requests (BestEffort) come first, so the per-node cap
   (`maxNoOfPodsToEvictPerNode: 3`) was always spent on them. Evicting a 0m pod removes 0m of
   requests from the node, so the node stayed above target and the cycle repeated.
2. **No destination check.** `nodeFit: false` let the descheduler evict pods without any worker able
   to take them, and the recreated 0-request pods went back to the same hp nodes (no resource reason
   to move).
3. **The only usable target ran out of headroom.** node5 (59% CPU requests) was the only schedulable
   underutilized node; at `thresholds.cpu: 60` it absorbed ~30m of requests and stopped being a
   target. The three tainted control-plane nodes are always classified underutilized (the classifier
   only skips `spec.unschedulable`, not NoSchedule taints), and once only they remained,
   `PodToleratesTaints` skipped every eviction. Raising `thresholds` to **80/60/50** (cpu/memory/pods)
   gives node5 ~830m of CPU-request headroom plus memory and pod-count room for the pods that move
   onto it, enough to bring hp-1 (94%) and hp-2 (92%) below 90%.
4. **Missing requests made the workload invisible.** The BestEffort controllers/exporters on the
   workers were given requests in the same change so evicting them actually lowers node usage and
   so kube-scheduler prefers node5 on rollout.

`longhorn-system` was added to `namespaceLabelSelector`: Longhorn instance-managers
(priority 1e9, ~480m CPU request each) and the CSI controllers are otherwise evictable once the
lower-priority candidates are exhausted. `minPodAge: 30m` prevents back-to-back cycles from
re-evicting a recreated pod. `nodeFit` is now enabled — see below.

#### RemoveDuplicates

Ensures no two pods belonging to the same owner (ReplicaSet, StatefulSet, Job) run on the same node. This spreads single-replica deployments across nodes when multiple services share a common label or when multi-replica workloads get co-located.

### Pod protections (DefaultEvictor)

The descheduler will **not** evict:

| Protection | Reason |
|------------|--------|
| `system-cluster-critical` priority | Control-plane stability |
| DaemonSet pods | One-per-node by design |
| Pods with PVCs (`PodsWithPVC`) | Avoid storage disruption |
| Pods with local storage (`PodsWithLocalStorage`) | Prevent data loss |
| Mirror pods | Kubelet-managed |
| Static pods | Kubelet-managed |
| Pods in `kube-system`, `cert-manager`, `flux-system` | Webhook, GitOps and CNI helpers must stay up (`namespaceLabelSelector`; v1alpha2 has no `excludedNamespaces`) |

### nodeFit and control-plane taints

`nodeFit: true` with `DefaultEvictor.nodeSelector: "kubernetes.io/role=worker"`.

An earlier revision ran with `nodeFit: false` because the fit check was believed to evaluate every
node, including the control-plane nodes (node2/3/4) tainted with
`node-role.kubernetes.io/control-plane:NoSchedule`. That was wrong: in v0.37 `PreEvictionFilter`
calls `nodeutil.ReadyNodes(..., args.NodeSelector)` and then `nodeutil.PodFitsAnyOtherNode()`, which
checks the scheduler predicates (requests, taints, node selector, inter-pod anti-affinity) against
the filtered node list, skipping the pod's current node. Every worker node carries
`kubernetes.io/role=worker`, so the selector keeps hp-1/2/3 and node5 and drops the tainted
control-plane nodes. Eviction now only happens when the pod could actually fit on another worker.

`nodeFit: true` compares **requests**, so it only works once the eviction candidates declare
requests (see the 2026-12-19 change above).

## Files

| File | Purpose |
|------|---------|
| `design/adr/0010-descheduler-for-pod-distribution.md` | Architecture Decision Record |
| `kubernetes/platform/descheduler/app/base/helm.yaml` | HelmRepository + HelmRelease |
| `kubernetes/platform/descheduler/app/base/values.yaml` | Descheduler policy and configuration |
| `kubernetes/platform/descheduler/app/base/kustomization.yaml` | Kustomize base |
| `kubernetes/platform/descheduler/app/base/kustomizeconfig.yaml` | Name reference config |
| `kubernetes/platform/descheduler/app/overlays/prod/kustomization.yaml` | Prod overlay (namespace: kube-system) |
| `kubernetes/platform/descheduler/app/overlays/prod/helm-patch.yaml` | Adds overlay values ConfigMap ref |
| `kubernetes/platform/descheduler/app/overlays/prod/values.yaml` | Prod-specific values |
| `kubernetes/platform/descheduler/app/overlays/dev/kustomization.yaml` | Dev overlay (replicas: 0, disabled in k3d) |
| `kubernetes/platform/descheduler/app/overlays/dev/values.yaml` | Dev values |
| `kubernetes/clusters/prod/infra/descheduler-app.yaml` | Flux Kustomization CR |
| `kubernetes/platform/metrics-server/app/base/values.yaml` | Metrics-server args (25s timeout, 30s resolution) |

## Troubleshooting

### All pods skipped with "doesn't tolerate node taint"

The underutilized nodes include tainted control-plane nodes. Verify with:

```bash
kubectl logs -n kube-system deployment/descheduler | grep "Node has been classified"
```

Control-plane nodes are never evicted from (they are in no `namespaceLabelSelector` candidate set and
are tainted), but they are still classified as underutilized because the classifier only skips
`spec.unschedulable` nodes, not NoSchedule taints. When the only underutilized nodes left are the
tainted control-plane ones, `PodToleratesTaints` skips every candidate and nothing is evicted.

Do **not** set `nodeFit: false` to work around this. Check that an untainted worker (node5 or an hp
node) actually meets every `thresholds` dimension (keeping `thresholds` at cpu/memory/pods 80/60/50
gives node5 enough headroom), and that the `DefaultEvictor.nodeSelector` selects worker nodes.

### Descheduler doesn't detect overutilized nodes

Check that the metrics-server is successfully scraping all nodes:

```bash
kubectl logs -n kube-system deployment/metrics-server | grep "Failed to scrape"
```

If timeouts appear, increase `--kubelet-request-timeout` (ensuring it remains strictly less than `--metric-resolution`).

### Verifying descheduler operation

```bash
# See node classification
kubectl logs -n kube-system deployment/descheduler | grep "classified"

# See eviction decisions
kubectl logs -n kube-system deployment/descheduler | grep "Evicting\|evicted"

# Check HelmRelease health
flux get helmrelease -n kube-system descheduler
```
