# Tearing down an experiment

An experiment leaves two kinds of things behind. They are removed by two different pipelines, and the order matters.

| What | Where it lives | Removed by |
|---|---|---|
| Kubernetes namespace, Helm release, pods | the cluster VM | OSM, when the NS instance is terminated |
| NS instance, Kubernetes cluster registration, VIM account | OSM | **this guide: the `OSM teardown` workflow** |
| Descriptors (NSD, VNFD) and the Helm repository | OSM, shared by all experiments | the same workflow, only if asked |
| The cluster VM, its pool and volumes | the libvirt host | the P1 pipeline (`destroy_after`), see the last section |

**Order: OSM first, then the VM.** Terminating an NS asks the cluster to remove the release, so the cluster must still be running. If the VM is already gone, OSM cannot finish the termination and the NS stays stuck; use `force` (below) to delete the records anyway.

## How objects are found

The cluster name given to the deploy workflow (`cluster_name`) is used for both the VIM account and the Kubernetes cluster registration, so one name identifies everything an experiment created. The NS instances belong to that VIM account. The teardown never matches anything else: other clusters, their NS instances and their VIM accounts are not touched.

Names must be unique in OSM. If two objects of one kind carry the same name, the teardown refuses to guess and stops without changing anything.

## Running it

GitHub: **Actions, OSM teardown, Run workflow.** No new secrets or variables are needed: it uses the same ones as the deploy workflow (`PROXY_*`, `SSH_PROXY_KEY`, `HOST`, `USERNAME`, `KEY`, `OSM_USER`, `OSM_PASSWORD`, `OSM_PROJECT`, `ODIM_KNOWN_HOSTS`, optional `OSM_CA_FILE`).

| Input | Meaning |
|---|---|
| `mode` | `inventory`: list everything OSM holds. `dry-run` (default): show what would be removed for `cluster_name`. `apply`: remove it. |
| `cluster_name` | The name the cluster was registered with. Not needed for `inventory`. |
| `confirm` | `apply` only: type the cluster name again. A different text stops the run before anything is contacted. |
| `force` | Delete records that OSM cannot terminate cleanly (VM already destroyed, NS stuck in `BUILDING` or `BROKEN`). Off by default. |
| `remove_catalogue` | Also remove the `free5gc` descriptors and Helm repository, unless something still uses them. Off by default. |
| `wait_seconds` | How long to wait for each termination or deletion (default 300). |

The same from a terminal, with the GitHub CLI:

```
gh workflow run "OSM teardown" -R <owner>/free5gc-osm -f mode=dry-run -f cluster_name=<name>
gh workflow run "OSM teardown" -R <owner>/free5gc-osm -f mode=apply -f cluster_name=<name> -f confirm=<name>
```

### The usual sequence

1. Run `inventory` once to see what exists (names, ids, NS states). Credentials are never printed.
2. Run `dry-run` for the cluster you want to remove and read the plan.
3. Run `apply` with `confirm`. The job summary shows the plan and the result, and a second inventory is printed at the end.
4. Destroy the VM (last section), or do this first if the experiment is finished and the VM was already destroyed, adding `force`.

## What `apply` does

1. For each NS instance of the cluster's VIM account: ask OSM to terminate it with `autoremove`, and wait until it is gone. An NS that never instantiated is deleted directly.
2. Delete the Kubernetes cluster registration and wait.
3. Delete the VIM account and wait.
4. With `remove_catalogue`: delete the NS descriptor, then the VNF descriptor, then the Helm repository. A descriptor that another NS still uses is kept (OSM refuses to delete it), and the repository is then kept as well, because the remaining descriptors need it.
5. Look again. If anything of that cluster is still there the run fails.

If a step fails, the later steps are not attempted: the cluster registration is never deleted while an NS is still attached, and the VIM account is never deleted while the cluster registration exists. Fix the cause or rerun with `force`; rerunning is safe, objects already removed are reported as gone.

## Situations

| You see | What to do |
|---|---|
| `termination did not finish within N s; rerun with --force` | The NS is stuck, usually because the cluster VM is gone or unreachable. Rerun with `force`. The Helm release on a destroyed VM disappears with the VM. |
| `rerun with --force to override` on a cluster or VIM | OSM refused the deletion (something still attached). Look at the inventory; if it is only stale records, use `force`. |
| `more than one ... is named` | Two objects share the name. Remove one by hand in OSM; the workflow will not choose. |
| `nothing to remove` | Already clean. |
| Deploy fails with 409 / "already exists" for the VIM or cluster | A previous experiment with the same `cluster_name` was not torn down. Tear it down, or use a new name. |
| A descriptor is `kept (still in use)` | Normal when another cluster's NS uses it. Remove that NS first. |

## What it never does

- It does not run unless the host keys are pinned, and it verifies the OSM certificate against the pinned CA. There is no option to skip either.
- It does not delete by pattern, by age or "everything": only the objects of the one name you give, plus the catalogue when asked.
- It does not touch the cluster VM, the libvirt host or Terraform state.
- The default is a dry run, and `force` and `remove_catalogue` are off unless chosen.
- Two teardowns never run at the same time.

## The VM side (P1)

The cluster VMs are created by the P1 pipeline from the Terraform repository. A run keeps its Terraform state only on its runner, so a VM can only be removed by the same run: set **`destroy_after=true`** when starting P1. Without it a successful run leaves its VMs, pools and volumes on the libvirt host, and CI cannot remove them afterwards; the administrator of the libvirt host removes them (the host's own guard tooling shows what an experiment left).

Do not combine `destroy_after=true` with the automatic handover (`dispatch_free5gc=true`): P1 destroys the VM right after it starts P2, while P2 is still registering and deploying on it. For a handover experiment leave `destroy_after` off and remove the VM afterwards through the libvirt host administrator. If a VM does get destroyed first, remove the NS with `force`.

## Limits of this tool

- It removes OSM records and, through OSM, what OSM deployed. It does not clean a cluster that OSM no longer knows about.
- The first real run of the workflow happens on GitHub after merge. Before that the client was exercised against a real OSM NBI on a lab host (stuck NS, force, catalogue kept while in use, rerun) and the workflow's shell logic against a stand-in client.
