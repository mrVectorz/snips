# Meter OSAC and AI Grid inference with OpenMeter

Use this procedure after OSAC and AI Grid MaaS are serving a model. It adds
server-side usage for a dedicated MaaS model alias on the hub. The existing
MaaS gateway still authenticates the key and routes to Praxis, llm-d and the
model server. The adapter reads the authorized subscription from gateway
metadata and maps it to OSAC tenant and project IDs. It keeps completion ID
and token counts for event processing. It does not collect prompts,
responses, user names, API keys or authorization headers.

```mermaid
flowchart LR
    Client --> MaaS[Hub MaaS gateway and key authorization]
    MaaS --> Praxis --> LLM[Spoke llm-d and model server]
    MaaS -->|Scoped TLS OTLP usage| Collector[Collector with persistent queue]
    Collector --> Adapter[Subscription-to-project mapping]
    Adapter -->|Completion CloudEvents| Meter[OpenMeter]
    Meter --> Tenant[Tenant totals with project breakdown]
    Meter --> Operator[Platform-wide totals]
```

This procedure covers successful OpenAI-compatible chat responses through
the specified path using native MaaS API keys. It meters both JSON responses
and completed Server-Sent Events (SSE) streams with a final usage event.
It requires the Envoy JSON-to-metadata, Lua and OpenTelemetry access log
extensions, and a MaaS authorization filter that sets
`X-MaaS-Subscription`. The scoped example was tested on OpenShift 4.22 and
RHOAI 3.5.4 with the Kuadrant auth Wasm filter.
[OpenShift AI MaaS documentation](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/html-single/govern_llm_access_with_models-as-a-service/index)

### Choose the usage source

