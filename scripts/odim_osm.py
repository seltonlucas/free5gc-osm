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
