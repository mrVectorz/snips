# Runtime-only kubelet CPU pinning and IRQ steering MoP

Draft method of procedure. Tested with OpenShift Container Platform **4.12.53**
on Red Hat Enterprise Linux CoreOS.

## 1. Purpose and outcome

This MoP applies a temporary, runtime-only host workaround that:

1. discovers eight free online CPUs outside the reserved CPU set and ready
   workload cgroup cpusets;
2. confines `kubelet.service` to those CPUs;
3. moves the existing kubelet threads onto those CPUs immediately;
4. sets `GOMAXPROCS=8` for the next kubelet start;
5. bans those CPUs from irqbalance;
6. steers writable, movable interrupts onto the remaining online CPUs;
7. records fixed or kernel-managed interrupts that cannot be moved;
8. reapplies the affinity settings through a systemd timer.

The workaround does not modify the Machine Config Operator-managed kubelet unit
or `/etc/sysconfig/irqbalance`. Persistent runtime state is kept under `/run`,
and the timer recreates it after a reboot.

This is not a replacement for a `PerformanceProfile`. Use a `PerformanceProfile`
and the Node Tuning Operator whenever that declarative path is available and
operationally acceptable.

## Index

1. [Purpose and outcome](#1-purpose-and-outcome)
2. [Scope and exclusions](#2-scope-and-exclusions)
3. [Tested versions](#3-tested-versions)
4. [Required parameters](#4-required-parameters)
5. [Safety and impact](#5-safety-and-impact)
6. [Prechecks](#6-prechecks)
7. [Artifact bundle](#7-artifact-bundle)
8. [Install and enable](#8-install-and-enable)
9. [Validation](#9-validation)
10. [Optional reboot validation](#10-optional-reboot-validation)
11. [Rollback](#11-rollback)
12. [Troubleshooting](#12-troubleshooting)
13. [Evidence to retain](#13-evidence-to-retain)
14. [Appendix A -- workaround script](#14-appendix-a----workaround-script)
15. [Appendix B -- validation script](#15-appendix-b----validation-script)
16. [Appendix C -- service unit](#16-appendix-c----service-unit)
17. [Appendix D -- timer unit](#17-appendix-d----timer-unit)
18. [Appendix E -- checksums](#18-appendix-e----checksums)

### OCP 4.12 systemd compatibility

OCP 4.12 RHCOS uses RHEL 8 systemd 239 with the legacy cgroup hierarchy.
Although the RHEL 8 build can parse `AllowedCPUs`, the cpuset implementation is
supported only with the unified hierarchy. Therefore, this procedure does not
use or validate `AllowedCPUs` as the enforcement mechanism.

The runtime systemd drop-in sets `CPUAffinity` and `GOMAXPROCS=8` for future
kubelet starts. `taskset --all-tasks` applies affinity to the current process
immediately. The Go setting caps parallel execution of Go code at eight and
takes effect when kubelet starts. Actual `/proc/<pid>/task/*/status` masks are
the gate for affinity validation.
irqbalance 1.4.0 is banned from the selected CPUs through the supported
`IRQBALANCE_BANNED_CPUS` hexadecimal bitmask, not a CPU-list variable.
Do not enable cgroup v2 as part of this change. On OCP 4.12 that creates
MachineConfig-managed node configuration and can cause drains and reboots.

## 2. Scope and exclusions

### In scope

- One OpenShift 4.12 RHCOS node at a time.
- `kubelet.service` CPU confinement.
- Dynamic CPU discovery from online CPUs, reserved CPU configuration, and
  ready workload cgroup cpusets.
- irqbalance banning and movable IRQ steering.
- Runtime-only systemd state under `/run`.
- A custom unmanaged service, timer, and helper files.

### Out of scope

- Control-plane static-pod containers, CRI-O, and other host daemons.
- Container CPU manager policy or workload CPU pinning.
- NUMA topology, hugepages, kernel boot arguments, or `isolcpus`.
- Replacing, creating, or modifying a `PerformanceProfile`.
- Application-traffic impact testing.

## 3. Tested versions

Affinity and IRQ steering were tested on disposable 16- and 40-vCPU guests.
The 40-vCPU coverage included both single-node OpenShift and the worker of a
single-node cluster with one added worker (SNO+1). On both 40-vCPU test nodes,
irqbalance reported the expected two-word mask `0000000f,f0000000` for CPUs
`28-35`, and kubelet reported Go parallelism of eight after activation. HTTP
probes from the control-plane pod to the worker pod passed during the worker
kubelet restart.

| Component | Tested version |
| --- | --- |
| OpenShift Container Platform | 4.12.53 |
| RHCOS | 412.86.202403120448-0 |
| Kernel | 4.18.0-372.96.1.el8_6.x86_64 |
| systemd | 239 |
| irqbalance | 1.4.0-6.el8 |
| Python interpreter | `/usr/libexec/platform-python`, Python 3.6 |

## 4. Required parameters

Replace these values throughout the procedure:

| Placeholder | Meaning | Example |
| --- | --- | --- |
| `<target-node>` | OpenShift node name | `worker-0.example.com` |
| `<cpu-list>` | Reviewed static fallback only; dynamic mode is the default | `4-11` |
| `<previous-kubelet-affinity>` | The `Cpus_allowed_list` captured in section 6.4 | `0-15` |
| `<all-online-cpus>` | Every online CPU, used as the rollback fallback | `0-15` |
| `<irqbalance-prechange-state>` | `active` or `inactive`, captured in section 6.4 | `active` |

Dynamic mode selects exactly eight online CPUs that are outside both the
reserved CPU set and every ready pod's effective cgroup cpuset, and inside the
kubelet cgroup's `cpuset.effective_cpus`. If hyperthread siblings are present,
it selects complete sibling groups; it never splits a physical core. The
selected list is cached in `/run` and remains stable between timer runs. After
a reboot, discovery runs again.

If discovery cannot find exactly eight eligible logical CPUs in complete
sibling groups, it makes no change and exits with an error. A reviewer may then
supply `<cpu-list>` explicitly with `--cpu-list`. A static list must also avoid
reserved CPUs and contain complete sibling groups, but it may require an
explicit operational decision to accept workload overlap.

## 5. Safety and impact

- The helper and timer apply affinity without rebooting the node or restarting
  kubelet. Activate the Go limit with a planned kubelet restart in section 9.4.
- `taskset` changes the affinity of current kubelet threads immediately.
- irqbalance is restarted only when its runtime drop-in changes.
- IRQ distribution changes while the script runs.
- The timer runs every minute; each run is a short oneshot service.
- The first dynamic run stores its selected CPUs in `/run`; later timer runs
  reuse that selection rather than moving kubelet whenever workload placement
  changes.
- The custom unit files under `/etc/systemd/system` use unique names and are
  not declared by the current MachineConfig. MCO does not reconcile them, and
  they remain on disk after reboot; a future MachineConfig must not claim the
  same paths without requalifying this workaround.
- Runtime drop-ins and state under `/run` disappear on reboot. The timer starts
  30 seconds after boot and recreates them.
- If kubelet starts before the first post-boot timer run, it initially uses its
  inherited settings. The timer reapplies affinity to its existing threads.
  The Go limit takes effect at the next kubelet start after the drop-in is
  recreated.

### Known limitations

- Some interrupts are kernel-managed or fixed by hardware. Their
  `effective_affinity_list` can remain on a selected CPU even after a successful
  write to `smp_affinity_list`. The script also treats a rejected write as
  kernel-managed when the IRQ's existing `smp_affinity_list` is already limited
  entirely to the selected CPUs. The script records these IRQs as exceptions.
- This confines the host kubelet process only. It does not confine control-plane
  pods, CRI-O, or other daemons, so overlap with the selected CPUs remains
  possible.
- Dynamic discovery considers only ready CRI-O pod cgroups. It does not prove
  that non-container processes, host daemons, or future workload placement will
  avoid the selected CPUs.
- A pod cgroup that can use every online CPU makes every online CPU
  workload-eligible. Dynamic mode intentionally fails closed in that common
  shared-CPU case rather than guessing which CPUs are lightly loaded.
- Once the first dynamic selection is cached in `/run`, later workload changes
  do not automatically move kubelet to a new CPU list until the next reboot.
- The reserved-CPU check reads `systemd.cpu_affinity` from the kernel command
  line, `reservedSystemCPUs` from `/etc/kubernetes/kubelet.conf`, and PID 1's
  affinity. Other deployment-specific reservation mechanisms must be reviewed
  manually.
- On a node with the `master` or `control-plane` role, control-plane static
  pods can still use the selected CPUs. Selecting CPUs that are otherwise
  unused by platform pods requires separate workload and CPU-manager analysis.
- A newly appearing IRQ can remain unclassified until the next timer run.
- The script intentionally requires exactly eight CPUs. A different count
  requires a reviewed script change.
- The service and timer survive reboot and are not declared to the Machine
  Config Operator. Remove them or requalify them before an OCP or RHCOS
  upgrade; do not carry an unreviewed host workaround through an upgrade.
- `/var/log/pin-kubelet-irqs.log` is unbounded and duplicates journald output.
  Set a workaround-removal deadline and a log-rotation or log-size-monitoring
  control before production use.

## 6. Prechecks

Run all commands as a user with OpenShift administration rights. Host commands
use `oc debug node/<target-node>` and `chroot /host` so the host filesystem is
used.

### 6.1 Confirm node and cluster health

```bash
set -euo pipefail
oc get node "<target-node>" -o wide
oc get clusterversion
oc get clusterversion version -o jsonpath='{.status.desired.version}{"\n"}'
oc get node "<target-node>" -o jsonpath='{.status.nodeInfo.osImage}{"\n"}'
oc get machineconfigpool
oc get nodes.config/cluster -o jsonpath='{.spec.cgroupMode}{"\n"}'
oc get node "<target-node>" -o jsonpath='{.metadata.labels}{"\n"}'
oc get node "<target-node>" -o jsonpath='{.metadata.annotations.machineconfiguration\.openshift\.io/currentConfig}{"\n"}{.metadata.annotations.machineconfiguration\.openshift\.io/desiredConfig}{"\n"}'
```

What these commands do:

- `oc get node` confirms the node exists, is `Ready`, and shows its internal IP.
- `oc get clusterversion` confirms the cluster version is available and not
  progressing.
- `oc get machineconfigpool` confirms the relevant pool is updated and not
  degraded before the change.
- The node-role output identifies whether the target is a worker or a
  control-plane node. Control-plane placement requires the additional review
  described in section 5.
- The two MachineConfig annotations record the node's current and desired
  rendered MachineConfigs. Save them; they must not change during this
  procedure.
- The cluster `cgroupMode` is recorded as evidence. Do not change it during
  this procedure. On OCP 4.12, `spec.cgroupMode` may be absent and the command
  may print an empty line; the host `/sys/fs/cgroup` filesystem type captured
  in section 6.3 is authoritative.

### 6.2 Confirm no declarative performance configuration conflicts

```bash
set -euo pipefail
oc get performanceprofile.performance.openshift.io -A
oc get kubeletconfig.machineconfiguration.openshift.io -A
oc get profile.tuned.openshift.io -A
```

If a relevant `PerformanceProfile`, `KubeletConfig`, or tuned `Profile` exists,
stop and review the configuration with the responsible platform team. This
workaround is for an emergency or temporary case where a declarative CPU policy
is not available.

### 6.3 Confirm CPU topology and host constraints

```bash
oc debug node/"<target-node>" -- chroot /host bash -c '
  set -euo pipefail
  printf "online="; cat /sys/devices/system/cpu/online
  printf "cpu_count="; nproc
  printf "kernel_cmdline="; cat /proc/cmdline
  lscpu -e=CPU,NODE,CORE,SOCKET,ONLINE
  grep -E "^[[:space:]]*reservedSystemCPUs:" /etc/kubernetes/kubelet.conf || true
  pid=$(systemctl show -p MainPID --value kubelet.service)
  test "${pid}" != 0
  cpuset_path=$(grep ":cpuset:" "/proc/${pid}/cgroup" | cut -d: -f3)
  printf "kubelet_cpuset="
  cat "/sys/fs/cgroup/cpuset${cpuset_path}/cpuset.cpus"
  printf "kubelet_effective_cpus="
  cat "/sys/fs/cgroup/cpuset${cpuset_path}/cpuset.effective_cpus"
  printf "cgroup_fs="; stat -c %T -f /sys/fs/cgroup
  printf "systemd="; systemctl --version | head -1
  if systemctl cat kubelet.service | grep "^CPUAffinity=" >/dev/null; then
    echo "kubelet.service already has CPUAffinity; review it before this workaround" >&2
    exit 1
  fi
  configured_gomaxprocs=$(systemctl show -p Environment --value kubelet.service |
    tr " " "\n" | awk "/^\"?GOMAXPROCS=/")
  running_gomaxprocs=$(tr "\000" "\n" < "/proc/${pid}/environ" |
    awk "/^GOMAXPROCS=/")
  if [[ -n "${configured_gomaxprocs}${running_gomaxprocs}" ]]; then
    echo "kubelet already has a GOMAXPROCS setting; review it before this workaround" >&2
    exit 1
  fi
  test ! -e /etc/systemd/system/pin-kubelet-irqs.service
  test ! -e /etc/systemd/system/pin-kubelet-irqs.timer
  test ! -e /var/lib/pin-kubelet-irqs/pin_kubelet_irqs.py
  test ! -e /var/lib/pin-kubelet-irqs/validate_kubelet_irqs.py
'
```

`/sys/devices/system/cpu/online` is the kernel's online CPU mask. `nproc`
prints the number of online processors available to the current process.
`/proc/cmdline` and the kubelet configuration record explicit CPU reservations
that dynamic discovery must exclude. `lscpu` shows NUMA nodes, physical cores,
and online status; use it to review hyperthread siblings before the helper
selects complete sibling groups.

Review any existing kubelet `CPUAffinity` or `GOMAXPROCS` assignment before
using this workaround. The precheck stops on either setting so rollback can
restore the original unit and process behaviour.
The `test ! -e` commands abort the command if a file with the same custom name
already exists. This prevents an accidental overwrite of unrelated content.
Record the systemd version and confirm it is the tested 239 release or an
approved equivalent.
Record the cgroup filesystem type. On the tested OCP 4.12 default, it is the
legacy cgroup-v1 layout; this procedure deliberately does not depend on
`AllowedCPUs` or require a cgroup-v2 transition.
Record `kubelet_effective_cpus` as the current scheduler constraint on
kubelet. The helper must not select CPUs outside the node's online and kubelet
cgroup constraints.

Use the NUMA, physical-core, and kubelet-cpuset output to review dynamic
selection with the platform and application owners. In particular, confirm NIC
NUMA affinity, SR-IOV workload placement, and CPU Manager exclusive CPUs are
considered. Do not treat a merely idle CPU as a substitute for placement
review.

### 6.4 Capture rollback state

```bash
oc debug node/"<target-node>" -- chroot /host bash -c '
  set -euo pipefail
  date -u
  systemctl show kubelet.service -p CPUAffinity -p MainPID
  pid=$(systemctl show -p MainPID --value kubelet.service)
  awk "/Cpus_allowed_list/ {print}" "/proc/${pid}/status"
  systemctl show irqbalance.service -p Environment -p ActiveState
  systemctl is-enabled irqbalance.service
  rpm -q systemd irqbalance
  find /run/systemd/system/kubelet.service.d \
       /run/systemd/system/irqbalance.service.d \
       -maxdepth 1 -type f -print -exec cat {} \; 2>/dev/null || true
  for irq_dir in /proc/irq/[0-9]*; do
    printf "IRQ=%s AFF=%s\n" "${irq_dir##*/}" \
      "$(cat "${irq_dir}/smp_affinity_list" 2>/dev/null || echo unavailable)"
  done
'
```

Save this output in the change record. The kubelet affinity and IRQ records are
needed if an explicit rollback is required. The IRQ record is a point-in-time
snapshot; irqbalance can legitimately change movable IRQ affinity later.

## 7. Artifact bundle

Create a private working directory on the administration workstation and save
the four files from the appendices:

```text
pin_kubelet_irqs.py
validate_kubelet_irqs.py
pin-kubelet-irqs.service
pin-kubelet-irqs.timer
```

The production bundle contains only these four files. Do not add
lab-rendering scripts, site inventories, environment-specific IP addresses, or
other disposable infrastructure files.

The service template uses dynamic CPU discovery by default and does not
contain a CPU-list placeholder.

Create an integrity record for the dynamic-mode template:

```bash
set -euo pipefail
sha256sum pin_kubelet_irqs.py validate_kubelet_irqs.py \
  pin-kubelet-irqs.service pin-kubelet-irqs.timer \
  | tee hightp-546.artifact.sha256
```

`sha256sum` calculates a cryptographic digest of each artifact. The file is
used after the copy to prove that the deployed bytes match the reviewed bytes.

## 8. Install and enable

This procedure requires SSH to a RHCOS `core` user with passwordless `sudo`.
Confirm the prerequisite before the change window:

```bash
ssh -o BatchMode=yes core@"<target-node>" 'sudo -n true'
```

If this check fails, do not improvise a transfer method. Stop and obtain the
organisation's approved host-file transfer and execution procedure.

```bash
scp pin_kubelet_irqs.py validate_kubelet_irqs.py \
  pin-kubelet-irqs.service pin-kubelet-irqs.timer \
  core@"<target-node>":/tmp/

ssh core@"<target-node>" '
  set -euo pipefail
  sudo mkdir -p /var/lib/pin-kubelet-irqs
  sudo install -o root -g root -m 0755 \
    /tmp/pin_kubelet_irqs.py /var/lib/pin-kubelet-irqs/pin_kubelet_irqs.py
  sudo install -o root -g root -m 0755 \
    /tmp/validate_kubelet_irqs.py /var/lib/pin-kubelet-irqs/validate_kubelet_irqs.py
  sudo install -o root -g root -m 0644 \
    /tmp/pin-kubelet-irqs.service /etc/systemd/system/pin-kubelet-irqs.service
  sudo install -o root -g root -m 0644 \
    /tmp/pin-kubelet-irqs.timer /etc/systemd/system/pin-kubelet-irqs.timer
  sudo systemd-analyze verify \
    /etc/systemd/system/pin-kubelet-irqs.service \
    /etc/systemd/system/pin-kubelet-irqs.timer
  sudo systemctl daemon-reload
'
```

Verify the deployed artifact hashes:

```bash
set -euo pipefail
awk '{print $1}' hightp-546.artifact.sha256 > hightp-546.local.hashes
ssh core@"<target-node>" '
  sudo sha256sum \
    /var/lib/pin-kubelet-irqs/pin_kubelet_irqs.py \
    /var/lib/pin-kubelet-irqs/validate_kubelet_irqs.py \
    /etc/systemd/system/pin-kubelet-irqs.service \
    /etc/systemd/system/pin-kubelet-irqs.timer
' | awk '{print $1}' > hightp-546.target.hashes
diff -u hightp-546.local.hashes hightp-546.target.hashes
```

`diff` exits non-zero if any hash differs. Abort and remove the copied files if
the comparison fails.

After the hashes match, run dynamic discovery without changing CPU or IRQ
affinity. A failed preflight may append one diagnostic line to
`/var/log/pin-kubelet-irqs.log`; it does not create or modify runtime systemd
drop-ins:

```bash
set -euo pipefail
ssh core@"<target-node>" '
  set -euo pipefail
  sudo /usr/libexec/platform-python \
    /var/lib/pin-kubelet-irqs/pin_kubelet_irqs.py --discover-only
'
```

The output records the online, reserved, workload, selected, and sibling-group
CPU sets, together with the kubelet cpuset. Do not continue unless the selected
list is acceptable to the change approver.

If discovery fails, make no CPU or IRQ affinity change. A reviewer may
explicitly choose the static fallback only after recording the dynamic error
and accepting the reason the proposed CPUs are safe:

```bash
set -euo pipefail
sed -i \
  "s|pin_kubelet_irqs.py$|pin_kubelet_irqs.py --cpu-list <cpu-list>|" \
  pin-kubelet-irqs.service
sha256sum pin-kubelet-irqs.service \
  | tee hightp-546.static-service.sha256
scp pin-kubelet-irqs.service core@"<target-node>":/tmp/

ssh core@"<target-node>" '
  set -euo pipefail
  sudo install -o root -g root -m 0644 \
    /tmp/pin-kubelet-irqs.service \
    /etc/systemd/system/pin-kubelet-irqs.service
  sudo systemd-analyze verify \
    /etc/systemd/system/pin-kubelet-irqs.service
  sudo systemctl daemon-reload
  sudo sha256sum /etc/systemd/system/pin-kubelet-irqs.service
'
awk '{print $1}' hightp-546.static-service.sha256 > hightp-546.static-service-local.sha256
ssh core@"<target-node>" '
  sudo sha256sum /etc/systemd/system/pin-kubelet-irqs.service
' | awk '{print $1}' > hightp-546.static-service-target.sha256
diff -u \
  hightp-546.static-service-local.sha256 \
  hightp-546.static-service-target.sha256
```

Save the dynamic `--discover-only` JSON before applying dynamic mode. After the
first service run, compare `state.json` `pin_cpus` with the preflight
`selected_cpus`; roll back if they differ. Workload placement can change
between the no-change preflight and the first application.

Then enable the timer and apply the selected mode immediately:

```bash
set -euo pipefail
ssh core@"<target-node>" '
  set -euo pipefail
  sudo systemctl enable --now pin-kubelet-irqs.timer
  sudo systemctl start pin-kubelet-irqs.service
'
```

What these commands do:

- `install` copies each file to its final path with explicit ownership and mode.
- The dynamic service template contains no CPU-list placeholder. If dynamic
  discovery fails, the approved static fallback modifies the service unit
  explicitly and verifies its final checksum before activation.
- `systemd-analyze verify` checks that systemd can parse the unit files.
- `systemctl daemon-reload` makes systemd read the new unit files.
- `systemctl enable --now` starts the timer and enables it after future boots.
- `systemctl start pin-kubelet-irqs.service` applies the workaround immediately
  rather than waiting for the first timer run.

## 9. Validation

### 9.1 Confirm service and timer state

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  systemctl show pin-kubelet-irqs.service \
    -p ActiveState -p Result -p ExecMainStatus
  systemctl list-timers pin-kubelet-irqs.timer --no-pager
'
```

Expected result:

- `ActiveState=inactive` for the oneshot service after it exits.
- `Result=success`.
- `ExecMainStatus=0`.
- The timer has a future `NEXT` value.

### 9.2 Confirm systemd properties and actual thread masks

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  systemctl show kubelet.service \
    -p CPUAffinity -p MainPID
  pid=$(systemctl show -p MainPID --value kubelet.service)
  awk "/Cpus_allowed_list/ {print}" "/proc/${pid}/status"
'
```

Expected result:

- `CPUAffinity` expands to the eight selected CPUs.
- `Cpus_allowed_list` in `/proc/<pid>/status` contains only those CPUs.

Do not rely on the systemd property alone. `/proc/<pid>/status` proves the
scheduler affinity of the running kubelet process. On OCP 4.12,
`AllowedCPUs` is not a valid enforcement check because the node uses the
legacy cgroup hierarchy.

### 9.3 Confirm every kubelet thread

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  pid=$(systemctl show -p MainPID --value kubelet.service)
  for task in /proc/"${pid}"/task/*; do
    printf "thread=%s " "${task##*/}"
    awk "/Cpus_allowed_list/ {print \$2}" "${task}/status"
  done
'
```

The script also runs `taskset --all-tasks`, so this check should show the same
affinity for every kubelet thread. Use the validator in section 9.4 as the
semantic success gate because the kernel may normalise equivalent CPU lists.

### 9.4 Run the validator

```bash
ssh core@"<target-node>" '
  sudo /usr/libexec/platform-python \
    /var/lib/pin-kubelet-irqs/validate_kubelet_irqs.py --json
'
```

Expected result:

```json
{
  "cpu_affinity": "<selected-cpu-list>",
  "selection_mode": "dynamic",
  "gomaxprocs_configured": true,
  "gomaxprocs_running": null,
  "bad_thread_count": 0,
  "errors": []
}
```

The JSON also lists IRQs that overlap the selected CPUs and identifies them as
`fixed_or_managed_irqs`. A non-empty fixed/managed list is not automatically a
failure; an empty `errors` array is the success gate.
The validator also confirms that the active irqbalance environment contains the
expected `IRQBALANCE_BANNED_CPUS` hexadecimal mask.
With no positional argument, the validator reads the selected CPU list from
`/run/pin-kubelet-irqs/state.json`. A reviewer may pass an explicit CPU list to
compare it with the recorded selection.

#### Activate and verify the kubelet Go limit

During the approved change window, restart kubelet once after the initial
validator pass. If the restart is deferred, record the Go limit as pending.

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  sudo systemctl restart kubelet.service
  sudo /usr/libexec/platform-python \
    /var/lib/pin-kubelet-irqs/validate_kubelet_irqs.py --json \
    --require-running-gomaxprocs
'
```

Expect `gomaxprocs_configured` and `gomaxprocs_running` to be `true`, with an
empty `errors` array. The default validator checks the systemd assignment.
`--require-running-gomaxprocs` also checks that the current kubelet process
inherited it. Use that flag for subsequent monitoring once the limit is active.

### 9.5 Inspect the recorded state

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  sudo cat /run/pin-kubelet-irqs/state.json
  sudo tail -20 /var/log/pin-kubelet-irqs.log
'
```

`state.json` records:

- the selected and IRQ CPU sets;
- whether selection was dynamic or static;
- the reserved, kubelet-cpuset, workload, and selected sibling-group evidence
  used by discovery;
- the number of movable IRQs changed;
- the number already clear;
- IRQ IDs that are fixed or kernel-managed;
- IRQ IDs whose affinity write failed.

The log records each timer run and any runtime drop-in changes.

### 9.6 Confirm cluster and MCO health

```bash
set -euo pipefail
oc get node "<target-node>"
oc get clusterversion
oc get machineconfigpool
oc get clusteroperators
```

Expected result:

- Node remains `Ready`.
- ClusterVersion remains available and not progressing.
- The relevant MachineConfigPool remains updated and not degraded.
- No operator becomes newly unavailable or degraded because of this change.

### 9.7 Confirm no MCO transition occurred

```bash
set -euo pipefail
oc get node "<target-node>" -o jsonpath='{.metadata.annotations.machineconfiguration\.openshift\.io/currentConfig}{"\n"}{.metadata.annotations.machineconfiguration\.openshift\.io/desiredConfig}{"\n"}'
oc get machineconfigpool
```

The current and desired MachineConfig values must equal the values captured in
section 6.1. A changed value indicates an unrelated MCO rollout, not drift
caused by this runtime-only workaround.

### 9.8 Change-window monitoring and abort criteria

Monitor for at least 10 minutes after the first successful validator run:

```bash
set -euo pipefail
oc get node "<target-node>"
oc get machineconfigpool
ssh core@"<target-node>" '
  set -euo pipefail
  systemctl is-active kubelet.service
  systemctl show pin-kubelet-irqs.service -p Result -p ExecMainStatus
  sudo /usr/libexec/platform-python \
    /var/lib/pin-kubelet-irqs/validate_kubelet_irqs.py --json
'
```

Roll back immediately if any of these conditions occurs:

- the node becomes `NotReady`;
- `kubelet.service` is not active;
- the custom service fails on two consecutive timer runs;
- validator errors do not clear after one manual retry;
- a MachineConfigPool becomes degraded, or its current/desired MachineConfig
  values change unexpectedly;
- the node reboots unexpectedly.

If rollback does not restore the node to `Ready` within five minutes, stop
making further changes, preserve the collected evidence, and escalate through
the approved OpenShift support path.

## 10. Optional reboot validation

Perform this only with explicit change approval.

1. Record the boot ID and current affinity:

```bash
ssh core@"<target-node>" '
  cat /proc/sys/kernel/random/boot_id
  systemctl show kubelet.service -p CPUAffinity
'
```

2. Reboot the target node through the approved operations process.
3. Wait for SSH and OpenShift node readiness.
4. Wait at least 60 seconds after SSH becomes available.
5. Record the new boot ID and rerun all validation commands.

Expected result:

- The boot ID changes once.
- The timer records a run approximately 30 seconds after boot.
- The kubelet runtime drop-in is recreated.
- The validator returns an empty `errors` array.
- If the running process started before the drop-in was recreated, follow the
  activation step in section 9.4 to restore the Go limit.
- No MCO current/desired transition occurs. Any reboot beyond the approved
  intentional reboot is an abort condition.

Dynamic-mode state is under `/run`, so discovery runs again after reboot and
may select a different CPU list. If post-reboot workload cpusets make every CPU
workload-eligible, the service fails closed and kubelet keeps its inherited
affinity until an approved static list is supplied. Do not approve reboot
validation unless the operations team accepts either rediscovery or an
explicit static fallback.

## 11. Rollback

Rollback does not require a reboot.

### 11.1 Stop and disable the custom units

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  sudo systemctl disable --now pin-kubelet-irqs.timer
  sudo systemctl stop pin-kubelet-irqs.service 2>/dev/null || true
'
```

### 11.2 Remove runtime state and restore kubelet settings

Use the `Cpus_allowed_list` value captured in section 6.4 as
`<previous-kubelet-affinity>`. If that value was unavailable, use
`<all-online-cpus>`.

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  sudo rm -f \
    /run/systemd/system/kubelet.service.d/50-pin-kubelet-irqs.conf \
    /run/systemd/system/irqbalance.service.d/50-pin-kubelet-irqs.conf \
    /run/pin-kubelet-irqs/state.json
  sudo systemctl daemon-reload
  if sudo systemctl is-active --quiet kubelet.service; then
    pid=$(systemctl show -p MainPID --value kubelet.service)
    running_gomaxprocs=$(sudo cat "/proc/${pid}/environ" | tr "\000" "\n" |
      awk "/^GOMAXPROCS=8\$/")
    if [[ -n "${running_gomaxprocs}" ]]; then
      sudo systemctl restart kubelet.service
    fi
  else
    sudo systemctl start kubelet.service
  fi
  pid=$(systemctl show -p MainPID --value kubelet.service)
  if [[ "${pid}" =~ ^[0-9]+$ ]] && [[ "${pid}" != 0 ]]; then
    sudo taskset -a -p -c "<previous-kubelet-affinity>" "${pid}"
  else
    echo "kubelet.service has no MainPID after start" >&2
    exit 1
  fi
  if [[ "<irqbalance-prechange-state>" == active ]]; then
    sudo systemctl restart irqbalance.service
  else
    sudo systemctl stop irqbalance.service
  fi
'
```

What these commands do:

- Removing the runtime drop-ins clears the custom systemd settings for future
  service starts.
- If kubelet is running with the workaround's Go limit, rollback restarts it
  after removing the drop-in so it returns to the baseline Go runtime setting.
  If kubelet is already stopped, rollback starts it with the baseline settings.
- `taskset --all-tasks` restores affinity for all current kubelet threads.
- Restarting irqbalance clears the custom banned-CPU environment and returns
  movable IRQ placement to the node's normal balancing policy. The pre-change
  IRQ snapshot is evidence, not a guaranteed steady-state target.

### 11.3 IRQ rollback limitation

This rollback removes the custom banned-CPU policy and returns irqbalance to
its pre-change active/inactive state. It does **not** guarantee that each
movable IRQ returns to the exact CPU recorded before the change, because
irqbalance dynamically rebalances movable interrupts.

The change approver must explicitly accept this limitation. If exact IRQ
affinity restoration is mandatory, stop irqbalance, restore each recorded
affinity, and keep irqbalance stopped; that is a different change with
different service-risk trade-offs and is outside this MoP.

### 11.4 Remove the persistent helper files

Only remove these files after affinity has been restored and validated:

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  sudo rm -f \
    /etc/systemd/system/pin-kubelet-irqs.service \
    /etc/systemd/system/pin-kubelet-irqs.timer \
    /var/lib/pin-kubelet-irqs/pin_kubelet_irqs.py \
    /var/lib/pin-kubelet-irqs/validate_kubelet_irqs.py
  sudo rm -f \
    /tmp/pin_kubelet_irqs.py \
    /tmp/validate_kubelet_irqs.py \
    /tmp/pin-kubelet-irqs.service \
    /tmp/pin-kubelet-irqs.timer
  sudo systemctl daemon-reload
  sudo systemctl reset-failed pin-kubelet-irqs.service \
    pin-kubelet-irqs.timer 2>/dev/null || true
'
```

### 11.5 Validate rollback

```bash
set -euo pipefail
ssh core@"<target-node>" '
  set -euo pipefail
  systemctl show kubelet.service -p CPUAffinity
  pid=$(systemctl show -p MainPID --value kubelet.service)
  awk "/Cpus_allowed_list/ {print}" "/proc/${pid}/status"
  running_gomaxprocs=$(sudo cat "/proc/${pid}/environ" | tr "\000" "\n" |
    awk "/^GOMAXPROCS=/")
  test -z "${running_gomaxprocs}"
  systemctl show irqbalance.service -p Environment -p ActiveState
'
oc get node "<target-node>"
oc get machineconfigpool
```

Expected result:

- `CPUAffinity` and `Cpus_allowed_list` match the pre-change affinity, or the
  approved all-online fallback.
- The running kubelet has returned to its pre-change Go runtime environment.
- The `irqbalance.service` environment no longer contains
  `IRQBALANCE_BANNED_CPUS`, and its active state matches the captured
  pre-change state.
- The node remains `Ready`, and the MachineConfigPool remains healthy.

### 11.6 Remove remaining local data

After retaining the evidence required in section 13, remove the workaround log
and helper directory if the change process requires full local cleanup:

```bash
ssh core@"<target-node>" '
  set -euo pipefail
  sudo rm -f /var/log/pin-kubelet-irqs.log
  sudo rmdir /var/lib/pin-kubelet-irqs 2>/dev/null || true
'
```

## 12. Troubleshooting

| Symptom | Likely cause | Action |
| --- | --- | --- |
| `status=203/EXEC` from the service | Wrong Python interpreter path | Confirm `/usr/libexec/platform-python` exists and the unit uses it. |
| Dynamic discovery reports zero free CPUs | Ready pod cgroups can use every online CPU | This is the intended fail-closed result. Review placement and use an approved static `--cpu-list` only if workload overlap is acceptable. |
| Dynamic discovery cannot form exactly eight CPUs | Available CPUs do not form complete hyperthread-sibling groups, overlap reserved CPUs, or are too few | Make no change; review the reported online, reserved, workload, and available sets before choosing a static fallback. |
| Static fallback is rejected | The list differs from cached `/run` state, overlaps reserved CPUs, splits a sibling group, or includes offline CPUs | Review the error, roll back or remove state only through the approved procedure, and supply a valid reviewed list. |
| `taskset: failed to set affinity` | The CPU list is invalid, offline, or constrained by a cgroup cpuset | Stop, verify the online CPU list and current kubelet cgroup, and review the selected CPUs before retrying. |
| Validator reports `unclassified IRQ overlaps` | A new IRQ appeared after the last run | Wait for the next timer run or start `pin-kubelet-irqs.service`, then rerun the validator. If it persists, inspect the IRQ in `state.json`. |
| Validator reports kubelet thread affinity errors | Kubelet restarted after the last timer run | Start `pin-kubelet-irqs.service` and rerun validation. |
| Running kubelet is missing `GOMAXPROCS=8` | Kubelet started before the drop-in was loaded, or another setting overrides it | Check the configured assignment and use the planned restart in section 9.4. If the value is still absent, review the unit environment and its environment files. |
| Kubelet fails to start after a restart | The service affinity is invalid or constrained by a cgroup cpuset | Verify the runtime kubelet drop-in contains the intended `CPUAffinity`, then review the kernel command line and node configuration. |
| `No remaining online CPUs available for IRQ handling` | The selected CPU list leaves no other online CPU | Stop and choose a valid eight-CPU list. |
| MachineConfigPool becomes degraded | Unrelated MCO change or conflict | Do not continue. Preserve logs and review MCO state before rollback. |

### 12.1 Manual Bash fallback

[View a short SSH transcript from the 40-vCPU SNO test](manual-bash-demo.md).

Use [pin-kubelet-irqs-once.sh](pin-kubelet-irqs-once.sh) if the Python helper
cannot run. If dynamic discovery alone fails, the automated service also
accepts a reviewed static CPU list.

Complete the prechecks in section 6. After a partial automated apply, use
section 11 to get back to baseline before starting this fallback. Stop and
disable the custom timer and service if installed. The operator must review
the selected eight CPUs against reserved CPUs, complete online SMT sibling
groups, and workload and NIC placement. The script checks that the supplied
CPUs are distinct, online, and in the kubelet's effective cpuset.

Copy the script to the target node and run these commands from the directory
that contains it. Replace `28-35` with the reviewed CPU list.

```bash
sudo bash ./pin-kubelet-irqs-once.sh 28-35
sudo bash ./pin-kubelet-irqs-once.sh --apply 28-35
```

Save the preview and apply output for rollback. Before each host change,
`--apply` prints the expanded shell command to stdout, including any file
redirection. Check the planned kubelet list, IRQ target list, and banned mask
before using `--apply`. The script
writes the same two runtime drop-ins as the Python helper, pins all current
kubelet threads with `taskset`, and makes one pass over IRQs whose effective
affinity overlaps the selected CPUs. It restarts irqbalance if it was active.
Allow an irqbalance cycle and review any `REVIEW` lines against
`/proc/irq/<IRQ>/effective_affinity_list`. Resolve any unexplained overlap
before accepting the change. Check the effective affinity again if devices
or queues change.

After the planned kubelet restart, verify thread masks and the Go setting
using host commands:

```bash
sudo bash -c '
  set -euo pipefail
  pid=$(systemctl show -p MainPID --value kubelet.service)
  taskset --all-tasks --pid --cpu-list "$pid"
  tr "\000" "\n" < "/proc/$pid/environ" | grep -Fx GOMAXPROCS=8
  systemctl show irqbalance.service -p ActiveState
  if systemctl is-active --quiet irqbalance.service; then
    irq_pid=$(systemctl show -p MainPID --value irqbalance.service)
    tr "\000" "\n" < "/proc/$irq_pid/environ" | grep "^IRQBALANCE_BANNED_CPUS="
  fi
'
```

Compare the live irqbalance mask, when active, with the preview.
The fallback applies once. The drop-ins live under `/run` and disappear on
reboot. Use section 11.2 to roll back with the affinity and irqbalance
state recorded in the apply output, then run the checks in section 11.5.

## 13. Evidence to retain

For the change record, retain:

- pre-change node, ClusterVersion, and MachineConfigPool output;
- captured kubelet affinity, runtime drop-ins, and IRQ affinity snapshot;
- pre-change current and desired MachineConfig annotations;
- the final artifact checksums;
- dynamic `--discover-only` output, or the recorded dynamic error and approved
  static-list decision;
- validator JSON from at least one successful run;
- validator JSON confirming the running kubelet inherited `GOMAXPROCS=8`
  after activation, or the record of the deferred restart;
- `state.json`;
- the last 20 log lines;
- post-change node, ClusterVersion, MachineConfigPool, and ClusterOperator
  output;
- boot IDs before and after reboot if reboot validation was approved.

## 14. Appendix A -- workaround script

Save as `pin_kubelet_irqs.py`.

```python
#!/usr/bin/env python3
"""Apply runtime-only kubelet and IRQ CPU isolation on one RHCOS node."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable


LOG_PATH = Path("/var/log/pin-kubelet-irqs.log")
STATE_DIR = Path("/run/pin-kubelet-irqs")
STATE_PATH = STATE_DIR / "state.json"
KUBELET_RUNTIME_DIR = Path("/run/systemd/system/kubelet.service.d")
KUBELET_DROPIN = KUBELET_RUNTIME_DIR / "50-pin-kubelet-irqs.conf"
SYSTEMD_RUNTIME_DIR = Path("/run/systemd/system/irqbalance.service.d")
IRQBALANCE_DROPIN = SYSTEMD_RUNTIME_DIR / "50-pin-kubelet-irqs.conf"


def parse_cpu_spec(value: str):
    result = set()
    for token in value.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            start_text, _, end_text = token.partition("-")
            if not start_text.isdigit() or not end_text.isdigit():
                raise ValueError(f"Invalid CPU token: {token}")
            start = int(start_text)
            end = int(end_text)
            if start > end:
                raise ValueError(f"Invalid CPU range: {token}")
            result.update(range(start, end + 1))
        elif token.isdigit():
            result.add(int(token))
        else:
            raise ValueError(f"Invalid CPU token: {token}")
    return result


def normalize_cpus(cpus: Iterable[int]) -> str:
    return ",".join(str(cpu) for cpu in sorted(cpus))


def cpu_mask(cpus: Iterable[int]) -> str:
    selected = set(cpus)
    if not selected:
        return "0"
    highest_word = max(selected) // 32
    chunks = []
    for word in range(highest_word, -1, -1):
        value = 0
        for cpu in selected:
            if word * 32 <= cpu < (word + 1) * 32:
                value |= 1 << (cpu - word * 32)
        chunks.append(f"{value:08x}")
    while len(chunks) > 1 and chunks[0] == "00000000":
        chunks.pop(0)
    return ",".join(chunks)


def read_file(path: Path) -> str:
    return path.read_text().strip()


def log(message: str) -> None:
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    line = f"{timestamp} {message}"
    print(line, flush=True)
    with LOG_PATH.open("a") as log_file:
        log_file.write(line + "\n")


def run_command(command, check: bool = True):
    result = subprocess.run(
        command,
        universal_newlines=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(command)}\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    return result


def online_cpus():
    return parse_cpu_spec(read_file(Path("/sys/devices/system/cpu/online")))


def reserved_cpus(online):
    reserved = set()
    cmdline = read_file(Path("/proc/cmdline"))
    match = re.search(r"(?:^|\s)systemd\.cpu_affinity=([^\s]+)", cmdline)
    if match:
        reserved.update(parse_cpu_spec(match.group(1)))

    kubelet_config = Path("/etc/kubernetes/kubelet.conf")
    if kubelet_config.exists():
        config = kubelet_config.read_text()
        match = re.search(
            r"^\s*reservedSystemCPUs:\s*[\"']?([0-9][0-9,-]*)",
            config,
            re.MULTILINE,
        )
        if match:
            reserved.update(parse_cpu_spec(match.group(1)))

    pid1_status = read_file(Path("/proc/1/status"))
    match = re.search(r"^Cpus_allowed_list:\s*(.+)$", pid1_status, re.MULTILINE)
    if not match:
        raise RuntimeError("Could not read PID 1 CPU affinity")
    manager_affinity = parse_cpu_spec(match.group(1))
    if manager_affinity != online:
        reserved.update(manager_affinity)
    return reserved


def kubelet_cpuset_cpus():
    main_pid = run_command(
        ["systemctl", "show", "-p", "MainPID", "--value", "kubelet.service"]
    ).stdout.strip()
    if not main_pid.isdigit() or main_pid == "0":
        raise RuntimeError(f"Could not determine kubelet MainPID: {main_pid!r}")
    cgroups = read_file(Path(f"/proc/{main_pid}/cgroup"))
    for line in cgroups.splitlines():
        fields = line.split(":")
        if len(fields) != 3 or fields[1] != "cpuset":
            continue
        effective_file = (
            Path("/sys/fs/cgroup/cpuset") / fields[2].lstrip("/")
            / "cpuset.effective_cpus"
        )
        return parse_cpu_spec(read_file(effective_file))
    raise RuntimeError("Could not find kubelet cpuset hierarchy")


def pod_cgroup_path(pod_data):
    pod_id = pod_data["status"]["id"]
    cgroups_path = pod_data["info"]["runtimeSpec"]["linux"]["cgroupsPath"]
    parent, marker, runtime_id = cgroups_path.partition(":crio:")
    if not marker:
        raise RuntimeError(f"Unexpected CRI-O cgroups path for pod {pod_id}: {cgroups_path!r}")
    if runtime_id != pod_id:
        raise RuntimeError(f"CRI-O cgroups path does not match pod {pod_id}")

    path = Path("/sys/fs/cgroup/cpuset/kubepods.slice")
    if parent.startswith("kubepods-burstable-"):
        path /= "kubepods-burstable.slice"
    elif parent.startswith("kubepods-besteffort-"):
        path /= "kubepods-besteffort.slice"
    elif not parent.startswith("kubepods-"):
        raise RuntimeError(f"Unexpected kubepods cgroup parent: {parent!r}")
    path /= parent
    path /= f"crio-{pod_id}"
    return path


def workload_cpus():
    result = run_command(["crictl", "pods", "--state", "Ready", "-q"])
    pod_ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not pod_ids:
        raise RuntimeError("crictl returned no ready pods; dynamic CPU discovery is not safe")

    busy = set()
    evidence = []
    for pod_id in pod_ids:
        pod_data = json.loads(
            run_command(["crictl", "inspectp", pod_id]).stdout
        )
        cgroup = pod_cgroup_path(pod_data)
        if not (cgroup / "cpuset.effective_cpus").exists():
            cgroup = cgroup.parent
        cpus = parse_cpu_spec(read_file(cgroup / "cpuset.effective_cpus"))
        busy.update(cpus)
        evidence.append(
            {
                "pod_id": pod_id,
                "cgroup": str(cgroup),
                "cpuset_cpus": sorted(cpus),
            }
        )
    return busy, evidence


def sibling_groups(online):
    groups = []
    for cpu in sorted(online):
        siblings_file = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
        siblings = parse_cpu_spec(read_file(siblings_file)) & online
        if not siblings:
            raise RuntimeError(f"CPU {cpu} has no online thread siblings")
        group = tuple(sorted(siblings))
        if group not in groups:
            groups.append(group)
    return sorted(groups, key=lambda group: group[0])


def validate_complete_sibling_groups(requested, online):
    groups = sibling_groups(online)
    for group in groups:
        selected = set(group) & requested
        if selected and set(group) != selected:
            raise ValueError(
                "CPU list must include every hyperthread sibling in a selected group; "
                f"complete group={normalize_cpus(group)}"
            )
    return groups


def select_dynamic_cpus(online, reserved, busy):
    available = online - reserved - busy
    groups = sibling_groups(online)
    selected = []
    selected_groups = []
    for group in groups:
        if set(group) <= available:
            selected.extend(group)
            selected_groups.append(list(group))
            if len(selected) == 8:
                break
            if len(selected) > 8:
                raise RuntimeError(
                    "Dynamic CPU discovery cannot select exactly eight CPUs "
                    "from complete sibling groups"
                )
    if len(selected) != 8:
        raise RuntimeError(
            "Dynamic CPU discovery found "
            f"{len(selected)} free CPUs in complete sibling groups; "
            "provide a reviewed static --cpu-list. "
            f"online={normalize_cpus(online)} "
            f"reserved={normalize_cpus(reserved)} "
            f"workload={normalize_cpus(busy)} "
            f"available={normalize_cpus(available)}"
        )
    return set(selected), selected_groups


def load_state():
    if not STATE_PATH.exists():
        return None
    state = json.loads(STATE_PATH.read_text())
    if sorted(state.get("pin_cpus", [])) != sorted(set(state.get("pin_cpus", []))):
        raise RuntimeError("Invalid duplicate CPUs in workaround state")
    return state


def set_kubelet_properties(pin_cpus):
    normalized = normalize_cpus(pin_cpus)
    desired_dropin = (
        f"[Service]\nCPUAffinity={normalized}\nEnvironment=GOMAXPROCS=8\n"
    )
    current_dropin = KUBELET_DROPIN.read_text() if KUBELET_DROPIN.exists() else ""
    if current_dropin != desired_dropin:
        KUBELET_RUNTIME_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
        KUBELET_DROPIN.write_text(desired_dropin)
        run_command(["systemctl", "daemon-reload"])
        log(f"Wrote kubelet runtime drop-in {KUBELET_DROPIN}")
    else:
        log("kubelet runtime drop-in is already correct")

    main_pid = run_command(
        ["systemctl", "show", "-p", "MainPID", "--value", "kubelet.service"]
    ).stdout.strip()
    if not main_pid.isdigit() or int(main_pid) == 0:
        raise RuntimeError(f"Could not determine kubelet MainPID: {main_pid!r}")
    run_command(["taskset", "-a", "-p", "-c", normalized, main_pid])
    log(
        "Set kubelet CPUAffinity and all current thread affinities "
        f"to {normalized}"
    )


def configure_irqbalance(pin_cpus):
    mask = cpu_mask(pin_cpus)
    SYSTEMD_RUNTIME_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    desired = f"[Service]\nEnvironment=IRQBALANCE_BANNED_CPUS={mask}\n"
    current = IRQBALANCE_DROPIN.read_text() if IRQBALANCE_DROPIN.exists() else ""
    if current != desired:
        IRQBALANCE_DROPIN.write_text(desired)
        run_command(["systemctl", "daemon-reload"])
        log(f"Wrote irqbalance runtime drop-in {IRQBALANCE_DROPIN}")
        if (
            subprocess.run(
                ["systemctl", "is-active", "--quiet", "irqbalance.service"]
            ).returncode
            == 0
        ):
            run_command(["systemctl", "restart", "irqbalance.service"])
            log("Restarted irqbalance to apply the runtime environment")
    else:
        log("irqbalance runtime drop-in is already correct")


def steer_irqs(pin_cpus, irq_cpus):
    desired = normalize_cpus(irq_cpus)
    changed = 0
    unchanged = 0
    fixed_or_managed = []
    failed = []
    for irq_dir in sorted(Path("/proc/irq").glob("[0-9]*"), key=lambda path: int(path.name)):
        effective_file = irq_dir / "effective_affinity_list"
        affinity_file = irq_dir / "smp_affinity_list"
        if not effective_file.exists() or not affinity_file.exists():
            continue
        try:
            effective = parse_cpu_spec(read_file(effective_file))
        except (OSError, ValueError):
            continue
        if effective.isdisjoint(pin_cpus):
            unchanged += 1
            continue
        if not os.access(affinity_file, os.W_OK):
            fixed_or_managed.append(int(irq_dir.name))
            continue
        result = subprocess.run(
            ["tee", str(affinity_file)],
            input=desired + "\n",
            universal_newlines=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            after = parse_cpu_spec(read_file(effective_file))
            existing = parse_cpu_spec(read_file(affinity_file))
            if after & pin_cpus and existing <= pin_cpus:
                fixed_or_managed.append(int(irq_dir.name))
            elif after & pin_cpus:
                failed.append(int(irq_dir.name))
            continue
        after = parse_cpu_spec(read_file(effective_file))
        if after & pin_cpus:
            fixed_or_managed.append(int(irq_dir.name))
        else:
            changed += 1
    return {
        "changed": changed,
        "already_clear": unchanged,
        "fixed_or_managed": fixed_or_managed,
        "failed": failed,
    }


def write_state(
    pin_cpus,
    irq_cpus,
    irq_result,
    selection_mode,
    discovery,
):
    state = {
        "pin_cpus": sorted(pin_cpus),
        "irq_cpus": sorted(irq_cpus),
        "banned_cpu_mask": cpu_mask(pin_cpus),
        "selection_mode": selection_mode,
        "discovery": discovery,
        "changed_irqs": irq_result["changed"],
        "clear_irqs": irq_result["already_clear"],
        "fixed_or_managed_irqs": irq_result["fixed_or_managed"],
        "failed_irqs": irq_result["failed"],
    }
    STATE_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, sort_keys=True) + "\n")
    log(
        f"IRQ affinity pass: changed={irq_result['changed']}, "
        f"already_clear={irq_result['already_clear']}, "
        f"fixed_or_managed={len(irq_result['fixed_or_managed'])}, "
        f"failed={len(irq_result['failed'])}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cpu-list",
        help="Reviewed static fallback; otherwise select CPUs dynamically",
    )
    parser.add_argument(
        "--discover-only",
        action="store_true",
        help="Print dynamic selection evidence without changing the node",
    )
    args = parser.parse_args()

    try:
        if os.geteuid() != 0:
            raise RuntimeError("Run as root")

        online = online_cpus()
        reserved = reserved_cpus(online)
        allowed_cpus = kubelet_cpuset_cpus()
        if args.discover_only:
            if args.cpu_list:
                raise ValueError("--discover-only does not accept --cpu-list")
            busy, evidence = workload_cpus()
            requested, selected_groups = select_dynamic_cpus(online, reserved, busy)
            outside_cpuset = requested - allowed_cpus
            if outside_cpuset:
                raise ValueError(
                    "Discovered CPUs outside kubelet cpuset.effective_cpus: "
                    f"{normalize_cpus(outside_cpuset)}"
                )
            print(
                json.dumps(
                    {
                        "selected_cpus": sorted(requested),
                        "selection_mode": "dynamic",
                        "online_cpus": sorted(online),
                        "reserved_cpus": sorted(reserved),
                        "kubelet_cpuset_cpus": sorted(allowed_cpus),
                        "workload_cpus": sorted(busy),
                        "selected_sibling_groups": selected_groups,
                        "pod_count": len(evidence),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        state = load_state()
        discovery = {
            "reserved_cpus": sorted(reserved),
            "kubelet_cpuset_cpus": sorted(allowed_cpus),
            "workload_cpus": [],
            "selected_sibling_groups": [],
        }
        if args.cpu_list:
            requested = parse_cpu_spec(args.cpu_list)
            if state and sorted(state["pin_cpus"]) != sorted(requested):
                raise RuntimeError(
                    "Static CPU list does not match existing /run state; "
                    "remove the state only through an approved reselection"
                )
            selection_mode = "static"
        elif state:
            requested = set(state["pin_cpus"])
            selection_mode = state.get("selection_mode", "unknown")
            discovery = state.get("discovery", discovery)
        else:
            busy, evidence = workload_cpus()
            requested, selected_groups = select_dynamic_cpus(online, reserved, busy)
            selection_mode = "dynamic"
            discovery.update(
                {
                    "workload_cpus": sorted(busy),
                    "selected_sibling_groups": selected_groups,
                }
            )

        if len(requested) != 8:
            raise ValueError(f"Expected exactly 8 CPUs, got {len(requested)}")
        offline = requested - online
        if offline:
            raise ValueError(f"Requested offline CPUs: {normalize_cpus(offline)}")
        outside_cpuset = requested - allowed_cpus
        if outside_cpuset:
            raise ValueError(
                "Requested CPUs outside kubelet cpuset.effective_cpus: "
                f"{normalize_cpus(outside_cpuset)}"
            )
        discovery["kubelet_cpuset_cpus"] = sorted(allowed_cpus)
        groups = validate_complete_sibling_groups(requested, online)
        discovery["selected_sibling_groups"] = [
            list(group) for group in groups if set(group) & requested
        ]
        reserved_overlap = requested & reserved
        if reserved_overlap:
            raise ValueError(
                "Requested CPUs overlap the reserved CPU list: "
                f"{normalize_cpus(reserved_overlap)}"
            )
        irq_cpus = online - requested
        if not irq_cpus:
            raise ValueError("No online CPUs remain for IRQ handling")

        set_kubelet_properties(requested)
        configure_irqbalance(requested)
        irq_result = steer_irqs(requested, irq_cpus)
        write_state(requested, irq_cpus, irq_result, selection_mode, discovery)
        return 0
    except Exception as error:
        log(f"ERROR: {error}")
        print(f"pin_kubelet_irqs: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
```

## 15. Appendix B -- validation script

Save as `validate_kubelet_irqs.py`.

```python
#!/usr/bin/env python3
"""Validate runtime-only kubelet and IRQ CPU isolation."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


def parse_cpu_spec(value):
    result = set()
    for token in value.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            start_text, _, end_text = token.partition("-")
            if not start_text.isdigit() or not end_text.isdigit():
                raise ValueError(f"Invalid CPU token: {token}")
            start, end = int(start_text), int(end_text)
            if start > end:
                raise ValueError(f"Invalid CPU range: {token}")
            result.update(range(start, end + 1))
        elif token.isdigit():
            result.add(int(token))
        else:
            raise ValueError(f"Invalid CPU token: {token}")
    return result


def normalize_cpus(cpus):
    return ",".join(str(cpu) for cpu in sorted(cpus))


def cpu_mask(cpus):
    selected = set(cpus)
    if not selected:
        return "0"
    highest_word = max(selected) // 32
    chunks = []
    for word in range(highest_word, -1, -1):
        value = 0
        for cpu in selected:
            if word * 32 <= cpu < (word + 1) * 32:
                value |= 1 << (cpu - word * 32)
        chunks.append(f"{value:08x}")
    while len(chunks) > 1 and chunks[0] == "00000000":
        chunks.pop(0)
    return ",".join(chunks)


def read_file(path: Path) -> str:
    return path.read_text().strip()


def systemctl_show(properties, unit="kubelet.service"):
    command = ["systemctl", "show"]
    for prop in properties:
        command.extend(["-p", prop])
    command.append(unit)
    result = subprocess.run(
        command,
        check=True,
        universal_newlines=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    values = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value.strip()
    return values


def kubelet_pid():
    result = subprocess.run(
        ["systemctl", "show", "-p", "MainPID", "--value", "kubelet.service"],
        check=True,
        universal_newlines=True,
        stdout=subprocess.PIPE,
    )
    pid = int(result.stdout.strip())
    if pid <= 0:
        raise RuntimeError("kubelet.service has no running MainPID")
    return pid


def thread_affinities(pid):
    affinities = {}
    for task in Path(f"/proc/{pid}/task").iterdir():
        if not task.name.isdigit():
            continue
        status = read_file(task / "status")
        match = re.search(r"^Cpus_allowed_list:\s*(.+)$", status, re.MULTILINE)
        if not match:
            continue
        affinities[int(task.name)] = parse_cpu_spec(match.group(1))
    return affinities


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "cpu_list",
        nargs="?",
        help="Optional expected CPU list; default is the recorded selection",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument(
        "--require-running-gomaxprocs",
        action="store_true",
        help="Require GOMAXPROCS=8 in the running kubelet after restart",
    )
    args = parser.parse_args()

    errors = []
    try:
        state = json.loads(read_file(Path("/run/pin-kubelet-irqs/state.json")))
        recorded = set(state["pin_cpus"])
        selection_mode = state.get("selection_mode", "unknown")
    except Exception as error:
        errors.append(f"workaround state unavailable: {error}")
        recorded = set()
        selection_mode = "unknown"

    if args.cpu_list:
        expected = parse_cpu_spec(args.cpu_list)
    else:
        expected = recorded
    if len(expected) != 8:
        print("Expected exactly eight CPUs", file=sys.stderr)
        return 2
    properties = systemctl_show(["CPUAffinity", "Environment"])
    affinity = parse_cpu_spec(properties.get("CPUAffinity", ""))
    if affinity != expected:
        errors.append(f"CPUAffinity={normalize_cpus(affinity)}")
    gomaxprocs_assignment = "GOMAXPROCS=8"
    configured_gomaxprocs = gomaxprocs_assignment in properties.get(
        "Environment", ""
    ).split()
    if not configured_gomaxprocs:
        errors.append("kubelet.service Environment is missing GOMAXPROCS=8")

    irqbalance_environment = systemctl_show(["Environment"], "irqbalance.service").get(
        "Environment", ""
    )
    expected_banned_assignment = f"IRQBALANCE_BANNED_CPUS={cpu_mask(expected)}"
    if expected_banned_assignment not in irqbalance_environment.split():
        errors.append(
            f"irqbalance banned CPU environment={irqbalance_environment!r}"
        )

    running_gomaxprocs = None
    try:
        pid = kubelet_pid()
        affinities = thread_affinities(pid)
    except Exception as error:
        errors.append(str(error))
        affinities = {}
    else:
        if args.require_running_gomaxprocs:
            try:
                environment = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                running_gomaxprocs = (
                    gomaxprocs_assignment.encode("ascii") in environment
                )
                if not running_gomaxprocs:
                    errors.append("running kubelet is missing GOMAXPROCS=8")
            except OSError as error:
                errors.append(f"could not read kubelet process environment: {error}")

    bad_threads = {
        thread: affinity_set
        for thread, affinity_set in affinities.items()
        if affinity_set != expected
    }
    if bad_threads:
        errors.append(
            "threads with unexpected affinity: "
            + ",".join(
                f"{thread}:{normalize_cpus(affinity_set)}"
                for thread, affinity_set in sorted(bad_threads.items())
            )
        )

    writable_overlaps = []
    irq_overlaps = []
    fixed_or_managed = []
    failed_irqs = []
    try:
        fixed_or_managed = state.get("fixed_or_managed_irqs", [])
        failed_irqs = state.get("failed_irqs", [])
        if sorted(state.get("pin_cpus", [])) != sorted(expected):
            errors.append("workaround state does not match expected CPU list")
        if failed_irqs:
            errors.append("failed IRQ affinity writes: " + ",".join(map(str, failed_irqs)))
    except Exception as error:
        errors.append(f"workaround state unavailable: {error}")

    for irq_dir in sorted(Path("/proc/irq").glob("[0-9]*"), key=lambda path: int(path.name)):
        effective_file = irq_dir / "effective_affinity_list"
        affinity_file = irq_dir / "smp_affinity_list"
        if not effective_file.exists() or not affinity_file.exists():
            continue
        try:
            effective = parse_cpu_spec(read_file(effective_file))
        except (OSError, ValueError):
            continue
        if effective & expected:
            irq_overlap = f"{irq_dir.name}:{normalize_cpus(effective)}"
            irq_overlaps.append(irq_overlap)
            if int(irq_dir.name) not in fixed_or_managed:
                writable_overlaps.append(irq_overlap)
    if writable_overlaps:
        errors.append("unclassified IRQ overlaps: " + ",".join(writable_overlaps))

    result = {
        "expected_cpus": normalize_cpus(expected),
        "selection_mode": selection_mode,
        "cpu_affinity": normalize_cpus(affinity),
        "gomaxprocs_configured": configured_gomaxprocs,
        "gomaxprocs_running": running_gomaxprocs,
        "expected_banned_cpu_mask": cpu_mask(expected),
        "kubelet_pid": pid if "pid" in locals() else None,
        "thread_count": len(affinities),
        "bad_thread_count": len(bad_threads),
        "irq_overlaps": irq_overlaps,
        "fixed_or_managed_irqs": fixed_or_managed,
        "failed_irqs": failed_irqs,
        "unclassified_irq_overlaps": writable_overlaps,
        "errors": errors,
    }

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Expected CPUs: {normalize_cpus(expected)}")
        print(f"CPUAffinity: {normalize_cpus(affinity)}")
        print(f"GOMAXPROCS=8 configured: {configured_gomaxprocs}")
        if args.require_running_gomaxprocs:
            print(f"GOMAXPROCS=8 inherited by kubelet: {running_gomaxprocs}")
        print(f"Kubelet threads: {len(affinities)}; bad: {len(bad_threads)}")
        print(f"IRQ overlaps: {len(irq_overlaps)}; fixed/managed: {len(fixed_or_managed)}; failed: {len(failed_irqs)}")
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
```

## 16. Appendix C -- service unit

Save as `pin-kubelet-irqs.service`; it uses dynamic CPU discovery by default.

```ini
[Unit]
Description=Pin kubelet and isolate IRQs on selected CPUs
After=network-online.target kubelet.service irqbalance.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStartPre=/usr/bin/systemctl is-active --quiet kubelet.service
ExecStart=/usr/libexec/platform-python /var/lib/pin-kubelet-irqs/pin_kubelet_irqs.py

[Install]
WantedBy=multi-user.target
```

## 17. Appendix D -- timer unit

Save as `pin-kubelet-irqs.timer`.

```ini
[Unit]
Description=Periodically reapply kubelet and IRQ CPU isolation

[Timer]
OnBootSec=30s
OnUnitActiveSec=1min
AccuracySec=1s
Unit=pin-kubelet-irqs.service

[Install]
WantedBy=timers.target
```

## 18. Appendix E -- checksums

Expected SHA-256 values for the template files in this repository are:

| Artefact | SHA-256 |
| --- | --- |
| `pin_kubelet_irqs.py` | `cdf53bd20706522167c4007e6aa14c996ed1381aa8a001175f3b7668a83c9fab` |
| `validate_kubelet_irqs.py` | `031d2ecb88585e27f16dff8602b6460c8fd40e2fd4348d887d9740b0fd90adf6` |
| `pin-kubelet-irqs.service` (template) | `c647be54ce9cc5ad39e8a1c10e61133dc893214d515eb806c405edc3aaa43ff1` |
| `pin-kubelet-irqs.timer` | `426ac702d6fd1d6ce22adab8f2f314172a03ac0193a590a52da3e1cf5e12920f` |

Verify that the local dynamic-mode template checksums match this table. If the
approved static fallback adds `--cpu-list` to the service unit, calculate and
record the final deployment checksums:

```bash
sha256sum pin_kubelet_irqs.py validate_kubelet_irqs.py pin-kubelet-irqs.service pin-kubelet-irqs.timer
```

Retain the output in the change record and compare it again after copying the
files to the target node.
