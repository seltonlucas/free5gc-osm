# Free5GC on OSM

P2 deploys free5GC through OSM onto a ready Kubernetes cluster and tears the deployment down again. The repository holds the OSM descriptors, the Helm chart packages and two workflows. P1 (`<owner>/terraform-libvirt-selton-vim-on-demand`) builds the cluster and hands it over; P2 can also be started by hand.

## Flow

```mermaid
flowchart LR
    p1["P1: ODIM VIM provisioning"] -->|"dispatch after the readiness gate"| deploy["Deploy functions"]
    deploy --> gate["Readiness gate again"]
    gate --> onboard["Onboard Helm repository and descriptors"]
    onboard --> register["Register the VIM and the cluster"]
    register --> ns["Create the network service"]
    ns --> monitor["Monitor NS readiness"]
    monitor --> teardown["OSM teardown"]
```

## Quick start

1. Set the repository secrets and variables ([secrets and variables](docs/deploy.md#secrets-and-variables)).
2. Start `Deploy functions`, or let P1 start it with `core=free5gc`.
3. Follow the run: the readiness gate, the OSM steps and the NS monitor ([stages](docs/deploy.md#stages)).
4. Read the artifact `readiness-<run id>-<attempt>`.
5. Run `OSM teardown` when the experiment is over ([teardown](docs/teardown.md)).

## Documentation

| Document | Workflow | Read it when |
|---|---|---|
| [Deploy](docs/deploy.md) | `Deploy functions` | You configure, run or debug a deployment. |
| [Teardown](docs/teardown.md) | `OSM teardown` | You remove an experiment from OSM. |

The terms P1, core, group, VIM, NS and gate are defined in the glossary of the P1 README.

## Repository map and checks

| Path | Content |
|---|---|
| `.github/workflows/` | `Deploy functions`, `OSM teardown` and `ODIM guard offline tests`. |
| `free5gc/` | VNFD and NSD per function. `free5gc/free5gc/` is the combined network service the workflow onboards. |
| `auxiliary/` | Descriptors of helper functions such as UERANSIM. |
| `packages/` | Helm chart packages and `index.yaml`. GitHub Pages serves them as the Helm repository `free5gc`. |
| `scripts/` | The tools the workflows call, run as `python3 -m scripts.<name>`. |
| `tests/` | The offline tests. |

`python3 -m unittest discover -s tests` runs the offline suite: no network, no OSM. CI runs it on every pull request and push to `main`. A finished deployment proves the OSM lifecycle completed. It does not prove UE registration, a PDU session or traffic.
