"""The HTTP API: a serverless front door to the multi-node scheduler.

A request names a function over DROID datasets already ingested in the cluster. The API
builds the task graph, the coordinator places every task and every output with the
requested policy, and the workers run beside the data. No data passes through the API.

    python3 -m cephdag.api --mode cs:CLUSTER.json:MODELS.json \\
        --datasets droid-128-00017,droid-128-00018 [--host 127.0.0.1] [--port 8000]

    POST   /jobs       {"keywords": ["put", "mug"]}                       202 {"job_id", ...}
                       {"function": "preprocess", "policy": "heft"}
                       {"function": "slice-preprocess", "keywords": ["mug"], "resolution": 64}
    GET    /jobs/<id>  queued | running | done | failed; the run's measurements when done
    GET    /jobs       every job, newest first
    DELETE /jobs/<id>  remove the stored outputs of a finished job
    GET    /cluster    modes, nodes, served datasets, policies
    GET    /health

Request fields (all but `keywords` optional):

    function    slice | preprocess | slice-preprocess (default slice, given keywords)
    keywords    words that every kept episode's instruction contains (slice functions)
    datasets    served datasets to read (default: all of them)
    policy      a scheduler name, see cephdag.policies (default: --policy)
    mode        a mode given with --mode, e.g. cs or disagg (default: the first)
    resolution  frame size of the preprocessing pipeline (default: the ingest bound)
    fused       run the pipeline as one droid_fused task per partition
    verify      check the outputs independently after the run (reads them back)
    keep        final (default) removes intermediate objects after the run; all keeps them

Jobs run one at a time, in order: a worker holds one task, and the coordinator requires
idle workers. A mode's workers must be running; the lab runs one mode at a time
(infra/lab.py mode). Standard library only, so the API runs in the lab image.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import queue
import re
import threading
import time
import uuid

from . import coordinator, droid
from .client import Client
from .cluster import Cluster
from .graph import ObjectRef, ref_from_dict
from .policies import FIXED, make_policy

FUNCTIONS = ("slice", "preprocess", "slice-preprocess")
FIELDS = {
    "function",
    "keywords",
    "datasets",
    "policy",
    "mode",
    "resolution",
    "fused",
    "verify",
    "keep",
}
KEEP = ("final", "all")
MAX_BODY = 64 * 2**10
JOB_ID = re.compile(r"[a-z]+-[0-9a-f]{12}")
DYNAMIC_POLICIES = (r"beam-\d{1,3}", r"native-mcts-(heuristic|uniform)-\d{1,6}")
MIN_RESOLUTION = 16


class RequestError(ValueError):
    """A request the API refuses, with the HTTP status to answer."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def known_policy(name):
    return name in FIXED or any(re.fullmatch(pattern, name) for pattern in DYNAMIC_POLICIES)


def workloads():
    """The graph builders, imported on first use: they live with the experiments."""
    from experiments import droid_workload

    return droid_workload


class Mode:
    """One way of running the cluster: its client (cluster file, models, store) by name."""

    def __init__(self, name, client):
        self.name = name
        self.client = client

    def describe(self):
        cluster = self.client.cluster
        return {
            "name": self.name,
            "nodes": [
                {
                    "node": index,
                    "stores": node.pool is not None,
                    "computes": node.worker is not None,
                }
                for index, node in enumerate(cluster.nodes)
            ],
            "storage_nodes": len(cluster.storage_nodes),
            "worker_nodes": len(cluster.worker_nodes),
        }


