"""The final system on a Rook-managed Ceph cluster: configuration and the pods' commands.

infra/rook.sh drives these. On the machine that runs kubectl (standard library only):

    python3 -m experiments.rook ceph-conf --endpoints a=10.0.0.1:6789,b=... --out DIR
    python3 -m experiments.rook config --storage NODE=IP --storage ... --compute IP --out DIR
    python3 -m experiments.rook manifests --image IMAGE --storage-count N > objects.json
    python3 -m experiments.rook ingest-job --image IMAGE --name NAME --shards 550-552 ...

In the pods, which run the Ceph image Rook itself runs (it has python3 and the rados
bindings) with this code and the lab's hash-locked wheels added at start:

    python3 -m experiments.rook setup --code /code/code.tgz   init container: code and wheels
    python3 -m experiments.rook worker --mode cs              a worker; its node from the pod
    python3 -m experiments.rook api                           models, then the API

The Ceph objects (one pool per storage node, pinned to that node's CRUSH host, and the
user client.cephdag allowed only those pools) are made by infra/rook.sh through Rook's
toolbox, with the commands infra/onehost.sh uses; Rook leaves pools it did not create alone.
"""

import argparse
import hashlib
import html.parser
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile
import urllib.parse
import urllib.request

NAMESPACE = "cephdag"
USER = "client.cephdag"
POOL = "cephdag-n{}"
CONFIG = "/etc/cephdag"
APP = "/app"
VENDOR = "/app/vendor"
STORAGE_PORT = 18080
COMPUTE_PORT = 18081
API_PORT = 18000
LOCKS = ("infra/requirements-linux-amd64.lock", "infra/requirements-droid-linux-amd64.lock")
PIP_INDEX = "https://pypi.org/simple/pip/"
LABEL = "app.kubernetes.io/part-of"


# Configuration (kubectl side, standard library only) ---------------------------------------


def mon_hosts(endpoints):
    """Rook's mon endpoints (ConfigMap rook-ceph-mon-endpoints, key `data`), e.g.
    'a=10.0.0.1:6789,b=10.0.0.2:6789', as a mon_host value; the parsing of Rook's toolbox."""
    hosts = [re.sub(r"^[a-z0-9_-]+=", "", entry.strip()) for entry in endpoints.split(",")]
    hosts = [host for host in hosts if host]
    if not hosts or not all(
        re.fullmatch(r"(\[[0-9a-fA-F:]+\]|[0-9.]+):\d+", host) for host in hosts
    ):
        raise ValueError(f"unexpected mon endpoints: {endpoints!r}")
    return ",".join(hosts)


def ceph_conf(endpoints, user=USER, keyring=f"{CONFIG}/keyring"):
    return f"[global]\nmon_host = {mon_hosts(endpoints)}\n\n[{user}]\nkeyring = {keyring}\n"


def keyring(key, user=USER):
    if not re.fullmatch(r"[A-Za-z0-9+/=]{20,}", key):
        raise ValueError("the key does not look like a cephx key")
    return f"[{user}]\n\tkey = {key}\n"


def cluster_files(storage, compute_ip, ceph_conf_path=f"{CONFIG}/ceph.conf", user=USER):
    """cluster-cs.json and cluster-disagg.json for storage nodes [(name, ip)] and one compute
    node: in cs a worker on every storage node; in disagg as many workers on the compute node,
    each on its own port, sharing its interface."""
    common = {
        "metadata_pool": POOL.format(0),
        "ceph_conf": ceph_conf_path,
        "namespace": "cephdag",
        "ceph_name": user,
    }
    cs = [
        {"pool": POOL.format(i), "worker": f"http://{ip}:{STORAGE_PORT}"}
        for i, (_, ip) in enumerate(storage)
    ]
    disagg = [{"pool": POOL.format(i), "worker": None} for i in range(len(storage))]
    disagg += [
        {"pool": None, "worker": f"http://{compute_ip}:{COMPUTE_PORT + i}"}
        for i in range(len(storage))
    ]
    return {"cs": {"nodes": cs, **common}, "disagg": {"nodes": disagg, **common}}


