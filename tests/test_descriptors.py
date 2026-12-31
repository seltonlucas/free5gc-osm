"""Consistency checks over every OSM descriptor pair in the repository.

A pair is a directory under free5gc/ or auxiliary/ that holds one *_vnfd.yaml and one *_nsd.yaml, the layout that
scripts.odim_osm reads when it onboards a directory. The pairs are discovered from the tree and never listed here, so a
new directory is checked as soon as it exists.
"""
import difflib
import functools
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROOTS = ("free5gc", "auxiliary")
# The Helm repository the workflows register in OSM (--repo-name free5gc): every chart is referenced as free5gc/<chart>.
HELM_REPOSITORY = "free5gc"
# deploy.yaml and teardown.yaml onboard and remove this directory by path, and OSM already holds its two ids.
CATALOGUE_DIRECTORY = "free5gc/free5gc"
CATALOGUE_IDS = ("free5gc_knf", "free5gc_ns")
VNFD_FIELDS = ("id", "product-name", "provider", "version", "description", "mgmt-cp", "df", "ext-cpd", "k8s-cluster", "kdu")
NSD_FIELDS = ("id", "name", "designer", "version", "description", "df", "virtual-link-desc", "vnfd-id")


def read_yaml(path):
    try:
        with open(path, encoding="utf-8") as stream:
            return yaml.safe_load(stream)
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise AssertionError(f"{path.relative_to(ROOT).as_posix()} cannot be read as YAML: {error}") from None


def mapping(value):
    return value if isinstance(value, dict) else {}


def sequence(value):
    return value if isinstance(value, list) else []


def blank(value):
    """True for None, an empty or whitespace-only string, and an empty list or mapping."""
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return not value
    return value is None


def chart_name(reference):
    """The chart of a '<repository>/<chart>' helm-chart reference."""
    return str(reference).rpartition("/")[2]


def indexed_charts():
    """The chart names packages/index.yaml lists."""
    return set(mapping(mapping(read_yaml(ROOT / "packages" / "index.yaml")).get("entries")))


def descriptor_directories():
    """Every directory under free5gc/ and auxiliary/ that holds a *_vnfd.yaml or a *_nsd.yaml."""
    found = []
    for top in ROOTS:
        base = ROOT / top
        if base.is_dir():
            found += [d for d in sorted(base.iterdir()) if d.is_dir() and (any(d.glob("*_vnfd.yaml")) or any(d.glob("*_nsd.yaml")))]
    return found


class Pair:
    """The parsed descriptors of one directory."""

    def __init__(self, directory):
        self.name = directory.relative_to(ROOT).as_posix()
        self.function = directory.name
        self.vnfd = mapping(mapping(read_yaml(next(directory.glob("*_vnfd.yaml")))).get("vnfd"))
        nsds = sequence(mapping(mapping(read_yaml(next(directory.glob("*_nsd.yaml")))).get("nsd")).get("nsd"))
        self.nsd = mapping(nsds[0]) if nsds else {}
        self.kdus = [mapping(kdu) for kdu in sequence(self.vnfd.get("kdu"))]
        self.profiles = [mapping(profile) for df in sequence(self.nsd.get("df")) for profile in sequence(mapping(df).get("vnf-profile"))]
        params = directory / "params.yaml"
        self.params = mapping(read_yaml(params)) if params.is_file() else None


@functools.lru_cache(maxsize=None)
def pairs():
    """The well-formed pairs; the layout test reports any directory that is not."""
    return tuple(Pair(d) for d in descriptor_directories() if len(list(d.glob("*_vnfd.yaml"))) == 1 and len(list(d.glob("*_nsd.yaml"))) == 1)


def shared(values):
    """{value: [pair names]} for the values that more than one pair has."""
    seen = {}
    for pair, value in values:
        seen.setdefault(value, []).append(pair.name)
    return {value: names for value, names in seen.items() if len(names) > 1}


