# Validate MaaS key access when an OSAC project member leaves

Use an existing OSAC and AI Grid deployment to walk a two-project test.
Two people in one OSAC tenant use the same model through the MaaS gateway.
Each person can issue a key only for their own subscription. Remove one person
from their project and confirm when they lose both inference access and the
ability to issue another key. Keep the other project serving throughout.

The executed trial used named OSAC and OpenShift sessions, an explicit
project-to-subscription mapping and MaaS's key API. The OSAC CLI checks
project access. Use the same acceptance steps for the OSAC key workflow once
its CLI and Fulfillment commands are available.

## 1. Prepare the fixtures

1. In a disposable OSAC tenant, create two projects and two named test
   users. Assign one viewer per project. Record the tenant ID, both project
   IDs and the membership ID for the first user. Use the project membership
   flow in the [OSAC tenant identity and access guide](https://github.com/osac-project/osac/blob/main/docs/guides/tenant-identity-and-access-guide.md).
2. Publish a disposable model alias through the existing Grid path. Use
   a model reference and model-access policy dedicated to this alias
   with both named users as subjects. Give each project one
   `MaaSSubscription` with its corresponding named OpenShift identity in
   `spec.owner.users`. Match that identity to the named OSAC member.
3. Set the subscription's `spec.tokenMetadata.organizationId` to the OSAC
   tenant ID and `spec.tokenMetadata.costCenter` to the corresponding
   project ID. Confirm the model reference is Ready and both subscriptions
   are Active. Select the subscription explicitly when issuing the key.
   Use distinct projects and separate identities. [Subscription example](openmeter-maas/README.md#3-bind-subscriptions-to-osac-tenants-and-projects)
4. Give the test operator the public OSAC URL and CA, the hub OpenShift API
   and CA, the MaaS key endpoint, and the exact HTTPS chat completions URL.
   The chat URL depends on the gateway and model route. Get it from the
   deployed model or your administrator. [OSAC sign-in](OSAC-INFERENCE-MOP.md#3-sign-in-and-make-the-first-osac-api-read)

Open separate OSAC CLI profiles and separate OpenShift kubeconfigs for the
two named users. Run the test commands from Bash with `oc`, `osac`,
`curl` and `jq`. Keep shell tracing off.

```bash
export PUBLIC_OSAC=https://fulfillment.example.org
export OSAC_CA=/secure/path/osac-ca.pem
export GRID_CA=/secure/path/gateway-ca.pem
export EAST_OSAC_CONFIG=/secure/path/east-osac-profile
export WEST_OSAC_CONFIG=/secure/path/west-osac-profile
export EAST_HUB_KUBECONFIG=/secure/path/east-kubeconfig
export WEST_HUB_KUBECONFIG=/secure/path/west-kubeconfig
export ADMIN_OSAC_CONFIG=/secure/path/administrator-private-osac-profile
export HUB_KUBECONFIG=/secure/path/administrator-hub-kubeconfig
export MODEL_NAMESPACE=models-as-a-service
export TRIAL_MODEL=replace-with-model-alias
export EAST_SUB=replace-with-east-subscription
export WEST_SUB=replace-with-west-subscription
export EAST_PROJECT_ID=replace-with-east-project-id
export WEST_PROJECT_ID=replace-with-west-project-id
export EAST_MEMBERSHIP_ID=replace-with-east-project-membership-id

export KEY_API=https://maas.example.org/maas-api/v1/api-keys
export CHAT_URL=https://maas.example.org/v1/chat/completions

east() { OSAC_CONFIG="${EAST_OSAC_CONFIG:?}" osac "$@"; }
west() { OSAC_CONFIG="${WEST_OSAC_CONFIG:?}" osac "$@"; }
admin() { OSAC_CONFIG="${ADMIN_OSAC_CONFIG:?}" osac "$@"; }
hub() { oc --kubeconfig "${HUB_KUBECONFIG:?}" --request-timeout=15s "$@"; }

hub -n "$MODEL_NAMESPACE" get maassubscription "$EAST_SUB" "$WEST_SUB" -o json |
  jq '.items[]|{name:.metadata.name,phase:.status.phase,owners:.spec.owner.users,
    tenant:.spec.tokenMetadata.organizationId,project:.spec.tokenMetadata.costCenter}'
```

## 2. Check project and key boundaries

With each named profile authenticated, examine the project lists and get
the projects by ID. Expect each user to see their own project. The peer
project should be absent from the list and its direct Get should fail.
Common projects may appear in both lists.

```bash
east whoami
east get projects
east get project "$EAST_PROJECT_ID"
east get project "$WEST_PROJECT_ID"
west whoami
west get projects
west get project "$WEST_PROJECT_ID"
west get project "$EAST_PROJECT_ID"
```

Save the two OpenShift bearer headers in a private directory and use one
file per operation. The bearer used to manage keys is the named user's
OpenShift token. The bearer used for inference is the newly returned MaaS
key.

```bash
umask 077
state=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/maas-offboarding.XXXXXXXX")
{
  printf 'Authorization: Bearer '
  oc --kubeconfig "$EAST_HUB_KUBECONFIG" whoami -t
} > "$state/east.login"
{
  printf 'Authorization: Bearer '
  oc --kubeconfig "$WEST_HUB_KUBECONFIG" whoami -t
} > "$state/west.login"

mint() {
  local login=$1 subscription=$2 label=$3
  jq -nc --arg sub "$subscription" --arg label "$label"     '{name:$label,subscription:$sub,ephemeral:true,expiresIn:"1h"}' |
    curl -sS --max-time 25 --cacert "$GRID_CA"       -H "@$state/$login.login" -H 'Content-Type: application/json'       -o "$state/$label.json" -w 'HTTP %{http_code}\n' --data-binary @- "$KEY_API"
}

mint east "$WEST_SUB" east-cross
mint west "$EAST_SUB" west-cross
mint east "$EAST_SUB" east-own
mint west "$WEST_SUB" west-own
for label in east-own west-own; do
  jq -er '.id' "$state/$label.json" > "$state/$label.id"
  jq -er '"Authorization: Bearer " + .key' "$state/$label.json" > "$state/$label.inference"
done

read_key() {
  local login=$1 label=$2
  curl -sS --max-time 20 --cacert "$GRID_CA" -H "@$state/$login.login"     -o "$state/key-read.json" -w 'HTTP %{http_code}\n'     "$KEY_API/$(cat "$state/$label.id")"
}
read_key east east-own
jq -e --arg sub "$EAST_SUB" '.subscription==$sub and ((.key // "") == "")' "$state/key-read.json"
read_key east west-own

infer() {
  local label=$1
  jq -nc --arg model "$TRIAL_MODEL"     '{model:$model,messages:[{role:"user",content:"Reply with the word ready."}],max_tokens:16}' |
    curl -sS --max-time 30 --cacert "$GRID_CA"       -H "@$state/$label.inference" -H 'Content-Type: application/json'       -o "$state/inference.json" -w 'HTTP %{http_code}\n' --data-binary @- "$CHAT_URL"
}
infer east-own
infer west-own
```

The executed trial got `400` for the other subscription, `201` for each
own subscription, `200` for reading the owned key, `404` for reading
the other user's key ID, and `200` for both inference calls. Key reads
did not reveal the key plaintext.

## 3. Remove project access and retire the MaaS keys

The OSAC administrator removes only the first user's disposable
membership. Verify the membership is gone and have the first user
authenticate again.

```bash
admin get projectmembership "$EAST_MEMBERSHIP_ID"
admin delete projectmembership "$EAST_MEMBERSHIP_ID"
east logout
east login --ca-file "$OSAC_CA" --flow device   --scopes 'openid,organization:*' "$PUBLIC_OSAC"
east whoami
east get project "$EAST_PROJECT_ID"
west get project "$WEST_PROJECT_ID"

infer east-own
mint east "$EAST_SUB" east-after-osac
if jq -e '.id and .key' "$state/east-after-osac.json" >/dev/null; then
  jq -er '.id' "$state/east-after-osac.json" > "$state/east-after-osac.id"
fi
```

In the trial, fresh OSAC project access was denied for East and still
worked for West. East's old inference key still returned `200`.
East could mint another key with `201` while the corresponding MaaS
subscription still allowed that user.

Revoke both East keys as their owner. Then remove East's **disposable,
single-project subscription** as the hub administrator. For a shared
subscription, remove only the specific user's entitlement through the
approved policy change. Verify the sibling subscription remains Active.

```bash
revoke() {
  local login=$1 label=$2
  curl -sS --max-time 20 --cacert "$GRID_CA" -H "@$state/$login.login"     -X DELETE -o "$state/revoke.json" -w 'HTTP %{http_code}\n'     "$KEY_API/$(cat "$state/$label.id")"
}
revoke east east-own
if [[ -s "$state/east-after-osac.id" ]]; then
  revoke east east-after-osac
fi
infer east-own
hub -n "$MODEL_NAMESPACE" delete maassubscription "$EAST_SUB"
hub -n "$MODEL_NAMESPACE" get maassubscription "$WEST_SUB"
mint east "$EAST_SUB" east-after-maas
infer west-own
```

Expect `200` on revoke, `403` on the revoked key, `400` when East
requests a key for the removed subscription, and `200` from West.
Wait for policy reconciliation and retest if a call races the change.
An unexpected successful mint creates another test key. Record its ID
and revoke it as part of cleanup.

## 4. Clean up and record acceptance

1. Revoke West's test key with `revoke west west-own`. Check the result
   and repeat inference to confirm the key is rejected. Review private
   responses from any unexpected successful mint. Save the returned ID to the corresponding
   `$state/<label>.id` file, then call `revoke <issuing-user> <label>` for each key.
2. Remove the disposable subscriptions, model access policy and model
   reference in that order. Verify the existing Grid model remains Ready.
3. Delete the remaining disposable project membership, then the trial
   projects, tenant and identity fixtures if the run created them. Log out
   from the named OSAC and OpenShift sessions. Remove private header and
   response files after saving a sanitised receipt with statuses only.
4. Record four independent results: OSAC project access, key issuance,
   old-key inference and sibling-project inference. The current procedure
   has explicit OSAC and MaaS offboarding steps. An integrated OSAC
   workflow should pass the same checks using its key lifecycle commands.