def node_map(storage):
    """Kubernetes node name -> cluster node index of its storage worker."""
    return {name: index for index, (name, _) in enumerate(storage)}


def placement_pattern(count):
    """About half of every dataset's partitions on node 0, the rest spread over the others:
    the skew of the local demo, for a node pattern of experiments.droid_ingest."""
    if count == 1:
        return "0"
    return ",".join(["0"] * (count - 1) + [str(i) for i in range(1, count)])


# Kubernetes objects -------------------------------------------------------------------------


def labels(component):
    return {"app.kubernetes.io/name": f"cephdag-{component}", LABEL: "cephdag"}


def selector(text):
    """'key=value' -> {key: value}"""
    key, equals, value = text.partition("=")
    if not equals or not key:
        raise ValueError(f"a node selector is key=value, not {text!r}")
    return {key: value}


def pod_spec(image, node_selector, command, cpus=None, memory=None, ports=()):
    resources = {}
    if cpus or memory:
        limits = {key: value for key, value in (("cpu", cpus), ("memory", memory)) if value}
        resources = {"requests": dict(limits), "limits": dict(limits)}
    environment = [
        {"name": "PYTHONPATH", "value": f"{VENDOR}:{APP}"},
        {"name": "PYTHONUNBUFFERED", "value": "1"},
        {"name": "OPENBLAS_NUM_THREADS", "value": "1"},
        {"name": "OMP_NUM_THREADS", "value": "1"},
        {"name": "NODE_NAME", "valueFrom": {"fieldRef": {"fieldPath": "spec.nodeName"}}},
        {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
    ]
    mounts = [
        {"name": "app", "mountPath": APP},
        {"name": "config", "mountPath": CONFIG, "readOnly": True},
    ]
    return {
        "nodeSelector": node_selector,
        # Host networking, as Rook runs Ceph: workers reach the OSDs at the nodes' own
        # addresses, the coordinator reaches the workers there, and a worker's interface
        # counters are its node's.
        "hostNetwork": True,
        "dnsPolicy": "ClusterFirstWithHostNet",
        "terminationGracePeriodSeconds": 10,
        "initContainers": [
            {
                "name": "setup",
                "image": image,
                "command": [
                    "/bin/bash",
                    "-c",
                    f"set -e; tar -xzf /code/code.tgz -C {APP}; cd {APP}; "
                    "exec python3 -m experiments.rook setup",
                ],
                "workingDir": APP,
                "volumeMounts": [
                    {"name": "app", "mountPath": APP},
                    {"name": "code", "mountPath": "/code"},
                ],
            }
        ],
        "containers": [
            {
                "name": "main",
                "image": image,
                "command": command,
                "workingDir": APP,
                "env": environment,
                "resources": resources,
                "volumeMounts": mounts,
                "ports": [{"containerPort": port, "name": name} for name, port in ports],
            }
        ],
        "volumes": [
            {"name": "app", "emptyDir": {}},
            {"name": "code", "configMap": {"name": "cephdag-code"}},
            {
                "name": "config",
                "projected": {
                    "sources": [
                        {"configMap": {"name": "cephdag-config"}},
                        {"secret": {"name": "cephdag-ceph"}},
                    ]
                },
            },
        ],
    }


COMPONENTS = ("storage", "compute", "api")


def manifests(
    image,
    storage_count,
    storage_selector="cstore/role=storage",
    compute_selector="cstore/role=compute",
    worker_cpus="2",
    worker_memory="4Gi",
    namespace=NAMESPACE,
    only=COMPONENTS,
):
    """The namespace's workloads, as one List for kubectl apply: a worker on every storage
    node (DaemonSet, mode cs), as many workers on the compute node (StatefulSet, mode
    disagg), and the API on the compute node (Deployment); `only` picks some of them."""
    python = ["python3", "-m", "experiments.rook"]
    storage = {
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {
            "name": "cephdag-storage",
            "namespace": namespace,
            "labels": labels("storage"),
        },
        "spec": {
            "selector": {"matchLabels": labels("storage")},
            "template": {
                "metadata": {"labels": labels("storage")},
                "spec": pod_spec(
                    image,
                    selector(storage_selector),
                    [*python, "worker", "--mode", "cs"],
                    worker_cpus,
                    worker_memory,
                    [("worker", STORAGE_PORT)],
                ),
            },
        },
    }
    compute = {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": {
            "name": "cephdag-compute",
            "namespace": namespace,
            "labels": labels("compute"),
        },
        "spec": {
            "serviceName": "cephdag-compute",
            "replicas": storage_count,
            "podManagementPolicy": "Parallel",
            "selector": {"matchLabels": labels("compute")},
            "template": {
                "metadata": {"labels": labels("compute")},
                "spec": pod_spec(
                    image,
                    selector(compute_selector),
                    [*python, "worker", "--mode", "disagg"],
                    worker_cpus,
                    worker_memory,
                ),
            },
        },
    }
    api = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "cephdag-api", "namespace": namespace, "labels": labels("api")},
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": labels("api")},
            "template": {
                "metadata": {"labels": labels("api")},
                "spec": pod_spec(image, selector(compute_selector), [*python, "api"]),
            },
        },
    }
    chosen = {"storage": storage, "compute": compute, "api": api}
    return {"apiVersion": "v1", "kind": "List", "items": [chosen[name] for name in only]}


