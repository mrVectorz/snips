# Run an on-demand GPU readiness check with NVCRE

NVCRE provides run evidence for a GPU set aside for validation. In the reference
trial, a cloud administrator checked one GPU while an inference workload on
the peer remained available. A CUDA smoke pass establishes a successful
calculation on the assigned GPU. Return-to-service policy can require
additional DCGM, bandwidth, topology and inference checks.

## Install and check the controller

NVCRE uses Kubeflow Trainer and JobSet even for a single `exec` workload.
First identify any existing installation from OpenShift AI or another tenant.
Reuse compatible controllers and CRDs through their owner. On a dedicated
spoke with no compatible installation, install Trainer and JobSet through
their documented release workflow. The reference versions are Trainer 2.2.1
and JobSet 0.11.0. Trainer's Helm chart can install JobSet with
`jobset.install=true`. Review the scope of its admission webhooks, especially
any Pod hooks. On shared spokes, scope compatible hooks through the owning
installation before proceeding. Generated webhook credentials stay private.
[NVCRE install and dependencies](https://docs.nvidia.com/cluster-readiness-engine/getting-started/install) · [Trainer installation](https://www.kubeflow.org/docs/components/trainer/operator-guides/installation/)

```bash
spoke get crd | grep -E 'trainer.kubeflow.org|jobsets.jobset.x-k8s.io|nvcre.nvidia.com'
spoke get deploy -A | grep -E 'trainer|jobset'
spoke get validatingwebhookconfigurations,mutatingwebhookconfigurations | grep -E 'trainer|jobset'
```

On a dedicated new spoke without these dependencies, inspect the pinned
chart first. Apply it only after reviewing the cluster-scoped resources,
admission selectors and image architecture. The reference shared-spoke
install used separately reviewed namespaced webhook selectors.

```bash
export TRAINER_NS=gpu-readiness-trainer
trainer_chart='oci://ghcr.io/kubeflow/charts/kubeflow-trainer@sha256:8e8e3de0257be804f60dbc8e6784eaddb64b2e158a46cade30ca18b6030183b1'
umask 077
D=$(mktemp -d)
helm pull "$trainer_chart" --destination "$D"
helm template gpu-trainer "$D"/kubeflow-trainer*.tgz \
  --namespace "$TRAINER_NS" --include-crds --set jobset.install=true > "$D/trainer.yaml"
helm upgrade --install gpu-trainer "$D"/kubeflow-trainer*.tgz --kube-context "$SPK_CONTEXT" \
  --namespace "$TRAINER_NS" --create-namespace --set jobset.install=true --wait --timeout 5m
spoke -n "$TRAINER_NS" get deploy,pods
```

When compatible dependencies already exist, this next section installs
only NVCRE. Keep the private render directory local.

```bash
umask 077
D=$(mktemp -d)
export NVCRE_NS=gpu-readiness RUN_NS=gpu-readiness-runs
spoke create namespace "$NVCRE_NS"
spoke create namespace "$RUN_NS"
chart='oci://ghcr.io/nvidia/cluster-readiness-engine@sha256:470e79b83153b402f5b29d0a6a2702628cea507bb66109e4ea64699d0c5252ed'
helm pull "$chart" --destination "$D"
helm template gpu-readiness "$D"/cluster-readiness-engine*.tgz --namespace "$NVCRE_NS" --include-crds \
  --set rbac.scope=namespaced --set "rbac.runNamespaces[0]=$RUN_NS" \
  --set metrics.serviceMonitor.enabled=false > "$D/nvcre.yaml"
```

Review the controller image and admission for its actual ServiceAccount.
NVCRE still uses cluster-scoped discovery and its own API types. The scoped
run binding restricts where it creates Trainer jobs. Install using the same
values and explicit context after checking CRD and controller ownership.

```bash
helm upgrade --install gpu-readiness "$D"/cluster-readiness-engine*.tgz --kube-context "$SPK_CONTEXT" \
  --namespace "$NVCRE_NS" --set rbac.scope=namespaced \
  --set "rbac.runNamespaces[0]=$RUN_NS" --set metrics.serviceMonitor.enabled=false \
  --wait --timeout 5m
spoke -n "$NVCRE_NS" get deploy,pods
spoke -n "$RUN_NS" get rolebindings
spoke explain workloadrun.spec.target --api-version=nvcre.nvidia.com/v1alpha1
```

## Submit one bounded run

Set `DIAG_NODE` to the exact hostname label of the reserved GPU node.
Verify no serving or other active workload has already requested its GPU.
Use maintenance controls so another workload cannot claim it between
preflight and scheduling. The image below is the pinned NVIDIA GPU Operator
validator image used for the reference CUDA smoke. Verify platform support and
use a corresponding approved image if running a different release.

```bash
export DIAG_NODE=gpu-worker-01
spoke get node "$DIAG_NODE" -L kubernetes.io/hostname
spoke get pods -A --field-selector "spec.nodeName=$DIAG_NODE" -o json | jq -r '
  .items[] | select(.status.phase!="Succeeded" and .status.phase!="Failed")
  | select(any(((.spec.initContainers//[])+.spec.containers)[];
      ((.resources.requests["nvidia.com/gpu"]//.resources.limits["nvidia.com/gpu"]//0)|tonumber)>0))
  | [.metadata.namespace,.metadata.name] | @tsv'
umask 077
RUN_FILE=$(mktemp)
cat > "$RUN_FILE" <<EOF
apiVersion: nvcre.nvidia.com/v1alpha1
kind: WorkloadRun
metadata:
  name: cuda-smoke
  namespace: ${RUN_NS:?}
spec:
  target:
    nodeSelector:
      kubernetes.io/hostname: ${DIAG_NODE:?}
  numNodes: 1
  gpusPerNode: 1
  image: nvcr.io/nvidia/gpu-operator@sha256:02933b43d286d1321cd0dadd460b9ae8f5e5c0ee99a087e2d10254febc94ba45
  framework:
    exec:
      command: ["sh", "-ec"]
      args: ["vectorAdd; nvidia-smi --query-gpu=uuid,name --format=csv,noheader"]
  resources:
    requests:
      cpu: 100m
      memory: 128Mi
    limits:
      cpu: "1"
      memory: 512Mi
  orchestration:
    placement: Pinned
    maxConcurrent: 1
    timeoutPerJob: 2m
EOF
spoke create --validate=strict --dry-run=server -f "$RUN_FILE" -o json |
  jq -e --arg host "$DIAG_NODE" '.spec.target.nodeSelector["kubernetes.io/hostname"]==$host and .spec.numNodes==1 and .spec.gpusPerNode==1'
spoke create -f "$RUN_FILE"
spoke -n "$RUN_NS" wait workloadrun/cuda-smoke --for=condition=Succeeded --timeout=5m
spoke -n "$RUN_NS" get workloadruns,workflows.nvcre.nvidia.com,jobs.nvcre.nvidia.com,trainjobs,jobsets,pods -o wide
```

Check the workload pod's logs for `Test PASSED` and the assigned GPU UUID.
If the run fails, archive the WorkloadRun status, Events, NVCRE Job objects
and pod logs before retry or cleanup. Retries and pod deletion can remove
previous worker logs. A green controller scrape only establishes that the
controller is answering monitoring requests. WorkloadRun status and the
retained evidence remain the inputs to the maintenance decision.

The ACM dashboards link this procedure to the affected spoke through the
operator workflow. Durable NVCRE result export and automatic Praxis return
to rotation are separate integration work. Remove the exact run after
archiving its evidence. Uninstall only the dedicated Helm release if no other
runs use it. CRDs and shared Trainer and JobSet resources have their own owners.
