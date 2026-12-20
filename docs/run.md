# Run the handover monitor

## Requirements

- Two VIMs from P1, each with a free5GC core from P2 (NS `free5gc` READY), on one LAN.
- A separate N2, N3, N4 and N6 address plan per core (P2's `config_base64`).
- One free LAN address for the collector, outside the DHCP range.

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `mode` | `run` | `run`, `check` to test the settings, the SSH hops and both clusters without changing anything, or `cleanup` to remove the monitor namespace and the subscriber from both VIMs. |
| `vim_a` | | First VIM as `<name>=<cluster VM address>`. The UE starts here and the collector runs here. |
| `vim_b` | | Second VIM in the same form. |
| `collector_address` | `10.7.230.203/24` | Free LAN address of the collector with its prefix, `<address>/<prefix>`. Not used by `cleanup`. |
| `imsi` | `imsi-208930000000101` | The UE. It must not exist in either core. |
| `cycles` | `2` | Handovers. 1 is A to B, 2 is A to B to A. |
| `dwell_s` | `30` | Seconds the UE stays on a VIM between handovers. |
| `keep_resources` | `false` | Leave the monitor and the subscriber in place after the run. |
| `cluster_user` | `packer` | SSH user of the cluster VMs. |
| `experiment_id` | `ho-<run id>` | Suffix of the run title. |

The UE reports every 500 ms and must report through the started core within 180 s of each start.

## Secrets and variables

| Name | Type | Content |
|---|---|---|
| `PROXY_HOST`, `PROXY_PORT`, `PROXY_USERNAME`, `SSH_PROXY_KEY` | Secrets | The jump host. |
| `QEMU_HOST`, `QEMU_USERNAME`, `QEMU_SSH_KEY` | Secrets | The libvirt host, when the jump host forwards only to it. |
| `CLUSTER_SSH_KEY`, `CLUSTER_PASSWORD` | Secrets | Login of `cluster_user` on the cluster VMs. The key wins when both exist. |
| `ODIM_KNOWN_HOSTS` | Secret | Public host keys of the jump host and the libvirt host. A variable also works, but its host names would show in the public logs. |
| `UE_KEY`, `UE_OPC` | Secrets | The UE's permanent key K and its OPc, 32 hexadecimal digits each. Any pair works: the run writes it to both cores and to the UE. |
| `WEBUI_PASSWORD` | Secret | Password of the `admin` user of the cores' WebUI. |

The SSH settings take the names and the values P2 (free5gc-osm) uses. The repository is public: only secrets are masked in its logs.

## Stages

| Step | What it does |
|---|---|
| Check out the repository | |
| Validate the inputs | Checks every input and writes the run context. |
| Check the settings | Names every setting the mode needs that is missing and checks the shape of the UE keys. No value reaches the log. |
| Configure SSH | Pins the jump hosts and defines `vim-a` and `vim-b`, one multiplexed connection each. |
| Install sshpass | Only without `CLUSTER_SSH_KEY`. |
| Check the clusters | Finds each core from its pods, plans the gNB addresses, and stops on leftovers or on a collector address in use. In `check` mode it writes what it found to the job summary. |
| Add the subscriber | Adds the UE to both cores through their WebUI, from the core's DBPython pod. |
| Deploy the monitor | Starts the collector on VIM A and tests it from VIM B's host, then a gNB and an idle UE per VIM, and waits for NG Setup. |
| Run the handover | Starts the UE on VIM A, moves it `cycles` times and prints every report. |
| Collect the evidence | Keeps the records, the timeline, the job summary and the logs, and fails when a check fails. |
| Remove the test resources | Deletes the monitor namespace and the subscribers this run added. |
| Upload the evidence | Artifact `handover-<run id>-<attempt>`, kept 90 days. |

## Evidence

| File | Content |
|---|---|
| `records.jsonl` | Every report: collector time, IMSI, UE address, source address (the UPF N6), the VIM of the reporting UE pod, sequence. |
| `records-live.jsonl` | The reports as the handover step polled them. |
| `timeline.json` | Commands, periods per core, attachments, handovers and checks. |
| `summary.md` | The job summary. |
| `core-<vim>.json` | Core namespace, pods and addresses, and the gNB plan. |
| `subscriber-<vim>-<action>.json` | The WebUI answers, without keys. |
| `ue-<vim>.log`, `gnb-<vim>.log` | UERANSIM logs with timestamps. |
| `<function>-<vim>.log` | AMF, SMF and UPF logs from the check on. |
| `pods-<vim>.txt`, `events-<vim>.txt` | Pods of the cluster and events of the monitor namespace. |
| `collector.log` | The collector's log. |
| `collect-errors.txt` | What could not be collected. |
| `cleanup.json` | What the cleanup removed. |

## Checks

`Collect the evidence` passes when the UE reported through both cores, every start led to a report through the started core, every handover has a report on each side, no report came from an unknown source and every report came through the core of the VIM whose UE pod sent it.

## Addresses

| Object | Address |
|---|---|
| gNB N2 | AMF N2 address + 1 in the AMF's subnet, or the next free host. |
| gNB N3 | UPF N3 address + 3 in the UPF's subnet, or the next free host. |
| Collector | `collector_address` (default 10.7.230.203/24), on an ipvlan interface of VIM A's node NIC. |

An ipvlan interface cannot reach the address of its parent NIC. VIM A's UPF could not reach a collector behind VIM A's node address, so the collector takes an address of its own, and the deploy step tests it from VIM B's host.

## Check mode

Run `mode` `check` after creating or changing the settings and after P1 or P2 rebuilt a VIM. It runs the settings check, the SSH hops and the cluster check, and changes nothing: no namespace, pod or subscriber is created.

## Cleanup

A failed or cancelled run can leave the namespace `handover-monitor` and the subscriber behind. Run `Monitor handover` with `mode` set to `cleanup` and the same `vim_a`, `vim_b` and `imsi`.
