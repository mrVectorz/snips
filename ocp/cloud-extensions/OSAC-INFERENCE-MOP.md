# Onboard an OSAC user and call an inference endpoint

This procedure assumes OSAC, its identity provider and an OpenAI-compatible inference gateway are already deployed. It covers an existing tenant and model grant. The service administrator supplies the gateway policy and publishes the model and endpoint on the tenant record.

For per-project MaaS subscriptions and user removal, see the [MaaS key offboarding procedure](OSAC-MAAS-PROJECT-OFFBOARDING-MOP.md).

| Identity | Access |
| --- | --- |
| Named OSAC user | Signs in through the browser and reads the tenant's service metadata using the `tenant-reader` role |
| Workload OAuth client | Uses its own bearer token to call the inference gateway under the provisioned model grant |

Adding a user or granting `tenant-reader` does not provision a workload identity. Validate the grant with the inference service administrator before handing over the endpoint.

## 1. Gather the handoff details

**Administrator and tenant user.** Work in Bash. Install a compatible `osac` CLI, `grpcurl`, `jq` and Python 3.9 or later. Get the public Tenants protobuf descriptor set and the public CA files for your deployment from the administrator. The browser must trust the CA used by the device login site. The scripts use the operating system trust store when their CA options are omitted.

Run this block from the directory containing the two Python scripts. Replace the examples with your deployment's values. Run it in each terminal used for the procedure.

```bash
PILOT_CLIENT="$PWD/osac_inference_client.py"
BURST_CLIENT="$PWD/inference_burst.py"
OSAC_TENANT=demo-tenant
PUBLIC_OSAC=https://fulfillment.example.org
PRIVATE_OSAC=https://fulfillment-admin.example.org
PRIVATE_OSAC_GRPC=fulfillment-admin.example.org:443
OIDC_ISSUER=https://identity.example.org/realms/osac
EXPECTED_BASE_URL=https://inference.example.org/v1
INFERENCE_CLIENT_ID=demo-inference-client
OSAC_ADMIN_CLIENT_ID=osac-admin

OSAC_CA="$HOME/.config/example-osac/osac-ca.pem"
GATEWAY_CA="$HOME/.config/example-osac/gateway-ca.pem"
TENANTS_PROTOSET="$HOME/.config/example-osac/public-tenants.pb"

URL_ANNOTATION=inference.example.org/base-url
MODEL_ANNOTATION=inference.example.org/model

osac login --help
grpcurl -help
python3 "$PILOT_CLIENT" --help
```

**Pass:** the CLI supports device login and `--ca-file`. The service owner has confirmed the approved tenant, endpoint, model, workload client ID, scope and access period. The annotation keys are deployment conventions. Use the keys your administrator publishes.

## 2. Confirm the tenant and prepare the user

**Administrator.** Use a separate terminal. Set `OSAC_ADMIN_SECRET_FILE` to the private file supplied by your secret store for the administrator client. Keep shell tracing off. Use a dedicated CLI profile.

```bash
umask 077
ADMIN_CONFIG=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/osac-inference-admin.XXXXXX")
OSAC_CONFIG="$ADMIN_CONFIG" osac login --private \
  --ca-file "$OSAC_CA" --issuer "$OIDC_ISSUER" \
  --flow credentials --client-id "$OSAC_ADMIN_CLIENT_ID" \
  --client-secret-file "${OSAC_ADMIN_SECRET_FILE:?set the administrator credential file path}" \
  "$PRIVATE_OSAC"

OSAC_CONFIG="$ADMIN_CONFIG" osac get tenants \
  --filter "this.id == \"$OSAC_TENANT\"" -o json |
  jq -e --arg url "$URL_ANNOTATION" --arg model "$MODEL_ANNOTATION" \
    '{id, state: .status.state, url: .metadata.annotations[$url],
      model: .metadata.annotations[$model]}'
```

**Pass:** the exact tenant is `TENANT_STATE_SYNCED` and carries the expected HTTPS endpoint and model ID. If either annotation is absent, have the service owner publish the two agreed discovery fields. This metadata describes a service whose gateway entitlement is already configured.

If you need to export the public descriptors for this API build, use the authenticated private server's reflection service. Supply the resulting descriptor file to the user along with the appropriate CA files.

```bash
OSAC_ADMIN_TOKEN="$(OSAC_CONFIG="$ADMIN_CONFIG" osac get token)" \
  grpcurl -cacert "$OSAC_CA" -expand-headers -max-time 15 \
    -H 'authorization: Bearer ${OSAC_ADMIN_TOKEN}' \
    -protoset-out ./public-tenants.pb "$PRIVATE_OSAC_GRPC" \
    describe osac.public.v1.Tenants
```

For a Keycloak-backed deployment:

