import inspect
import re
import unittest

from tests.workflow_support import WORKFLOWS, all_text, env_of, find_index, find_step, job_steps, load, triggers

JOB = "deploy"
CA_FILE = "${{ vars.OSM_CA_FILE || '/usr/local/share/osm20/osm201-ca.crt' }}"
OSM_TOKEN = "${{ env.OSM_TOKEN }}"


def deploy():
    return load("deploy.yaml")


def deploy_steps():
    return job_steps(deploy(), JOB)


class WorkflowWiringTests(unittest.TestCase):
    def test_p2_monitor_passes_only_the_optional_explicit_ca_path(self):
        monitor = find_step(deploy_steps(), id="ns-monitor")
        self.assertEqual(env_of(monitor)["OSM_CA_FILE"], CA_FILE)

    def test_p2_checks_cluster_before_osm_and_accepts_both_event_types(self):
        workflow = deploy()
        steps = job_steps(workflow, JOB)
        self.assertIn("repository_dispatch", triggers(workflow))
        self.assertLess(find_index(steps, running="context p2"), find_index(steps, name="Configure SSH"))
        self.assertLess(find_index(steps, id="cluster-ready"), find_index(steps, name="Get an OSM token"))
        text = all_text(workflow)
        self.assertNotIn("${{ inputs.cluster_ip }}", text)
        self.assertNotIn("${{ inputs.config_base64 }}", text)
        self.assertIn("metrics/cluster-readiness.json", find_step(steps, id="cluster-ready")["run"])

    def test_guard_checks_workflow_only_runs_offline_tests(self):
        workflow = load("guard-tests.yaml")
        scripts = [step.get("run", "") for step in job_steps(workflow, "unit-tests")]
        self.assertTrue(any("unittest discover" in script for script in scripts))
        for forbidden in ["terraform apply", "terraform destroy", "workflow run", "odim_ci dispatch"]:
            self.assertNotIn(forbidden, all_text(workflow))

    def test_workflows_do_not_use_the_unsupported_checkout_v3(self):
        for path in WORKFLOWS.glob("*.yaml"):
            self.assertNotIn("actions/checkout@v3", all_text(load(path.name)), path.name)

    def test_p2_monitor_is_structured_and_uses_the_retrieved_token(self):
        workflow = deploy()
        steps = job_steps(workflow, JOB)
        monitor = find_step(steps, id="ns-monitor")
        self.assertIn("scripts.odim_ns", monitor["run"], "structured NS monitor not wired")
        self.assertIn("metrics/ns-readiness.json", monitor["run"])
        self.assertNotIn("STATUS_WORD", all_text(workflow))
        self.assertIn("python3 -m scripts.odim_osm login", find_step(steps, name="Get an OSM token")["run"])
        osm_steps = {name: find_step(steps, name=name) for name in ["Onboard the Helm repository and descriptors", "Register the VIM", "Register the cluster", "Create the network service"]}
        osm_steps["Monitor NS readiness"] = monitor
        for name, step in osm_steps.items():
            self.assertEqual(env_of(step).get("OSM_TOKEN"), OSM_TOKEN, "OSM requests must use the newly retrieved token: " + name)

    def test_p2_job_budget_covers_configured_deadlines_and_finalization(self):
        from scripts import odim_context, odim_ns
        workflow = deploy()
        job_seconds = workflow["jobs"][JOB]["timeout-minutes"] * 60
        gate_maximum = inspect.signature(odim_context.integer).parameters["high"].default
        ns_timeout = inspect.signature(odim_ns.monitor).parameters["timeout"].default
        sleeps = sum(int(value) for step in job_steps(workflow, JOB) for value in re.findall(r"\bsleep ([0-9]+)", step.get("run", "")))
        self.assertGreaterEqual(job_seconds, gate_maximum + ns_timeout + sleeps + 600, "job budget must include setup and evidence publication")

    def test_the_pod_listing_also_runs_after_a_failed_monitor_and_never_fails_the_job(self):
        steps = deploy_steps()
        pods = find_step(steps, name="List deployment pods")
        self.assertEqual(pods["if"], "${{ !cancelled() }}")
        self.assertIs(pods["continue-on-error"], True)
        self.assertEqual(pods["timeout-minutes"], 5)
        self.assertGreater(find_index(steps, name="List deployment pods"), find_index(steps, id="ns-monitor"))
        # the listing goes to the log only: the evidence artifact keeps exactly the metrics files
        self.assertNotIn("metrics/", pods["run"])

    def test_run_scripts_read_values_from_the_environment_never_from_expressions(self):
        for step in deploy_steps():
            self.assertNotIn("${{", step.get("run", ""), step.get("name"))

    def test_the_durations_come_from_the_actions_api_not_from_timers_in_the_steps(self):
        for step in deploy_steps():
            self.assertNotIn("date +%s", step.get("run", ""), step.get("name"))
            self.assertNotIn("_duration", step.get("run", ""), step.get("name"))

    def test_a_step_has_an_id_only_when_something_reads_it(self):
        workflow = deploy()
        text = all_text(workflow)
        for step in job_steps(workflow, JOB):
            if step.get("id") not in (None, "cluster-ready", "ns-monitor"):
                self.assertTrue(("steps." + step["id"] + ".") in text, "nothing reads the step id " + step["id"])

    def test_p2_yaml_env_mapping_expands_cluster_metadata(self):
        steps = deploy_steps()
        for step_name, name, source in (("Configure SSH", "CLUSTER_HOST", "ODIM_CLUSTER_IP"), ("Register the VIM", "VIM_NAME", "ODIM_CLUSTER_NAME"), ("Register the cluster", "CLUSTER_NAME", "ODIM_CLUSTER_NAME")):
            self.assertEqual(env_of(find_step(steps, name=step_name)).get(name), "${{ env." + source + " }}", "YAML env values must use Actions interpolation, not shell syntax")


