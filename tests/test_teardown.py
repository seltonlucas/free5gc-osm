import json
import re
import unittest
from unittest import mock

from tests.test_osm import CA, SECRET, TOKEN, FakeNBI

try:
    from scripts import odim_osm as osm
except ImportError:
    osm = None

# All identifiers are synthetic.
VIM = "00000000-0000-4000-8000-0000000000a1"
VIM_OTHER = "00000000-0000-4000-8000-0000000000a2"
CLUSTER = "00000000-0000-4000-8000-0000000000b1"
NS1 = "00000000-0000-4000-8000-0000000000c1"
NS2 = "00000000-0000-4000-8000-0000000000c2"
NS_OTHER = "00000000-0000-4000-8000-0000000000c3"
NSD = "00000000-0000-4000-8000-0000000000d1"
VNFD = "00000000-0000-4000-8000-0000000000d2"
REPO = "00000000-0000-4000-8000-0000000000e1"

NSD_TEXT = "nsd:\n  nsd:\n  - id: free5gc_ns\n    name: free5gc_ns\n"
VNFD_TEXT = "vnfd:\n  id: free5gc_knf\n  product-name: free5gc\n"


class FakeOSM(FakeNBI):
    """A small stateful OSM: objects live in dicts, deletes are asynchronous (the object disappears after `lag` polls)."""

    def __init__(self, ns_states=None, lag=0, stuck_ns=(), refuse=(), conflicts=()):
        super().__init__({})
        self.vims = {VIM: {"_id": VIM, "name": "p2-pilot"}, VIM_OTHER: {"_id": VIM_OTHER, "name": "keep-me"}}
        self.clusters = {CLUSTER: {"_id": CLUSTER, "name": "p2-pilot", "vim_account": VIM}}
        self.ns = {
            NS1: {"_id": NS1, "name": "free5gc", "datacenter": VIM, "nsState": (ns_states or {}).get(NS1, "READY")},
            NS2: {"_id": NS2, "name": "free5gc", "datacenter": VIM, "nsState": (ns_states or {}).get(NS2, "BROKEN")},
            NS_OTHER: {"_id": NS_OTHER, "name": "free5gc", "datacenter": VIM_OTHER, "nsState": "READY"},
        }
        self.nsds = {NSD: {"_id": NSD, "id": "free5gc_ns"}}
        self.vnfds = {VNFD: {"_id": VNFD, "id": "free5gc_knf"}}
        self.repos = {REPO: {"_id": REPO, "name": "free5gc"}}
        self.lag, self.stuck_ns, self.refuse, self.conflicts = lag, set(stuck_ns), set(refuse), set(conflicts)
        self.pending = {}   # (store name, id) -> polls left before the object is gone
        self.stores = {"vim": self.vims, "cluster": self.clusters, "ns": self.ns, "nsd": self.nsds, "vnfd": self.vnfds, "repo": self.repos}

    ROUTES = (
        ("vim", "/osm/admin/v1/vim_accounts"), ("cluster", "/osm/admin/v1/k8sclusters"), ("ns", "/osm/nslcm/v1/ns_instances"),
        ("nsd", "/osm/nsd/v1/ns_descriptors"), ("vnfd", "/osm/vnfpkgm/v1/vnf_packages"), ("repo", "/osm/admin/v1/k8srepos"),
    )

    def _tick(self):
        for key in list(self.pending):
            self.pending[key] -= 1
            if self.pending[key] < 0:
                del self.pending[key]
                self.stores[key[0]].pop(key[1], None)

    def _remove(self, store, identifier, force):
        if identifier in self.refuse and not force:
            return 409, '{"detail": "in use"}'
        if identifier in self.conflicts:
            return 409, '{"detail": "descriptor in use"}'
        if store not in self.stores or identifier not in self.stores[store]:
            return 404, '{"detail": "not found"}'
        self.pending[(store, identifier)] = self.lag
        return (204 if store in ("nsd", "vnfd") else 202), ""

    def __call__(self, argv, timeout, input=None, text=True, env=None, capture_output=True):
        import subprocess
        from tests.test_osm import parse_config
        self.argvs.append(argv); self.inputs.append(input)
        config = parse_config(input)
        path = "/" + config["url"].split("://", 1)[1].split("/", 1)[1]
        method, force = config["request"], "FORCE=true" in path
        self.calls.append({"method": method, "path": path, "headers": config["header"], "body": config.get("data-binary")})
        self._tick()
        base, _, query = path.partition("?")
        status, body = 404, '{"detail": "no such route"}'
        for store, root in self.ROUTES:
            content = root + "_content"
            if base in (root, content) and method == "GET":
                filters = [p.split("=") for p in query.split("&") if p and "FORCE" not in p]
                rows = [r for r in self.stores[store].values() if all(str(r.get(k)) == v for k, v in filters)]
                status, body = 200, json.dumps(rows)
            elif base.startswith(root + "/") or base.startswith(content + "/"):
                rest = base.split("/")
                identifier = rest[-1] if rest[-1] != "terminate" else rest[-2]
                if method == "GET" and rest[-1] != "terminate":
                    row = self.stores[store].get(identifier)
                    status, body = (200, json.dumps(row)) if row else (404, '{"detail": "not found"}')
                elif method == "DELETE":
                    status, body = self._remove(store, identifier, force)
                elif method == "POST" and rest[-1] == "terminate":
                    if identifier in self.stuck_ns:
                        status, body = 202, json.dumps({"id": "op"})
                    elif identifier not in self.ns:
                        status, body = 404, '{"detail": "not found"}'
                    elif self.ns[identifier]["nsState"] == "NOT_INSTANTIATED":
                        status, body = 409, '{"detail": "not instantiated"}'
                    else:
                        self.pending[("ns", identifier)] = self.lag
                        status, body = 202, json.dumps({"id": "op"})
        return subprocess.CompletedProcess(argv, 0, body + "\n" + str(status), "")


