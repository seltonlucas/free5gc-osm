"""OSM NBI client for the P2 workflow.

Every request goes over SSH to the OSM host (alias "osm") and is executed there by curl that VERIFIES the NBI certificate
against a pinned CA file. The request (URL, headers, bearer token, credentials, body) is sent to curl on standard input as a
curl configuration (-K -), so no secret and no payload appears on any command line or is written to a file, on the runner or
on the OSM host. There is deliberately no option to skip certificate verification.
"""
import argparse
import json
import os
import re
import shlex
import sys
import time

from .odim_guard import run_bounded

HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{8,512}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
ENV_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
ENV_VALUE = re.compile(r"[A-Za-z0-9._:/@+-]{1,512}")
PATH = re.compile(r"/osm/[A-Za-z0-9_./?=&%-]{1,300}")
VNFD_PATH = "/osm/vnfpkgm/v1/vnf_packages"
NSD_PATH = "/osm/nsd/v1/ns_descriptors"
SAFE_ENV = ("PATH", "HOME", "LANG", "SSH_AUTH_SOCK")
POLL_SECONDS = 5
_sleep = time.sleep


class NBIError(Exception):
    """A failed NBI exchange. The message never contains request data."""


def _quote(text):
    """Quote text for a double-quoted curl config value."""
    if not isinstance(text, str) or "\x00" in text or any(ord(c) < 32 and c not in "\n\r\t" for c in text) or "\x7f" in text:
        raise ValueError("value contains control characters")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'


def _header(name, value):
    if any(c in value for c in "\r\n\x00") or any(ord(c) < 32 and c != "\t" for c in value):
        raise ValueError("header value contains control characters")
    return "header = " + _quote(name + ": " + value) + "\n"


def curl_config(url, method, headers=(), body=None):
    if method not in {"GET", "POST", "DELETE", "PUT", "PATCH"}:
        raise ValueError("unsupported method")
    lines = "url = " + _quote(url) + "\nrequest = " + _quote(method) + "\n"
    for name, value in headers:
        lines += _header(name, value)
    if body is not None:
        if body.startswith("@"):
            raise ValueError("a body starting with @ would be read as a file name by curl")
        lines += "data-binary = " + _quote(body) + "\n"
    return lines


class NBI:
    def __init__(self, hostname, ca_file, runner=run_bounded, alias="osm", timeout=60):
        if not isinstance(hostname, str) or not HOSTNAME.fullmatch(hostname):
            raise ValueError("invalid OSM hostname")
        if not isinstance(ca_file, str) or not ca_file.startswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in ca_file):
            raise ValueError("OSM_CA_FILE must be an absolute path on the OSM host: certificate verification cannot be disabled")
        if not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", alias):
            raise ValueError("invalid SSH alias")
        self.hostname, self.ca_file, self.runner, self.alias, self.timeout = hostname, ca_file, runner, alias, timeout
        self.environment = {key: os.environ[key] for key in SAFE_ENV if key in os.environ}

    def call(self, method, path, token=None, body=None, content_type="application/json", timeout=None):
        if not PATH.fullmatch(path):
            raise ValueError("invalid NBI path")
        headers = [("Accept", "application/json")]
        if token is not None:
            if not TOKEN.fullmatch(token):
                raise ValueError("invalid OSM token")
            headers.append(("Authorization", "Bearer " + token))
        if body is not None:
            headers.append(("Content-Type", content_type))
        config = curl_config("https://" + self.hostname + path, method, headers, body)
        remote = "curl -q -s -S --connect-timeout 5 --max-time " + str(int(timeout or self.timeout)) + " -K - --cacert " + shlex.quote(self.ca_file) + " -w '\\n%{http_code}'"
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.alias, remote]
        try:
            response = self.runner(argv, timeout=(timeout or self.timeout) + 15, input=config, text=True, env=self.environment)
        except OSError:
            raise NBIError("could not run ssh") from None
        except Exception as error:
            if type(error).__name__ == "TimeoutExpired":
                raise NBIError("the NBI request timed out") from None
            raise
        if response.returncode != 0:
            raise NBIError("the NBI request failed over SSH/curl (exit " + str(response.returncode) + "; TLS verification failures are exit 60)")
        text, _, code = response.stdout.rpartition("\n")
        if not re.fullmatch(r"[1-5][0-9]{2}", code):
            raise NBIError("unreadable NBI response")
        return int(code), text


