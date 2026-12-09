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

## 1. Verify prerequisites and select the metered route

Run from the directory containing this guide. Set the kubeconfig, gateway
and storage settings explicitly. Choose a disposable MaaS model alias backed
by an existing Praxis provider. Verify that it serves using a named MaaS
key before adding the metering filter. The alias used by the runbook is
separate from any shared model alias.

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
oc_hub() { oc --kubeconfig "${HUB_KUBECONFIG:?}" "$@"; }

oc_hub whoami --show-server
oc_hub get clusterversion version -o jsonpath='{.spec.clusterID}{"\n"}'
oc_hub get sc "$BACKEND_STORAGE_CLASS" "$QUEUE_STORAGE_CLASS"
oc_hub -n "$GATEWAY_NAMESPACE" get gateway "$GATEWAY_NAME"
oc_hub -n "$GATEWAY_NAMESPACE" get envoyfilter
```

Confirm the Gateway is Programmed. Verify the request filter chain with
the Istio gateway's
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
jq -nc --arg name "$MAAS_MODEL" --arg ns "$MODEL_NAMESPACE" '{
  apiVersion:"maas.opendatahub.io/v1alpha1",kind:"MaaSModelRef",
  metadata:{name:$name,namespace:$ns},spec:{modelRef:{kind:"ExternalModel",name:$name}}}' |
  oc_hub create --validate=strict -f -
```

## 2. Prepare OpenMeter

Reuse a private OpenMeter OSS deployment if present. The tested stack uses
OpenMeter OSS v1.0.0-beta.241, Kafka, ClickHouse, PostgreSQL and Redis. The
`backend/` manifests provide the matching single-replica lab installation
under OpenShift's `restricted-v2` SCC. Plan persistence and availability
separately for a production installation. The bundled API service and
ingestion endpoint are cluster-local. Use a private administrator
port-forward and network policies to constrain access to the API.

For a fresh installation, create a dedicated namespace and the backend
secrets once. The supplied manifests reference the secrets by name.
Retain the credentials in the cluster's approved secret store.

```bash
oc_hub create namespace "$METERING_NAMESPACE"
envsubst '${METERING_NAMESPACE}' < backend/namespace-access.yaml |
  oc_hub apply --validate=strict -f -

(
  set -euo pipefail
  umask 077
  tmp=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/openmeter.XXXXXXXX")
  trap 'rm -f "$tmp"/{postgres-password,clickhouse-password,signing-key}; rmdir "$tmp"' EXIT
  for field in postgres-password clickhouse-password signing-key; do
    openssl rand -hex 32 | tr -d '\n' > "$tmp/$field"
  done
  oc_hub -n "$METERING_NAMESPACE" create secret generic openmeter-database \
    --from-file=postgres-password="$tmp/postgres-password" \
    --from-file=clickhouse-password="$tmp/clickhouse-password"
  oc_hub -n "$METERING_NAMESPACE" create secret generic openmeter-portal \
    --from-file=signing-key="$tmp/signing-key"
)

envsubst '${METERING_NAMESPACE} ${BACKEND_STORAGE_CLASS}' < backend/dependencies.yaml |
  oc_hub apply --validate=strict -f -
for app in meter-kafka meter-clickhouse meter-postgres meter-redis; do
  oc_hub -n "$METERING_NAMESPACE" rollout status "deployment/$app" --timeout=180s
done

for app in openmeter openmeter-sink; do
  envsubst '${METERING_NAMESPACE}' < "backend/$app.yaml" |
    oc_hub apply --validate=strict -f -
  target="$app"
  if test "$target" = openmeter; then target=openmeter-api; fi
  oc_hub -n "$METERING_NAMESPACE" rollout status "deployment/$target" --timeout=180s
done
oc_hub -n "$METERING_NAMESPACE" get pods,pvc
```

Use a separate terminal for the port-forward. Leave it running during
validation and terminate it with Ctrl+C afterwards.

```bash
oc --kubeconfig "$HUB_KUBECONFIG" -n "$METERING_NAMESPACE" port-forward \
  --address 127.0.0.1 svc/openmeter-api 18888:80
```

In the original terminal, create three separate meter definitions before
enabling usage. If a name already exists, read its definition and confirm
the event type, aggregation and dimensions match before reusing it.

