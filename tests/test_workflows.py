from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WorkflowWiringTests(unittest.TestCase):
    def test_p2_monitor_passes_only_the_optional_explicit_ca_path(self):
        path = ROOT / ".github/workflows/deploy.yaml"
        if not path.exists():
            self.skipTest("P2 workflow not in this repository")
        monitor = path.read_text().split("id: ns-monitor", 1)[1].split("      - name:", 1)[0]
        self.assertIn("OSM_CA_FILE: " + chr(36) + "{{ vars.OSM_CA_FILE || '/usr/local/share/osm20/osm201-ca.crt' }}", monitor)

    def test_p1_dispatch_is_after_the_readiness_gate_and_explicitly_guarded(self):
        path = ROOT / ".github/workflows/ondemand.yaml"
        if not path.exists():
            self.skipTest("P1 workflow not in this repository")
        text = path.read_text()
        self.assertIn("id: cluster-ready", text)
        self.assertIn("scripts.odim_ci", text)
        self.assertLess(text.index("context p1"), text.index("Terraform Init"))
        self.assertLess(text.index("id: cluster-ready"), text.index("name: Dispatch Free5GC after readiness"))
        self.assertIn("steps.cluster-ready.outputs.ready", text)
        self.assertIn("ODIM_DISPATCH_FREE5GC", text)
        self.assertNotIn(chr(36) + "{{ inputs.terraform_variables }}", text)


    def test_p2_checks_cluster_before_osm_and_accepts_both_event_types(self):
        path = ROOT / ".github/workflows/deploy.yaml"
        if not path.exists():
            self.skipTest("P2 workflow not in this repository")
        text = path.read_text()
        self.assertIn("id: cluster-ready", text)
        self.assertIn("repository_dispatch:", text)
        self.assertLess(text.index("context p2"), text.index("Configure SSH"))
        self.assertLess(text.index("id: cluster-ready"), text.index("Retrieve OSM token"))
        self.assertNotIn(chr(36) + "{{ inputs.cluster_ip }}", text)
        self.assertNotIn(chr(36) + "{{ inputs.config_base64 }}", text)
        self.assertIn("metrics/cluster-readiness.json", text)



    def test_guard_checks_workflow_only_runs_offline_tests(self):
        path = ROOT / ".github/workflows/guard-tests.yaml"
        self.assertTrue(path.exists(), "offline CI test workflow missing")
        text = path.read_text()
        self.assertIn("unittest discover", text)
        for forbidden in ["terraform apply", "terraform destroy", "workflow run", "odim_ci dispatch"]:
            self.assertNotIn(forbidden, text)



    def test_workflows_do_not_use_the_unsupported_checkout_v3(self):
        for path in (ROOT / ".github/workflows").glob("*.yaml"):
            self.assertNotIn("actions/checkout@v3", path.read_text(), path.name)



    def test_p2_monitor_is_structured_and_uses_the_retrieved_token(self):
        p2 = ROOT / ".github/workflows/deploy.yaml"
        if not p2.exists():
            self.skipTest("P2 workflow not in this repository")
        text = p2.read_text()
        self.assertIn("scripts.odim_ns", text, "structured NS monitor not wired")
        self.assertIn("metrics/ns-readiness.json", text)
        self.assertNotIn("STATUS_WORD", text)
        self.assertIn("python3 -m scripts.odim_osm login", text)
        for block in ["Onboard Helm repository and descriptors", "Create dummy vim", "Register cluster", "Deploy free5gc", "Monitor NS readiness"]:
            part = text.split("name: " + block, 1)[1].split("      - name:", 1)[0]
            self.assertIn("OSM_TOKEN: ${{ env.OSM_TOKEN }}", part, "OSM requests must use the newly retrieved token: " + block)


    def test_p2_job_budget_covers_configured_deadlines_and_finalization(self):
        import inspect
        import re
        from scripts import odim_context, odim_ns
        path = ROOT / ".github/workflows/deploy.yaml"
        if not path.exists():
            self.skipTest("P2 workflow not in this repository")
        text = path.read_text()
        job_seconds = int(re.search(r"timeout-minutes: ([0-9]+)", text).group(1)) * 60
        gate_maximum = inspect.signature(odim_context.integer).parameters["high"].default
        ns_timeout = inspect.signature(odim_ns.monitor).parameters["timeout"].default
        sleeps = sum(int(value) for value in re.findall(r"\bsleep ([0-9]+)", text))
        self.assertGreaterEqual(job_seconds, gate_maximum + ns_timeout + sleeps + 600, "job budget must include setup and evidence publication")


    def test_p1_optout_is_recorded_without_a_dispatch_secret(self):
        path = ROOT / ".github/workflows/ondemand.yaml"
        if not path.exists():
            self.skipTest("P1 workflow not in this repository")
        text = path.read_text()
        name = "name: Record disabled Free5GC handoff"
        self.assertIn(name, text, "disabled handoff needs an explicit report")
        step = text.split(name, 1)[1].split("      - name:", 1)[0]
        self.assertIn("ODIM_DISPATCH_FREE5GC", step)
        self.assertIn("dispatch --readiness-report", step)
        self.assertNotIn("ODIM_DISPATCH_TOKEN", step)
        self.assertNotIn("secrets.", step)


    def test_p2_summary_uses_environment_expansion_not_actions_interpolation(self):
        path = ROOT / ".github/workflows/deploy.yaml"
        if not path.exists():
            self.skipTest("P2 workflow not in this repository")
        summary = path.read_text().split("name: Performance Summary", 1)[1]
        self.assertNotIn(chr(36) + "{{ env.ODIM_CLUSTER_IP }}", summary)
        self.assertNotIn(chr(36) + "{{ env.ODIM_CLUSTER_NAME }}", summary)
        self.assertIn(chr(36) + "{ODIM_CLUSTER_IP}", summary)


    def test_p2_yaml_env_mapping_expands_cluster_metadata(self):
        path = ROOT / ".github/workflows/deploy.yaml"
        if not path.exists():
            self.skipTest("P2 workflow not in this repository")
        text = path.read_text()
        for name, source in (("CLUSTER_HOST", "ODIM_CLUSTER_IP"), ("VIM_NAME", "ODIM_CLUSTER_NAME"), ("CLUSTER_NAME", "ODIM_CLUSTER_NAME")):
            self.assertIn(name + ": " + chr(36) + "{{ env." + source + " }}", text, "YAML env values must use Actions interpolation, not shell syntax")