def _json(text):
    try:
        return json.loads(text)
    except ValueError:
        raise NBIError("the NBI answered with something that is not JSON") from None


def _fail(action, status, text, secrets=()):
    detail = ""
    try:
        data = json.loads(text)
        detail = str(data.get("detail", ""))[:300] if isinstance(data, dict) else ""
    except ValueError:
        pass
    for secret in secrets:
        if secret:
            detail = detail.replace(secret, "***")
    return NBIError(action + " failed: HTTP " + str(status) + (" - " + detail if detail else ""))


def login(nbi, user, password, project):
    body = json.dumps({"username": user, "password": password, "project_id": project})
    status, text = nbi.call("POST", "/osm/admin/v1/tokens", body=body)
    if status != 200:
        raise _fail("login", status, text, (password,))
    token = _json(text).get("id")
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise NBIError("login answered without a usable token")
    return token


def _list(nbi, token, path, field, value):
    status, text = nbi.call("GET", path + "?" + field + "=" + value, token)
    if status != 200:
        raise _fail("lookup", status, text)
    data = _json(text)
    if not isinstance(data, list):
        raise NBIError("lookup answered with an unexpected shape")
    return data


def _created_id(action, status, text):
    if status not in (200, 201, 202):
        raise _fail(action, status, text)
    value = _json(text)
    identifier = value.get("id") or value.get("_id") if isinstance(value, dict) else None
    if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
        raise NBIError(action + " answered without an identifier")
    return identifier


def create_vim(nbi, token, name):
    if not NAME.fullmatch(name):
        raise ValueError("invalid VIM name")
    body = json.dumps({"name": name, "vim_type": "dummy", "vim_user": "u", "vim_password": "p", "vim_tenant_name": "p", "vim_url": "http://localhost/dummy"})
    return _created_id("VIM registration", *nbi.call("POST", "/osm/admin/v1/vim_accounts", token, body))


def register_cluster(nbi, token, name, vim_id, kubeconfig, nets=None, k8s_version="1.26"):
    if not NAME.fullmatch(name) or not UUID.fullmatch(vim_id) or not isinstance(kubeconfig, dict) or not kubeconfig:
        raise ValueError("invalid cluster registration input")
    body = json.dumps({"name": name, "k8s_version": k8s_version, "vim_account": vim_id, "description": "ODIM managed cluster", "nets": nets or {"net1": "osm-ext"}, "credentials": kubeconfig})
    return _created_id("cluster registration", *nbi.call("POST", "/osm/admin/v1/k8sclusters", token, body))


def ensure_repo(nbi, token, name, url):
    if not NAME.fullmatch(name) or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9_.~/-]*)?", url):
        raise ValueError("invalid Helm repository input")
    found = _list(nbi, token, "/osm/admin/v1/k8srepos", "name", name)
    if found:
        if found[0].get("url") != url:
            raise NBIError("a Helm repository named " + name + " exists with a different URL; refusing to change it")
        return "present"
    _created_id("Helm repository registration", *nbi.call("POST", "/osm/admin/v1/k8srepos", token, json.dumps({"name": name, "type": "helm-chart", "url": url, "description": "ODIM"})))
    return "created"


def descriptor_id(text, kind):
    import yaml
    document = yaml.safe_load(text)
    try:
        if kind == "vnfd":
            value = document["vnfd"]["id"]
        else:
            value = document["nsd"]["nsd"][0]["id"]
    except (KeyError, IndexError, TypeError):
        raise ValueError("the descriptor has no " + kind + " id") from None
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError("the descriptor has an invalid " + kind + " id")
    return value