class NBIAccessTests(unittest.TestCase):
    """The OSM NBI path must verify the certificate, keep secrets off command lines and pin the SSH host keys."""

    def test_workflow_is_valid_yaml_with_the_expected_jobs(self):
        data = deploy()
        self.assertIn(JOB, data["jobs"])
        names = [step.get("name", "") for step in data["jobs"][JOB]["steps"]]
        for expected in ["Configure SSH", "Get an OSM token", "Onboard the Helm repository and descriptors", "Register the VIM", "Register the cluster", "Create the network service"]:
            self.assertIn(expected, names)
        self.assertLess(names.index("Get an OSM token"), names.index("Onboard the Helm repository and descriptors"))
        self.assertLess(names.index("Onboard the Helm repository and descriptors"), names.index("Create the network service"))

    def test_certificate_verification_is_never_disabled(self):
        text = all_text(deploy())
        for forbidden in ["curl -k", "--insecure", "StrictHostKeyChecking no", "StrictHostKeyChecking=no", "UserKnownHostsFile=/dev/null"]:
            self.assertNotIn(forbidden, text)
        self.assertIn("StrictHostKeyChecking yes", find_step(deploy_steps(), name="Configure SSH")["run"])

    def test_host_keys_are_required_and_the_cluster_hop_may_use_a_second_jump(self):
        configure = find_step(deploy_steps(), name="Configure SSH")
        self.assertEqual(env_of(configure)["KNOWN_HOSTS"], "${{ vars.ODIM_KNOWN_HOSTS || secrets.ODIM_KNOWN_HOSTS }}")
        script = configure["run"]
        self.assertLess(script.index('if [ -z "$KNOWN_HOSTS" ]'), script.index("printf \"%s\\n\" \"$SSH_KEY\""))
        self.assertIn("ODIM_SSH_VIA=$CLUSTER_VIA", script)
        self.assertIn("ProxyJump $CLUSTER_VIA", script)

    def test_no_secret_or_payload_reaches_a_command_line_or_a_temporary_file(self):
        steps = deploy_steps()
        text = all_text(deploy())
        for forbidden in ["${OSM_PASSWORD}", "$OSM_PASSWORD", "Bearer", "/tmp/k8s_payload", "/tmp/ns_deploy", "scp ", "--data-binary", "-d '{"]:
            self.assertNotIn(forbidden, text)
        self.assertIn("python3 -m scripts.odim_osm login", find_step(steps, name="Get an OSM token")["run"])
        for name in ["Onboard the Helm repository and descriptors", "Register the VIM", "Register the cluster", "Create the network service"]:
            step = find_step(steps, name=name)
            self.assertNotIn("OSM_PASSWORD", step.get("run", ""), name)
            self.assertNotIn("OSM_PASSWORD", env_of(step), name)
            self.assertEqual(env_of(step).get("OSM_CA_FILE"), CA_FILE, name)

    def test_every_nbi_call_targets_the_published_nbi_host(self):
        # OSM 20 routes by host name: only nbi.<address>.nip.io reaches the NBI, the bare name reaches the default 404 backend.
        values = [env_of(step)["OSM_HOSTNAME"] for step in deploy_steps() if "OSM_HOSTNAME" in env_of(step)]
        self.assertGreaterEqual(len(values), 6)
        for value in values:
            self.assertRegex(value, r"^nbi\.[0-9.]+\.nip\.io$")

    def test_the_nsd_is_resolved_from_the_onboarded_descriptor_not_hard_coded(self):
        self.assertNotRegex(all_text(deploy()), r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        self.assertEqual(env_of(find_step(deploy_steps(), name="Create the network service")).get("NSD_ID"), "${{ env.NSD_ID }}")


class ContractTests(unittest.TestCase):
    """What the dispatching repository and the operators rely on. Renaming any of it breaks them without an error here."""

    def test_the_workflow_names_and_the_display_title_are_unchanged(self):
        self.assertEqual(deploy()["name"], "Deploy functions")
        self.assertEqual(load("teardown.yaml")["name"], "OSM teardown")
        # the dispatcher finds the run it started by this display title
        self.assertEqual(deploy()["run-name"], "ODIM-${{ inputs.experiment_id || github.event.client_payload.experiment_id || format('odim-{0}', github.run_id) }}")

    def test_the_deploy_events_and_inputs_are_unchanged(self):
        events = triggers(deploy())
        self.assertEqual(events["repository_dispatch"], {"types": ["ondemand"]})
        shape = {name: (spec.get("type"), spec.get("required"), spec.get("default")) for name, spec in events["workflow_dispatch"]["inputs"].items()}
        self.assertEqual(shape, {
            "cluster_ip": ("string", True, None),
            "cluster_name": ("string", True, None),
            "config_base64": ("string", True, None),
            "experiment_id": ("string", False, None),
            "minimum_ready_nodes": ("number", False, 1),
            "readiness_timeout_s": ("number", False, 900),
            "cluster_user": ("string", False, "packer"),
            "upstream_run_id": ("string", False, None),
            "upstream_run_attempt": ("string", False, None),
        })

    def test_the_permissions_stay_read_only(self):
        self.assertEqual(deploy()["permissions"], {"contents": "read"})
        self.assertEqual(load("teardown.yaml")["permissions"], {"contents": "read"})

    def test_the_step_ids_that_others_rely_on_exist(self):
        steps = deploy_steps()
        find_step(steps, id="cluster-ready")
        find_step(steps, id="ns-monitor")

    def test_the_readiness_evidence_keeps_its_artifact_name_and_files(self):
        uploads = [step for step in deploy_steps() if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
        evidence = [step for step in uploads if step["with"]["name"].startswith("readiness-")]
        self.assertEqual(len(uploads), 1, "the readiness evidence is the only artifact")
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["with"]["name"], "readiness-${{ github.run_id }}-${{ github.run_attempt }}")
        self.assertEqual(evidence[0]["with"]["path"], "metrics/*.json")
        self.assertEqual(evidence[0]["if"], "always()")

    def test_the_secret_and_variable_names_are_unchanged(self):
        shared = {"PROXY_USERNAME", "SSH_PROXY_KEY", "PROXY_HOST", "PROXY_PORT", "USERNAME", "HOST", "KEY", "ODIM_KNOWN_HOSTS", "OSM_USER", "OSM_PASSWORD", "OSM_PROJECT"}
        expected = {"deploy.yaml": shared | {"QEMU_USERNAME", "QEMU_HOST", "QEMU_SSH_KEY", "CLUSTER_SSH_KEY", "CLUSTER_PASSWORD"}, "teardown.yaml": shared}
        for filename, secrets in expected.items():
            text = all_text(load(filename))
            self.assertLessEqual(secrets, set(re.findall(r"\bsecrets\.([A-Za-z0-9_]+)", text)), filename)
            self.assertLessEqual({"ODIM_KNOWN_HOSTS", "OSM_CA_FILE"}, set(re.findall(r"\bvars\.([A-Za-z0-9_]+)", text)), filename)


class StepNameTests(unittest.TestCase):
    """A step name is a short sentence in sentence case, a verb and its object, with no decoration."""

    PROPER_NOUNS = {"Kubernetes", "Helm", "PyYAML"}

    def test_names_are_plain_sentence_case(self):
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            for job in load(path.name)["jobs"].values():
                for step in job["steps"]:
                    where = "%s: %s" % (path.name, step["name"])
                    self.assertRegex(step["name"], r"^[A-Z][a-z]+( [A-Za-z0-9]+)*$", where)
                    for word in step["name"].split()[1:]:
                        title_case = word[0].isupper() and not word.isupper() and word not in self.PROPER_NOUNS
                        self.assertFalse(title_case, where)


class ShellDefaultTests(unittest.TestCase):
    """GitHub's implicit shell is `bash -e {0}`. Naming bash turns on pipefail, which is also how the tests run the scripts."""

    def test_every_workflow_runs_its_scripts_with_bash(self):
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            self.assertEqual(load(path.name).get("defaults"), {"run": {"shell": "bash"}}, path.name)

    def test_no_step_overrides_the_default_shell(self):
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            for job in load(path.name)["jobs"].values():
                for step in job["steps"]:
                    self.assertNotIn("shell", step, "%s: %s" % (path.name, step.get("name")))


class GuardWorkflowTests(unittest.TestCase):
    """The offline suite gates every change to the live branch, so it has to start for it."""

    def workflow(self):
        return load("guard-tests.yaml")

    def test_it_runs_for_pull_requests_and_pushes_to_main_and_on_demand(self):
        events = triggers(self.workflow())
        self.assertEqual(set(events), {"pull_request", "push", "workflow_dispatch"})
        # no path filter: the suite also covers the descriptors, the docs and the packages
        self.assertEqual(events["pull_request"], {"branches": ["main"]})
        self.assertEqual(events["push"], {"branches": ["main"]})

    def test_the_steps_are_named_and_the_shell_is_explicit(self):
        data = self.workflow()
        self.assertEqual(data["defaults"], {"run": {"shell": "bash"}})
        steps = data["jobs"]["unit-tests"]["steps"]
        self.assertEqual([step.get("name") for step in steps], ["Check out the repository", "Lint the workflows", "Install PyYAML when the runner lacks it", "Run the offline tests"])
        self.assertIn("unittest discover", steps[3]["run"])

    def test_the_workflow_linter_is_pinned_by_version_and_checksum(self):
        step = next(s for s in self.workflow()["jobs"]["unit-tests"]["steps"] if s["name"] == "Lint the workflows")
        self.assertRegex(step["env"]["ACTIONLINT_VERSION"], r"^\d+\.\d+\.\d+$")
        self.assertRegex(step["env"]["ACTIONLINT_SHA256"], r"^[0-9a-f]{64}$")
        self.assertIn("sha256sum --check", step["run"])
        self.assertLess(step["run"].index("sha256sum --check"), step["run"].index("tar -xzf"), "the archive is checked before it is unpacked")


if __name__ == "__main__":
    unittest.main()
