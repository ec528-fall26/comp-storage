#!/usr/bin/env python3
"""A stand-in for kubectl that runs infra/rook.sh against the one-host Ceph cluster.

Not a test of Kubernetes: a test of everything around it. Rook's toolbox is the real
`ceph` command on infra/onehost.sh's cluster (Ceph 19.2.3), whose CRUSH hosts n0..n2
play the storage nodes; the mon endpoints are that cluster's, in Rook's format. Objects
that rook.sh applies are kept as JSON, and its pods become local processes that run
exactly the containers' commands and environment from the manifests, with the config
projected into /etc/cephdag as the pods would see it. What is emulated: scheduling, host
networking (each storage node is a loopback address), and the init container (the code
is unpacked, the wheels come from the one-host venv instead of PyPI). The ingest Job
reads the DROID fixture from a local directory instead of GCS.

    export KUBECTL="python3 tests/rook_emulation.py"     (from cephdag/, as root)
    infra/rook.sh up && infra/rook.sh ingest 217 && infra/rook.sh api && infra/rook.sh demo
"""

import base64
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import time

ONEHOST = Path(os.environ.get("ONEHOST_DIR", "/var/tmp/cephdag-onehost"))
STATE = Path(os.environ.get("EMULATION_DIR", "/var/tmp/rook-emulation"))
PYTHON = str(ONEHOST / "venv" / "bin" / "python")
CEPH = ["python3.12", shutil.which("ceph") or "/usr/bin/ceph", "--conf", str(ONEHOST / "ceph.conf")]
CEPH += ["--admin-socket", ""]  # several toolbox calls at once must not share a socket
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "droid-mini.tfrecord"
NODES = {
    "cstore/role=storage": [(f"n{i}", f"127.0.2.{1 + i}") for i in range(3)],
    "cstore/role=compute": [("compute", "127.0.0.1")],
}
IMAGE = "quay.io/ceph/ceph:v19.2.3"


def objects():
    path = STATE / "objects.json"
    return json.loads(path.read_text()) if path.exists() else {}


def save(store):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "objects.json").write_text(json.dumps(store, indent=1))


def key(kind, name):
    return f"{kind.lower()}/{name}"


def jsonpath(value, path):
    """The few JSONPath forms rook.sh uses: {.a.b}, {.items[0].a}, {.data.x\\.y}."""
    path = path.strip("{}").lstrip(".")
    parts = []
    current = ""
    escape = False
    for char in path:
        if escape:
            current += char
            escape = False
        elif char == "\\":
            escape = True
        elif char == ".":
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    for part in parts:
        if "[" in part:
            name, index = part[:-1].split("[")
            value = value[name][int(index)]
        else:
            value = value.get(part) if isinstance(value, dict) else None
        if value is None:
            return ""
    return value if isinstance(value, str) else json.dumps(value)


def from_files(kind, name, files):
    data, binary = {}, {}
    for spec in files:
        path = Path(spec.split("=", 1)[-1])
        raw = path.read_bytes()
        if kind == "Secret":
            data[path.name] = base64.b64encode(raw).decode()
            continue
        try:
            data[path.name] = raw.decode()
        except UnicodeDecodeError:
            binary[path.name] = base64.b64encode(raw).decode()
    obj = {"apiVersion": "v1", "kind": kind, "metadata": {"name": name}, "data": data}
    if binary:
        obj["binaryData"] = binary
    return obj


def project_config(store):
    """/etc/cephdag as the pods' projected volume would show it."""
    target = Path("/etc/cephdag")
    target.mkdir(parents=True, exist_ok=True)
    config = store.get(key("ConfigMap", "cephdag-config"), {}).get("data", {})
    for name, text in config.items():
        (target / name).write_text(text)
    secret = store.get(key("Secret", "cephdag-ceph"), {}).get("data", {})
    for name, text in secret.items():
        (target / name).write_bytes(base64.b64decode(text))


def pods_of(store, obj):
    """(pod name, node name) for each pod a workload would run."""
    kind, name = obj["kind"], obj["metadata"]["name"]
    spec = obj["spec"]["template"]["spec"]
    selector = "{}={}".format(*next(iter(spec["nodeSelector"].items())))
    nodes = [node for node, _ in NODES.get(selector, [])]
    if kind == "DaemonSet":
        return [(f"{name}-{node}", node) for node in nodes]
    if kind == "StatefulSet":
        return [(f"{name}-{i}", nodes[0]) for i in range(obj["spec"]["replicas"])]
    return [(f"{name}-emulated", nodes[0])]