def ingest_job(image, name, shards, placement, resolution, compute_selector, namespace=NAMESPACE):
    """A Job on the compute node that streams DROID shards from public GCS (checking their
    MD5) into the storage nodes' pools: experiments.droid_ingest, as in the lab."""
    command = [
        "python3",
        "-m",
        "experiments.droid_ingest",
        "--shards",
        shards,
        "--resolution",
        str(resolution),
        "--placement",
        placement,
        "--cluster",
        f"{CONFIG}/cluster-cs.json",
    ]
    spec = pod_spec(image, selector(compute_selector), command)
    spec["restartPolicy"] = "Never"
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": namespace, "labels": labels("ingest")},
        "spec": {
            "backoffLimit": 0,
            "template": {"metadata": {"labels": labels("ingest")}, "spec": spec},
        },
    }


def code_archive(root):
    """The code the pods run, as one gzipped tar: the cephdag and experiments packages
    (Python files only), the lab's locks, and the client as bin/cstore-client."""
    root = Path(root)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for package in ("cephdag", "experiments"):
            for path in sorted((root / package).rglob("*.py")):
                archive.add(path, str(path.relative_to(root)), recursive=False)
        for lock in LOCKS:
            archive.add(root / lock, lock)
        archive.add(root.parent / "bin" / "cstore-client", "bin/cstore-client")
    return buffer.getvalue()


# In the pods --------------------------------------------------------------------------------


