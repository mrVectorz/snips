# Set up the hub and GPU spoke

Use Bash, `oc`, `helm`, `curl`, `jq` and registry access. Use an admin
context for installation and scoped read access for operator checks. Start
the commands from this guide directory.

```bash
export HUB_CONTEXT=blue SPK_CONTEXT=gpu-spoke-a SPOKE=gpu-spoke-a
export GPU_NS=nvidia-gpu-operator
hub() { oc --context="${HUB_CONTEXT:?}" "$@"; }
spoke() { oc --context="${SPK_CONTEXT:?}" "$@"; }
hub whoami --show-server
spoke whoami --show-server
hub get clusterversion version -o jsonpath='{.spec.clusterID}{"\n"}'
spoke get clusterversion version -o jsonpath='{.spec.clusterID}{"\n"}'
spoke get nodes -L kubernetes.io/arch,nvidia.com/gpu.present
```

Compare the endpoints and IDs with your inventory before every write.
Install ACM and import the GPU spoke using the lifecycle UI or your existing
registration workflow. On a new hub, configure the observability instance
and S3-compatible object storage using the documentation for your ACM
release. Create the object-store Secret from a private file. For an existing
hub, retain its storage, retention settings and managed-cluster placement.
[ACM observability setup and custom metrics](https://docs.redhat.com/en/documentation/red_hat_advanced_cluster_management_for_kubernetes/2.16/html/observability/observing-environments-intro)

```bash
hub get managedcluster "$SPOKE"
hub get multiclusterobservability
hub -n open-cluster-management-observability get svc observability-thanos-query
```

On the spoke, install the certified NVIDIA GPU Operator through OperatorHub
in `nvidia-gpu-operator`. Use the release channel supported for the OpenShift
version, architecture and GPU. Reuse any existing NFD installation.
Create or review the Operator's ClusterPolicy and enable the driver,
device plugin, standalone DCGM and DCGM Exporter as appropriate to the site.
Enable user workload monitoring through the existing
`openshift-monitoring/cluster-monitoring-config` configuration. Preserve its
other settings and verify the UWM Prometheus is ready before installing any
PodMonitor. [NVIDIA installation on OpenShift](https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/install-gpu-ocp.html) · [OpenShift monitoring](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/monitoring)

```bash
spoke -n openshift-monitoring edit cm cluster-monitoring-config
```

Set `enableUserWorkload: true` inside the `data.config.yaml` payload.
If the ConfigMap does not exist, create it with the following content.

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: cluster-monitoring-config
  namespace: openshift-monitoring
data:
  config.yaml: |
    enableUserWorkload: true
```

```bash
spoke get clusterpolicy
spoke -n "$GPU_NS" get ds nvidia-dcgm nvidia-dcgm-exporter
spoke -n "$GPU_NS" get svc nvidia-dcgm -o jsonpath='{.spec.internalTrafficPolicy}{"\n"}'
spoke -n "$GPU_NS" get endpointslice -l kubernetes.io/service-name=nvidia-dcgm
spoke -n "$GPU_NS" get servicemonitor nvidia-dcgm-exporter
spoke -n openshift-user-workload-monitoring get pods -l prometheus=user-workload
```

For per-node health, confirm the DCGM Service selects a ready HostEngine on
every eligible GPU node and uses `internalTrafficPolicy: Local` for the
topology in this guide. A healthy exporter alone does not establish that a
node-local standalone HostEngine is reachable.

## Enable native ECC through ClusterPolicy

On the reference exporter, the four ECC rows were commented out. Compare
the GPU's `nvidia-smi` ECC counters and raw `/metrics` before proceeding. Read
the running collector configuration and back up the policy reference and
any existing ConfigMap. If a custom profile is active, start from its actual
CSV and merge the four rows. Rebuilding from image defaults would drop
existing site settings.

For the reference image and no existing override, extract the actual CSV
from the digest in the DaemonSet. Set `ARCH` to the node architecture.
This example creates a new ConfigMap. Choose an unused name.

```bash
export ARCH=arm64 POLICY=gpu-cluster-policy CSV_CM=ai-grid-dcgm-ecc
umask 077
D=$(mktemp -d)
spoke get clusterpolicy "$POLICY" -o json > "$D/policy-before.json"
jq -e '(.spec.dcgmExporter.config.name // "") == ""' "$D/policy-before.json"
image=$(spoke -n "$GPU_NS" get ds nvidia-dcgm-exporter -o json |
  jq -er '.spec.template.spec.containers[] | select(.name=="nvidia-dcgm-exporter") | .image')
printf '%s\n' "$image"
test "${image#*@sha256:}" != "$image"
oc image extract "$image" --filter-by-os="linux/$ARCH" \
  --path "/etc/dcgm-exporter/dcp-metrics-included.csv:$D"
sed -E 's/^#[[:space:]]+(DCGM_FI_DEV_ECC_(SBE|DBE)_(VOL|AGG)_TOTAL,)/\1/' \
  "$D/dcp-metrics-included.csv" > "$D/dcgm-metrics.csv"
diff -u "$D/dcp-metrics-included.csv" "$D/dcgm-metrics.csv"
```

Expect four uncommented rows and no other changes. Verify the selected
collector path before changing it. Once reviewed, the following rolls the
exporter DaemonSet. Take serving and GPU metric baselines first.

```bash
spoke -n "$GPU_NS" create configmap "$CSV_CM" --from-file="dcgm-metrics.csv=$D/dcgm-metrics.csv" --dry-run=server -o name
patch=$(jq -cn --arg name "$CSV_CM" '{spec:{dcgmExporter:{config:{name:$name}}}}')
spoke patch clusterpolicy "$POLICY" --type=merge -p "$patch" --dry-run=server -o name
spoke -n "$GPU_NS" create configmap "$CSV_CM" --from-file="dcgm-metrics.csv=$D/dcgm-metrics.csv"
spoke patch clusterpolicy "$POLICY" --type=merge -p "$patch"
spoke -n "$GPU_NS" wait --timeout=120s ds/nvidia-dcgm-exporter \
  --for="jsonpath={.spec.template.spec.containers[0].env[?(@.name=='DCGM_EXPORTER_COLLECTORS')].value}=/etc/dcgm-exporter/dcgm-metrics.csv"
spoke -n "$GPU_NS" rollout status ds/nvidia-dcgm-exporter --timeout=5m
```

Query the raw exporter and **Observe → Metrics** on the spoke. Confirm all
four counters on every expected GPU and fresh timestamps across two scrapes.
Check previously exposed GPU series and run a bounded inference probe.
Use the preceding policy reference for rollback. In this empty-reference
example restore `name: ""`, wait for the default CSV to return and the
DaemonSet to roll, then delete the new ConfigMap.
[NVIDIA custom DCGM metrics configuration](https://docs.nvidia.com/datacenter/dcgm/latest/installation/install-dcgm-exporter.html)