class DescriptorPairTests(unittest.TestCase):
    def report(self, problems):
        if problems:
            self.fail("\n" + "\n".join(problems))

    def test_every_descriptor_directory_holds_exactly_one_vnfd_and_one_nsd(self):
        problems = []
        for directory in descriptor_directories():
            vnfds, nsds = list(directory.glob("*_vnfd.yaml")), list(directory.glob("*_nsd.yaml"))
            if len(vnfds) != 1 or len(nsds) != 1:
                problems.append(f"{directory.relative_to(ROOT).as_posix()}: {len(vnfds)} *_vnfd.yaml and {len(nsds)} *_nsd.yaml, expected one of each")
        self.report(problems)
        self.assertTrue(pairs(), "no descriptor pair found under " + " or ".join(ROOTS))

    def test_the_pair_the_workflows_use_keeps_the_ids_osm_already_holds(self):
        by_directory = {pair.name: pair for pair in pairs()}
        self.assertIn(CATALOGUE_DIRECTORY, by_directory)
        pair = by_directory[CATALOGUE_DIRECTORY]
        self.assertEqual((pair.vnfd.get("id"), pair.nsd.get("id")), CATALOGUE_IDS)

    def test_vnfd_ids_are_unique_across_the_pairs(self):
        ids = [(pair, pair.vnfd.get("id")) for pair in pairs() if not blank(pair.vnfd.get("id"))]
        self.report([f"VNFD id {value!r} is used by {', '.join(names)}" for value, names in shared(ids).items()])

    def test_nsd_ids_are_unique_across_the_pairs(self):
        ids = [(pair, pair.nsd.get("id")) for pair in pairs() if not blank(pair.nsd.get("id"))]
        self.report([f"NSD id {value!r} is used by {', '.join(names)}" for value, names in shared(ids).items()])

    def test_each_nsd_references_the_vnfd_of_its_own_pair(self):
        problems = []
        for pair in pairs():
            own, listed = pair.vnfd.get("id"), pair.nsd.get("vnfd-id")
            if listed != [own]:
                problems.append(f"{pair.name}: the NSD lists vnfd-id {listed!r} but the VNFD of the pair is {own!r}")
            for profile in pair.profiles:
                if profile.get("vnfd-id") != own:
                    problems.append(f"{pair.name}: vnf-profile {profile.get('id')!r} uses vnfd-id {profile.get('vnfd-id')!r} but the VNFD of the pair is {own!r}")
        self.report(problems)

    def test_every_helm_chart_reference_resolves_in_the_package_index(self):
        indexed = indexed_charts()
        self.assertTrue(indexed, "packages/index.yaml lists no chart")
        problems = []
        for pair in pairs():
            for kdu in pair.kdus:
                reference = kdu.get("helm-chart")
                if blank(reference):
                    continue  # reported by the fixed-fields test
                repository, _, chart = str(reference).rpartition("/")
                if repository != HELM_REPOSITORY:
                    problems.append(f"{pair.name}: helm-chart {reference!r} is not in the {HELM_REPOSITORY!r} repository the workflows register")
                if chart not in indexed:
                    close = ", ".join([name for name in sorted(indexed) if chart and chart in name] or difflib.get_close_matches(chart, sorted(indexed), n=3)) or "none"
                    problems.append(f"{pair.name}: helm-chart {reference!r} names chart {chart!r}, which packages/index.yaml does not list (closest: {close})")
        self.report(problems)

    def test_kdu_names_follow_one_rule(self):
        """The KDU is named exactly like its chart.

        The rule comes from the majority. When it was written down, 11 of the 15 pairs named the KDU after the chart
        (free5gc-udm for free5gc/free5gc-udm, free5gc for free5gc/free5gc) and the other four (amf, smf, upf, ueransim)
        used an underscore form such as free5gc_amf. So the KDU name is the helm-chart reference without its
        '<repository>/' prefix, and the kdu_name of every params.yaml is that same name.
        """
        problems = []
        for pair in pairs():
            for kdu in pair.kdus:
                reference = kdu.get("helm-chart")
                if not blank(reference) and kdu.get("name") != chart_name(reference):
                    problems.append(f"{pair.name}: KDU {kdu.get('name')!r} should be {chart_name(reference)!r}, the chart of helm-chart {reference!r}")
        self.report(problems)

    def test_each_pair_is_named_after_its_own_directory(self):
        """Ids, names, KDUs and charts carry the name of the directory, so a copied pair cannot pass as a new function."""
        problems = []
        for pair in pairs():
            named = [("VNFD id", pair.vnfd.get("id")), ("VNFD product-name", pair.vnfd.get("product-name")), ("NSD id", pair.nsd.get("id")), ("NSD name", pair.nsd.get("name"))]
            for kdu in pair.kdus:
                named += [("KDU name", kdu.get("name")), ("chart", chart_name(kdu.get("helm-chart")))]
            for label, value in named:
                if pair.function not in re.split(r"[_-]", str(value).lower()):
                    problems.append(f"{pair.name}: {label} {value!r} does not name {pair.function!r}")
        self.report(problems)

    def test_no_chart_is_deployed_by_two_pairs(self):
        charts = [(pair, kdu.get("helm-chart")) for pair in pairs() for kdu in pair.kdus if not blank(kdu.get("helm-chart"))]
        self.report([f"helm-chart {value!r} is deployed by {', '.join(names)}" for value, names in shared(charts).items()])

    def test_fixed_fields_are_not_empty(self):
        problems = []
        for pair in pairs():
            problems += [f"{pair.name}: VNFD field {field!r} is missing or empty" for field in VNFD_FIELDS if blank(pair.vnfd.get(field))]
            problems += [f"{pair.name}: NSD field {field!r} is missing or empty" for field in NSD_FIELDS if blank(pair.nsd.get(field))]
            for kdu in pair.kdus:
                problems += [f"{pair.name}: a KDU has no {field!r}" for field in ("name", "helm-chart") if blank(kdu.get(field))]
            if not pair.profiles:
                problems.append(f"{pair.name}: the NSD has no vnf-profile")
            for profile in pair.profiles:
                problems += [f"{pair.name}: a vnf-profile has no {field!r}" for field in ("id", "vnfd-id") if blank(profile.get(field))]
        self.report(problems)

    def test_params_files_address_the_kdus_and_vnf_profiles_of_their_pair(self):
        problems = []
        for pair in pairs():
            if pair.params is None:
                continue
            profiles = {profile.get("id") for profile in pair.profiles}
            kdus = {kdu.get("name") for kdu in pair.kdus}
            networks = {mapping(vld).get("id") for vld in sequence(pair.nsd.get("virtual-link-desc"))}
            for vld in sequence(pair.params.get("vld")):
                if mapping(vld).get("name") not in networks:
                    problems.append(f"{pair.name}/params.yaml: vld {mapping(vld).get('name')!r} is not a virtual-link-desc of the NSD ({sorted(map(str, networks))})")
            for vnf in map(mapping, sequence(pair.params.get("additionalParamsForVnf"))):
                if vnf.get("member-vnf-index") not in profiles:
                    problems.append(f"{pair.name}/params.yaml: member-vnf-index {vnf.get('member-vnf-index')!r} is not a vnf-profile of the NSD ({sorted(map(str, profiles))})")
                for kdu in map(mapping, sequence(vnf.get("additionalParamsForKdu"))):
                    if kdu.get("kdu_name") not in kdus:
                        problems.append(f"{pair.name}/params.yaml: kdu_name {kdu.get('kdu_name')!r} is not a KDU of the VNFD ({sorted(map(str, kdus))})")
        self.report(problems)


