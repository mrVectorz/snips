# Install the health agents

Use the spoke context and GPU Operator baseline from [setup](01-foundation.md).
Both examples are monitoring-only. Before installing, confirm that the
expected host paths, node selectors, SCC permissions and chart image
architectures match your deployment. Use the tested ARM64 pins on ARM64.
For other architectures, verify the vendor image and repin each overlay.

## NVSentinel GPU and syslog monitoring

The example uses NVSentinel 1.32.0, `STORE_ONLY` observations, an existing
DCGM HostEngine and the Prometheus connector. The node journal is expected
at `/var/log/journal` on every selected node. Confirm your OS journald
configuration first. The profile disables action controllers, Kubernetes
condition writes and the optional event stores. Syslog and GPU monitor
observations are available through metrics and component logs. See the
[NVSentinel release documentation](https://docs.nvidia.com/nvsentinel/v1.32.0/getting-started/overview).

```bash
umask 077
D=$(mktemp -d)
mkdir "$D/nvsentinel"
cp nvsentinel/kustomization.yaml "$D/nvsentinel/"
helm template nvsentinel oci://ghcr.io/nvidia/nvsentinel --version v1.32.0 \
  --namespace nvsentinel-observe --kube-version 1.35.8 \
  -f nvsentinel/values.yaml > "$D/nvsentinel/chart.yaml"
oc kustomize "$D/nvsentinel" > "$D/nvsentinel-rendered.yaml"
spoke apply --dry-run=client -f "$D/nvsentinel-rendered.yaml" -o name
```

Review the render for absent action workloads, no GPU requests and
`STORE_ONLY` on monitor containers. Review chart-provided RBAC, especially
the connector. The reference lab removed unused connector permissions for
`nodes/status`, `events` and `pods/eviction`; the overlay includes that
reduction. Stop for collisions with an existing release or cluster-scoped
object. Use the following ACLs only after reviewing root host access.
For each distinct pod template, create a temporary Pod manifest from its
`spec.template`, then use `oc adm policy scc-subject-review` with that
template's actual ServiceAccount. Confirm the expected SCC in
`status.allowedBy` before installing.

```bash
spoke create --dry-run=server -f nvsentinel/access.yaml -o name
spoke create -f nvsentinel/access.yaml
spoke -n nvsentinel-observe create --dry-run=client -f "$D/nvsentinel-rendered.yaml" -o json |
  jq -s '[.[] | if .kind=="List" then .items[] else . end
    | select(.kind=="DaemonSet" or .kind=="Deployment")
    | {apiVersion:"v1",kind:"Pod",
       metadata:(.spec.template.metadata + {name:(.metadata.name|gsub("[.]";"-")),namespace:"nvsentinel-observe"}),
       spec:.spec.template.spec}]' > "$D/nvsentinel-pods.json"
jq -c '.[]' "$D/nvsentinel-pods.json" | while IFS= read -r pod; do
  sa=$(jq -r '.spec.serviceAccountName // "default"' <<< "$pod")
  printf '%s\n' "$pod" | spoke -n nvsentinel-observe adm policy scc-subject-review \
    -u "system:serviceaccount:nvsentinel-observe:$sa" -f - -o json |
    jq -e '.status.allowedBy'
done
```

The lab used the dedicated SCC for GPU, syslog and connector pods,
`privileged` for the metadata collector, and `restricted-v2` for the
labeler. Continue only after reviewing the results.

```bash
spoke -n nvsentinel-observe apply --dry-run=server -f "$D/nvsentinel-rendered.yaml" -o name
spoke -n nvsentinel-observe apply -f "$D/nvsentinel-rendered.yaml"
spoke -n nvsentinel-observe get ds,pods -o wide
spoke -n nvsentinel-observe get pods -o json |
  jq -r '.items[] | [.metadata.name,.spec.nodeName,.metadata.annotations["openshift.io/scc"]] | @tsv'
```

Require a Ready GPU and regular syslog monitor on each expected node.
A zero-desired variant contributes no coverage. In the spoke metrics UI,
inspect `increase(dcgm_reconcile_time_count{namespace="nvsentinel-observe"}[2m])`
and `syslog_health_monitor_xid_errors`. Check polling and scrape freshness
separately from physical fault detection. When cleaning up a dedicated
installation, delete the exact rendered resources first, then the owned
SCC bindings and namespace from `nvsentinel/access.yaml`.

## Optional Fleet Intelligence Agent

This example keeps the detailed API private on loopback and denies
external egress. It disables NVIDIA hosted enrolment and the vendor OTLP
gateway. It uses one dedicated ServiceAccount and the **privileged** SCC
because the reviewed agent requires host access. Do not share that grant.
The override removes the Fabric Manager log host mount and isolates local
state. Verify host support before adding a second node.
[NVIDIA Helm installation](https://docs.nvidia.com/fleet-intel/agent/install-helm/)

```bash
export FLEET_NS=gpu-fleet-agent CANARY_NODE=gpu-worker-01
D=$(mktemp -d)
curl -fsSL --retry 2 https://helm.ngc.nvidia.com/nvidia/fleet-intelligence/charts/fleet-intelligence-agent-1.6.1.tgz -o "$D/fleet.tgz"
printf '%s  %s\n' 67a05c5f7cc37ddf9c8b38841d4f6120a324a2c99e9f0e22ea0b012c48a5f8c3 "$D/fleet.tgz" | sha256sum -c -
cp fleet-intelligence/{kustomization,agent-patch,metrics-patch}.yaml "$D/"
helm template fleetint "$D/fleet.tgz" -n "$FLEET_NS" -f fleet-intelligence/values.yaml \
  --set "nodeSelector.kubernetes\\.io/hostname=$CANARY_NODE" > "$D/agent.yaml"
oc kustomize "$D" > "$D/fleet-rendered.yaml"
spoke create -f fleet-intelligence/access.yaml
spoke -n "$FLEET_NS" create configmap fleetint-metrics --from-file=fleet-intelligence/haproxy.cfg
spoke -n "$FLEET_NS" create --dry-run=client -f "$D/fleet-rendered.yaml" -o json |
  jq '{apiVersion:"v1",kind:"Pod",metadata:(.spec.template.metadata+{namespace:"gpu-fleet-agent",name:"fleet-admission-check"}),spec:.spec.template.spec}' > "$D/admission.json"
spoke -n "$FLEET_NS" adm policy scc-subject-review \
  -u "system:serviceaccount:$FLEET_NS:fleetint" -f "$D/admission.json" -o yaml
jq '.spec.serviceAccountName="default"' "$D/admission.json" |
  spoke -n "$FLEET_NS" adm policy scc-subject-review \
    -u "system:serviceaccount:$FLEET_NS:default" -f - -o yaml
```

Require that the dedicated account can use the privileged SCC and the default
account cannot admit the same template before applying.

```bash
spoke -n "$FLEET_NS" apply --dry-run=server -f "$D/fleet-rendered.yaml" -o name
spoke -n "$FLEET_NS" apply -f "$D/fleet-rendered.yaml"
spoke -n "$FLEET_NS" rollout status ds/fleet-intelligence-agent --timeout=5m
spoke apply -f fleet-intelligence/metrics-ingress.yaml -f fleet-intelligence/pod-monitor.yaml
```

Verify Pod readiness, node placement and
the expected privileged SCC. Port-forward the canary Pod individually to
inspect `/v1/states` and `/v1/events` on port 15133. The metrics sidecar
listens on 15134. Its configuration returns HTTP 403 for paths other than
`GET /metrics`. Keep the loopback API off shared networks.

```bash
spoke -n "$FLEET_NS" get pods -o wide
AGENT_POD=$(spoke -n "$FLEET_NS" get pods -l app.kubernetes.io/name=fleet-intelligence-agent \
  --field-selector "spec.nodeName=$CANARY_NODE" -o jsonpath='{.items[0].metadata.name}')
spoke -n "$FLEET_NS" port-forward "pod/${AGENT_POD:?}" 15133:15133
# In another terminal
curl -fsS http://127.0.0.1:15133/v1/states | jq .
curl -fsS http://127.0.0.1:15133/v1/events | jq .
```

Expand by setting an explicit selector for the eligible GPU nodes and
re-rendering the same overlay. Check `up{job="gpu-fleet-agent/fleetint"}`
and the four lowercase ECC metric families in spoke Prometheus.
`up` reports scrape reachability. The health-state API and timestamped
samples tell the operator what the agent actually observed. The comparative
profile drops the agent UUID label to bound cardinality. Keep native device
identity for a multi-GPU view.

For teardown, remove the ACM Fleet Intelligence matcher before deleting
the dedicated namespace. Stop local port-forwards. The host state directory
survives namespace deletion. Remove it only if it belongs to this trial
and you have archived any required evidence.