def start(store, obj, extra=()):
    """Run each pod: unpack the code (the init container), then the main command."""
    project_config(store)
    code = base64.b64decode(store[key("ConfigMap", "cephdag-code")]["binaryData"]["code.tgz"])
    spec = obj["spec"]["template"]["spec"]
    container = spec["containers"][0]
    pids = {}
    for pod, node in pods_of(store, obj):
        app = STATE / "pods" / pod / "app"
        shutil.rmtree(app.parent, ignore_errors=True)
        app.mkdir(parents=True)
        (app / "code.tgz").write_bytes(code)
        with tarfile.open(app / "code.tgz") as archive:
            archive.extractall(app, filter="data")
        # A pod has no proxy settings.
        env = {
            name: value
            for name, value in os.environ.items()
            if name.lower() not in ("http_proxy", "https_proxy")
        }
        for item in container.get("env", []):
            if "value" in item:
                env[item["name"]] = item["value"]
            elif item["valueFrom"]["fieldRef"]["fieldPath"] == "spec.nodeName":
                env[item["name"]] = node
            else:
                env[item["name"]] = pod
        # /app in the manifests is the pod's own directory here.
        env["PYTHONPATH"] = str(app)
        command = [PYTHON if part == "python3" else part for part in container["command"]]
        command = [part.replace("/app", str(app)) for part in command] + list(extra)
        log = open(app.parent / "log", "ab")
        # The exit status outlives this kubectl process in a file, for a Job's status.
        wrapped = ["/bin/sh", "-c", '"$@"; echo $? > "$0"', str(app.parent / "exit"), *command]
        process = subprocess.Popen(
            wrapped, cwd=app, env=env, stdout=log, stderr=log, start_new_session=True
        )
        pids[pod] = {"pid": process.pid, "node": node, "app": str(app)}
    return pids