def onboard(nbi, token, kind, text):
    """Create the descriptor unless one with the same descriptor id exists. Returns (OSM uuid, 'created' or 'present')."""
    path, content = (VNFD_PATH, VNFD_PATH + "_content") if kind == "vnfd" else (NSD_PATH, NSD_PATH + "_content")
    identifier = descriptor_id(text, kind)
    found = _list(nbi, token, path, "id", identifier)
    if found:
        value = found[0].get("_id")
        if not isinstance(value, str) or not UUID.fullmatch(value):
            raise NBIError("existing descriptor without an identifier")
        return value, "present"
    return _created_id(kind + " onboarding", *nbi.call("POST", content, token, text, "application/yaml")), "created"


def find_nsd(nbi, token, descriptor):
    found = _list(nbi, token, NSD_PATH, "id", descriptor)
    if len(found) != 1 or not isinstance(found[0].get("_id"), str) or not UUID.fullmatch(found[0]["_id"]):
        raise NBIError("expected exactly one NS descriptor with id " + descriptor + ", found " + str(len(found)))
    return found[0]["_id"]


def create_ns(nbi, token, nsd_uuid, vim_id, config, ns_name="free5gc"):
    if not UUID.fullmatch(nsd_uuid) or not UUID.fullmatch(vim_id) or not isinstance(config, dict) or not NAME.fullmatch(ns_name):
        raise ValueError("invalid NS creation input")
    payload = {**{"nsName": ns_name, "nsdId": nsd_uuid, "vimAccountId": vim_id}, **config}
    body = json.dumps(payload)
    return _created_id("NS creation", *nbi.call("POST", "/osm/nslcm/v1/ns_instances_content", token, body))


def _read_descriptor(directory, suffix):
    names = sorted(name for name in os.listdir(directory) if name.endswith(suffix))
    if len(names) != 1:
        raise ValueError("expected exactly one *" + suffix + " in " + directory)
    with open(os.path.join(directory, names[0]), encoding="utf-8", newline="") as stream:
        return stream.read()


def _all(nbi, token, path):
    status, text = nbi.call("GET", path, token)
    if status != 200:
        raise _fail("listing", status, text)
    data = _json(text)
    if not isinstance(data, list):
        raise NBIError("listing answered with an unexpected shape")
    return [row for row in data if isinstance(row, dict)]


def _identifier(row):
    value = row.get("_id") if isinstance(row, dict) else None
    if not isinstance(value, str) or not UUID.fullmatch(value):
        raise NBIError("the NBI returned an object without a usable identifier")
    return value


def _one(nbi, token, path, field, value, label):
    found = _list(nbi, token, path, field, value)
    if len(found) > 1:
        raise NBIError("more than one " + label + " is named " + value + ": refusing to guess which to remove")
    if not found:
        return None
    _identifier(found[0])
    return found[0]


def _gone(nbi, token, path, identifier):
    status, text = nbi.call("GET", path + "/" + identifier, token)
    if status == 404:
        return True
    if status != 200:
        raise _fail("lookup", status, text)
    return False