class Links(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links += [value for name, value in attrs if name == "href"]


def locked(lock, name):
    """(version, sha256) of `name` in a hash-locked requirements file."""
    match = re.search(
        rf"^{re.escape(name)}==(\S+) --hash=sha256:([0-9a-f]{{64}})", Path(lock).read_text(), re.M
    )
    if not match:
        raise ValueError(f"{name} is not in {lock}")
    return match[1], match[2]


def bootstrap_pip(lock, directory):
    """The pip wheel of the lock, from PyPI, checked against the lock's hash: the Ceph image
    has python3 but no pip."""
    version, digest = locked(lock, "pip")
    wheel = f"pip-{version}-py3-none-any.whl"
    parser = Links()
    with urllib.request.urlopen(PIP_INDEX, timeout=60) as response:
        parser.feed(response.read().decode())
    urls = [link for link in parser.links if link.split("#")[0].endswith("/" + wheel)]
    if not urls:
        raise RuntimeError(f"{wheel} is not on {PIP_INDEX}")
    url = urllib.parse.urljoin(PIP_INDEX, urls[0].split("#")[0])
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise RuntimeError(f"{wheel} from {url} does not match the lock's hash")
    path = Path(directory) / wheel
    path.write_bytes(data)
    return path


def check_image():
    """The image must be the one the locks are for: CPython 3.9 with the rados bindings."""
    if sys.version_info[:2] != (3, 9):
        raise RuntimeError(
            f"the locks are for CPython 3.9; this image has {sys.version.split()[0]}"
        )
    import rados  # noqa: F401


def install_wheels(app=APP, vendor=VENDOR, python=sys.executable):
    """Install the locked wheels of `app`'s locks into `vendor`, with a pip from PyPI
    checked against the lock."""
    import subprocess
    import tempfile

    locks = [str(Path(app) / lock) for lock in LOCKS]
    with tempfile.TemporaryDirectory() as scratch:
        pip = bootstrap_pip(locks[0], scratch)
        command = [python, "-m", "pip", "install", "--no-cache-dir", "--require-hashes"]
        command += ["--only-binary=:all:", "--target", vendor, "--disable-pip-version-check"]
        for lock in locks:
            command += ["-r", lock]
        subprocess.run(command, check=True, env={**os.environ, "PYTHONPATH": str(pip)})
    print(f"installed the locked wheels into {vendor}", flush=True)


def setup(app=APP):
    """(init container) Check the image, then install the wheels; the code is already in
    `app`."""
    check_image()
    install_wheels(app)


def worker_command(mode, config=CONFIG, environment=os.environ):
    """The worker command line of this pod: on a storage node (mode cs) the node of
    NODE_NAME; on the compute node (mode disagg) the node after the storage nodes given by
    the StatefulSet ordinal of POD_NAME."""
    nodes = json.loads((Path(config) / "nodes.json").read_text())
    if mode == "cs":
        name = environment["NODE_NAME"]
        if name not in nodes:
            raise RuntimeError(f"node {name} is not a storage node of {config}/nodes.json")
        node = nodes[name]
    else:
        ordinal = int(environment["POD_NAME"].rsplit("-", 1)[1])
        if not 0 <= ordinal < len(nodes):
            raise RuntimeError(f"ordinal {ordinal} is beyond the {len(nodes)} compute workers")
        node = len(nodes) + ordinal
    return [
        sys.executable,
        "-m",
        "cephdag.worker",
        "--cluster",
        f"{config}/cluster-{mode}.json",
        "--node",
        str(node),
        "--functions",
        "cephdag.droid",
        "--interface",
        "auto",
    ]


def api_command(config=CONFIG, models_dir="/app/models", port=API_PORT):
    """Write each mode's models (uncalibrated, with the DROID functions' measured costs),
    then the API's command line, serving the datasets in datasets.txt."""
    from dataclasses import replace

    from cephdag.cluster import Cluster
    from cephdag.model import ComputeModel, Models
    from experiments.local_demo import COSTS

    Path(models_dir).mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-m", "cephdag.api"]
    for mode in ("cs", "disagg"):
        cluster = Cluster.load(Path(config) / f"cluster-{mode}.json")
        models = replace(
            Models.uncalibrated(len(cluster.nodes)), compute=ComputeModel(functions=COSTS)
        )
        path = Path(models_dir) / f"models-{mode}.json"
        path.write_text(json.dumps(models.to_dict()))
        command += ["--mode", f"{mode}:{config}/cluster-{mode}.json:{path}"]
    datasets = (Path(config) / "datasets.txt").read_text().strip()
    if not datasets:
        raise RuntimeError("no datasets yet: run infra/rook.sh ingest first")
    command += ["--datasets", datasets, "--host", "127.0.0.1", "--port", str(port)]
    return command + ["--state-dir", "/app/jobs"]


# Command line -------------------------------------------------------------------------------


def parse_storage(text):
    name, equals, ip = text.partition("=")
    if not equals or not name or not re.fullmatch(r"[0-9.]+", ip):
        raise argparse.ArgumentTypeError("a storage node is NAME=IP")
    return name, ip


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    conf = sub.add_parser("ceph-conf", help="ceph.conf and keyring from Rook's mon endpoints")
    conf.add_argument("--endpoints", required=True)
    conf.add_argument("--key", required=True, help="the cephx key of client.cephdag")
    conf.add_argument("--out", type=Path, required=True)
    config = sub.add_parser("config", help="cluster files and the node map")
    config.add_argument("--storage", type=parse_storage, action="append", required=True)
    config.add_argument("--compute", required=True, help="the compute node's address")
    config.add_argument("--out", type=Path, required=True)
    objects = sub.add_parser("manifests", help="the workloads as one JSON List")
    objects.add_argument("--image", required=True)
    objects.add_argument("--storage-count", type=int, required=True)
    objects.add_argument("--storage-selector", default="cstore/role=storage")
    objects.add_argument("--compute-selector", default="cstore/role=compute")
    objects.add_argument("--worker-cpus", default="2")
    objects.add_argument("--worker-memory", default="4Gi")
    objects.add_argument("--only", default=",".join(COMPONENTS), help="e.g. storage,compute")
    job = sub.add_parser("ingest-job", help="the ingest Job as JSON")
    job.add_argument("--image", required=True)
    job.add_argument("--name", required=True)
    job.add_argument("--shards", required=True, help="e.g. 550-552")
    job.add_argument("--placement", required=True)
    job.add_argument("--resolution", type=int, default=128)
    job.add_argument("--compute-selector", default="cstore/role=compute")
    code = sub.add_parser("code", help="the code archive for ConfigMap cephdag-code")
    code.add_argument("--out", type=Path, required=True)
    pattern = sub.add_parser("placement", help="the ingest node pattern for N storage nodes")
    pattern.add_argument("count", type=int)
    sub.add_parser("setup", help="(init container) install the locked wheels")
    worker = sub.add_parser("worker", help="(worker container) run this pod's worker")
    worker.add_argument("--mode", choices=["cs", "disagg"], required=True)
    sub.add_parser("api", help="(API container) write models and run the API")
    args = parser.parse_args()

    if args.action == "ceph-conf":
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "ceph.conf").write_text(ceph_conf(args.endpoints))
        (args.out / "keyring").write_text(keyring(args.key))
    elif args.action == "config":
        args.out.mkdir(parents=True, exist_ok=True)
        for mode, data in cluster_files(args.storage, args.compute).items():
            (args.out / f"cluster-{mode}.json").write_text(json.dumps(data, indent=1))
        (args.out / "nodes.json").write_text(json.dumps(node_map(args.storage), indent=1))
    elif args.action == "manifests":
        objects = manifests(
            args.image,
            args.storage_count,
            args.storage_selector,
            args.compute_selector,
            args.worker_cpus,
            args.worker_memory,
            only=[name for name in args.only.split(",") if name],
        )
        json.dump(objects, sys.stdout, indent=1)
    elif args.action == "ingest-job":
        job = ingest_job(
            args.image,
            args.name,
            args.shards,
            args.placement,
            args.resolution,
            args.compute_selector,
        )
        json.dump(job, sys.stdout, indent=1)
    elif args.action == "code":
        args.out.write_bytes(code_archive(Path(__file__).resolve().parents[1]))
    elif args.action == "placement":
        print(placement_pattern(args.count))
    elif args.action == "setup":
        setup()
    elif args.action == "worker":
        command = worker_command(args.mode)
        print(" ".join(command), flush=True)
        os.execv(command[0], command)
    elif args.action == "api":
        command = api_command()
        print(" ".join(command), flush=True)
        os.execv(command[0], command)


if __name__ == "__main__":
    main()