def stop(entry):
    for pod in entry.get("pods", {}).values():
        try:
            os.killpg(pod["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"


def apply(store):
    document = json.load(sys.stdin)
    items = document["items"] if document.get("kind") == "List" else [document]
    for obj in items:
        name = key(obj["kind"], obj["metadata"]["name"])
        old = store.get(name)
        store[name] = obj
        if obj["kind"] in ("DaemonSet", "StatefulSet", "Deployment", "Job"):
            if old and old["kind"] != "Job" and old.get("spec") == obj.get("spec"):
                obj["pods"] = old["pods"]  # as in Kubernetes: same pod template, pods keep running
                print(f"{obj['kind'].lower()}/{obj['metadata']['name']} unchanged")
                continue
            if old:
                stop(old)
            extra = ["--source-dir", str(STATE / "shards")] if obj["kind"] == "Job" else ()
            if obj["kind"] == "Job":
                (STATE / "shards").mkdir(parents=True, exist_ok=True)
                for shard in (217, 218, 219):
                    target = STATE / "shards" / f"droid_101-train.tfrecord-{shard:05d}-of-02048"
                    if not target.exists():
                        shutil.copy(FIXTURE, target)
            obj["pods"] = start(store, obj, extra)
        print(f"{obj['kind'].lower()}/{obj['metadata']['name']} configured")
    save(store)


def workload(store, ref):
    kind, _, name = ref.partition("/")
    kinds = {
        "daemonset": "DaemonSet",
        "statefulset": "StatefulSet",
        "deployment": "Deployment",
        "deploy": "Deployment",
        "job": "Job",
        "ds": "DaemonSet",
        "sts": "StatefulSet",
    }
    return store.get(key(kinds[kind], name))


def main(argv):
    args = list(argv)
    namespace = None
    if args[:1] == ["-n"]:
        namespace, args = args[1], args[2:]
    if "-n" in args:
        at = args.index("-n")
        namespace = args[at + 1]
        del args[at : at + 2]
    store = objects()
    verb = args[0]
    if verb == "exec" and namespace == "rook-ceph":
        return subprocess.call(CEPH + args[args.index("--") + 2 :])
    if verb == "get" and args[1] == "cephcluster":
        if "jsonpath" in " ".join(args):
            print(IMAGE, end="")
        else:
            print("NAME        PHASE   HEALTH\nrook-ceph   Ready   HEALTH_OK")
        return 0
    if verb == "get" and args[1] == "nodes":
        selector = args[args.index("-l") + 1]
        items = [
            {
                "metadata": {"name": name},
                "status": {"addresses": [{"type": "InternalIP", "address": ip}]},
            }
            for name, ip in NODES.get(selector, [])
        ]
        print(json.dumps({"items": items}))
        return 0
    if verb == "get" and args[1] == "configmap" and args[2] == "rook-ceph-mon-endpoints":
        print("a=127.0.0.1:6789", end="")
        return 0
    if verb == "create" and "--dry-run=client" in args:
        if args[1] == "namespace":
            print(
                json.dumps({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": args[2]}})
            )
            return 0
        files = [arg.split("=", 1)[1] for arg in args if arg.startswith("--from-file=")]
        if args[1] == "secret":
            print(json.dumps(from_files("Secret", args[3], files)))
        else:
            print(json.dumps(from_files("ConfigMap", args[2], files)))
        return 0
    if verb == "apply":
        apply(store)
        return 0
    kinds = {
        "configmap": "ConfigMap",
        "deployment": "Deployment",
        "job": "Job",
        "daemonset": "DaemonSet",
        "statefulset": "StatefulSet",
    }
    if verb == "get" and args[1] in kinds:
        kind = kinds[args[1]]
        obj = store.get(key(kind, args[2]))
        if obj is None:
            print(
                f'Error from server (NotFound): {args[1]}s "{args[2]}" not found', file=sys.stderr
            )
            return 1
        if kind == "Job":
            exit_file = STATE / "pods" / next(iter(obj["pods"])) / "exit"
            code = exit_file.read_text().strip() if exit_file.exists() else ""
            obj["status"] = {} if not code else ({"succeeded": 1} if code == "0" else {"failed": 1})
        for arg in args:
            if arg.startswith("jsonpath="):
                print(jsonpath(obj, arg.split("=", 1)[1]), end="")
        return 0
    if verb == "patch":
        obj = store[key("ConfigMap", args[2])]
        obj["data"].update(json.loads(args[args.index("-p") + 1])["data"])
        save(store)
        return 0
    if verb == "rollout":
        for ref in [arg for arg in args[2:] if "/" in arg]:
            entry = workload(store, ref)
            if entry is None:
                return 1
            if args[1] == "restart":
                stop(entry)
                entry["pods"] = start(store, entry)
                save(store)
            else:
                time.sleep(3)
                for pod, info in entry["pods"].items():
                    if not alive(info["pid"]):
                        log = (STATE / "pods" / pod / "log").read_text()[-2000:]
                        print(f"pod {pod} exited:\n{log}", file=sys.stderr)
                        return 1
                print(f"{ref} successfully rolled out")
        return 0
    if verb == "exec":
        entry = workload(store, args[1])
        pod = next(iter(entry["pods"].values()))
        command = args[args.index("--") + 1 :]
        command = [PYTHON if part == "python3" else part for part in command]
        env = {
            name: value
            for name, value in os.environ.items()
            if name.lower() not in ("http_proxy", "https_proxy")
        }
        env["PYTHONPATH"] = pod["app"]
        return subprocess.call(command, cwd=pod["app"], env=env)
    if verb == "wait":
        return 0
    if verb == "logs":
        entry = workload(store, args[-1])
        pod, info = next(iter(entry["pods"].items()))
        while alive(info["pid"]):
            time.sleep(0.5)
        sys.stdout.write((STATE / "pods" / pod / "log").read_text())
        return 0
    if verb == "get" and args[1] == "pods":
        for entry in store.values():
            for pod, info in entry.get("pods", {}).items():
                print(
                    f"{pod:32s} {'Running' if alive(info['pid']) else 'Exited':8s} node {info['node']}"
                )
        return 0
    if verb == "delete" and args[1] == "namespace":
        for entry in store.values():
            stop(entry)
        shutil.rmtree(STATE, ignore_errors=True)
        return 0
    print(f"rook_emulation: unsupported: kubectl {' '.join(argv)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
