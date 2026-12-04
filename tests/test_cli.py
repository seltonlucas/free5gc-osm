import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class CLITests(unittest.TestCase):
    def test_context_command_writes_private_data_without_logging_it(self):
        self.assertTrue((ROOT / "scripts/odim_ci.py").exists(), "CI command adapter missing")
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = {"inputs": {"cluster_ip": "192.0.2.10", "cluster_name": "lab", "config_base64": base64.b64encode(b"nsName: test\n").decode()}}
            event = folder / "event.json"
            event.write_text(json.dumps(source))
            context = folder / "context.json"
            env = dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH=str(event), GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", GITHUB_ENV=str(folder / "github.env"))
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "context", "p2"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(context.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(context.read_text())["experiment_id"], "odim-123")
            self.assertNotIn(source["inputs"]["config_base64"], p.stdout + p.stderr)
            self.assertNotIn(source["inputs"]["config_base64"], (folder / "github.env").read_text())

    def test_context_command_exports_the_run_metadata_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            event = folder / "event.json"
            event.write_text(json.dumps({"inputs": {"cluster_ip": "192.0.2.10", "cluster_name": "lab", "config_base64": base64.b64encode(b"nsName: test\n").decode()}}))
            env = dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH=str(event), GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", GITHUB_ENV=str(folder / "github.env"))
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(folder / "context.json"), "context", "p2"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout), {"stage": "p2", "experiment_id": "odim-123", "status": "validated"})
            exported = dict(line.split("=", 1) for line in (folder / "github.env").read_text().splitlines())
            self.assertEqual(exported, {"ODIM_EXPERIMENT_ID": "odim-123", "ODIM_RUN_ID": "123", "ODIM_RUN_ATTEMPT": "1", "ODIM_CLUSTER_IP": "192.0.2.10", "ODIM_CLUSTER_NAME": "lab", "ODIM_CLUSTER_USER": "packer", "ODIM_MINIMUM_READY_NODES": "1", "ODIM_READINESS_TIMEOUT_S": "900"})

    def test_the_plan_and_dispatch_commands_and_the_p1_stage_are_gone(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context = folder / "context.json"
            context.write_text("{}")
            for arguments in (["plan"], ["dispatch", "--readiness-report", str(folder / "ready.json"), "--report", str(folder / "dispatch.json")], ["context", "p1"]):
                with self.subTest(command=arguments[:2]):
                    p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), *arguments], cwd=ROOT, capture_output=True, text=True)
                    self.assertEqual(p.returncode, 2, p.stderr)
                    self.assertIn("invalid choice", p.stderr)
                    self.assertEqual(sorted(path.name for path in folder.iterdir()), ["context.json"], "a removed command must not write anything")

    def test_gate_exercises_real_cli_with_fake_ssh_only(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bin"
            binary.mkdir()
            from tests.test_guard import node
            ssh = binary / "ssh"
            source = "#!/usr/bin/env python3\nimport json,sys\nif \"--raw=/readyz\" in sys.argv[-1]: print(\"ok\")\nelse: print(json.dumps(" + repr({"items": [node()]}) + "))\n"
            ssh.write_text(source)
            ssh.chmod(0o700)
            sshpass = binary / "sshpass"
            sshpass.write_text("#!/usr/bin/env python3\nimport os,sys\nos.execvp(sys.argv[2],sys.argv[2:])\n")
            sshpass.chmod(0o700)
            context = folder / "context.json"
            context.write_text(json.dumps({"stage": "p2", "experiment_id": "synthetic-cli-test", "run_id": "123", "run_attempt": 1, "cluster_ip": "192.0.2.10", "cluster_name": "lab", "cluster_user": "packer", "minimum_ready_nodes": 1, "readiness_timeout_s": 3, "upstream_run_id": "", "upstream_run_attempt": None}))
            report = folder / "readiness.json"
            env = dict(os.environ, PATH=str(binary)+os.pathsep+os.environ["PATH"], SSHPASS="SYNTHETIC_TEST_PASSWORD", GITHUB_ENV=str(folder / "github.env"), GITHUB_OUTPUT=str(folder / "output"))
            env.pop("ODIM_SSH_IDENTITY", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "gate", "--report", str(report), "--interval", "0.01"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(report.read_text())
            self.assertEqual(data["status"], "ready")
            self.assertEqual(len(data["observations"]), 3)
            self.assertNotIn("SYNTHETIC_TEST_PASSWORD", report.read_text())
            self.assertIn("ready=true", (folder / "output").read_text())

    def test_config_decoder_preserves_private_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context = folder / "context.json"
            content = b"nsName: synthetic-test\n"
            context.write_text(json.dumps({"config_base64": base64.b64encode(content).decode()}))
            output = folder / "config.yaml"
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "config", "--output", str(output)], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(output.read_bytes(), content)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_gate_timeout_is_a_failed_step_with_a_retained_report(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bin"
            binary.mkdir()
            for name in ("ssh", "sshpass"):
                fake = binary / name
                fake.write_text("#!/usr/bin/env python3\nraise SystemExit(1)\n")
                fake.chmod(0o700)
            context = folder / "context.json"
            context.write_text(json.dumps({"stage": "p2", "experiment_id": "synthetic-timeout-test", "run_id": "123", "run_attempt": 1, "cluster_ip": "192.0.2.10", "cluster_name": "lab", "cluster_user": "packer", "minimum_ready_nodes": 1, "readiness_timeout_s": 1}))
            report = folder / "readiness.json"
            env = dict(os.environ, PATH=str(binary)+os.pathsep+os.environ["PATH"], SSHPASS="SYNTHETIC_TEST_PASSWORD", GITHUB_OUTPUT=str(folder / "output"))
            env.pop("ODIM_SSH_IDENTITY", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "gate", "--report", str(report), "--interval", "0.02"], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 124, p.stderr)
            self.assertEqual(json.loads(report.read_text())["status"], "timeout")
            self.assertIn("ready=false", (folder / "output").read_text())

    def test_kubeconfig_command_keeps_key_material_out_of_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bin"
            binary.mkdir()
            source = {"current-context": "lab", "contexts": [{"name": "lab", "context": {"cluster": "lab"}}], "clusters": [{"name": "lab", "cluster": {"server": "https://127.0.0.1:16443"}}], "users": [{"name": "lab", "user": {"client-key-data": "SYNTHETIC_TEST_KEY"}}]}
            for name in ("ssh", "sshpass"):
                fake = binary / name
                fake.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps(" + repr(source) + "))\n")
                fake.chmod(0o700)
            context = folder / "context.json"
            context.write_text(json.dumps({"cluster_ip": "192.0.2.10", "cluster_user": "packer", "minimum_ready_nodes": 1, "readiness_timeout_s": 3}))
            output = folder / "kubeconfig"
            env = dict(os.environ, PATH=str(binary)+os.pathsep+os.environ["PATH"], SSHPASS="SYNTHETIC_TEST_PASSWORD")
            env.pop("ODIM_SSH_IDENTITY", None)
            p = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "kubeconfig", "--output", str(output)], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(output.read_text())["clusters"][0]["cluster"]["server"], "https://192.0.2.10:16443")
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("SYNTHETIC_TEST_KEY", p.stdout + p.stderr)

    def test_cli_ssh_fixtures_are_safe_with_an_inherited_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            identity = folder / "synthetic-key"
            identity.write_text("SYNTHETIC_KEY_NOT_VALID_FOR_AUTH")
            identity.chmod(0o600)
            sentinel = folder / "ssh"
            marker = folder / "unexpected-ssh"
            sentinel.write_text("#!" + sys.executable + "\nimport os\nfrom pathlib import Path\nPath(os.environ[\"ODIM_FORBIDDEN_SSH_MARKER\"]).write_text(\"UNEXPECTED_SSH\")\nraise SystemExit(98)\n")
            sentinel.chmod(0o700)
            env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"], ODIM_SSH_IDENTITY=str(identity), ODIM_FORBIDDEN_SSH_MARKER=str(marker))
            targets = ["test_gate_exercises_real_cli_with_fake_ssh_only", "test_gate_timeout_is_a_failed_step_with_a_retained_report", "test_kubeconfig_command_keeps_key_material_out_of_logs"]
            response = subprocess.run([sys.executable, "-m", "unittest", "-q", *["tests.test_cli.CLITests." + name for name in targets]], cwd=ROOT, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(response.returncode, 0, "offline child suite must ignore inherited identity: " + response.stderr)
            self.assertFalse(marker.exists(), "a fixture escaped to the external SSH sentinel")

    def test_gate_configuration_errors_preserve_run_and_upstream_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            context = folder / "context.json"
            context.write_text(json.dumps({"stage": "p2", "experiment_id": "synthetic-error", "run_id": "101", "run_attempt": 2, "upstream_run_id": "77", "upstream_run_attempt": 3, "cluster_user": "packer", "cluster_ip": "192.0.2.10", "cluster_name": "lab", "minimum_ready_nodes": 1, "readiness_timeout_s": 1}))
            report = folder / "report.json"
            report.write_text(json.dumps({"producer_run_id": "stale-other-run"}))
            env = dict(os.environ)
            for key in ("ODIM_SSH_IDENTITY", "SSHPASS"):
                env.pop(key, None)
            response = subprocess.run([sys.executable, "-m", "scripts.odim_ci", "--context", str(context), "gate", "--report", str(report)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(response.returncode, 2)
            result = json.loads(report.read_text())
            expected = {"phase": "cluster_readiness", "producer_run_id": "101", "producer_run_attempt": 2, "upstream_run_id": "77", "upstream_run_attempt": 3, "experiment_id": "synthetic-error", "ready": False}
            self.assertEqual({key: result.get(key) for key in expected}, expected, "failure report lost correlation")

class SecondHopTests(unittest.TestCase):
    def test_node_probes_use_the_configured_jump_alias(self):
        from scripts import odim_ci, odim_guard
        old = os.environ.pop("ODIM_SSH_VIA", None)
        try:
            self.assertEqual(odim_ci.ssh_via(), "proxy")
            os.environ["ODIM_SSH_VIA"] = "qemu"
            self.assertEqual(odim_ci.ssh_via(), "qemu")
            with tempfile.NamedTemporaryFile() as key:
                probe = odim_guard.SSHProbe("192.0.2.10", via=odim_ci.ssh_via(), identity=key.name)
            self.assertEqual(probe.command[probe.command.index("-J") + 1], "qemu")
        finally:
            os.environ.pop("ODIM_SSH_VIA", None)
            if old is not None:
                os.environ["ODIM_SSH_VIA"] = old

    def test_both_call_sites_pass_the_alias(self):
        text = (ROOT / "scripts/odim_ci.py").read_text()
        self.assertEqual(text.count("via=ssh_via()"), 2)


if __name__ == "__main__":
    unittest.main()
