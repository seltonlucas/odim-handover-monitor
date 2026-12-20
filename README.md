# Handover monitor

P3 moves one UE between two VIMs that each run a free5GC core (P1 builds the VIMs, P2 deploys the cores) and records, through the UE's own data path, which core carried it at each instant. It keeps the records, the timeline and the logs of the UE, the gNBs and the core functions as an artifact.

## Flow

```mermaid
flowchart LR
    check["Check the clusters"] --> subscriber["Add the subscriber to both cores"]
    subscriber --> deploy["Deploy the collector, and a gNB and a UE per VIM"]
    deploy --> handover["Start the UE on VIM A, move it to VIM B and back"]
    handover --> collect["Collect the records, the timeline and the logs"]
    collect --> cleanup["Remove the monitor and the subscriber"]
```

## How the handover is observed

- Each VIM gets a UERANSIM gNB on its core's N2 and N3 subnets and an idle UE pod with the same IMSI. The pipeline starts nr-ue on one VIM, then deregisters it (switch-off) and starts it on the other: the identity moves and the core changes, break before make.
- While nr-ue holds a PDU session, the UE agent calls the collector through `uesimtun0` every 500 ms with its IMSI and session address. The UPF masquerades the UE pool out of N6, so the collector sees the N6 address of the UPF that carried the report, and that address names the core.
- The collector runs on VIM A with a LAN address of its own and stamps every report with one clock. The pipeline polls it, prints each report as it arrives and builds the timeline from the records and its own start and stop commands.

| Measure | From | To |
|---|---|---|
| Gap | Last report through the old core | First report through the new core |
| Stop to first report | Stop command on the old VIM | First report through the new core |
| Start to first report | Start command | First report through the started core |

## Quick start

1. Create the settings of [secrets and variables](docs/run.md#secrets-and-variables).
2. Start `Monitor handover` with `mode` set to `check` and the two VIMs in `vim_a` and `vim_b` ([inputs](docs/run.md#inputs)). It tests the settings, the SSH hops and both clusters and changes nothing ([check mode](docs/run.md#check-mode)).
3. Start it again with `mode` set to `run`. Follow the reports in the log of `Run the handover`. The job summary shows the timeline.
4. Download the artifact `handover-<run id>-<attempt>` ([evidence](docs/run.md#evidence)).

## Documentation

| Document | Workflow | Read it when |
|---|---|---|
| [Run](docs/run.md) | `Monitor handover` | You configure, run or debug the monitor. |

## Repository map and checks

| Path | Content |
|---|---|
| `.github/workflows/` | `Monitor handover` and `Offline tests`. |
| `collector/` | The collector the UEs report to. |
| `ue/` | The UE agent and the start and stop scripts, mounted in the UE pod. |
| `scripts/` | The pipeline steps, run as `python3 -m scripts.hm_run <step>`. |
| `tests/` | The offline tests. |

`python3 -m unittest discover -s tests` runs the offline suite: no network, no cluster. CI runs it on every pull request and push to `main`. A passed run proves that the UE registered, got a session and carried traffic through each core in turn. It does not cover a handover between two gNBs of one core: UERANSIM supports neither Xn nor N2 handover.