def methods(fake):
    return [(c["method"], c["path"]) for c in fake.calls]


def deletes(fake):
    return [(c["method"], c["path"]) for c in fake.calls if c["method"] in ("DELETE", "POST")]


class TeardownCLI(unittest.TestCase):
    """Runs odim_osm.main against FakeOSM without sleeping."""

    def teardown(self, argv, fake=None, **kw):
        fake = fake or FakeOSM(**kw)
        import contextlib, io
        out, err = io.StringIO(), io.StringIO()
        environ = {"OSM_HOSTNAME": "nbi.example.test", "OSM_CA_FILE": CA, "OSM_TOKEN": TOKEN, "OSM_PASSWORD": SECRET}
        with mock.patch.object(osm, "_sleep", lambda seconds: None), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = osm.main(argv, runner=fake, environ=environ)
            except SystemExit as stop:   # argparse refusing the command line
                code = stop.code
        return code, out.getvalue(), err.getvalue(), fake


class DryRunTests(TeardownCLI):
    def test_the_default_is_a_dry_run_that_only_reads(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot"])
        self.assertEqual(code, 0, err)
        self.assertEqual(deletes(fake), [])
        self.assertIn("DRY RUN", out)
        for identifier in (VIM, CLUSTER, NS1, NS2):
            self.assertIn(identifier, out)

    def test_only_objects_of_the_named_cluster_are_planned(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot"])
        self.assertNotIn(NS_OTHER, out)
        self.assertNotIn(VIM_OTHER, out)

    def test_nothing_to_do_is_success(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "never-existed", "--apply"])
        self.assertEqual(code, 0, err)
        self.assertIn("nothing to remove", out)
        self.assertEqual(deletes(fake), [])

    def test_two_objects_with_one_name_are_refused(self):
        fake = FakeOSM()
        fake.clusters["00000000-0000-4000-8000-0000000000b2"] = {"_id": "00000000-0000-4000-8000-0000000000b2", "name": "p2-pilot"}
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"], fake)
        self.assertEqual(code, 1)
        self.assertEqual(deletes(fake), [])
        self.assertIn("more than one", err)

    def test_invalid_names_never_reach_the_network(self):
        for bad in ("a b", "x;y", "../x", "", "-lead", "a" * 80):
            code, out, err, fake = self.teardown(["teardown", "--cluster-name", bad, "--apply"])
            self.assertEqual(code, 2, bad)
            self.assertEqual(fake.calls, [], bad)


class PlanGuardTests(unittest.TestCase):
    def test_the_planner_itself_refuses_unsafe_names_before_any_call(self):
        from tests.test_osm import nbi_for
        for bad in ("a b", "x;y", "../x", "", "a" * 80):
            fake = FakeOSM()
            with self.assertRaises(ValueError):
                osm.plan_teardown(nbi_for(fake), TOKEN, bad)
            self.assertEqual(fake.calls, [])
        fake = FakeOSM()
        with self.assertRaises(ValueError):
            osm.plan_teardown(nbi_for(fake), TOKEN, "p2-pilot", repo_name="bad name")
        self.assertEqual(fake.calls, [])


class ApplyTests(TeardownCLI):
    def test_order_is_ns_then_cluster_then_vim_and_everything_is_gone(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"], lag=2)
        self.assertEqual(code, 0, err)
        self.assertEqual((set(fake.ns) & {NS1, NS2}, fake.clusters, set(fake.vims)), (set(), {}, {VIM_OTHER}))
        self.assertIn(NS_OTHER, fake.ns)
        order = [path for method, path in deletes(fake)]
        first = lambda needle: min(i for i, p in enumerate(order) if needle in p)
        self.assertLess(first(NS1 + "/terminate"), first("k8sclusters/" + CLUSTER))
        self.assertLess(first(NS2 + "/terminate"), first("k8sclusters/" + CLUSTER))
        self.assertLess(first("k8sclusters/" + CLUSTER), first("vim_accounts/" + VIM))
        self.assertNotIn(VIM_OTHER, " ".join(order))

    def test_terminate_asks_for_autoremove(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"])
        bodies = [json.loads(c["body"]) for c in fake.calls if c["path"].endswith("/terminate")]
        self.assertEqual(len(bodies), 2)
        self.assertTrue(all(b == {"autoremove": True} for b in bodies))

    def test_an_ns_that_never_instantiated_is_deleted_without_terminate(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"], ns_states={NS1: "NOT_INSTANTIATED", NS2: "NOT_INSTANTIATED"})
        self.assertEqual(code, 0, err)
        self.assertFalse([p for m, p in deletes(fake) if p.endswith("/terminate")])
        self.assertIn(("DELETE", "/osm/nslcm/v1/ns_instances_content/" + NS1), deletes(fake))

    def test_a_stuck_termination_stops_before_the_cluster_and_vim_are_touched(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply", "--wait", "10"], stuck_ns={NS1})
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        self.assertIn(CLUSTER, fake.clusters)
        self.assertIn(VIM, fake.vims)
        self.assertFalse([p for m, p in deletes(fake) if "k8sclusters" in p or "vim_accounts" in p])

    def test_force_removes_a_stuck_ns_and_carries_on(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply", "--wait", "10", "--force"], stuck_ns={NS1})
        self.assertEqual(code, 0, err)
        self.assertIn(("DELETE", "/osm/nslcm/v1/ns_instances_content/" + NS1 + "?FORCE=true"), deletes(fake))
        self.assertEqual((fake.clusters, set(fake.vims)), ({}, {VIM_OTHER}))

    def test_force_is_not_used_unless_asked(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"], lag=1)
        self.assertFalse([p for m, p in deletes(fake) if "FORCE" in p])

    def test_a_refused_cluster_delete_is_an_error_and_keeps_the_vim(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"], refuse={CLUSTER})
        self.assertEqual(code, 1)
        self.assertIn(VIM, fake.vims)
        self.assertFalse([p for m, p in deletes(fake) if "vim_accounts" in p])

    def test_force_retries_a_refused_cluster_delete_with_force(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply", "--force"], refuse={CLUSTER})
        self.assertEqual(code, 0, err)
        self.assertIn(("DELETE", "/osm/admin/v1/k8sclusters/" + CLUSTER + "?FORCE=true"), deletes(fake))

    def test_an_object_that_is_still_there_after_the_wait_is_a_failure(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply", "--wait", "10"], lag=10_000)
        self.assertEqual(code, 1)

    def test_rerunning_after_success_is_a_clean_no_op(self):
        fake = FakeOSM()
        self.assertEqual(self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"], fake)[0], 0)
        count = len(fake.calls)
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"], fake)
        self.assertEqual(code, 0, err)
        self.assertIn("nothing to remove", out)
        self.assertEqual([m for m, p in methods(fake)[count:] if m != "GET"], [])

    def test_no_secret_is_printed(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"])
        self.assertNotIn(SECRET, out + err)
        self.assertNotIn(TOKEN, out + err)


class CatalogueTests(TeardownCLI):
    def descriptors(self):
        import os, shutil, tempfile
        directory = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, directory)
        for name, text in (("free5gc_vnfd.yaml", VNFD_TEXT), ("free5gc_nsd.yaml", NSD_TEXT)):
            with open(os.path.join(directory, name), "w") as stream:
                stream.write(text)
        return directory

    def test_the_catalogue_is_kept_unless_requested(self):
        code, out, err, fake = self.teardown(["teardown", "--cluster-name", "p2-pilot", "--apply"])
        self.assertTrue(fake.nsds and fake.vnfds and fake.repos)

    def test_catalogue_removal_deletes_nsd_then_vnfd_then_repo(self):
        argv = ["teardown", "--cluster-name", "p2-pilot", "--apply", "--descriptor-dir", self.descriptors(), "--repo-name", "free5gc"]
        fake = FakeOSM()
        del fake.ns[NS_OTHER]   # the catalogue is only removable once no NS uses it
        code, out, err, fake = self.teardown(argv, fake)
        self.assertEqual(code, 0, err)
        self.assertEqual((fake.nsds, fake.vnfds, fake.repos), ({}, {}, {}))
        order = [p for m, p in deletes(fake) if m == "DELETE"]
        position = lambda needle: next(i for i, p in enumerate(order) if needle in p)
        self.assertLess(position("ns_descriptors_content/" + NSD), position("vnf_packages_content/" + VNFD))
        self.assertLess(position("vnf_packages_content/" + VNFD), position("k8srepos/" + REPO))

    def test_a_descriptor_still_in_use_is_kept_not_an_error(self):
        argv = ["teardown", "--cluster-name", "p2-pilot", "--apply", "--descriptor-dir", self.descriptors(), "--repo-name", "free5gc"]
        code, out, err, fake = self.teardown(argv, conflicts={NSD})
        self.assertEqual(code, 0, err)
        self.assertIn("kept", out)
        self.assertIn(NSD, fake.nsds)
        # the repository serves the descriptors that stay, so it stays too
        self.assertIn(REPO, fake.repos)
        self.assertFalse([p for m, p in deletes(fake) if "k8srepos" in p])

    def test_dry_run_with_catalogue_still_deletes_nothing(self):
        argv = ["teardown", "--cluster-name", "p2-pilot", "--descriptor-dir", self.descriptors(), "--repo-name", "free5gc"]
        code, out, err, fake = self.teardown(argv)
        self.assertEqual(deletes(fake), [])
        for identifier in (NSD, VNFD, REPO):
            self.assertIn(identifier, out)


class InventoryTests(TeardownCLI):
    def test_inventory_lists_names_ids_and_states_only(self):
        fake = FakeOSM()
        fake.clusters[CLUSTER]["credentials"] = {"users": [{"user": {"token": "LEAK-ME"}}]}
        code, out, err, fake = self.teardown(["inventory"], fake)
        self.assertEqual(code, 0, err)
        for needle in ("p2-pilot", VIM, CLUSTER, NS1, "BROKEN", "keep-me"):
            self.assertIn(needle, out)
        self.assertNotIn("LEAK-ME", out)
        self.assertEqual(deletes(fake), [])


if __name__ == "__main__":
    unittest.main()
