import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
try:
    from scripts import odim_osm as osm
except ImportError:
    osm = None

# All identifiers and secrets in these tests are synthetic.
VIM = "00000000-0000-4000-8000-000000000001"
NSD = "00000000-0000-4000-8000-000000000002"
NS = "00000000-0000-4000-8000-000000000003"
SECRET = "synthetic-Passw0rd-ZZ"
TOKEN = "synthetic.token-0123456789"
CA = "/usr/local/share/osm20/osm201-ca.crt"


def parse_config(text):
    """Inverse of the curl config quoting, used to see what the fake NBI receives."""
    result = {"header": []}
    for line in text.split("\n"):
        if not line:
            continue
        key, _, rest = line.partition(" = ")
        assert rest.startswith('"') and rest.endswith('"'), line
        out, i, body = [], 0, rest[1:-1]
        while i < len(body):
            if body[i] == "\\":
                out.append({"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}[body[i + 1]]); i += 2
            else:
                out.append(body[i]); i += 1
        value = "".join(out)
        if key == "header":
            result["header"].append(value)
        else:
            result[key] = value
    return result


class FakeNBI:
    """Plays the OSM host: records every call and answers from a table keyed by (method, path)."""
    def __init__(self, table=None):
        self.table, self.calls, self.argvs, self.inputs = table or {}, [], [], []

    def __call__(self, argv, timeout, input=None, text=True, env=None, capture_output=True):
        self.argvs.append(argv); self.inputs.append(input)
        config = parse_config(input)
        path = config["url"].split("://", 1)[1].split("/", 1)[1]
        key = (config["request"], "/" + path)
        self.calls.append({"method": config["request"], "path": "/" + path, "headers": config["header"], "body": config.get("data-binary")})
        status, body = self.table.get(key, (404, '{"detail": "no such route"}'))
        if callable(body):
            body = body(config)
        return subprocess.CompletedProcess(argv, 0, body + "\n" + str(status), "")


def nbi_for(fake):
    return osm.NBI("nbi.example.test", CA, runner=fake)


def ok(value, status=200):
    return (status, json.dumps(value))


class ConfigQuotingTests(unittest.TestCase):
    def test_round_trip_through_the_real_curl_preserves_every_byte(self):
        if not shutil.which("curl"):
            self.skipTest("curl not available")
        received = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received["body"] = self.rfile.read(int(self.headers["Content-Length"])).decode()
                received["auth"] = self.headers.get("Authorization")
                self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        body = 'a "quoted" \\ back\\slash\nline two\r\n\ttabbed $HOME `x` {y} [z] # not-a-comment ; & | %s\n' % SECRET
        config = osm.curl_config("http://127.0.0.1:%d/x" % server.server_address[1], "POST", [("Authorization", "Bearer " + TOKEN)], body)
        result = subprocess.run(["curl", "-q", "-s", "-K", "-"], input=config, capture_output=True, text=True, timeout=20)
        server.shutdown(); server.server_close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(received["body"], body)
        self.assertEqual(received["auth"], "Bearer " + TOKEN)

    def test_dangerous_values_are_rejected(self):
        self.assertIsNotNone(osm)
        with self.assertRaises(ValueError):
            osm.curl_config("https://h/x", "POST", [], "@/etc/passwd")
        with self.assertRaises(ValueError):
            osm.curl_config("https://h/x", "POST", [("X", "a\nheader = \"evil\"")], "{}")
        with self.assertRaises(ValueError):
            osm.curl_config("https://h/x", "POST", [], "bad\x00byte")
        with self.assertRaises(ValueError):
            osm.curl_config("https://h/x", "TRACE")


class TransportTests(unittest.TestCase):
    def test_certificate_verification_cannot_be_disabled_or_unpinned(self):
        self.assertIsNotNone(osm)
        for bad in ["", "relative/ca.pem", "/path\nwith/newline"]:
            with self.assertRaises(ValueError):
                osm.NBI("nbi.example.test", bad)

    def test_nothing_secret_is_on_the_ssh_command_line(self):
        fake = FakeNBI({("POST", "/osm/admin/v1/tokens"): ok({"id": TOKEN})})
        nbi = nbi_for(fake)
        osm.login(nbi, "admin", SECRET, "admin")
        argv = fake.argvs[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn("BatchMode=yes", argv)
        joined = " ".join(argv)
        for forbidden in [SECRET, TOKEN]:
            self.assertNotIn(forbidden, joined)
        self.assertIn(SECRET, fake.inputs[0])
        remote = argv[-1]
        self.assertIn("-K -", remote)
        self.assertIn("--cacert " + CA, remote)
        for flag in [" -k ", "--insecure", "--cacert /dev/null"]:
            self.assertNotIn(flag, " " + remote + " ")

    def test_transport_failure_never_leaks_the_request(self):
        def broken(argv, timeout, input=None, text=True, env=None):
            return subprocess.CompletedProcess(argv, 60, "", "SSL certificate problem " + input)
        with self.assertRaises(osm.NBIError) as caught:
            osm.login(osm.NBI("nbi.example.test", CA, runner=broken), "admin", SECRET, "admin")
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIn("60", str(caught.exception))

    def test_timeout_is_reported_without_the_request(self):
        def slow(argv, timeout, input=None, text=True, env=None):
            raise subprocess.TimeoutExpired(argv, timeout, output=input)
        with self.assertRaises(osm.NBIError) as caught:
            osm.login(osm.NBI("nbi.example.test", CA, runner=slow), "admin", SECRET, "admin")
        self.assertNotIn(SECRET, str(caught.exception))

    def test_malformed_tokens_and_paths_are_refused_before_any_call(self):
        fake = FakeNBI()
        nbi = nbi_for(fake)
        for token in ["short", "a b c d e f g h", "tok\nen-0123456789"]:
            with self.assertRaises(ValueError):
                nbi.call("GET", "/osm/admin/v1/vim_accounts", token)
        with self.assertRaises(ValueError):
            nbi.call("GET", "/etc/passwd")
        self.assertEqual(fake.calls, [])


class LoginTests(unittest.TestCase):
    def test_login_returns_the_token(self):
        fake = FakeNBI({("POST", "/osm/admin/v1/tokens"): ok({"id": TOKEN})})
        self.assertEqual(osm.login(nbi_for(fake), "admin", SECRET, "admin"), TOKEN)
        sent = json.loads(fake.calls[0]["body"])
        self.assertEqual(sent, {"username": "admin", "password": SECRET, "project_id": "admin"})

    def test_rejected_login_does_not_echo_the_password(self):
        detail = "bad credentials for " + SECRET
        fake = FakeNBI({("POST", "/osm/admin/v1/tokens"): (401, json.dumps({"detail": detail}))})
        with self.assertRaises(osm.NBIError) as caught:
            osm.login(nbi_for(fake), "admin", SECRET, "admin")
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIn("401", str(caught.exception))

    def test_answer_without_usable_token_is_an_error(self):
        for answer in [{"id": "x"}, {}, {"id": 5}]:
            fake = FakeNBI({("POST", "/osm/admin/v1/tokens"): ok(answer)})
            with self.assertRaises(osm.NBIError):
                osm.login(nbi_for(fake), "admin", SECRET, "admin")


class ResourceTests(unittest.TestCase):
    def test_vim_is_a_dummy_account_with_the_given_name(self):
        fake = FakeNBI({("POST", "/osm/admin/v1/vim_accounts"): ok({"id": VIM}, 202)})
        self.assertEqual(osm.create_vim(nbi_for(fake), TOKEN, "cluster-1"), VIM)
        body = json.loads(fake.calls[0]["body"])
        self.assertEqual((body["name"], body["vim_type"]), ("cluster-1", "dummy"))
        self.assertIn("Authorization: Bearer " + TOKEN, fake.calls[0]["headers"])

    def test_cluster_registration_carries_credentials_only_in_the_body(self):
        fake = FakeNBI({("POST", "/osm/admin/v1/k8sclusters"): ok({"id": NS}, 202)})
        kubeconfig = {"apiVersion": "v1", "users": [{"user": {"token": "kube-secret-token"}}]}
        self.assertEqual(osm.register_cluster(nbi_for(fake), TOKEN, "cluster-1", VIM, kubeconfig), NS)
        body = json.loads(fake.calls[0]["body"])
        self.assertEqual(body["credentials"], kubeconfig)
        self.assertEqual(body["vim_account"], VIM)
        self.assertNotIn("kube-secret-token", " ".join(fake.argvs[0]))

    def test_helm_repository_is_created_once_and_never_silently_changed(self):
        fake = FakeNBI({("GET", "/osm/admin/v1/k8srepos?name=free5gc"): ok([]), ("POST", "/osm/admin/v1/k8srepos"): ok({"id": VIM}, 202)})
        self.assertEqual(osm.ensure_repo(nbi_for(fake), TOKEN, "free5gc", "https://example.test/packages"), "created")
        fake = FakeNBI({("GET", "/osm/admin/v1/k8srepos?name=free5gc"): ok([{"name": "free5gc", "url": "https://example.test/packages"}])})
        self.assertEqual(osm.ensure_repo(nbi_for(fake), TOKEN, "free5gc", "https://example.test/packages"), "present")
        self.assertEqual([c["method"] for c in fake.calls], ["GET"])
        fake = FakeNBI({("GET", "/osm/admin/v1/k8srepos?name=free5gc"): ok([{"name": "free5gc", "url": "https://other.test/p"}])})
        with self.assertRaises(osm.NBIError):
            osm.ensure_repo(nbi_for(fake), TOKEN, "free5gc", "https://example.test/packages")
        with self.assertRaises(ValueError):
            osm.ensure_repo(nbi_for(fake), TOKEN, "free5gc", "http://insecure.test/p")


VNFD = "vnfd:\r\n  id: free5gc_knf\r\n  product-name: free5gc_knf\r\n"
NSD_TEXT = "nsd:\r\n  nsd:\r\n    - id: free5gc_ns\r\n      name: free5gc_ns\r\n"


class OnboardingTests(unittest.TestCase):
    def test_descriptor_id_is_read_from_the_descriptor(self):
        self.assertEqual(osm.descriptor_id(VNFD, "vnfd"), "free5gc_knf")
        self.assertEqual(osm.descriptor_id(NSD_TEXT, "nsd"), "free5gc_ns")
        for bad, kind in [("vnfd: {}", "vnfd"), ("nsd: {nsd: []}", "nsd"), ("[]", "vnfd"), ("vnfd: {id: 'a b'}", "vnfd")]:
            with self.assertRaises(ValueError):
                osm.descriptor_id(bad, kind)

    def test_missing_descriptor_is_created_from_the_exact_bytes(self):
        fake = FakeNBI({("GET", "/osm/vnfpkgm/v1/vnf_packages?id=free5gc_knf"): ok([]), ("POST", "/osm/vnfpkgm/v1/vnf_packages_content"): ok({"id": VIM}, 201)})
        self.assertEqual(osm.onboard(nbi_for(fake), TOKEN, "vnfd", VNFD), (VIM, "created"))
        post = fake.calls[1]
        self.assertEqual(post["body"], VNFD)
        self.assertIn("Content-Type: application/yaml", post["headers"])

    def test_existing_descriptor_is_reused_without_a_second_create(self):
        fake = FakeNBI({("GET", "/osm/nsd/v1/ns_descriptors?id=free5gc_ns"): ok([{"_id": NSD, "id": "free5gc_ns"}])})
        self.assertEqual(osm.onboard(nbi_for(fake), TOKEN, "nsd", NSD_TEXT), (NSD, "present"))
        self.assertEqual([c["method"] for c in fake.calls], ["GET"])

    def test_nsd_lookup_requires_exactly_one_match(self):
        for found in [[], [{"_id": NSD}, {"_id": VIM}]]:
            fake = FakeNBI({("GET", "/osm/nsd/v1/ns_descriptors?id=free5gc_ns"): ok(found)})
            with self.assertRaises(osm.NBIError):
                osm.find_nsd(nbi_for(fake), TOKEN, "free5gc_ns")
        fake = FakeNBI({("GET", "/osm/nsd/v1/ns_descriptors?id=free5gc_ns"): ok([{"_id": NSD}])})
        self.assertEqual(osm.find_nsd(nbi_for(fake), TOKEN, "free5gc_ns"), NSD)


class NSCreationTests(unittest.TestCase):
    def test_user_config_extends_but_may_override_the_defaults(self):
        fake = FakeNBI({("POST", "/osm/nslcm/v1/ns_instances_content"): ok({"id": NS}, 201)})
        config = {"vld": [{"name": "mgmtnet", "vim-network-name": "internal"}], "nsName": "custom"}
        self.assertEqual(osm.create_ns(nbi_for(fake), TOKEN, NSD, VIM, config), NS)
        body = json.loads(fake.calls[0]["body"])
        self.assertEqual((body["nsdId"], body["vimAccountId"], body["nsName"]), (NSD, VIM, "custom"))
        self.assertEqual(body["vld"], config["vld"])


class CommandLineTests(unittest.TestCase):
    def run_cli(self, argv, table, extra=None):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        env_file = os.path.join(directory, "env")
        environ = {"OSM_HOSTNAME": "nbi.example.test", "OSM_CA_FILE": CA, "GITHUB_ENV": env_file, "OSM_USER": "admin", "OSM_PASSWORD": SECRET, "OSM_PROJECT": "admin", "OSM_TOKEN": TOKEN}
        environ.update(extra or {})
        fake = FakeNBI(table)
        import contextlib, io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = osm.main(argv, runner=fake, environ=environ)
        exported = ""
        if os.path.exists(env_file):
            with open(env_file) as stream:
                exported = stream.read()
        return code, out.getvalue(), err.getvalue(), exported, fake, directory

    def test_login_masks_the_token_before_exporting_it(self):
        code, out, err, exported, fake, _ = self.run_cli(["login"], {("POST", "/osm/admin/v1/tokens"): ok({"id": TOKEN})})
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("::add-mask::" + TOKEN))
        self.assertEqual(exported, "OSM_TOKEN=" + TOKEN + "\n")
        self.assertNotIn(SECRET, out + err)
        self.assertEqual(out.count(TOKEN), 1)

    def test_failed_login_exits_nonzero_and_exports_nothing(self):
        code, out, err, exported, fake, _ = self.run_cli(["login"], {("POST", "/osm/admin/v1/tokens"): (401, '{"detail": "no"}')})
        self.assertEqual((code, exported), (1, ""))
        self.assertNotIn(SECRET, out + err)

    def test_missing_ca_is_a_configuration_error_not_an_insecure_call(self):
        code, out, err, exported, fake, _ = self.run_cli(["login"], {}, {"OSM_CA_FILE": ""})
        self.assertEqual(code, 2)
        self.assertEqual(fake.calls, [])

    def test_onboard_registers_the_repository_and_exports_the_nsd_uuid(self):
        directory = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, directory)
        for name, content in (("free5gc_vnfd.yaml", VNFD), ("free5gc_nsd.yaml", NSD_TEXT)):
            with open(os.path.join(directory, name), "w", newline="") as stream:
                stream.write(content)
        table = {
            ("GET", "/osm/admin/v1/k8srepos?name=free5gc"): ok([]), ("POST", "/osm/admin/v1/k8srepos"): ok({"id": VIM}, 202),
            ("GET", "/osm/vnfpkgm/v1/vnf_packages?id=free5gc_knf"): ok([]), ("POST", "/osm/vnfpkgm/v1/vnf_packages_content"): ok({"id": VIM}, 201),
            ("GET", "/osm/nsd/v1/ns_descriptors?id=free5gc_ns"): ok([]), ("POST", "/osm/nsd/v1/ns_descriptors_content"): ok({"id": NSD}, 201),
        }
        code, out, err, exported, fake, _ = self.run_cli(["onboard", "--repo-name", "free5gc", "--repo-url", "https://example.test/packages", "--descriptor-dir", directory], table)
        self.assertEqual(code, 0, err)
        self.assertEqual(exported, "NSD_ID=" + NSD + "\n")
        order = [(c["method"], c["path"].split("?")[0].rsplit("/", 1)[-1]) for c in fake.calls]
        self.assertLess(order.index(("POST", "vnf_packages_content")), order.index(("POST", "ns_descriptors_content")))
        self.assertNotIn(TOKEN, out)

    def test_unsafe_values_are_never_written_to_the_environment_file(self):
        directory = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, directory)
        path = os.path.join(directory, "env")
        for value in ["a\nB=c", "has space", "", "x" * 600]:
            with self.assertRaises(ValueError):
                osm.write_env("VIM_ID", value, {"GITHUB_ENV": path})
        with self.assertRaises(ValueError):
            osm.write_env("lower", "ok", {"GITHUB_ENV": path})
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
