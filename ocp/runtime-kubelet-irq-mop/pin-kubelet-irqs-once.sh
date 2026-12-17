#!/usr/bin/env bash
# OCP 4.12 fallback. Review reserved CPUs, workload placement and SMT siblings first.
set -euo pipefail

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

print_command() {
    local arg separator=
    for arg in "$@"; do
        printf '%s' "$separator"
        if [[ $arg =~ ^[-[:alnum:]_./,:=%+@]+$ ]]; then
            printf '%s' "$arg"
        elif [[ $arg != *"'"* && $arg != *$'\n'* ]]; then
            printf "'%s'" "$arg"
        else
            printf '%q' "$arg"
        fi
        separator=' '
    done
}

run() {
    print_command "$@"
    printf '\n'
    "$@"
}

write_file() {
    local path=$1
    shift
    if [[ -o noclobber ]]; then
        printf '( set -o noclobber; '
    fi
    print_command printf "$@"
    printf ' > %q' "$path"
    if [[ -o noclobber ]]; then
        printf ' )'
    fi
    printf '\n'
    printf "$@" > "$path"
}

apply=false
if [[ "${1:-}" == --apply ]]; then
    apply=true
    shift
fi
[[ $# == 1 ]] || die "Usage: sudo bash $0 [--apply] CPU-LIST (example: 28-35)"
(( EUID == 0 )) || die "Run on the target host as root."
command -v taskset >/dev/null || die "taskset is unavailable on this host."

# Expand Linux CPU-list notation to one CPU number per line.
expand_cpus() {
    local part first last
    local -a parts
    IFS=, read -r -a parts <<< "$1"
    for part in "${parts[@]}"; do
        [[ $part =~ ^(0|[1-9][0-9]{0,4})(-(0|[1-9][0-9]{0,4}))?$ ]] || return 1
        first=${BASH_REMATCH[1]}
        last=${BASH_REMATCH[3]:-$first}
        (( first <= last )) || return 1
        seq "$first" "$last"
    done
}

[[ $1 =~ ^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$ ]] || die "Invalid CPU list: $1"
selected=$(expand_cpus "$1" | sort -n) || die "Invalid CPU list: $1"
mapfile -t cpus <<< "$selected"
[[ -n $selected && ${#cpus[@]} == 8 ]] || die "Select exactly eight CPUs."
[[ $(sort -nu <<< "$selected") == "$selected" ]] || die "Duplicate CPU in list: $1"
declare -A pinned=()
for cpu in "${cpus[@]}"; do
    pinned[$cpu]=1
done

kubelet_dropin=/run/systemd/system/kubelet.service.d/50-pin-kubelet-irqs.conf
irqbalance_dropin=/run/systemd/system/irqbalance.service.d/50-pin-kubelet-irqs.conf
for unit in pin-kubelet-irqs.timer pin-kubelet-irqs.service; do
    state=$(systemctl show -p ActiveState --value "$unit")
    [[ $state == inactive || $state == failed ]] || die "Stop $unit first."
    if systemctl is-enabled --quiet "$unit"; then
        die "Disable $unit first."
    fi
done
for file in "$kubelet_dropin" "$irqbalance_dropin" /run/pin-kubelet-irqs/state.json; do
    [[ ! -e $file && ! -L $file ]] || die "Existing workaround state at $file. Roll back first."
done

pid=$(systemctl show -p MainPID --value kubelet.service)
[[ $pid =~ ^[1-9][0-9]*$ ]] || die "kubelet has no running MainPID."
previous_affinity=$(awk '/^Cpus_allowed_list:/ {print $2}' "/proc/$pid/status")
[[ -n $previous_affinity ]] || die "Could not read kubelet affinity."
[[ -z $(systemctl show -p CPUAffinity --value kubelet.service) ]] ||
    die "Review the existing kubelet CPUAffinity before using the fallback."
running_go=$(tr '\000' '\n' < "/proc/$pid/environ" | awk '/^GOMAXPROCS=/')
unit_environment=$(systemctl show -p Environment --value kubelet.service)
[[ -z $running_go && $unit_environment != *GOMAXPROCS=* ]] ||
    die "Review the existing kubelet GOMAXPROCS setting first."

online=$(expand_cpus "$(< /sys/devices/system/cpu/online)")
cpuset=$(awk -F: '$2=="cpuset" {print $3}' "/proc/$pid/cgroup")
[[ $cpuset == /* ]] || die "Expected the OCP 4.12 cgroup-v1 kubelet cpuset."
effective_cpus=$(expand_cpus "$(cat "/sys/fs/cgroup/cpuset$cpuset/cpuset.effective_cpus")")
declare -A mask_words=()
for cpu in "${cpus[@]}"; do
    grep -Fxq "$cpu" <<< "$online" || die "CPU $cpu is offline."
    grep -Fxq "$cpu" <<< "$effective_cpus" || die "CPU $cpu is outside the kubelet cpuset."
    word=$((cpu / 32))
    mask_words[$word]=$(( ${mask_words[$word]:-0} | (1 << (cpu % 32)) ))
done

irq_cpus=()
for cpu in $online; do
    if [[ ! ${pinned[$cpu]+yes} ]]; then
        irq_cpus+=("$cpu")
    fi
done
[[ ${#irq_cpus[@]} -gt 0 ]] || die "No online CPUs remain for IRQs."
join_cpu_list() { local IFS=,; printf '%s' "$*"; }
kubelet_list=$(join_cpu_list "${cpus[@]}")
irq_list=$(join_cpu_list "${irq_cpus[@]}")
# irqbalance 1.4 uses comma-separated 32-bit words, most significant first.
mask=
for ((word = cpus[7] / 32; word >= 0; word--)); do
    printf -v hex '%08x' "${mask_words[$word]:-0}"
    mask="${mask:+$mask,}$hex"
done

irqbalance_state=$(systemctl show -p ActiveState --value irqbalance.service)
case $irqbalance_state in
    active|inactive) ;;
    *) die "Review irqbalance state before applying: $irqbalance_state" ;;
esac
printf 'Kubelet PID %s affinity %s -> %s\nIRQ CPUs: %s\nirqbalance: %s, banned mask %s\n' \
    "$pid" "$previous_affinity" "$kubelet_list" "$irq_list" "$irqbalance_state" "$mask"
if ! $apply; then
    printf 'Preview. Use --apply after reviewing the MoP prechecks and CPU placement.\n'
    exit 0
fi

printf 'Use MoP section 11.2 for rollback. Baseline affinity: %s, irqbalance: %s\n' \
    "$previous_affinity" "$irqbalance_state"
# noclobber prevents replacing an existing drop-in after preflight.
run mkdir -p "${kubelet_dropin%/*}" "${irqbalance_dropin%/*}"
( set -o noclobber; write_file "$kubelet_dropin" '[Service]\nCPUAffinity=%s\nEnvironment=GOMAXPROCS=8\n' "$kubelet_list" )
( set -o noclobber; write_file "$irqbalance_dropin" '[Service]\nEnvironment=IRQBALANCE_BANNED_CPUS=%s\n' "$mask" )
run systemctl daemon-reload
[[ $(systemctl show -p MainPID --value kubelet.service) == "$pid" ]] ||
    die "Kubelet restarted during apply. Inspect the runtime drop-ins before proceeding."
run taskset --all-tasks --pid --cpu-list "$kubelet_list" "$pid"
if [[ $irqbalance_state == active ]]; then
    run systemctl restart irqbalance.service
fi

overlaps_kubelet() {
    local expanded cpu
    expanded=$(expand_cpus "$1") || die "Could not parse IRQ affinity: $1"
    for cpu in $expanded; do
        if [[ ${pinned[$cpu]+yes} ]]; then
            return 0
        fi
    done
    return 1
}

for affinity in /proc/irq/[0-9]*/smp_affinity_list; do
    effective="${affinity%/*}/effective_affinity_list"
    if ! before=$(cat "$effective" 2>/dev/null); then
        continue
    fi
    if ! overlaps_kubelet "$before"; then
        continue
    fi
    if [[ -w $affinity ]]; then
        if ! write_file "$affinity" '%s\n' "$irq_list"; then
            printf 'REVIEW: write rejected for %s\n' "$affinity" >&2
        fi
    fi
    if after=$(cat "$effective" 2>/dev/null) && overlaps_kubelet "$after"; then
        printf 'REVIEW: %s still overlaps kubelet CPUs (%s)\n' "$effective" "$after" >&2
    fi
done

printf 'GOMAXPROCS=8 takes effect at the next planned kubelet restart.\n'
printf 'Review every remaining IRQ overlap and verify all thread masks before accepting the change.\n'