1. Open the Keycloak admin console and select the OSAC realm.
2. In **Users**, search for the exact named identity. If a new local account is needed, choose **Add user**, complete the required profile fields and use the realm's approved account activation flow. For federated access, use the tenant's assigned identity provider.
3. In **Organizations**, open the enabled organisation whose alias matches the tenant. Under **Members**, verify the named user is present. For an existing realm user, add that user to the organisation if needed.
4. Hand over the public Fulfillment URL and sign-in instructions. Have the workload owner obtain their own OAuth credential from the approved secret store. [Keycloak administration guide](https://www.keycloak.org/docs/latest/server_admin/index.html#_managing_organizations)

**Pass:** the individual is enabled and belongs to the intended tenant organisation. The first API call in step 3 creates the OSAC user record if it does not already exist.

## 3. Sign in and make the first OSAC API read

**Tenant user.**

```bash
umask 077
export OSAC_CONFIG
OSAC_CONFIG=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/osac-inference-user.XXXXXX")
osac login --ca-file "$OSAC_CA" --flow device \
  --scopes 'openid,organization:*' "$PUBLIC_OSAC"
```

Open the device link in a private browser window, confirm the expected identity provider, enter the one-time code if asked, complete sign-in and approve the CLI session. Then run a real API read in the same terminal.

```bash
osac whoami
osac get computeinstances
```

**Pass:** `whoami` shows your named account and assigned tenant. The API read can return an empty list. If it is denied, ask the administrator to check whether the first request created your OSAC user record. A mismatched tenant needs correction before you continue. [OSAC tenant identity and access guide](https://github.com/osac-project/osac/blob/main/docs/guides/tenant-identity-and-access-guide.md)

## 4. Grant tenant-reader and verify reconciliation

**Administrator.** In the private admin terminal, substitute the actual username. Confirm the user has joined the intended organisation. Check the existing bindings before creating one.

```bash
OSAC_USERNAME=replace-with-assigned-username
BINDING_NAME="inference-reader-$OSAC_USERNAME"

OSAC_CONFIG="$ADMIN_CONFIG" osac get users \
  --filter "this.spec.username == \"$OSAC_USERNAME\"" -o json |
  jq -e '{id, username: .spec.username, tenant: .metadata.tenant}'

OSAC_CONFIG="$ADMIN_CONFIG" osac get rolebindings \
  --filter "this.metadata.tenant == \"$OSAC_TENANT\"" -o json |
  jq '{id, name: .metadata.name, role: .spec.role.name, users: .spec.users}'
```

Record the OSAC user ID from the matching row. If the row is missing, confirm the user has made a real API call. If a correct `tenant-reader` binding already exists, use it.

```bash
OSAC_USER_ID=replace-with-reviewed-osac-user-id

jq -n --arg tenant "$OSAC_TENANT" --arg name "$BINDING_NAME" --arg user "$OSAC_USER_ID" \
  '{object: {metadata: {name: $name, tenant: $tenant},
    spec: {role: {name: "tenant-reader"}, users: [{id: $user}]}}}' |
  OSAC_ADMIN_TOKEN="$(OSAC_CONFIG="$ADMIN_CONFIG" osac get token)" \
  grpcurl -cacert "$OSAC_CA" -expand-headers -max-time 15 \
    -H 'authorization: Bearer ${OSAC_ADMIN_TOKEN}' -d @ \
    "$PRIVATE_OSAC_GRPC" osac.private.v1.RoleBindings/Create |
  jq -e '.object | {id, name: .metadata.name, state: .status.state}'

OSAC_CONFIG="$ADMIN_CONFIG" osac get rolebindings \
  --filter "this.metadata.name == \"$BINDING_NAME\" && this.metadata.tenant == \"$OSAC_TENANT\"" \
  -o json |
  jq -e '{id, tenant: .metadata.tenant, users: .spec.users,
          role: .spec.role.name, state: .status.state}'
```

**Pass:** the exact binding reaches `ROLE_BINDING_STATE_READY` and lists the intended tenant, user and role. Record its ID. If it stays pending, inspect the binding conditions before retrying.

## 5. Discover the service as the tenant

**Tenant user.** After the grant is ready, refresh your identity with a new browser device login in the same dedicated CLI profile. Confirm `tenant-reader` in `whoami`. Use process substitution to pass the CLI token to the helper without displaying it.

```bash
osac logout
osac login --ca-file "$OSAC_CA" --flow device \
  --scopes 'openid,organization:*' "$PUBLIC_OSAC"
osac whoami

DISCOVERY=$(python3 "$PILOT_CLIENT" discover \
  --tenant "$OSAC_TENANT" --fulfillment-url "$PUBLIC_OSAC" \
  --fulfillment-ca "$OSAC_CA" --protoset "$TENANTS_PROTOSET" \
  --url-annotation "$URL_ANNOTATION" --model-annotation "$MODEL_ANNOTATION" \
  --expected-base-url "$EXPECTED_BASE_URL" \
  --bearer-file <(osac get token))

printf '%s\n' "$DISCOVERY" | jq -e '{tenant, base_url, model}'
INFERENCE_BASE_URL=$(jq -er '.base_url' <<< "$DISCOVERY")
INFERENCE_MODEL=$(jq -er '.model' <<< "$DISCOVERY")
```

**Pass:** the helper returns the approved tenant, HTTPS endpoint and model ID. If discovery fails or the URL differs from the approved one, resolve that with the service owner before sending inference credentials.

## 6. List models and make a single inference call

**Workload owner.** Use the inference client registration and the separate secret supplied for it. The following commands prompt for the client secret on a controlling terminal. For automation, replace `--prompt-secret` with `--secret-file /path/to/private/client-secret`. To use a previously issued inference bearer, replace the OAuth options with `--bearer-file /path/to/private/access-token`.

```bash
inference_args=(
  --base-url "${INFERENCE_BASE_URL:?complete discovery first}"
  --gateway-ca "$GATEWAY_CA"
  --token-url "$OIDC_ISSUER/protocol/openid-connect/token"
  --token-ca "$OSAC_CA"
  --client-id "$INFERENCE_CLIENT_ID"
  --prompt-secret
)

python3 "$PILOT_CLIENT" models "${inference_args[@]}"
printf '%s\n' 'Reply with a short greeting.' |
  python3 "$PILOT_CLIENT" chat "${inference_args[@]}" \
    --model "${INFERENCE_MODEL:?complete discovery first}" --max-tokens 64 --stdin
```

**Pass:** the model list includes the discovered model and chat returns a completion. The helper traces the TLS connection, HTTP methods and URLs, status, latency and available token counts to stderr. It redacts credentials and prompt contents. The command result goes to stdout. Use `--quiet` to suppress the trace.

## 7. Optionally run a bounded burst

**Workload owner.** Use an endpoint approved for concurrent requests. The burst verifies the selected model before sending requests and reports per-request status, latency and available token counts.

```bash
python3 "$BURST_CLIENT" "${inference_args[@]}" \
  --model "$INFERENCE_MODEL" --requests 4 --max-tokens 128
```

For an approved vLLM metrics listener, add `--metrics-url` with its full scrape URL and `--metrics-ca` if it uses a custom CA. The script samples `vllm:num_requests_running` and `vllm:num_requests_waiting` independently of the tenant requests. It sends no inference bearer to the metrics listener.

A platform operator can also run the burst through an existing loopback port-forward to a predictor. Use `--local-port 18081 --model MODEL_ID` in place of the gateway and OAuth options. That mode uses the predictor's own `/metrics` by default. A direct predictor burst measures serving behaviour through that tunnel. Use the authenticated gateway example to validate tenant access.

## 8. Record results and remove access

Record the tenant, named user, RoleBinding ID, workload client ID, returned endpoint/model, UTC time and response status. Keep device codes, tokens, credentials and prompts out of shared evidence.

| Symptom | Check |
| --- | --- |
| Unexpected tenant or no visible record | Confirm the browser identity, organisation and Ready binding, then renew the CLI session |
| Tenant record lacks a model or URL | Confirm the administrator published the expected annotation keys |
| Token endpoint rejects the request | Check the token URL and client registration with the workload administrator |
| Inference endpoint returns 401 | Check whether the bearer is expired or issued for a different audience |
| Inference endpoint returns 403 | Check the workload grant and model allowlist with the service administrator |
| Inference returns 503 or times out | Report the UTC time and status for gateway and provider triage |

To end a session, run `osac logout` in the dedicated user profile. At access expiry, the administrator verifies the exact per-user RoleBinding against the recorded tenant and user, then removes that binding.

```bash
BINDING_ID=replace-with-reviewed-role-binding-id
OSAC_CONFIG="$ADMIN_CONFIG" osac get rolebindings "$BINDING_ID" -o json |
  jq -e '{id, tenant: .metadata.tenant, users: .spec.users}'

jq -nc --arg id "$BINDING_ID" '{id: $id}' |
  OSAC_ADMIN_TOKEN="$(OSAC_CONFIG="$ADMIN_CONFIG" osac get token)" \
  grpcurl -cacert "$OSAC_CA" -expand-headers -max-time 15 \
    -H 'authorization: Bearer ${OSAC_ADMIN_TOKEN}' -d @ \
    "$PRIVATE_OSAC_GRPC" osac.private.v1.RoleBindings/Delete

OSAC_CONFIG="$ADMIN_CONFIG" osac get rolebindings "$BINDING_ID"
```

**Pass:** the binding is absent. Remove the named organisation membership or revoke the user's sessions as agreed, and verify discovery is denied after the old token expires. Verify a remaining authorised user can still discover the endpoint. For an expiring workload grant, use the gateway administrator's entitlement removal and revoke or rotate the associated client credential. End the private CLI session and release the credential file.

```bash
OSAC_CONFIG="$ADMIN_CONFIG" osac logout
```