```bash
export OM=http://127.0.0.1:18888
for suffix in completions input_tokens output_tokens; do
  aggregation=SUM
  field=".$suffix"
  if test "$suffix" = completions; then aggregation=COUNT; field=; fi
  jq -nc --arg slug "maas_inference_$suffix" --arg agg "$aggregation" --arg field "$field" '
    {slug:$slug,aggregation:$agg,eventType:"maas.inference.completed.v1",
      groupBy:{project:"$.project_id",model:"$.model"}} |
    if $field=="" then . else .+{valueProperty:("$"+$field)} end' |
    curl -fsS "$OM/api/v1/meters" -H 'Content-Type: application/json' \
      --data-binary @- | jq '{slug,aggregation,eventType,groupBy,valueProperty}'
done
```

## 3. Bind subscriptions to OSAC tenants and projects

In OSAC, create or identify the two tenant and project IDs you will use.
Use distinct project names throughout the test. In the lab, repeating
project names across tenants made the second tenant's named project
memberships fail with `Project '<name>' no longer exists`. Unique project
names resolved it. Verify project membership under each named OSAC login.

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

```bash
umask 077
state=$(mktemp -d)
oc_hub -n "$MODEL_NAMESPACE" get maassubscriptions \
  "$TENANT_A_EAST_SUB" "$TENANT_A_WEST_SUB" "$TENANT_B_SUB" -o json |
  jq -e '
    [.items[] | select(.status.phase == "Active") |
     {key:.metadata.name,
      value:{tenant_id:.spec.tokenMetadata.organizationId,
             project_id:.spec.tokenMetadata.costCenter}}]
    | select(length == 3 and all(.[]; .value.tenant_id and .value.project_id))
    | from_entries' > "$state/assignments.json"

oc_hub -n "$METERING_NAMESPACE" create configmap maas-openmeter-receiver \
  --from-file=usage_adapter.py --from-file=collector.yaml \
  --from-file="$state/assignments.json" --dry-run=client -o yaml |
  oc_hub apply --validate=strict -f -
```

Set the three subscription variables before running the example. Adjust
the expected count if adding further projects. Never publish a populated
assignment file to a public repository.

## 4. Deploy reception, then enable scoped export

Confirm your OpenMeter service targets the configured pod label and port.
The network policy grants that port to the adapter. The receiver policy
allows TLS OTLP on 4317 from the selected MaaS gateway pods. Review existing
policies for broader admission. The adapter listens inside the pod only.
OpenShift supplies the service TLS cert and the gateway verifies it using
the service CA. The Collector queues deliveries on an RWO PVC.

```bash
envsubst < receiver.yaml > "$state/receiver.yaml"
oc_hub apply --dry-run=server --validate=strict -f "$state/receiver.yaml"
oc_hub apply -f "$state/receiver.yaml"
oc_hub -n "$METERING_NAMESPACE" rollout status deploy/maas-openmeter-receiver --timeout=180s
oc_hub -n "$METERING_NAMESPACE" get pvc maas-openmeter-queue

envsubst < gateway.yaml > "$state/gateway.yaml"
oc_hub apply --dry-run=server --validate=strict -f "$state/gateway.yaml"
oc_hub apply -f "$state/gateway.yaml"
oc_hub -n "$GATEWAY_NAMESPACE" exec deploy/"$GATEWAY_DEPLOYMENT" \
  -c istio-proxy -- pilot-agent request GET config_dump |
  jq -e '.. | objects | select(.name? == "maas_openmeter_otlp") | .name'
```

Set `GATEWAY_DEPLOYMENT` to the existing Gateway's Deployment. The config
dump confirms the live proxy received the OTLP cluster configuration. If
the filter is missing or Istio rejects it, remove the added EnvoyFilter and
inspect the gateway's xDS status before retrying. After a mapping ConfigMap
change, roll only the receiver Deployment to reload the assignment file.
The receiver's Recreate strategy avoids a multi-attach on an RWO volume.

## 5. Reconcile a test run

Use an independent private authorization header file per project, in the
format `Authorization: Bearer …`. Issue keys with a short lifetime
through the named MaaS identity as in the onboarding guide. Use synthetic
prompts. Capture usage from the response, then independently query the
meter. The inference client sends only the inference request.

```bash
export MAAS_URL=https://maas.example.com
export GRID_CA=/secure/path/to/trusted-ca.pem
umask 077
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
rm -f "$state/portal.header"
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
oc_hub -n "$GATEWAY_NAMESPACE" delete networkpolicy maas-openmeter-gateway-egress
oc_hub -n "$METERING_NAMESPACE" delete deployment,service,configmap maas-openmeter-receiver
oc_hub -n "$METERING_NAMESPACE" delete networkpolicy \
  maas-openmeter-gateway-ingress maas-openmeter-api-ingress
```

Keep or dispose of the queue PVC according to your data retention decision.
Stop the OpenMeter port-forward and remove temporary receipt and header
files.
