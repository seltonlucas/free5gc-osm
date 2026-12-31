# Deploy

The workflow `Deploy functions` (`.github/workflows/deploy.yaml`) takes a ready Kubernetes cluster, registers it in OSM and deploys free5GC as a network service (NS). P1 starts it with `core=free5gc`; you can also start it by hand.

## Secrets and variables

Set them under Settings > Secrets and variables > Actions.

> `HOST`, `USERNAME` and `KEY` are the OSM host here. The P1 repository uses the same names for the libvirt host.

| Name | Read by | Value |
|---|---|---|
| `PROXY_HOST`, `PROXY_PORT`, `PROXY_USERNAME`, `SSH_PROXY_KEY` | deploy, teardown | The jump host: address, SSH port, account and its private key. |
| `HOST`, `USERNAME`, `KEY` | deploy, teardown | An unprivileged account on the OSM host, one that cannot modify its own home or `authorized_keys`, and its private key. |
| `OSM_USER`, `OSM_PASSWORD`, `OSM_PROJECT` | deploy, teardown | The NBI credentials. |
| `QEMU_HOST`, `QEMU_USERNAME`, `QEMU_SSH_KEY` | deploy | Optional: the libvirt host and its restricted CI key. When set, the cluster VM is reached through it (`ODIM_SSH_VIA=qemu`); otherwise through the jump host directly. |
| `CLUSTER_SSH_KEY`, `CLUSTER_PASSWORD` | deploy | Login of the cluster user. One of the two is needed; prefer the key. |
| `ODIM_KNOWN_HOSTS` | deploy, teardown | A variable or a secret: the public host keys (known_hosts format, hashed entries are fine) of the jump host and the OSM host. Required: the workflows refuse to start without it. |
| `OSM_CA_FILE` | deploy, teardown | A variable, optional: the absolute path of a CA file on the OSM host, for example `<ca-file-on-osm-host>`. It is a path, not certificate contents. |

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `cluster_ip` | required | Address of the cluster node. |
| `cluster_name` | required | The name of both the VIM account and the cluster registration in OSM. It identifies everything the experiment creates, and the teardown finds it by this name. |
| `config_base64` | required | The free5GC NS configuration, base64-encoded. |
| `experiment_id` | run id | Names the run `ODIM-<id>`. |
| `minimum_ready_nodes` | `1` | Nodes that must be Ready. |
| `readiness_timeout_s` | `900` | Deadline of the readiness gate in seconds. |
| `cluster_user` | `packer` | Login user of the node. It needs passwordless sudo. |
| `upstream_run_id`, `upstream_run_attempt` | | The P1 run that handed over. Kept in the reports. |

P1 sets all of them on a handoff. A `repository_dispatch` of type `ondemand` takes the same names under `client_payload`.

## Stages