def _wait_gone(nbi, token, path, identifier, wait):
    for _ in range(max(1, int(wait // POLL_SECONDS))):
        if _gone(nbi, token, path, identifier):
            return True
        _sleep(POLL_SECONDS)
    return _gone(nbi, token, path, identifier)


def _delete(nbi, token, path, force=False):
    return nbi.call("DELETE", path + ("?FORCE=true" if force else ""), token)


NS_PATH = "/osm/nslcm/v1/ns_instances"
NS_CONTENT = "/osm/nslcm/v1/ns_instances_content"
VIM_PATH = "/osm/admin/v1/vim_accounts"
CLUSTER_PATH = "/osm/admin/v1/k8sclusters"
REPO_PATH = "/osm/admin/v1/k8srepos"
ACCEPTED = (200, 202, 204)


def plan_teardown(nbi, token, cluster_name, descriptor_dir=None, repo_name=None):
    """Everything that belongs to one cluster name: its NS instances, the cluster, the VIM, and optionally the shared catalogue."""
    if not NAME.fullmatch(cluster_name) or (repo_name is not None and not NAME.fullmatch(repo_name)):
        raise ValueError("invalid name")
    vim = _one(nbi, token, VIM_PATH, "name", cluster_name, "VIM account")
    cluster = _one(nbi, token, CLUSTER_PATH, "name", cluster_name, "Kubernetes cluster")
    instances = [row for row in _all(nbi, token, NS_PATH) if vim and row.get("datacenter") == _identifier(vim)]
    for row in instances:
        _identifier(row)
    plan = {"ns": instances, "cluster": cluster, "vim": vim, "nsd": None, "vnfd": None, "repo": None}
    if descriptor_dir:
        plan["nsd"] = _one(nbi, token, NSD_PATH, "id", descriptor_id(_read_descriptor(descriptor_dir, "_nsd.yaml"), "nsd"), "NS descriptor")
        plan["vnfd"] = _one(nbi, token, VNFD_PATH, "id", descriptor_id(_read_descriptor(descriptor_dir, "_vnfd.yaml"), "vnfd"), "VNF descriptor")
    if repo_name:
        plan["repo"] = _one(nbi, token, REPO_PATH, "name", repo_name, "Helm repository")
    return plan


def describe_plan(plan):
    lines = []
    for row in plan["ns"]:
        lines.append("NS instance     " + _identifier(row) + "  name=" + str(row.get("name")) + " state=" + str(row.get("nsState")) + "  -> terminate and remove")
    if plan["cluster"]:
        lines.append("K8s cluster     " + _identifier(plan["cluster"]) + "  name=" + str(plan["cluster"].get("name")) + "  -> delete")
    if plan["vim"]:
        lines.append("VIM account     " + _identifier(plan["vim"]) + "  name=" + str(plan["vim"].get("name")) + "  -> delete")
    for key, label in (("nsd", "NS descriptor   "), ("vnfd", "VNF descriptor  "), ("repo", "Helm repository ")):
        if plan[key]:
            lines.append(label + _identifier(plan[key]) + "  -> delete (kept if still in use)")
    return lines


def remove_ns(nbi, token, row, wait, force):
    identifier = _identifier(row)
    if row.get("nsState") == "NOT_INSTANTIATED":
        status, text = _delete(nbi, token, NS_CONTENT + "/" + identifier)
        if status not in ACCEPTED + (404,):
            raise _fail("NS " + identifier + " removal", status, text)
        return "removed"
    status, text = nbi.call("POST", NS_PATH + "/" + identifier + "/terminate", token, json.dumps({"autoremove": True}))
    if status == 404:
        return "already gone"
    if status in (200, 201, 202, 204):
        if _wait_gone(nbi, token, NS_PATH, identifier, wait):
            return "terminated"
        reason = "termination did not finish within " + str(wait) + " s"
    else:
        reason = _fail("terminate", status, text).args[0]
    if not force:
        raise NBIError("NS " + identifier + ": " + reason + "; rerun with --force to delete the record anyway")
    status, text = _delete(nbi, token, NS_CONTENT + "/" + identifier, force=True)
    if status not in ACCEPTED + (404,):
        raise _fail("NS " + identifier + " forced removal", status, text)
    if not _wait_gone(nbi, token, NS_PATH, identifier, wait):
        raise NBIError("NS " + identifier + " is still present after a forced removal")
    return "force-removed (" + reason + ")"


def remove_object(nbi, token, label, path, identifier, wait, force):
    status, text = _delete(nbi, token, path + "/" + identifier)
    forced = False
    if status not in ACCEPTED + (404,):
        if not force:
            raise NBIError(_fail("delete " + label + " " + identifier, status, text).args[0] + "; rerun with --force to override")
        status, text = _delete(nbi, token, path + "/" + identifier, force=True)
        forced = True
        if status not in ACCEPTED + (404,):
            raise _fail("forced delete of " + label + " " + identifier, status, text)
    if status == 404:
        return "already gone"
    if not _wait_gone(nbi, token, path, identifier, wait):
        raise NBIError(label + " " + identifier + " is still present after " + str(wait) + " s")
    return "force-removed" if forced else "removed"


def remove_catalogue_item(nbi, token, label, path, identifier):
    status, text = _delete(nbi, token, path + "/" + identifier)
    if status == 409:
        return "kept (still in use)"
    if status not in ACCEPTED + (404,):
        raise _fail("delete " + label + " " + identifier, status, text)
    return "removed" if status != 404 else "already gone"


def teardown(nbi, token, cluster_name, apply=False, force=False, wait=300, descriptor_dir=None, repo_name=None, out=print):
    plan = plan_teardown(nbi, token, cluster_name, descriptor_dir, repo_name)
    lines = describe_plan(plan)
    if not lines:
        out("nothing to remove for cluster " + cluster_name)
        return
    out(("Teardown plan for " if apply else "DRY RUN (nothing is changed; add --apply). Plan for ") + "cluster " + cluster_name + ":")
    for line in lines:
        out("  " + line)
    if not apply:
        return
    for row in plan["ns"]:
        out("NS " + _identifier(row) + ": " + remove_ns(nbi, token, row, wait, force))
    if plan["cluster"]:
        out("cluster " + _identifier(plan["cluster"]) + ": " + remove_object(nbi, token, "Kubernetes cluster", CLUSTER_PATH, _identifier(plan["cluster"]), wait, force))
    if plan["vim"]:
        out("VIM " + _identifier(plan["vim"]) + ": " + remove_object(nbi, token, "VIM account", VIM_PATH, _identifier(plan["vim"]), wait, force))
    kept = False
    for key, label, path in (("nsd", "NS descriptor", NSD_PATH + "_content"), ("vnfd", "VNF descriptor", VNFD_PATH + "_content"), ("repo", "Helm repository", REPO_PATH)):
        if plan[key]:
            if key == "repo" and kept:
                out(label + " " + _identifier(plan[key]) + ": kept (the descriptors that remain use it)")
                continue
            outcome = remove_catalogue_item(nbi, token, label, path, _identifier(plan[key]))
            kept = kept or outcome.startswith("kept")
            out(label + " " + _identifier(plan[key]) + ": " + outcome)
    left = describe_plan(plan_teardown(nbi, token, cluster_name))
    if left:
        raise NBIError("objects of cluster " + cluster_name + " are still present after the teardown: " + "; ".join(left))
    out("teardown of cluster " + cluster_name + " complete")


def inventory(nbi, token, out=print):
    for label, path, fields in (
        ("VIM accounts", VIM_PATH, ("name",)), ("K8s clusters", CLUSTER_PATH, ("name", "vim_account")),
        ("NS instances", NS_PATH, ("name", "nsState", "datacenter")), ("NS descriptors", NSD_PATH, ("id",)),
        ("VNF descriptors", VNFD_PATH, ("id",)), ("Helm repositories", REPO_PATH, ("name", "url")),
    ):
        rows = _all(nbi, token, path)
        out(label + " (" + str(len(rows)) + ")")
        for row in rows:
            out("  " + _identifier(row) + "  " + "  ".join(key + "=" + str(row.get(key)) for key in fields if row.get(key) is not None))


def write_env(name, value, environ):
    """Append NAME=value to the GitHub environment file. Values are restricted to a safe alphabet (no newlines)."""
    if not ENV_KEY.fullmatch(name) or not isinstance(value, str) or not ENV_VALUE.fullmatch(value):
        raise ValueError("refusing to export an unsafe environment value")
    path = environ.get("GITHUB_ENV")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(name + "=" + value + "\n")


def _setting(environ, name):
    value = environ.get(name, "")
    if not value:
        raise ValueError(name + " is required")
    return value


def main(argv=None, runner=run_bounded, environ=None):
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(prog="odim_osm")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login")
    vim = commands.add_parser("vim"); vim.add_argument("--name", required=True)
    cluster = commands.add_parser("cluster"); cluster.add_argument("--name", required=True); cluster.add_argument("--vim-id", required=True); cluster.add_argument("--kubeconfig", required=True)
    pack = commands.add_parser("onboard"); pack.add_argument("--repo-name", required=True); pack.add_argument("--repo-url", required=True); pack.add_argument("--descriptor-dir", required=True)
    ns = commands.add_parser("ns-create"); ns.add_argument("--config", required=True); ns.add_argument("--vim-id", required=True); ns.add_argument("--nsd-id", required=True); ns.add_argument("--ns-name", default="free5gc")
    tear = commands.add_parser("teardown"); tear.add_argument("--cluster-name", required=True); tear.add_argument("--apply", action="store_true"); tear.add_argument("--force", action="store_true"); tear.add_argument("--wait", type=int, default=300); tear.add_argument("--descriptor-dir"); tear.add_argument("--repo-name")
    commands.add_parser("inventory")
    args = parser.parse_args(argv)
    secrets = [environ.get("OSM_PASSWORD", ""), environ.get("OSM_TOKEN", "")]
    started = time.monotonic()
    try:
        nbi = NBI(_setting(environ, "OSM_HOSTNAME"), _setting(environ, "OSM_CA_FILE"), runner=runner)
        if args.command == "login":
            token = login(nbi, _setting(environ, "OSM_USER"), _setting(environ, "OSM_PASSWORD"), _setting(environ, "OSM_PROJECT"))
            print("::add-mask::" + token)
            write_env("OSM_TOKEN", token, environ)
            print("OSM login succeeded")
            return 0
        token = _setting(environ, "OSM_TOKEN")
        if args.command == "vim":
            identifier = create_vim(nbi, token, args.name)
            write_env("VIM_ID", identifier, environ); print("VIM account created: " + identifier)
        elif args.command == "cluster":
            import yaml
            with open(args.kubeconfig, encoding="utf-8") as stream:
                kubeconfig = yaml.safe_load(stream)
            identifier = register_cluster(nbi, token, args.name, args.vim_id, kubeconfig)
            write_env("K8S_CLUSTER_ID", identifier, environ); print("Kubernetes cluster registered: " + identifier)
        elif args.command == "onboard":
            print("Helm repository " + args.repo_name + ": " + ensure_repo(nbi, token, args.repo_name, args.repo_url))
            for kind, suffix in (("vnfd", "_vnfd.yaml"), ("nsd", "_nsd.yaml")):
                names = sorted(name for name in os.listdir(args.descriptor_dir) if name.endswith(suffix))
                if len(names) != 1:
                    raise ValueError("expected exactly one *" + suffix + " in " + args.descriptor_dir)
                with open(os.path.join(args.descriptor_dir, names[0]), encoding="utf-8", newline="") as stream:
                    text = stream.read()
                identifier, state = onboard(nbi, token, kind, text)
                print(kind + " " + descriptor_id(text, kind) + ": " + state + " (" + identifier + ")")
                if kind == "nsd":
                    write_env("NSD_ID", identifier, environ)
        elif args.command == "teardown":
            if not 1 <= args.wait <= 3600:
                raise ValueError("--wait must be between 1 and 3600 seconds")
            if not NAME.fullmatch(args.cluster_name):
                raise ValueError("invalid cluster name")
            teardown(nbi, token, args.cluster_name, args.apply, args.force, args.wait, args.descriptor_dir, args.repo_name)
        elif args.command == "inventory":
            inventory(nbi, token)
        elif args.command == "ns-create":
            import yaml
            with open(args.config, encoding="utf-8") as stream:
                config = yaml.safe_load(stream) or {}
            identifier = create_ns(nbi, token, args.nsd_id, args.vim_id, config, args.ns_name)
            write_env("NS_INSTANCE_ID", identifier, environ); print("NS instance created: " + identifier)
        print("elapsed_s=" + str(round(time.monotonic() - started, 1)))
        return 0
    except NBIError as error:
        message = str(error)
        for secret in secrets:
            if secret:
                message = message.replace(secret, "***")
        print("ERROR: " + message, file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print("ERROR: invalid configuration or input (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