class DeployedCoreTests(unittest.TestCase):
    def test_the_upf_of_the_deployed_core_forwards_ipv4(self):
        """Calico leaves IPv4 forwarding off in pods and /proc/sys is read-only in an unprivileged container: without
        both settings the UPF drops every UE packet between upfgtp and n6, although registration and sessions work."""
        params = read_yaml(ROOT / CATALOGUE_DIRECTORY / "params.yaml")
        kdu = params["additionalParamsForVnf"][0]["additionalParamsForKdu"][0]
        upf = kdu["additionalParams"]["free5gc-upf"]["upf"]
        self.assertIs(upf["securityContext"]["privileged"], True)
        commands = upf["configmap"]["wrapperAdditionalCommands"]
        # The chart appends this value to the end of the line before it (toYaml | indent 2), a comment: only a block
        # scalar puts the command on a line of its own.
        self.assertIn("\n", commands)
        self.assertIn("echo 1 > /proc/sys/net/ipv4/ip_forward", commands.splitlines())

    def test_the_core_database_outlives_its_pod_and_goes_with_the_release(self):
        """Data kept in the pod is lost when Kubernetes evicts it: the NRF then lists no function although every pod runs.
        The claim of a StatefulSet stays after the release: a core deployed again on the same VM reads the NRF records of
        the removed core and sends the AMF to an AUSF that no longer exists. Only a Deployment's claim is in the release."""
        values = self.database_values()
        self.assertIs(values["persistence"]["enabled"], True)
        self.assertIs(values["useStatefulSet"], False)
        # Two MongoDB processes cannot share a data directory: the old pod has to stop before the new one starts.
        self.assertEqual(values["updateStrategy"], {"type": "Recreate"})

    def test_the_core_database_logs_to_standard_output(self):
        """The chart hides the image's link to standard output, so the health probes write about 77 MB a day to a file that
        counts towards the pod's storage limit (1 GiB). Kubernetes rotates standard output and evicts a pod that is full."""
        self.assertIn("--logpath=/dev/stdout", self.database_values().get("extraFlags", []))

    def test_a_function_restarts_without_asking_the_registry(self):
        """The chart pulls every image again at each start of a container: a crashed function then waits for the registry,
        and stays down while the registry cannot be reached."""
        values = self.core_values()
        for flag, deployed in values.items():
            if flag.startswith("deploy") and deployed:
                name = flag[len("deploy"):].lower()
                chart = values["mongodb"] if name == "mongodb" else values["free5gc-" + name][name]
                with self.subTest(function=name):
                    self.assertEqual(self.container(chart)["imagePullPolicy"], "IfNotPresent")

    def test_the_nrf_keeps_its_registry_when_its_pod_is_replaced(self):
        """At a normal stop the NRF deletes its registry, and the functions register only once, when they start. SIGQUIT ends
        it before that. SIGKILL would not: a process cannot kill the first process of its own container."""
        hook = self.container(self.core_values()["free5gc-nrf"]["nrf"])["lifecycle"]["preStop"]
        self.assertEqual(hook, {"exec": {"command": ["kill", "-QUIT", "1"]}})

    def test_the_upf_starts_again_after_a_crash(self):
        """A UPF that is killed leaves its device in the network namespace of the pod, where the next one cannot create it."""
        commands = self.core_values()["free5gc-upf"]["upf"]["configmap"]["wrapperAdditionalCommands"]
        self.assertIn("ip link delete upfgtp 2> /dev/null || true", commands.splitlines())

    def test_the_smf_notices_that_the_upf_restarted(self):
        """Without a heartbeat the SMF sets up its association once and then sends sessions to a UPF that does not know it.
        The chart has no value for it, but prints this text right after its pfcp block, so that the lines with two more
        spaces belong to that block."""
        smf = yaml.safe_load("pfcp:\n  nodeID: 192.0.2.1\n" + self.core_values()["free5gc-smf"]["smf"]["configuration"]["configuration"])
        self.assertEqual(smf["pfcp"], {"nodeID": "192.0.2.1", "heartbeatInterval": "1s", "assocFailRetryInterval": "1s", "assocFailAlertInterval": "10s"})
        self.assertEqual(smf["smfName"], "SMF")

    def test_the_chf_reaches_every_port_of_the_billing_server(self):
        """The CHF sends its records to the WebUI by FTP, which opens a second connection to one of the ports 2123 to 2130.
        The service of the chart publishes only 2122. A headless service leads to the pod itself, with all its ports."""
        service = yaml.safe_load("type: " + self.core_values()["global"]["webui"]["service"]["type"].replace("\n  ", "\n"))
        self.assertEqual(service, {"type": "ClusterIP", "clusterIP": "None"})

    @staticmethod
    def container(chart):
        """What the chart prints from its pull policy on. Its templates put this text in the container, indented by 8 spaces."""
        return yaml.safe_load("imagePullPolicy: " + chart["image"]["pullPolicy"].replace("\n        ", "\n"))

    def database_values(self):
        return self.core_values()["mongodb"]

    @staticmethod
    def core_values():
        params = read_yaml(ROOT / CATALOGUE_DIRECTORY / "params.yaml")
        return params["additionalParamsForVnf"][0]["additionalParamsForKdu"][0]["additionalParams"]


if __name__ == "__main__":
    unittest.main()