| Step | What it does |
|---|---|
| Check out the repository | |
| Validate the event | Normalizes the inputs into a private context file and refuses malformed values. |
| Configure SSH | Writes the keys and the SSH config. Host keys are pinned from `ODIM_KNOWN_HOSTS`; only the cluster hop, a new VM on every run, accepts a new key. |
| Install sshpass | For password logins. |
| Wait for Kubernetes readiness | The gate of P1 again, so the gap between the first observation and the deployment is short (`metrics/cluster-readiness.json`). |
| Get an OSM token | Logs in to the NBI. The token is masked and passed to later steps through the step environment. |
| Onboard the Helm repository and descriptors | Idempotent: a second run changes nothing. See [Onboarding](#onboarding). |
| Register the VIM | Creates the VIM account named `cluster_name`. |
| Get the kubeconfig | Reads it from the node as JSON, mode 0600. It never enters an artifact. |
| Register the cluster | Registers the Kubernetes cluster in OSM and waits 60 seconds. |
| Write the NS config | Decodes `config_base64`. |
| Create the network service | Instantiates the NS from the onboarded descriptor. |
| Monitor NS readiness | See [NS monitor](#ns-monitor) (`metrics/ns-readiness.json`). |
| List deployment pods | `kubectl get pods -A` on the node. It is an inspection, not a 5G test. |
| Upload readiness evidence | The artifact `readiness-<run id>-<attempt>`. |

The job limit is 65 minutes: the gate, the monitor, the 60 second wait and a margin. A test checks that the budget covers them.

## OSM access

All NBI calls run on the OSM host, over SSH, through `curl` that verifies the NBI certificate against the CA file named by `OSM_CA_FILE`. There is no insecure option: a missing or relative path is a configuration error, and a certificate that does not verify fails the step with curl exit 60.

- The certificate must be valid for TLS **server** use (`serverAuth`). The stock OSM 20 chart issues client-auth certificates only, and curl then fails with "unsuitable certificate purpose" even with the right CA. Add server auth to the Certificate usages; cert-manager re-issues them with the same CA. `openssl verify` does not check the purpose: test with `curl --cacert`.
- Credentials, the token, the kubeconfig and the descriptors reach curl on standard input as a curl configuration (`-K -`). They never appear on a command line or in a temporary file, on the runner or on the OSM host.
- The pinned CA has a limited lifetime (cert-manager's default CA lasts 90 days). Refresh the file on the OSM host before it expires.

## Onboarding

Before the NS is created, the workflow onboards what it needs: the Helm repository `free5gc`, served from `https://<owner>.github.io/free5gc-osm/packages`, and the VNFD and NSD in `free5gc/free5gc`. The ids `free5gc_knf` and `free5gc_ns` in those descriptors are the OSM catalogue ids. The NSD UUID is read from OSM by descriptor id, because a fresh OSM has an empty catalogue and its UUIDs differ per installation. A Helm repository with the same name and a different URL is refused, not changed. A descriptor that already exists under the same id is kept as it is, so after changing the files in `free5gc/free5gc` run [teardown](teardown.md) with `remove_catalogue` before the next deploy.

## NS monitor

The monitor reads `/osm/nslcm/v1/ns_instances_content/<id>` as JSON, the endpoint the official v16 client uses. It checks the exact id, the top-level fields and that no JSON key is duplicated. The NS counts as ready only when all four hold: `nsState=READY`, `currentOperation=IDLE`, `operational-status=running` and `config-status=configured`. A configuration failure, `BROKEN`, `DEGRADED` or a termination is never success. Known progress states keep it polling; any other format fails closed. Queries are read-only and bounded, and the bearer token travels through SSH and curl on standard input.

A timeout exits 124 and any other error exits non-zero. `metrics/ns-readiness.json` keeps the P1 correlation ids without the full NS response. A ready NS means OSM finished the lifecycle; it is not proof of UE-to-DN traffic.

## Artifacts

`readiness-<run id>-<attempt>` holds `cluster-readiness.json` and `ns-readiness.json`. It excludes the private context, `config_base64`, the kubeconfig and tokens.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| curl exit 60 | The NBI certificate does not verify against the CA file, or it lacks `serverAuth`. | [OSM access](#osm-access). |
| The workflow stops before it uses any key | `ODIM_KNOWN_HOSTS` is empty. | Set it. |
| 409 or "already exists" for the VIM or the cluster | An earlier experiment with the same `cluster_name` was not torn down. | Run [teardown](teardown.md), or use a new name. |
| The monitor times out | The NS is stuck. Look at `ns-readiness.json`; the usual cause is a VM with too few vCPUs (the core needs 4). | Tear down with `force`, then rerun. |
| The gate fails | See the readiness reasons in the P1 pipeline guide. | |
| Every UE is rejected with `CONGESTION` although all pods run | The NRF was stopped without the `preStop` hook of `params.yaml` and deleted its registry. | Restart the functions; each registers when it starts. |
| UEs register but get no session, and the AMF logs `NSSelection Get Error[400, Bad Request]` | The AMF registered while the NRF had no database, and has no ID. | Restart the AMF. To replace all pods, begin with MongoDB, then the NRF, then the rest. |
