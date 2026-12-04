# Forward GPU and inference metrics to ACM

The reference used ACM legacy collection. Use the installation and collector
mode supported for your release. For the newer multicluster observability
add-on, deliver explicit scrape and selection resources through the
appropriate placement. Confirm continuity for the existing fleet before a
collector migration.

```bash
hub get managedcluster "$SPOKE" -L observability
hub -n "$SPOKE" get observabilityaddon
spoke -n open-cluster-management-addon-observability get deploy,pods
```

For a new spoke, enable the observability add-on through the hub enrolment
workflow. If this specific spoke was opted out with `observability=disabled`,
remove that label only when onboarding for collection. Verify the platform
collector and, when used, the UWM collector. Preserve existing hub-wide
collection and placements.
[ACM platform and user-workload custom metrics](https://docs.redhat.com/en/documentation/red_hat_advanced_cluster_management_for_kubernetes/2.16/html/observability/observing-environments-intro#add-custom-metrics)

## Make each source queryable on the spoke

The GPU Operator supplies a ServiceMonitor for native DCGM. The agent
overlays provide the PodMonitors. For inference, check the serving workload's
actual metrics port and path. Use the KServe/llm-d installation's monitor
when it exists. Otherwise create a PodMonitor for the actual pod labels and
named port in the serving namespace. If the same port serves prediction,
restrict ingress through your existing policy and keep the vendor's auth
or mTLS settings where required.

```bash
spoke -n inference-serving get pods --show-labels
spoke -n inference-serving get podmonitors,servicemonitors
SERVING_POD=replace-with-your-serving-pod
spoke -n inference-serving get pod "$SERVING_POD" -o json |
  jq '.spec.containers[] | {name,ports}'
```

In **Observe → Metrics**, verify `DCGM_FI_DEV_GPU_UTIL`,
`DCGM_FI_DEV_ECC_DBE_VOL_TOTAL`, `syslog_health_monitor_xid_errors`,
`vllm:request_success_total`, and `inference_pool_ready_pods` where those
components are installed. Validate `up` and sample age as well as the
values. For idle inference, use a bounded authorised completion to produce
request counters and latency observations.
[vLLM metric reference](https://docs.vllm.ai/en/latest/usage/metrics.html)

## Add only the intended series on the managed spoke

Use the existing per-spoke
`open-cluster-management-addon-observability/observability-metrics-custom-allowlist`
ConfigMap. If it exists, back it up and append only the relevant
`matches` entries to each existing YAML string. If absent, start with the
following document. Substitute the actual serving namespace. Remove the
optional Fleet Intelligence matcher if native ECC is your only source.
Choose which XID codes your operations policy needs. The example bounds
the selected codes. Verify the controlling collector's observed selectors.

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: observability-metrics-custom-allowlist
  namespace: open-cluster-management-addon-observability
data:
  metrics_list.yaml: |
    matches:
      - '__name__=~"DCGM_FI_DEV_(GPU_UTIL|GPU_TEMP|FB_USED|POWER_USAGE)"'
      - '__name__=~"DCGM_FI_DEV_ECC_(SBE|DBE)_(VOL|AGG)_TOTAL"'
  uwl_metrics_list.yaml: |
    matches:
      - '__name__=~"dcgm_fi_dev_ecc_(sbe|dbe)_(agg|vol)_total",namespace="gpu-fleet-agent"'
      - '__name__="syslog_health_monitor_xid_errors",namespace="nvsentinel-observe",err_code=~"48|63|64|92|94|95"'
      - '__name__=~"vllm:(request_success_total|prompt_tokens_total|generation_tokens_total|num_requests_running|num_requests_waiting|time_to_first_token_seconds_(bucket|sum|count))",namespace="inference-serving"'
      - '__name__=~"inference_objective_request_total|inference_pool_ready_pods",namespace="inference-serving"'
```

Check the source of XID data by namespace in your environment. Use
`metrics_list.yaml` if the platform Prometheus owns its scrape. Use the
user-workload list if UWM owns it, as with the namespace settings in the
health agent guide. Compare existing configuration before applying.

```bash
spoke -n open-cluster-management-addon-observability edit cm observability-metrics-custom-allowlist
# On a newly onboarded spoke with no existing custom list, save the YAML above and use:
spoke create --dry-run=server -f allowlist.yaml -o name
spoke create -f allowlist.yaml
hub -n open-cluster-management-observability port-forward svc/observability-thanos-query 19093:9090
```

From a second terminal, confirm cluster and device labels, then sample age
across two deliveries. The reference interval was five minutes. Use a
longer window than the scrape cadence and align hub and spoke timestamps.

```bash
curl -fsS --get http://127.0.0.1:19093/api/v1/query \
  --data-urlencode 'query=DCGM_FI_DEV_ECC_DBE_VOL_TOTAL{cluster="gpu-spoke-a"}[15m]' |
  jq -e '.data.result | map({cluster:.metric.cluster,node:.metric.hostname,points:(.values|length),last:.values[-1]})'
```

A zero counter with a fresh timestamp is a valid measurement. Empty query
results, an old timestamp, and an unsupported signal need separate operator
states. Use one primary ECC input for alerts. The optional agent panels
show a separate comparison source.

## Load the dashboards

The examples use a Grafana Prometheus data-source variable. Choose the
ACM Thanos data source and the managed cluster label as the **Spoke**.
For ACM-managed Grafana, deploy dashboards as labelled ConfigMaps.
Follow your release's custom-dashboard procedure if the namespace or import
controller differs.
[ACM custom dashboard ConfigMaps](https://docs.redhat.com/en/documentation/red_hat_advanced_cluster_management_for_kubernetes/2.15/html/observability/observing-environments-intro)

```bash
OBS_NS=open-cluster-management-observability
hub -n "$OBS_NS" create configmap ai-grid-gpu-fleet-dashboard \
  --from-file=gpu-fleet.json=dashboards/gpu-fleet.json --dry-run=client -o yaml |
  oc label --local -f - grafana-custom-dashboard=true -o yaml |
  oc annotate --local -f - observability.open-cluster-management.io/dashboard-folder='AI Grid' -o yaml |
  hub apply -f -
hub -n "$OBS_NS" create configmap ai-grid-inference-dashboard \
  --from-file=inference.json=dashboards/inference.json --dry-run=client -o yaml |
  oc label --local -f - grafana-custom-dashboard=true -o yaml |
  oc annotate --local -f - observability.open-cluster-management.io/dashboard-folder='AI Grid' -o yaml |
  hub apply -f -
hub -n "$OBS_NS" get routes
```

Look for **AI Grid GPU Fleet** and **AI Grid Inference Service** under
**AI Grid** in Grafana. For demonstration, use at least 30 minutes at the
hub. For fast queue changes, use the spoke's shorter scrape interval.
Dashboard filters organise the view. Enforce access through monitoring
roles and data-source permissions.

## Screenshots from the reference trial

The Grafana captures show the dashboards used during the trial. Panel names
and layout can differ from the portable examples above.

**ACM hub GPU fleet.** GPU utilisation, framebuffer usage, temperature, power,
sample age and selected journal XIDs across the two monitored nodes.

![ACM Grafana panels for GPU telemetry, sample age and selected journal XIDs](screenshots/acm-gpu-fleet.png)

**ACM hub inference.** Token throughput, completed requests, time to first
token, request latency, queue depth and inference pool readiness. This was a
short probe viewed at the hub's collection cadence.

![ACM Grafana panels for inference throughput, latency, queues and pool readiness](screenshots/acm-inference.png)

**OpenShift spoke.** The native DCGM volatile double-bit ECC counter was zero
on both GPUs. Both Fleet Intelligence targets had `up=1`, which confirms
successful scrapes.

![OpenShift metrics view showing two native ECC series and two reachable Fleet Intelligence scrape targets](screenshots/openshift-spoke-ecc-and-agent.png)

### Open your own views

The dashboard UIDs allow direct navigation after import. Replace the example
hostname with your own Grafana route. Review the visible labels for sharing
before publishing captures from another environment.

- GPU fleet, showing both nodes, ECC and sample age:
  `https://grafana.example.com/d/ai-grid-gpu-fleet/ai-grid-gpu-fleet?from=now-1h&to=now`
- Inference, showing queue depth, throughput and TTFT during a bounded probe:
  `https://grafana.example.com/d/ai-grid-gpu-inference/ai-grid-inference-service?from=now-1h&to=now`
- Spoke **Observe → Metrics**, with `up{job="gpu-fleet-agent/fleetint"}`
  and one ECC family. Show the two expected nodes and label the view
  **OpenShift spoke**.

To back out, delete only the two owned dashboard ConfigMaps and remove
the added matcher rows on this spoke. Existing samples expire under
the hub's retention configuration.
