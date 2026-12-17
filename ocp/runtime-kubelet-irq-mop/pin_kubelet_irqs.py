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
