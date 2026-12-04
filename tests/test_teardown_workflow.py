import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.workflow_support import job_steps, load, triggers

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / ".github/workflows/teardown.yaml"


def workflow():
    return load(PATH.name)


def steps():
    return {step["name"]: step for step in job_steps(workflow(), "teardown")}


@unittest.skipUnless(PATH.exists(), "teardown workflow not in this repository")
@unittest.skipUnless(shutil.which("bash"), "bash not available")
class TeardownWorkflowTests(unittest.TestCase):
    def test_inputs_never_reach_a_shell_script_by_interpolation(self):
        for name, step in steps().items():
            self.assertNotIn("${{", step.get("run", ""), name)

    def test_dry_run_is_the_default_and_apply_needs_the_name_again(self):
        inputs = triggers(workflow())["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["default"], "dry-run")
        self.assertEqual(inputs["force"]["default"], False)
        self.assertEqual(inputs["remove_catalogue"]["default"], False)
        self.assertIn("confirm", inputs)

    def test_host_keys_are_pinned_and_the_ca_is_never_skipped(self):
        text = PATH.read_text()
        self.assertEqual(len(re.findall(r"StrictHostKeyChecking yes", text)), 2)
        self.assertNotIn("StrictHostKeyChecking no", text)
        self.assertNotIn("accept-new", text)
        self.assertNotRegex(text, r"curl\b.*\s-k\b|--insecure")
        self.assertIn("ODIM_KNOWN_HOSTS", text)

    def test_the_password_is_only_given_to_the_login_step(self):
        for name, step in steps().items():
            has = "OSM_PASSWORD" in (step.get("env") or {})
            self.assertEqual(has, name == "Get an OSM token", name)

    def test_one_teardown_runs_at_a_time(self):
        self.assertEqual(workflow()["concurrency"]["cancel-in-progress"], False)
        self.assertEqual(workflow()["permissions"], {"contents": "read"})

    def validate(self, **env):
        base = {"MODE": "dry-run", "CLUSTER_NAME": "p2-pilot", "CONFIRM": "", "WAIT": "300", "PATH": os.environ["PATH"]}
        base.update(env)
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", steps()["Validate the inputs"]["run"]], env=base, capture_output=True, text=True).returncode

    def test_validation_accepts_the_good_cases(self):
        self.assertEqual(self.validate(MODE="inventory", CLUSTER_NAME=""), 0)
        self.assertEqual(self.validate(), 0)
        self.assertEqual(self.validate(MODE="apply", CONFIRM="p2-pilot"), 0)

    def test_validation_refuses_the_bad_cases(self):
        bad = [dict(MODE="delete"), dict(MODE="apply", CONFIRM=""), dict(MODE="apply", CONFIRM="p2-pilo"), dict(CLUSTER_NAME=""),
               dict(CLUSTER_NAME="a b"), dict(CLUSTER_NAME="x;y"), dict(CLUSTER_NAME="$(id)"), dict(CLUSTER_NAME="-x"), dict(CLUSTER_NAME="a\nb"),
               dict(CLUSTER_NAME="a" * 64), dict(WAIT=""), dict(WAIT="1e3"), dict(WAIT="30;ls"), dict(WAIT="-5")]
        for env in bad:
            self.assertNotEqual(self.validate(**env), 0, env)

    def teardown_run(self, exit_code=0, **env):
        directory = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, directory)
        fake = Path(directory, "python3")
        fake.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$ARGS_FILE"\necho "plan line"\nexit ' + str(exit_code) + "\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        summary = Path(directory, "summary.md")
        args_file = Path(directory, "args")
        base = {"MODE": "dry-run", "CLUSTER_NAME": "p2-pilot", "WAIT": "300", "FORCE": "false", "CATALOGUE": "false", "ARGS_FILE": str(args_file),
                "GITHUB_STEP_SUMMARY": str(summary), "PATH": directory + os.pathsep + os.environ["PATH"]}
        base.update(env)
        result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", steps()["Remove the experiment from OSM"]["run"]], env=base, cwd=directory, capture_output=True, text=True)
        return result, args_file.read_text().strip() if args_file.exists() else "", summary.read_text() if summary.exists() else ""

    def test_a_dry_run_passes_no_apply_force_or_catalogue(self):
        result, args, summary = self.teardown_run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(args, "-m scripts.odim_osm teardown --cluster-name p2-pilot --wait 300")

    def test_apply_force_and_catalogue_are_passed_only_when_chosen(self):
        result, args, summary = self.teardown_run(MODE="apply", FORCE="true", CATALOGUE="true")
        self.assertEqual(args, "-m scripts.odim_osm teardown --cluster-name p2-pilot --wait 300 --apply --force --descriptor-dir free5gc/free5gc --repo-name free5gc")
        result, args, summary = self.teardown_run(MODE="apply")
        self.assertEqual(args, "-m scripts.odim_osm teardown --cluster-name p2-pilot --wait 300 --apply")

    def test_the_exit_status_of_the_client_fails_the_step_and_the_output_is_kept(self):
        result, args, summary = self.teardown_run(exit_code=1, MODE="apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("plan line", result.stdout)
        self.assertIn("plan line", summary)

    def test_a_hostile_cluster_name_stays_one_argument(self):
        result, args, summary = self.teardown_run(CLUSTER_NAME="a b; echo pwned")
        self.assertNotIn("pwned\n", result.stdout.replace("plan line", ""))
        self.assertIn("--cluster-name a b; echo pwned --wait", args)


if __name__ == "__main__":
    unittest.main()
