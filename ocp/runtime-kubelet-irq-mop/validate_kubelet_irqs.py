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