class Service:
    """Accepts requests, runs them one at a time and keeps their records.

    `modes` is a list of Mode, the first the default; all of them must see the same
    datasets (one Ceph cluster, run with or without workers on the storage nodes).
    """

    def __init__(
        self,
        modes,
        datasets,
        *,
        policy="data-local",
        state_dir=None,
        timeout=7200,
    ):
        if not modes:
            raise ValueError("the API needs at least one mode")
        if not known_policy(policy):
            raise ValueError(f"unknown default policy {policy}")
        self.modes = {mode.name: mode for mode in modes}
        self.default_mode = modes[0].name
        self.datasets = tuple(datasets)
        if not self.datasets:
            raise ValueError("the API needs at least one dataset to serve")
        self.policy = policy
        self.timeout = timeout
        self.state_dir = Path(state_dir) if state_dir else None
        if self.state_dir:
            self.state_dir.mkdir(parents=True, exist_ok=True)
        self.jobs = {}
        self.lock = threading.Lock()
        self.queue = queue.Queue()
        self.partitions = {}
        self.runner = threading.Thread(target=self._run_forever, daemon=True)
        self.runner.start()

    # Requests -----------------------------------------------------------------------------

    def parse(self, body):
        """The normalized request, or RequestError(400) saying what is wrong with it."""
        if not isinstance(body, dict):
            raise RequestError(400, "the request body must be a JSON object")
        unknown = sorted(set(body) - FIELDS)
        if unknown:
            raise RequestError(400, f"unknown fields: {', '.join(unknown)}")
        function = body.get("function", "slice" if "keywords" in body else None)
        if function not in FUNCTIONS:
            raise RequestError(400, f"function must be one of {', '.join(FUNCTIONS)}")
        request = {"function": function}
        if function.startswith("slice"):
            if "keywords" not in body:
                raise RequestError(400, f"{function} needs keywords")
            try:
                request["keywords"] = droid.normalize_keywords(body["keywords"])
            except ValueError as error:
                raise RequestError(400, str(error)) from None
        elif "keywords" in body:
            raise RequestError(400, "keywords apply only to slice and slice-preprocess")
        datasets = body.get("datasets", list(self.datasets))
        if (
            not isinstance(datasets, list)
            or not datasets
            or not all(isinstance(name, str) for name in datasets)
        ):
            raise RequestError(400, "datasets must be a nonempty list of dataset names")
        missing = [name for name in datasets if name not in self.datasets]
        if missing:
            raise RequestError(404, f"not served here: {', '.join(missing)}")
        request["datasets"] = list(dict.fromkeys(datasets))
        policy = body.get("policy", self.policy)
        if not isinstance(policy, str) or not known_policy(policy):
            raise RequestError(400, f"unknown policy {policy!r}; see GET /cluster")
        request["policy"] = policy
        mode = body.get("mode", self.default_mode)
        if mode not in self.modes:
            raise RequestError(400, f"mode must be one of {', '.join(self.modes)}")
        request["mode"] = mode
        for flag in ("fused", "verify"):
            if not isinstance(body.get(flag, False), bool):
                raise RequestError(400, f"{flag} must be true or false")
        if body.get("fused") and function == "slice":
            raise RequestError(400, "fused applies only to the preprocessing functions")
        request["fused"] = body.get("fused", False)
        request["verify"] = body.get("verify", False)
        keep = body.get("keep", "final")
        if keep not in KEEP:
            raise RequestError(400, f"keep must be one of {', '.join(KEEP)}")
        request["keep"] = keep
        if function != "slice":
            request["resolution"] = self._resolution(body.get("resolution"), request)
        elif "resolution" in body:
            raise RequestError(400, "resolution applies only to the preprocessing functions")
        return request

    def _resolution(self, value, request):
        bound = min(
            self._index(request["mode"], name)["resolution_bound"] for name in request["datasets"]
        )
        if value is None:
            return bound
        if isinstance(value, bool) or not isinstance(value, int):
            raise RequestError(400, "resolution must be an integer")
        if not MIN_RESOLUTION <= value <= bound:
            raise RequestError(
                400,
                f"resolution must be between {MIN_RESOLUTION} and {bound}, "
                "the bound the datasets were partitioned for",
            )
        return value

    def _index(self, mode, name):
        client = self.modes[mode].client
        try:
            return client.store.get_manifest(
                client.cluster.metadata_pool, f"datasets/{name}/droid.json"
            )
        except client.store.not_found:
            raise RequestError(404, f"dataset {name} is not in the cluster") from None

    def submit(self, body):
        request = self.parse(body)
        prefix = "slice" if request["function"] == "slice" else "prep"
        job_id = f"{prefix}-{uuid.uuid4().hex[:12]}"
        job = {
            "job_id": job_id,
            "status": "queued",
            "request": request,
            "submitted_at": now_iso(),
        }
        with self.lock:
            self.jobs[job_id] = job
            position = sum(
                1 for other in self.jobs.values() if other["status"] in ("queued", "running")
            )
        self.queue.put(job_id)
        return {"job_id": job_id, "status": "queued", "position": position, **request}

    def get(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise RequestError(404, f"no job {job_id!r}")
            return public(job)

    def list(self):
        with self.lock:
            # Insertion order is submission order.
            return {"jobs": [public(job, brief=True) for job in reversed(list(self.jobs.values()))]}

    def delete(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise RequestError(404, f"no job {job_id!r}")
            if job["status"] not in ("done", "failed"):
                raise RequestError(409, f"job {job_id} is {job['status']}; wait until it finishes")
            if job.get("outputs_removed") or job["status"] == "failed":
                return public(job)
        client = self.modes[job["request"]["mode"]].client
        removed = 0
        for output in job["final_outputs"]:
            client.store.remove_generated(ref_from_dict(output), job["run_id"])
            removed += output["size"]
        with self.lock:
            job.update(outputs_removed=True, removed_bytes=removed)
            self._persist(job)
            return public(job)

    def describe(self):
        return {
            "modes": [mode.describe() for mode in self.modes.values()],
            "default_mode": self.default_mode,
            "datasets": list(self.datasets),
            "functions": list(FUNCTIONS),
            "policies": [
                *FIXED,
                "beam-<width>",
                "native-mcts-heuristic-<n>",
                "native-mcts-uniform-<n>",
            ],
            "default_policy": self.policy,
        }

    # Execution ----------------------------------------------------------------------------

    def _run_forever(self):
        while True:
            job_id = self.queue.get()
            with self.lock:
                job = self.jobs[job_id]
                job.update(status="running", started_at=now_iso())
            try:
                outcome = self._execute(job["request"])
            except Exception as error:
                outcome = {"status": "failed", "error": f"{type(error).__name__}: {error}"}
            with self.lock:
                job.update(outcome, finished_at=now_iso())
                self._persist(job)

    def _execute(self, request):
        client = self.modes[request["mode"]].client
        build = time.perf_counter()
        graph, wave = self._graph(client, request)
        build_seconds = time.perf_counter() - build
        # Fail fast, before any task runs, on a policy or a mode that cannot run now.
        make_policy(request["policy"])
        check_workers(client, request["mode"])
        result = coordinator.run(
            graph,
            client.models,
            request["policy"],
            cluster=client.cluster,
            store=client.store,
            transport=client.transport,
            timeout=self.timeout,
        )
        summary = summarize(graph, result, client.cluster)
        summary["graph_build_seconds"] = build_seconds
        details = self._function_summary(client, request, graph, result, wave)
        removed = 0
        if request["keep"] == "final":
            removed = remove_intermediate(client.store, graph, result)
        return {
            "status": "done",
            "run_id": result["run_id"],
            **summary,
            **details,
            "intermediate_bytes_removed": removed,
            "final_outputs": result["final_outputs"],
        }

    def _graph(self, client, request):
        droid_workload = workloads()
        partitions = []
        for name in request["datasets"]:
            partitions += droid_workload.load_partitions(client, [name])
        (wave,) = droid_workload.waves(partitions, math.inf)
        function = request["function"]
        if function == "slice":
            graph = droid_workload.build_slice_graph(wave.dataset, request["keywords"])
        elif function == "slice-preprocess":
            graph = droid_workload.build_slice_graph(
                wave.dataset,
                request["keywords"],
                request["resolution"],
                wave.steps,
                request["fused"],
            )
        elif request["fused"]:
            graph = droid_workload.build_fused_graph(
                wave.dataset, request["resolution"], wave.steps
            )
        else:
            graph = droid_workload.build_graph(wave.dataset, request["resolution"], wave.steps)
        return graph, wave

    def _function_summary(self, client, request, graph, result, wave):
        droid_workload = workloads()
        details = {}
        if request["function"].startswith("slice"):
            details.update(
                droid_workload.slice_summary(client.store, result, graph, verify=request["verify"])
            )
        if request["function"] != "slice":
            details.update(pipeline_outputs(graph, result))
            if request["verify"]:
                details["verification"] = droid_workload.verify(
                    client.store, result, graph, request["resolution"]
                )
        details["datasets_bytes"] = sum(ref.size for ref in wave.dataset.shards)
        return details

    def _persist(self, job):
        if self.state_dir:
            path = self.state_dir / f"{job['job_id']}.json"
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(job, indent=1, sort_keys=True))
            os.replace(temporary, path)


def check_workers(client, mode):
    """Raise unless every worker of `mode` answers; the lab runs one mode at a time."""
    for node in client.cluster.worker_nodes:
        try:
            client.transport.post(node, "state", {"keys": []})
        except Exception as error:
            raise RuntimeError(
                f"worker {node} of mode {mode} ({client.cluster.nodes[node].worker}) does not "
                f"answer: {error}. Is mode {mode} running? (infra/lab.py mode {mode})"
            ) from None


def public(job, brief=False):
    """What GET returns: the record without the output references, which stay internal."""
    hidden = {"final_outputs"}
    if brief:
        keep = (
            "job_id",
            "status",
            "request",
            "submitted_at",
            "finished_at",
            "wall_seconds",
            "error",
        )
        return {key: job[key] for key in keep if key in job}
    return {key: value for key, value in job.items() if key not in hidden}


def summarize(graph, result, cluster):
    """Where every task ran and how many of its bytes crossed between hosts, from the stored
    sizes of its inputs and outputs (each transfer counted once)."""
    pools = cluster.pools
    node_of = {pool: node for node, pool in enumerate(pools) if pool is not None}
    outputs = {
        task_id: [ref_from_dict(output) for output in record["result"]["outputs"]]
        for task_id, record in result["tasks"].items()
    }
    nodes = {}
    read_local = read_remote = write_local = write_remote = 0
    functions = Counter()
    for task_id, record in result["tasks"].items():
        task = graph.tasks[task_id]
        functions[task.function] += 1
        host = cluster.hosts[record["worker"]]
        entry = nodes.setdefault(
            str(record["worker"]),
            {"tasks": 0, "read_local_bytes": 0, "read_remote_bytes": 0, "stored_bytes": 0},
        )
        entry["tasks"] += 1
        for ref in task.inputs:
            stored = ref if isinstance(ref, ObjectRef) else outputs[ref.task][ref.output]
            if node_of[stored.pool] == host:
                entry["read_local_bytes"] += stored.size
                read_local += stored.size
            else:
                entry["read_remote_bytes"] += stored.size
                read_remote += stored.size
        for stored in outputs[task_id]:
            target = nodes.setdefault(
                str(node_of[stored.pool]),
                {"tasks": 0, "read_local_bytes": 0, "read_remote_bytes": 0, "stored_bytes": 0},
            )
            target["stored_bytes"] += stored.size
            if node_of[stored.pool] == host:
                write_local += stored.size
            else:
                write_remote += stored.size
    read = read_local + read_remote
    return {
        "policy": result["scheduler"],
        "storage_backend": result["storage_backend"],
        "tasks": len(graph.tasks),
        "tasks_by_function": dict(sorted(functions.items())),
        "wall_seconds": result["wall_seconds"],
        "planning_seconds": result["scheduler_seconds"],
        "dispatches": result["dispatches"],
        "waits": result["waits"],
        "moved_bytes": read_remote + write_remote,
        "moved_read_bytes": read_remote,
        "moved_write_bytes": write_remote,
        "local_read_fraction": read_local / read if read else 1.0,
        "network_tx_bytes": result["network_tx_bytes"],
        "nodes": dict(sorted(nodes.items(), key=lambda item: int(item[0]))),
        "outputs": len(result["final_outputs"]),
        "output_bytes": sum(output["size"] for output in result["final_outputs"]),
        "outputs_digest": outputs_digest(graph, result),
    }


def outputs_digest(graph, result):
    """One digest of the partition, type and checksum of every final output: equal for two
    runs that produced the same bytes, whatever the policy, mode or placement."""
    finals = sorted(
        (graph.tasks[output["key"].split("/")[2]].partition, output["dtype"], output["sha256"])
        for output in result["final_outputs"]
    )
    return hashlib.sha256(json.dumps(finals).encode()).hexdigest()


def pipeline_outputs(graph, result):
    counts = Counter()
    sizes = Counter()
    for output in result["final_outputs"]:
        counts[output["dtype"]] += 1
        sizes[output["dtype"]] += output["size"]
    return {
        "pipeline_outputs": {
            dtype: {"objects": counts[dtype], "bytes": sizes[dtype]} for dtype in sorted(counts)
        }
    }


def remove_intermediate(store, graph, result):
    """Remove every stored output that another task of the graph consumed; keep the finals."""
    consumed = {
        (ref.task, ref.output)
        for task in graph.tasks.values()
        for ref in task.inputs
        if not isinstance(ref, ObjectRef)
    }
    removed = 0
    for task_id, record in result["tasks"].items():
        for index, output in enumerate(record["result"]["outputs"]):
            if (task_id, index) in consumed:
                store.remove_generated(ref_from_dict(output), result["run_id"])
                removed += output["size"]
    return removed


# HTTP -------------------------------------------------------------------------------------


def handler_for(service):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cephdag-api/1"

        def log_message(self, format, *args):
            pass

        def _answer(self, status, body):
            data = json.dumps(body, indent=1, sort_keys=True).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _route(self, method):
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                if method == "GET" and path == "/health":
                    return self._answer(200, {"ok": True, "backend": "cephdag"})
                if method == "GET" and path == "/cluster":
                    return self._answer(200, service.describe())
                if method == "GET" and path == "/jobs":
                    return self._answer(200, service.list())
                if method == "POST" and path == "/jobs":
                    return self._answer(202, service.submit(self._body()))
                match = re.fullmatch(r"/jobs/([^/]+)", path)
                if match and JOB_ID.fullmatch(match[1]):
                    if method == "GET":
                        return self._answer(200, service.get(match[1]))
                    if method == "DELETE":
                        return self._answer(200, service.delete(match[1]))
                elif match:
                    raise RequestError(404, f"no job {match[1]!r}")
                raise RequestError(404, f"no route {method} {path}")
            except RequestError as error:
                return self._answer(error.status, {"error": str(error)})
            except Exception as error:
                return self._answer(500, {"error": f"{type(error).__name__}: {error}"})

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise RequestError(400, "invalid Content-Length") from None
            if length > MAX_BODY:
                raise RequestError(413, f"request body over {MAX_BODY} bytes")
            try:
                return json.loads(self.rfile.read(length) or b"null")
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise RequestError(400, "the request body is not JSON") from None

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_DELETE(self):
            self._route("DELETE")

        def _not_allowed(self):
            self._answer(405, {"error": f"method {self.command} not allowed"})

        do_PUT = do_PATCH = _not_allowed

    return Handler


def serve(service, host="127.0.0.1", port=8000):
    """A started server (in a daemon thread); call shutdown() to stop it."""
    server = ThreadingHTTPServer((host, port), handler_for(service))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def parse_mode(text):
    """NAME:CLUSTER_FILE:MODELS_FILE"""
    parts = text.split(":")
    if len(parts) != 3 or not all(parts):
        raise argparse.ArgumentTypeError("a mode is NAME:CLUSTER_FILE:MODELS_FILE")
    return parts


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--mode",
        type=parse_mode,
        action="append",
        required=True,
        help="NAME:CLUSTER_FILE:MODELS_FILE; repeat for several, the first is the default",
    )
    parser.add_argument("--datasets", required=True, help="comma-separated ingested DROID datasets")
    parser.add_argument("--policy", default="data-local", help="default scheduler")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--state-dir", type=Path, help="write each finished job's record here")
    parser.add_argument("--functions", nargs="*", default=[], help="extra function modules")
    args = parser.parse_args()
    from .functions import import_modules

    import_modules(args.functions)
    store = None
    modes = []
    for name, cluster_file, models in args.mode:
        client = Client(Cluster.load(cluster_file), models, store=store)
        store = client.store  # one connection to the one Ceph cluster, shared by every mode
        modes.append(Mode(name, client))
    datasets = [name.strip() for name in args.datasets.split(",") if name.strip()]
    service = Service(modes, datasets, policy=args.policy, state_dir=args.state_dir)
    server = ThreadingHTTPServer((args.host, args.port), handler_for(service))
    print(
        f"cephdag API on http://{args.host}:{args.port}: modes {', '.join(service.modes)}, "
        f"{len(datasets)} datasets, default policy {args.policy}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