class NBIAccessTests(unittest.TestCase):
    """The OSM NBI path must verify the certificate, keep secrets off command lines and pin the SSH host keys."""

    def workflow(self):
        path = ROOT / ".github/workflows/deploy.yaml"
        if not path.exists():
            self.skipTest("P2 workflow not in this repository")
        return path.read_text()

    def test_workflow_is_valid_yaml_with_the_expected_jobs(self):
        import yaml
        data = yaml.safe_load(self.workflow())
        self.assertIn("ondemand-test", data["jobs"])
        names = [step.get("name", "") for step in data["jobs"]["ondemand-test"]["steps"]]
        for expected in ["Configure SSH", "Retrieve OSM token", "Onboard Helm repository and descriptors", "Create dummy vim", "Register cluster", "Deploy free5gc"]:
            self.assertIn(expected, names)
        self.assertLess(names.index("Retrieve OSM token"), names.index("Onboard Helm repository and descriptors"))
        self.assertLess(names.index("Onboard Helm repository and descriptors"), names.index("Deploy free5gc"))

    def test_certificate_verification_is_never_disabled(self):
        text = self.workflow()
        for forbidden in ["curl -k", "--insecure", "StrictHostKeyChecking no", "StrictHostKeyChecking=no", "UserKnownHostsFile=/dev/null"]:
            self.assertNotIn(forbidden, text)
        self.assertIn("StrictHostKeyChecking yes", text)

    def test_host_keys_are_required_and_the_cluster_hop_may_use_a_second_jump(self):
        text = self.workflow()
        self.assertIn("vars.ODIM_KNOWN_HOSTS || secrets.ODIM_KNOWN_HOSTS", text)
        self.assertLess(text.index('if [ -z "$KNOWN_HOSTS" ]'), text.index("printf \"%s\\n\" \"$SSH_KEY\""))
        self.assertIn("ODIM_SSH_VIA=$CLUSTER_VIA", text)
        self.assertIn("ProxyJump $CLUSTER_VIA", text)

    def test_no_secret_or_payload_reaches_a_command_line_or_a_temporary_file(self):
        text = self.workflow()
        for forbidden in ["${OSM_PASSWORD}", "$OSM_PASSWORD", "Bearer", "/tmp/k8s_payload", "/tmp/ns_deploy", "scp ", "--data-binary", "-d '{"]:
            self.assertNotIn(forbidden, text)
        login = text.split("name: Retrieve OSM token", 1)[1].split("      - name:", 1)[0]
        self.assertIn("python3 -m scripts.odim_osm login", login)
        for block in ["Onboard Helm repository", "Create dummy vim", "Register cluster", "Deploy free5gc"]:
            part = text.split("name: " + block, 1)[1].split("      - name:", 1)[0]
            self.assertNotIn("OSM_PASSWORD", part, block)
            self.assertIn("OSM_CA_FILE: ${{ vars.OSM_CA_FILE || '/usr/local/share/osm20/osm201-ca.crt' }}", part, block)

    def test_every_nbi_call_targets_the_published_nbi_host(self):
        # OSM 20 routes by host name: only nbi.<address>.nip.io reaches the NBI, the bare name reaches the default 404 backend.
        import re
        values = re.findall(r"OSM_HOSTNAME: (\S+)", self.workflow())
        self.assertGreaterEqual(len(values), 6)
        for value in values:
            self.assertRegex(value, r"^nbi\.[0-9.]+\.nip\.io$")

    def test_the_nsd_is_resolved_from_the_onboarded_descriptor_not_hard_coded(self):
        text = self.workflow()
        self.assertNotRegex(text, r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        self.assertIn("NSD_ID: ${{ env.NSD_ID }}", text)


class GuardWorkflowTests(unittest.TestCase):
    """The offline suite gates every change to the live branch, so it has to start for it."""

    def workflow(self):
        import yaml
        return yaml.safe_load((ROOT / ".github/workflows/guard-tests.yaml").read_text())

    def test_it_runs_for_pull_requests_and_pushes_to_main_and_on_demand(self):
        data = self.workflow()
        triggers = data.get("on", data.get(True))  # YAML 1.1 reads the bare key on as True
        self.assertEqual(set(triggers), {"pull_request", "push", "workflow_dispatch"})
        # no path filter: the suite also covers the descriptors, the docs and the packages
        self.assertEqual(triggers["pull_request"], {"branches": ["main"]})
        self.assertEqual(triggers["push"], {"branches": ["main"]})

    def test_the_steps_are_named_and_the_shell_is_explicit(self):
        data = self.workflow()
        self.assertEqual(data["defaults"], {"run": {"shell": "bash"}})
        steps = data["jobs"]["unit-tests"]["steps"]
        self.assertEqual([step.get("name") for step in steps], ["Check out the repository", "Run the offline tests"])
        self.assertIn("unittest discover", steps[1]["run"])


if __name__ == "__main__":
    unittest.main()