Check for an operator-managed MaaS usage-log path first. The upstream MaaS
configuration uses JSON-to-metadata for ordinary responses, a Lua reader
for SSE and an OpenTelemetry collector for Loki. If that path is enabled
and supplies the subscription, stable request identifier and final token
counts, reuse it as the source for an OpenMeter adapter. Keep one
OpenMeter producer per request and verify the source fields end to end.
The stock path's collector sends to Loki. It needs an adapter or another
export stage to reach OpenMeter. [MaaS usage-log setup](https://github.com/opendatahub-io/models-as-a-service/blob/main/docs/content/observability/setup.md) · [MaaS Envoy usage-log filter](https://github.com/opendatahub-io/models-as-a-service/blob/main/deployment/components/observability/usage-logs/dsci-managed/envoy-otel-access-log.yaml)

The lab's installed RHOAI 3.5.4 deployment had no native usage-log
EnvoyFilter, usage-log collector or dedicated usage LokiStack. The
example applies the same JSON and Lua capture approach to a single alias
and sends it to the TLS OpenMeter receiver. It reassembles only the
current SSE event across transport chunks and emits usage after
`[DONE]`. It leaves the response body and its delivery unchanged.

### Installation checklist

| What | Where it comes from | When it is configured |
| --- | --- | --- |
| OSAC, OSAC tenant and project membership, OpenShift AI MaaS, hub gateway, Praxis provider and spoke model serving | Existing deployment. Named operator and tenant logins use the site's configured identity providers. | [Verify the existing deployment](#1-verify-prerequisites-and-select-the-metered-route) |
| Kafka, ClickHouse, PostgreSQL, Redis, OpenMeter API and OpenMeter sink | The bundled standalone OpenMeter OSS manifests deploy the metering backend on the hub. | [Install OpenMeter](#2-install-openmeter) |
| MaaS model alias, named model grant and one subscription per tested project | Standard MaaS resources created for this walkthrough. Each subscription carries its OSAC tenant and project IDs. | [Bind subscriptions](#3-bind-subscriptions-to-osac-tenants-and-projects) |
| OpenTelemetry Collector Contrib, persistent queue, conversion adapter, service TLS and network policies | The bundled receiver deployment runs the Collector and adapter in the same pod. | [Install the collector and adapter](#4-install-the-collector-and-adapter) |
| Scoped JSON and SSE usage capture | The bundled EnvoyFilter adds usage export to the hub MaaS gateway. The model alias and native API-key match scope the change. | [Enable gateway export](#enable-gateway-export) |

OSAC project membership and MaaS key entitlement are separate controls in
this setup. The administrator provisions the MaaS subscription and reviews
its OSAC mapping. The procedure uses standard OSAC APIs and adds no OSAC
service, operator or CRD. The lab's existing MaaS payload chain already
included the stream-usage enforcer. The walkthrough explicitly asks the
backend for stream usage, so it needs no additional payload processor
plugin. The OpenMeter path runs independently of the optional RHOAI
Loki and Perses usage views, OSAC's Kafka metering and external billing
adapters.

## 1. Verify prerequisites and select the metered route

Use Bash with `oc`, `curl`, `jq`, `envsubst` and `openssl`. Use a hub
administrative session for installation and separate named OpenShift
sessions for inference checks. The backend manifests select `amd64`
hub nodes and request four dynamically provisioned RWO volumes
(17 GiB total). The receiver needs another 1 GiB RWO volume.

```bash
git clone --branch master https://github.com/mrVectorz/snips.git
cd snips/ocp/cloud-extensions/openmeter-maas
```

Set the actual hub kubeconfig and storage classes. Use a dedicated MaaS
model alias backed by an existing Praxis provider. Keep the variables
and commands in the same terminal unless the guide calls for a second
one.

```bash
export HUB_KUBECONFIG=/secure/path/to/hub-kubeconfig
export GATEWAY_NAMESPACE=openshift-ingress
export GATEWAY_NAME=maas-default-gateway
export MODEL_NAMESPACE=models-as-a-service
export MAAS_MODEL=example-metered-model
export METERING_NAMESPACE=openmeter
export BACKEND_STORAGE_CLASS=your-rwo-storage-class
export QUEUE_STORAGE_CLASS="$BACKEND_STORAGE_CLASS"
export OPENMETER_API_POD_NAME=openmeter-api
export OPENMETER_API_TARGET_PORT=8080
export OPENMETER_URL="http://openmeter-api.$METERING_NAMESPACE.svc"
export CLOUDEVENT_SOURCE=urn:example:ai-grid:hub-one
export INFERENCE_PATH="/$MODEL_NAMESPACE/$MAAS_MODEL/v1/chat/completions"
export MAAS_URL=https://maas.example.com
export GRID_CA=/secure/path/to/trusted-ca.pem
oc_hub() { oc --kubeconfig "${HUB_KUBECONFIG:?}" "$@"; }
umask 077
state=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/maas-openmeter.XXXXXXXX")

oc_hub whoami --show-server
oc_hub get clusterversion version -o jsonpath='{.spec.clusterID}{"\n"}'
oc_hub get nodes -L kubernetes.io/arch
oc_hub get sc "$BACKEND_STORAGE_CLASS" "$QUEUE_STORAGE_CLASS"
oc_hub -n "$GATEWAY_NAMESPACE" get gateway "$GATEWAY_NAME"
oc_hub -n "$GATEWAY_NAMESPACE" get envoyfilter
oc_hub -n "$MODEL_NAMESPACE" get maasmodelrefs,externalmodels.inference.opendatahub.io,externalproviders.inference.opendatahub.io
```

Confirm the Gateway is Programmed and the existing Praxis-backed model
is Ready. Verify the request filter chain with the Istio gateway's
`pilot-agent request GET config_dump`. The example inserts subscription
capture immediately after `envoy.filters.http.wasm` and before the
payload processor can remove the header. If your authorization stage has
a different filter name, identify the actual filter before changing the
manifest. Confirm the gateway validates native MaaS API keys and uses the
validated key's subscription. The metering filter matches the native
`Bearer sk-oai-` scheme before response parsing. Other credential types
can continue to use whatever inference access the gateway grants them,
without contributing to these meters.

If your existing model is a Praxis-backed `ExternalModel`, set
`EXISTING_MODEL` to its name and clone its provider settings into a
dedicated alias. The alias becomes Ready once it has the governance
from step 3.

```bash
oc_hub -n "$MODEL_NAMESPACE" get externalmodels.inference.opendatahub.io \
  "$EXISTING_MODEL" -o json |
  jq --arg name "$MAAS_MODEL" --arg ns "$MODEL_NAMESPACE" '
    {apiVersion,kind,metadata:{name:$name,namespace:$ns},spec}' |
  oc_hub create --validate=strict -f -
jq -nc --arg name "$MAAS_MODEL" --arg ns "$MODEL_NAMESPACE" --arg endpoint "$MAAS_URL" '{
  apiVersion:"maas.opendatahub.io/v1alpha1",kind:"MaaSModelRef",
  metadata:{name:$name,namespace:$ns},
  spec:{modelRef:{kind:"ExternalModel",name:$name},endpointOverride:$endpoint}}' |
  oc_hub create --validate=strict -f -
```

## 2. Install OpenMeter

For the bundled installation, the order is namespace and Secrets,
storage and backing services, then API and sink. If you have a
compatible private OpenMeter deployment in the metering namespace, set
its service URL, pod label and pod HTTP port. Continue with
[Verify OpenMeter and create the meters](#verify-openmeter-and-create-the-meters).
The tested stack uses
OpenMeter OSS v1.0.0-beta.241. The pinned manifests run one replica of
each component under OpenShift's `restricted-v2` SCC. The OpenMeter
API stays cluster-local.

### Create the namespace and backend credentials

Run this block once for a fresh installation. The supplied manifests
reference `openmeter-database` and `openmeter-portal` by name. Retain the
credentials in the cluster's approved secret store. When resuming a
partial install, reuse the existing Secrets and create only whichever
one is missing.

```bash
(
  set -euo pipefail
  oc_hub create namespace "$METERING_NAMESPACE"
  envsubst '${METERING_NAMESPACE}' < backend/namespace-access.yaml |
    oc_hub apply --validate=strict -f -

  umask 077
  tmp=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/openmeter.XXXXXXXX")
  trap 'for field in postgres-password clickhouse-password signing-key; do
    if test -f "$tmp/$field"; then unlink "$tmp/$field"; fi
  done; rmdir "$tmp"' EXIT
  for field in postgres-password clickhouse-password signing-key; do
    openssl rand -hex 32 | tr -d '\n' > "$tmp/$field"
  done
  oc_hub -n "$METERING_NAMESPACE" create secret generic openmeter-database \
    --from-file=postgres-password="$tmp/postgres-password" \
    --from-file=clickhouse-password="$tmp/clickhouse-password"
  oc_hub -n "$METERING_NAMESPACE" create secret generic openmeter-portal \
    --from-file=signing-key="$tmp/signing-key"
)
```

### Start the storage services, API and sink

The four claims back Kafka (4 GiB), ClickHouse (8 GiB), PostgreSQL (4 GiB)
and Redis (1 GiB). Wait for the backing deployments to be Ready before
starting the API. The API runs database migrations before the sink
starts processing events.

```bash
(
  set -euo pipefail
  envsubst '${METERING_NAMESPACE} ${BACKEND_STORAGE_CLASS}' \
    < backend/dependencies.yaml > "$state/dependencies.yaml"
  oc_hub apply --dry-run=server --validate=strict -f "$state/dependencies.yaml"
  oc_hub apply -f "$state/dependencies.yaml"
  for app in meter-kafka meter-clickhouse meter-postgres meter-redis; do
    oc_hub -n "$METERING_NAMESPACE" rollout status "deployment/$app" --timeout=180s
  done

  for stage in openmeter openmeter-sink; do
    envsubst '${METERING_NAMESPACE}' < "backend/$stage.yaml" > "$state/$stage.yaml"
    oc_hub apply --dry-run=server --validate=strict -f "$state/$stage.yaml"
    oc_hub apply -f "$state/$stage.yaml"
    target="$stage"
    if test "$target" = openmeter; then target=openmeter-api; fi
    oc_hub -n "$METERING_NAMESPACE" rollout status "deployment/$target" --timeout=180s
  done
  oc_hub -n "$METERING_NAMESPACE" get deployment,service,pvc
)
```

Expect six ready deployments and four `Bound` claims. For a pending
claim, inspect its events and the StorageClass. For a startup failure,
read the affected deployment's logs and verify the named Secrets and
backing services before retrying the API or sink.

### Verify OpenMeter and create the meters

In a second terminal, set `HUB_KUBECONFIG` and `METERING_NAMESPACE` to
the values from step 1. For the bundled stack, forward the API on 18888
and its health port on 18889. Leave the forward running through the
usage checks and end it with Ctrl+C.

```bash
oc --kubeconfig "$HUB_KUBECONFIG" -n "$METERING_NAMESPACE" port-forward \
  --address 127.0.0.1 svc/openmeter-api 18888:80 18889:10000
```

In the original terminal, check readiness and API access, then create
the three MaaS meters before enabling the gateway export. The 18889
forward serves the bundled stack's readiness endpoint. For another
OpenMeter installation, use its configured health port. The commands
reuse existing meters only when their definitions match.

```bash
export OM=http://127.0.0.1:18888
curl -fsS -o /dev/null -w 'OpenMeter readiness HTTP %{http_code}\n' \
  http://127.0.0.1:18889/healthz/ready
curl -fsS "$OM/api/v1/meters" | jq 'map(.slug)'

(
  set -euo pipefail
  for suffix in completions input_tokens output_tokens; do
    slug="maas_inference_$suffix"
    aggregation=SUM
    field=".$suffix"
    if test "$suffix" = completions; then aggregation=COUNT; field=; fi
    definition=$(jq -nc --arg slug "$slug" --arg agg "$aggregation" --arg field "$field" '
      {slug:$slug,aggregation:$agg,eventType:"maas.inference.completed.v1",
        groupBy:{project:"$.project_id",model:"$.model"}} |
      if $field=="" then . else .+{valueProperty:("$"+$field)} end')
    status=$(curl -sS -o "$state/meter.json" -w '%{http_code}' "$OM/api/v1/meters/$slug")
    case "$status" in
      200) ;;
      404) curl -fsS "$OM/api/v1/meters" -H 'Content-Type: application/json' \
             --data-binary "$definition" -o "$state/meter.json" ;;
      *) printf 'Unexpected HTTP %s reading meter %s\n' "$status" "$slug" >&2; exit 1 ;;
    esac
    jq -e --argjson expected "$definition" '
      def config: {slug,aggregation,eventType,groupBy,valueProperty};
      select(config == ($expected|config)) | config' "$state/meter.json"
  done
)
```

## 3. Bind subscriptions to OSAC tenants and projects

In OSAC, create or identify the two tenant and project IDs you will use.
Use distinct project names throughout the test. In the lab, repeating
project names across tenants made the second tenant's named project
memberships fail with `Project '<name>' no longer exists`. Unique project
names resolved it. From each named OSAC session, run `osac get projects
-o json` to verify the expected project is visible and record its
`id`. Use the corresponding tenant's `id` as `OSAC_TENANT_ID`. Use
the username returned by `oc whoami` in that user's **hub OpenShift**
session for the MaaS owner. Verify it represents the same user as the
OSAC project member.

Publish the alias with a `MaaSModelRef`, a `MaaSAuthPolicy` granting the
named users and separate `MaaSSubscription` resources whose owners are the
corresponding users or groups. Set
`spec.tokenMetadata.organizationId` to the actual OSAC tenant ID and
`spec.tokenMetadata.costCenter` to the OSAC project ID. Select the
subscription explicitly at key issue time. See the
[OSAC inference onboarding guide](../OSAC-INFERENCE-MOP.md) for the named
session and [MaaS governance](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/html-single/govern_llm_access_with_models-as-a-service/index)
for model and subscription resources.

For each project, set `SUBSCRIPTION`, `MAAS_USER`, `OSAC_TENANT_ID`
and `OSAC_PROJECT_ID` to its approved values. This example uses an
explicit named owner and a lab rate limit. The `MaaSAuthPolicy` covering
the alias must also grant access to the named users.

```bash
jq -nc --arg ns "$MODEL_NAMESPACE" --arg model "$MAAS_MODEL" \
  --arg sub "$SUBSCRIPTION" --arg user "$MAAS_USER" \
  --arg tenant "$OSAC_TENANT_ID" --arg project "$OSAC_PROJECT_ID" '{
    apiVersion:"maas.opendatahub.io/v1alpha1",kind:"MaaSSubscription",
    metadata:{name:$sub,namespace:$ns},
    spec:{owner:{users:[$user]},priority:5,
      tokenMetadata:{organizationId:$tenant,costCenter:$project},
      modelRefs:[{name:$model,namespace:$ns,
        tokenRateLimits:[{limit:512,window:"1m"}]}]}}' |
  oc_hub create --validate=strict -f -
```

Create one grant with all three named users. Set `EAST_MAAS_USER`,
`WEST_MAAS_USER` and `PEER_MAAS_USER` to the corresponding MaaS
identities.

```bash
jq -nc --arg ns "$MODEL_NAMESPACE" --arg model "$MAAS_MODEL" \
  --arg east "$EAST_MAAS_USER" --arg west "$WEST_MAAS_USER" --arg peer "$PEER_MAAS_USER" '{
    apiVersion:"maas.opendatahub.io/v1alpha1",kind:"MaaSAuthPolicy",
    metadata:{name:$model,namespace:$ns},
    spec:{subjects:{users:[$east,$west,$peer]},modelRefs:[{name:$model,namespace:$ns}]}}' |
  oc_hub create --validate=strict -f -
oc_hub -n "$MODEL_NAMESPACE" wait --for=jsonpath='{.status.phase}'=Ready \
  "maasmodelref/$MAAS_MODEL" --timeout=90s
```

Generate the receiver's allowlist from reviewed subscriptions and compare
the result to the corresponding OSAC project membership. Make the policy
change and receiver allowlist change together when onboarding, moving or
offboarding a project. The adapter accepts only listed subscriptions. It
does not infer the OSAC project from the request or authenticate a client.

Set `TENANT_A_EAST_SUB`, `TENANT_A_WEST_SUB` and `TENANT_B_SUB` to
the three subscription resource names. Adjust the expected count if
adding further projects.

```bash
set -o pipefail
oc_hub -n "$MODEL_NAMESPACE" get maassubscriptions \
  "$TENANT_A_EAST_SUB" "$TENANT_A_WEST_SUB" "$TENANT_B_SUB" -o json |
  jq -e '
    [.items[] | select(.status.phase == "Active") |
     {key:.metadata.name,
      value:{tenant_id:.spec.tokenMetadata.organizationId,
             project_id:.spec.tokenMetadata.costCenter}}]
    | select(length == 3 and all(.[]; .value.tenant_id and .value.project_id))
    | from_entries' > "$state/assignments.json"
```

The result is a map keyed by MaaS subscription name. Keep populated
assignment files private.

## 4. Install the collector and adapter

This installs OpenTelemetry Collector Contrib and the Python usage
adapter in a dedicated two-container pod. It mounts the checked-in
`collector.yaml`, the adapter and your private assignment map from one
ConfigMap. The Collector receives OTLP gRPC on port 4317, buffers exports
on the `maas-openmeter-queue` claim and passes logs to the adapter
over the pod's loopback interface. The adapter sends CloudEvents to the
OpenMeter API.

```bash
(
  set -euo pipefail
  jq -e 'type == "object" and length > 0' "$state/assignments.json" > /dev/null
  oc_hub -n "$METERING_NAMESPACE" get svc openmeter-api -o json |
    jq '{selector:.spec.selector,ports:.spec.ports}'
  oc_hub -n "$METERING_NAMESPACE" create configmap maas-openmeter-receiver \
    --from-file=usage_adapter.py --from-file=collector.yaml \
    --from-file="$state/assignments.json" --dry-run=client -o yaml > "$state/receiver-config.yaml"
  envsubst < receiver.yaml > "$state/receiver.yaml"
  oc_hub apply --dry-run=server --validate=strict -f "$state/receiver-config.yaml" -f "$state/receiver.yaml"
  oc_hub apply -f "$state/receiver-config.yaml" -f "$state/receiver.yaml"
  oc_hub -n "$METERING_NAMESPACE" rollout status deploy/maas-openmeter-receiver --timeout=180s
  oc_hub -n "$METERING_NAMESPACE" get pvc maas-openmeter-queue
  oc_hub -n "$METERING_NAMESPACE" get secret maas-openmeter-receiver-tls -o name
  oc_hub -n "$METERING_NAMESPACE" get pods -l app.kubernetes.io/name=maas-openmeter-receiver
)
```

Confirm the OpenMeter Service targets the configured pod label and
container HTTP port. The receiver policies permit OTLP ingress from the
selected gateway pods and allow the adapter to reach that OpenMeter port
in the metering namespace. Review any existing policies that also
select those pods. Expect a bound 1 GiB claim, the OpenShift-generated
TLS Secret and a `2/2` Ready receiver pod. If readiness fails, check
both containers before applying the gateway filter.

```bash
oc_hub -n "$METERING_NAMESPACE" logs deploy/maas-openmeter-receiver -c collector --tail=30
oc_hub -n "$METERING_NAMESPACE" logs deploy/maas-openmeter-receiver -c adapter --tail=30
```

The Collector logs should report the OTLP receiver listening and the
persistent queue starting. The adapter logs accepted batches after the
first metered request. After updating the ConfigMap, restart only the
receiver deployment to reload its configuration. The `Recreate`
strategy allows the old pod to release the RWO volume before the new
pod mounts it.

### Enable gateway export

With the receiver ready, use [a named MaaS key](#issue-native-maas-keys)
to confirm the alias serves through its exact metered path. Then apply
the separate EnvoyFilter. OpenShift
signs the receiver's certificate and the gateway validates it with the
service CA. Verify the export cluster and both usage filters on every
active gateway pod.

```bash
(
  set -euo pipefail
  envsubst < gateway.yaml > "$state/gateway.yaml"
  oc_hub apply --dry-run=server --validate=strict -f "$state/gateway.yaml"
  oc_hub apply -f "$state/gateway.yaml"
  pods=$(oc_hub -n "$GATEWAY_NAMESPACE" get pods \
    -l "gateway.networking.k8s.io/gateway-name=$GATEWAY_NAME" -o name)
  test -n "$pods"
  for pod in $pods; do
    printf '%s\n' "$pod"
    oc_hub -n "$GATEWAY_NAMESPACE" exec "$pod" -c istio-proxy -- pilot-agent request GET config_dump |
      jq -e '[.. | objects | .name? | strings] as $names |
        ["maas_openmeter_otlp","maas-openmeter-usage-body","maas-openmeter-usage-sse"] |
        all(.[]; . as $name | $names | index($name) != null)'
  done
)
```

Allow a few seconds for xDS to propagate if a pod has just started.
If Istio rejects the filter, remove it and inspect the gateway's xDS
status before retrying.

## 5. Reconcile a test run

### Issue native MaaS keys

Sign in to hub OpenShift as each named MaaS user with a separate kubeconfig
(for example, `oc --kubeconfig "$EAST_HUB_KUBECONFIG" login --web "$HUB_API"`).
Set `EAST_HUB_KUBECONFIG`, `WEST_HUB_KUBECONFIG`, and
`PEER_HUB_KUBECONFIG` to those files. Issue a short-lived MaaS key for
each approved subscription. The function stores the OpenShift header,
MaaS header and key ID in the private working directory for testing and
revocation.

```bash
mint_maas_key() (
  set -euo pipefail
  label=$1
  kubeconfig=$2
  subscription=$3
  oc --kubeconfig "$kubeconfig" whoami
  {
    printf 'Authorization: Bearer '
    oc --kubeconfig "$kubeconfig" whoami -t
  } > "$state/$label.login.header"
  jq -nc --arg label "$label" --arg sub "$subscription" '{
    name:("openmeter-check-"+$label),subscription:$sub,ephemeral:true,expiresIn:"1h"}' |
    curl -fsS --cacert "$GRID_CA" -H "@$state/$label.login.header" \
      -H 'Content-Type: application/json' --data-binary @- \
      "$MAAS_URL/maas-api/v1/api-keys" -o "$state/$label.key-response.json"
  jq -er '.key | strings | "Authorization: Bearer " + .' \
    "$state/$label.key-response.json" > "$state/$label.key.header"
  jq -er '.id | strings' "$state/$label.key-response.json" > "$state/$label.key.id"
  unlink "$state/$label.key-response.json"
)

mint_maas_key east "$EAST_HUB_KUBECONFIG" "$TENANT_A_EAST_SUB"
mint_maas_key west "$WEST_HUB_KUBECONFIG" "$TENANT_A_WEST_SUB"
mint_maas_key peer "$PEER_HUB_KUBECONFIG" "$TENANT_B_SUB"
EAST_KEY_HEADER="$state/east.key.header"
WEST_KEY_HEADER="$state/west.key.header"
PEER_KEY_HEADER="$state/peer.key.header"
```

### Check inference and compare meter totals

Use synthetic prompts. Capture usage from the response, then query
OpenMeter independently. The client sends only the inference request.
For the access preflight before enabling export, run the inference loop
and confirm it returns a completion ID and usage for each project.

```bash
for auth in "$EAST_KEY_HEADER" "$WEST_KEY_HEADER" "$PEER_KEY_HEADER"; do
  curl -fsS --max-time 60 --cacert "$GRID_CA" -H "@$auth" \
    -H 'Content-Type: application/json' \
    --data "$(jq -nc --arg model "$MAAS_MODEL" \
      '{model:$model,messages:[{role:"user",content:"Reply with ready."}],
        max_tokens:32,temperature:0,stream:false}')" \
    "$MAAS_URL$INFERENCE_PATH" | jq '{id,usage}'
done

for meter in completions input_tokens output_tokens; do
  url="$OM/api/v1/meters/maas_inference_$meter/query"
  curl -fsSG "$url" --data-urlencode groupBy=subject --data-urlencode groupBy=project |
    jq '{projects:[.data[]|{tenant:.subject,project:.groupBy.project,value}],
         total:([.data[].value] | add // 0)}'
  curl -fsSG "$url" --data-urlencode groupBy=subject |
    jq '{tenants:[.data[]|{tenant:.subject,value}],total:([.data[].value] | add // 0)}'
  curl -fsS "$url" | jq '{global:([.data[].value] | add // 0)}'
done
curl -fsS "$OM/api/v1/billing/invoices" | jq '{invoices:.totalCount}'
```

Set the header variables to the private files. For an existing meter with
history, add an explicit UTC `from` and `to` to each meter query and compare
with a baseline. Allow time for the Collector flush and OpenMeter sink.
Each completed response should increment its project by exactly one and
increase input and output by the amounts in the response. The platform
sum should match the tenant sums. An anonymous denial must leave usage
unchanged. The adapter's event ID uses the OSAC tenant, project, alias
and server completion ID, with a stable CloudEvents source. Reusing the
same source and event ID tests OpenMeter deduplication.

For the streaming check, request final usage and keep the connection
open until `[DONE]`. Use identity encoding for this filter unless your
gateway already decompresses the response before capture.

```bash
curl -NfsS --max-time 60 --cacert "$GRID_CA" -H "@$EAST_KEY_HEADER" \
  -H 'Content-Type: application/json' -H 'Accept-Encoding: identity' \
  --data "$(jq -nc --arg model "$MAAS_MODEL" '{
    model:$model,messages:[{role:"user",content:"Reply with ready."}],
    max_tokens:32,temperature:0,stream:true,stream_options:{include_usage:true}}')" \
  "$MAAS_URL$INFERENCE_PATH" |
  jq -Rrc 'select(startswith("data: ")) | ltrimstr("data: ") |
           if .=="[DONE]" then {done:true}
           else fromjson | select(.usage != null) | {id,usage} end'
```

Expect the final usage and a `done:true` line. Run the same meter queries
again and verify one new completion and matching input and output counts.
Stock MaaS can enforce `include_usage` for OpenAI Chat Completions.
Omitting it or sending `false` may still produce a valid usage event.
If a provider completes without final usage, or the client cancels before
`[DONE]`, this filter records no completed usage.
[MaaS stream-usage enforcer](https://github.com/opendatahub-io/ai-gateway-payload-processing/pull/367)

Mint a short-lived OpenMeter portal token from the private administrative
session to verify a tenant view. The portal endpoint uses the token's
subject and meter allowlist. In the lab it returned the same tenant
totals when a request supplied the other tenant's subject, and rejected
anonymous or out-of-allowlist requests. The token can show all projects
under that tenant.

```bash
umask 077
jq -nc --arg tenant "$OSAC_TENANT_ID" '{
  subject:$tenant,allowedMeterSlugs:["maas_inference_completions",
    "maas_inference_input_tokens","maas_inference_output_tokens"]}' |
  curl -fsS "$OM/api/v1/portal/tokens" -H 'Content-Type: application/json' \
    --data-binary @- |
  jq -er '"Authorization: Bearer " + .token' > "$state/portal.header"
curl -fsSG "$OM/api/v1/portal/meters/maas_inference_completions/query" \
  -H "@$state/portal.header" --data-urlencode groupBy=project |
  jq '{projects:[.data[]|{project:.groupBy.project,value}],total:([.data[].value] | add // 0)}'
unlink "$state/portal.header"
```

Use a private platform administrator session for global queries. A scoped
tenant usage application must derive its subject from the authenticated
tenant. For per-project restrictions inside the same tenant it must
enforce OSAC project membership before querying. The administrative API
should remain private.

### Billing boundary

The completion, input and output meters support showback. To produce
invoices, configure one OpenMeter customer per OSAC tenant, with the
tenant ID as its usage subject. Create separate input and output token
features and assign their rates through a plan and a subscription. Qualify
draft invoices with the sandbox app before enabling payments.
[OpenMeter billing overview](https://openmeter.io/docs/billing/overview) ·
[Customer attribution](https://openmeter.io/docs/billing/customer/quickstart)

The example captures completed OpenAI chat usage. Multimodal usage
dimensions, embeddings, cached-token pricing and incomplete responses are
outside this profile. The Collector queues after receipt, but the Envoy
telemetry hop can lose events when unavailable. Qualify an acknowledged
gateway event source or a replayable source of record, and reconcile usage
before invoicing. Count denied or throttled requests independently of
billable completions.

### Lab acceptance

Eight actual completions across two tenants and four projects produced
matching OpenMeter events. Tenant A had five requests, 109 input tokens
and 27 output tokens. Tenant B had three requests, 66 input tokens and
22 output tokens. The four project rows and both tenant rows reconciled
to eight requests, 175 input tokens and 49 output tokens. An anonymous
request got HTTP 401. Replaying one event returned HTTP 204 and left all
three meter totals unchanged. The collector queue claim was Bound, the
receiver ran under `restricted-v2`, and OpenMeter produced zero invoices.
In a separate protocol control after adding the native
key match, a MaaS API key and an OpenShift service account token each
returned HTTP 200. Only the normal MaaS API-key request contributed an
event. Use a subject filter to exclude that control from the two-tenant
totals.

The streaming follow-up reconciled three completed SSE requests and one
JSON control to four OpenMeter events, 92 input tokens and eight output
tokens. The provider returned an identity-encoded stream even when the
client accepted gzip. The gateway also supplied usage for a stream whose
client requested `include_usage:false`. An early client cancellation
produced no completion event. The parser controls exercised split SSE
frames, missing usage and missing `[DONE]`.

## 6. Stop or roll back

Remove only the added EnvoyFilter first. Verify the normal MaaS route
and inference continue responding. Revoke trial keys and remove their
disposable subscriptions and policy. Remove the receiver only after
permitting the queue to drain. Keep the OpenMeter database, meters and
PVCs if retaining usage history.

```bash
oc_hub -n "$GATEWAY_NAMESPACE" delete envoyfilter maas-openmeter-usage
for label in east west peer; do
  key_id=$(cat "$state/$label.key.id")
  curl -fsS --cacert "$GRID_CA" -H "@$state/$label.login.header" -X DELETE \
    "$MAAS_URL/maas-api/v1/api-keys/$key_id" -o /dev/null -w 'Revoke HTTP %{http_code}\n'
done
```

After confirming the trial keys are revoked, delete the grant,
subscriptions and model objects created for the trial. Let the receiver
drain before removing it.

```bash
oc_hub -n "$MODEL_NAMESPACE" delete maassubscriptions \
  "$TENANT_A_EAST_SUB" "$TENANT_A_WEST_SUB" "$TENANT_B_SUB"
oc_hub -n "$MODEL_NAMESPACE" delete maasauthpolicy "$MAAS_MODEL"
oc_hub -n "$MODEL_NAMESPACE" delete maasmodelref "$MAAS_MODEL"
oc_hub -n "$MODEL_NAMESPACE" delete externalmodels.inference.opendatahub.io "$MAAS_MODEL"
oc_hub -n "$GATEWAY_NAMESPACE" delete networkpolicy maas-openmeter-gateway-egress
oc_hub -n "$METERING_NAMESPACE" delete deployment,service,configmap maas-openmeter-receiver
oc_hub -n "$METERING_NAMESPACE" delete networkpolicy \
  maas-openmeter-gateway-ingress maas-openmeter-api-ingress
```

Keep or dispose of the queue PVC according to your data retention decision.
Stop the OpenMeter port-forward and remove temporary receipt and header
files.
