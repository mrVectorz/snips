# Manual Bash fallback demo

Terminal excerpt from a 40-vCPU OpenShift 4.12.53 SNO. The SSH hostname and
staging directory are illustrative. Stage the script and complete the
[MoP prechecks](runtime-kubelet-irq-mop.md#121-manual-bash-fallback) first.

```console
$ ssh core@sno.example
$ cd /var/tmp/irq-demo
$ sudo bash ./pin-kubelet-irqs-once.sh 28-35
Kubelet PID 625249 affinity 0-39 -> 28,29,30,31,32,33,34,35
irqbalance: active, banned mask 0000000f,f0000000
Preview. Use --apply after reviewing the MoP prechecks and CPU placement.

$ sudo bash ./pin-kubelet-irqs-once.sh --apply 28-35
...
systemctl daemon-reload
taskset --all-tasks --pid --cpu-list 28,29,30,31,32,33,34,35 625249
...
systemctl restart irqbalance.service
printf '%s\n' 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,36,37,38,39 > /proc/irq/114/smp_affinity_list
REVIEW: write rejected for /proc/irq/114/smp_affinity_list
REVIEW: /proc/irq/114/effective_affinity_list still overlaps kubelet CPUs (28)
...

$ sudo systemctl restart kubelet.service
$ pid=$(systemctl show -p MainPID --value kubelet.service)
$ grep -h "^Cpus_allowed_list:" /proc/"$pid"/task/*/status | sort -u
Cpus_allowed_list:	28-35
$ sudo cat "/proc/$pid/environ" | tr "\000" "\n" | grep -Fx GOMAXPROCS=8
GOMAXPROCS=8
$ exit
```

Review any remaining IRQ overlaps before accepting the change. The automated
service and timer were restored after the recording.
