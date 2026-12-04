# AI Grid GPU observability on OpenShift

Start with a GPU-enabled OpenShift spoke and an ACM hub. Throughout this guide,
**Blue** is an example name for the ACM hub and **gpu-spoke-a** is the managed
cluster registration. Use your own contexts, names and registry access.

```mermaid
flowchart LR
  subgraph S[GPU OpenShift spoke]
    GPU[NVIDIA GPUs] --> DCGM[DCGM HostEngine]
    DCGM --> DX[GPU Operator DCGM Exporter]
    DCGM --> FI[Optional Fleet Intelligence Agent]
    DCGM --> NV[NVSentinel GPU monitor]
    J[Node journal] --> NVX[NVSentinel syslog monitor]
    DX --> P[Platform Prometheus]
    FI --> MP[Metrics-only proxy]
    MP --> U[User workload Prometheus]
    NV --> U
    NVX --> U
    V[vLLM and llm-d] --> U
    NVC[NVCRE WorkloadRun] --> E[Spoke run evidence]
  end
  subgraph H[Blue ACM hub]
    A[Scoped ACM collection] --> T[Thanos]
    T --> G[Grafana]
  end
  P --> A
  U --> A
  E --> O[Operator decides return to service]
```

| Step | Operator task | Procedure |
| --- | --- | --- |
| 1 | Connect the clusters and validate the GPU Operator, DCGM and native ECC | [Hub, spoke and native GPU metrics](01-foundation.md) |
| 2 | Add monitoring-only NVSentinel and optional Fleet Intelligence | [Health and event sources](02-health-agents.md) |
| 3 | Qualify a GPU already reserved for maintenance | [NVCRE diagnostics](03-readiness.md) |
| 4 | Forward selected series and import both dashboards | [ACM and Grafana](04-acm-dashboards.md) |

[See the reference hub and spoke screenshots](04-acm-dashboards.md#screenshots-from-the-reference-trial).

The reference runs used OpenShift 4.22, certified GPU Operator 26.7.2,
DCGM 4.6.1, DCGM Exporter 4.6.1-4.8.4, NVSentinel 1.32.0, Fleet Intelligence
1.6.1, NVCRE 0.14.0 and ACM 5.0.1 with legacy collection. The ARM64 overlays
are release-specific. The examples use generic names and do not contain
environment credentials or captures. Render and review them for your target.

The reference tests established local native ECC, scoped central collection
of Fleet Intelligence ECC, and NVSentinel XID series. They separately
demonstrated a one-GPU NVCRE run. Native ECC forwarding is included as a
deployment step to verify on your hub. The two portable dashboards contain
12 queries checked against the reference Thanos API. Eleven returned series.
The native ECC panel had no series because central forwarding of those
counters had only reached the dry-run stage.
Physical fault detection, automatic remediation and routing decisions require
their own acceptance tests.
