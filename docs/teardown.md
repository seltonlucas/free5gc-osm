# Teardown

An experiment leaves things in two places, and two pipelines remove them. Order matters: OSM first, then the VM. Terminating an NS asks the cluster to remove the Helm release, so the cluster must still be running. If the VM is already gone, OSM cannot finish the termination: use `force`.

| What | Lives in | Removed by |
|---|---|---|
| Namespace, Helm release, pods and the core's database | the cluster VM | OSM, when the NS instance is terminated |
| NS instance, cluster registration, VIM account | OSM | the workflow `OSM teardown` (this guide) |
| Descriptors (NSD, VNFD) and the Helm repository | OSM, shared by all experiments | the same workflow, only with `remove_catalogue` |
| The cluster VM, its pool and volumes | the libvirt host | P1 (`destroy_after`) or `ODIM VM cleanup` |

Objects are found by name. `cluster_name` names both the VIM account and the cluster registration, and the NS instances belong to that VIM account. Nothing else is touched. If two objects of one kind share a name, the run stops without changing anything.

## Inputs

The workflow needs no secrets beyond those of `Deploy functions` ([secrets](deploy.md#secrets-and-variables)).

| Input | Meaning |
|---|---|
| `mode` | `inventory` lists everything OSM holds. `dry-run` (the default) shows what would be removed for `cluster_name`. `apply` removes it. |
| `cluster_name` | The name the cluster was registered with. Not needed for `inventory`. |
| `confirm` | `apply` only: the cluster name again. A different text stops the run before anything is contacted. |
| `force` | Delete records OSM cannot terminate cleanly: the VM is already destroyed, or the NS is stuck in `BUILDING` or `BROKEN`. Off by default. |
| `remove_catalogue` | Also remove the `free5gc` descriptors and Helm repository, unless something still uses them. Off by default. |
| `wait_seconds` | How long to wait for each termination or deletion. Default 300. |

## Procedure

1. Run `inventory` to see what exists: names, ids and NS states. Credentials are never printed.
2. Run `dry-run` for the cluster and read the plan.
3. Run `apply` with `confirm`. The job summary shows the plan and the result, and a second inventory follows.
4. Remove the VM with P1 `destroy_after`, or with `ODIM VM cleanup` (see the cleanup guide of P1). If the VM is already gone, add `force` in step 3.

## What apply does

1. Terminate each NS instance of the cluster's VIM account with `autoremove` and wait until it is gone. An NS that never instantiated is deleted directly.
2. Delete the cluster registration, then the VIM account, waiting after each.
3. With `remove_catalogue`: delete the NSD, the VNFD and then the Helm repository. A descriptor another NS still uses is kept, and then so is the repository.
4. Look again. If anything of that cluster remains, the run fails.

A failed step stops the rest: the cluster registration is never deleted while an NS is attached, nor the VIM account while the registration exists. Fix the cause or rerun with `force`. Rerunning is safe: removed objects are reported as gone.

## Situations

| You see | What to do |
|---|---|
| `termination did not finish within N s; rerun with --force` | The NS is stuck, usually because the VM is gone or unreachable. Rerun with `force`. The Helm release on a destroyed VM disappears with the VM. |
| `rerun with --force to override` on a cluster or VIM | OSM refused the deletion because something is attached. Read the inventory; if it is only stale records, use `force`. |
| `more than one ... is named` | Two objects share the name. Remove one by hand in OSM. |
| `nothing to remove` | Already clean. |
| Deploy fails with 409 or "already exists" | An earlier experiment with the same `cluster_name` was not torn down. Tear it down, or use a new name. |
| A descriptor is `kept (still in use)` | Another cluster's NS uses it. Remove that NS first. |

## Limits

- It removes OSM records and what OSM deployed through them. It does not clean a cluster OSM no longer knows, and it never touches the VM, the libvirt host or Terraform state.
- It deletes only the name you give, plus the catalogue when asked: no pattern, no age, no "everything".
- It refuses to run without pinned host keys and verifies the OSM certificate against the pinned CA. There is no option to skip either. Two teardowns never run at the same time.
- P1 refuses `destroy_after` together with a core, so the VM stays while P2 deploys onto it. Remove it afterwards. If the VM is gone before the NS is, remove the NS with `force`.
