"""The whole request path on one machine: HTTP API, scheduler, workers and storage.

    python3 -m experiments.local_demo                 # scripted requests, then a table
    python3 -m experiments.local_demo --serve         # then keep the API up for bin/cstore-client

Builds an in-process cluster of --nodes storage nodes in two modes over one object
store: `cs`, where every storage node also runs a worker, and `disagg`, where the
storage nodes only store and as many compute-only nodes run the workers. DROID episodes
are ingested as datasets with uneven placement (the first node holds about half). The
API from cephdag.api then serves both modes over HTTP on localhost, and the requests
below go through it exactly as bin/cstore-client sends them.

Storage is in memory, not Ceph, and the network is emulated: a worker's read or write of
an object on another node waits size / --link-mbit, one transfer at a time per worker,
without contention. Byte counts are exact (from the stored sizes); times show the
effect of the emulated link only. Measurements on real Ceph are in the design documents.

The input is tests/fixtures/droid-mini.tfrecord (three real DROID 1.0.1 episodes, cut
short) unless --shard names real DROID RLDS shard files.
"""

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import threading
import time
import urllib.request

from cephdag import api
from cephdag.client import Client
from cephdag.cluster import Cluster
from cephdag.model import ComputeModel, FunctionCost, Models
from cephdag.storage import MemoryStore
from cephdag.worker import DurableWorker
from experiments import droid_ingest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "droid-mini.tfrecord"
# Per-function costs measured on the lab VM at 128x128 (tests/test_droid.py, MEASURED).
COSTS = (
    ("decode_resize@1", FunctionCost(0.0, 3.1e-8, 0.0)),
    ("encode_video@1", FunctionCost(0.0, 1.6e-8, 0.0)),
    ("frame_stats@1", FunctionCost(0.0, 8.7e-9, 0.0)),
    ("state_parquet@1", FunctionCost(0.002, 0.0, 0.0)),
)
REQUESTS = (
    ("slice", {"keywords": ["cup"], "mode": "cs", "policy": "data-local"}),
    ("slice", {"keywords": ["cup"], "mode": "disagg", "policy": "fifo-hash"}),
    ("preprocess", {"function": "preprocess", "mode": "cs", "policy": "data-local"}),
    ("preprocess", {"function": "preprocess", "mode": "cs", "policy": "heft"}),
    ("preprocess", {"function": "preprocess", "mode": "disagg", "policy": "fifo-hash"}),
    ("preprocess", {"function": "preprocess", "mode": "disagg", "policy": "heft"}),
    (
        "slice-preprocess",
        {"function": "slice-preprocess", "keywords": ["cup"], "mode": "cs", "policy": "heft"},
    ),
    (
        "slice-preprocess",
        {"function": "slice-preprocess", "keywords": ["cup"], "mode": "disagg", "policy": "heft"},
    ),
)


class NodeStore:
    """One node's view of the shared store: transfers to or from other nodes' pools wait
    for the emulated link; local reads and writes do not."""

    def __init__(self, store, pool, mbit):
        self.store = store
        self.pool = pool
        self.seconds_per_byte = 8 / (mbit * 1e6) if mbit else 0.0
        self.backend = store.backend
        self.not_found = store.not_found

    def _transfer(self, pool, size):
        if pool != self.pool and self.seconds_per_byte:
            time.sleep(size * self.seconds_per_byte)

    def read(self, ref):
        data = self.store.read(ref)
        self._transfer(ref.pool, len(data))
        return data

    def write(self, pool, key, data, dtype="float32", partition=0):
        self._transfer(pool, len(data))
        return self.store.write(pool, key, data, dtype, partition)

    def __getattr__(self, name):
        return getattr(self.store, name)


class InProcessTransport:
    """Delivers the coordinator's requests to in-process workers through a JSON round trip,
    as the HTTP transport would."""

    def __init__(self, workers):
        self.workers = workers

    def post(self, node, path, payload):
        reply = self.workers[node].handle("/" + path, json.loads(json.dumps(payload)))
        return json.loads(json.dumps(reply))


def mode_cluster(storage, disaggregated):
    """Cluster-file entries: storage nodes with a worker each, or storage-only nodes and as
    many compute-only nodes (each on its own emulated host)."""
    if not disaggregated:
        nodes = [
            {"pool": f"node{i}", "worker": f"http://127.0.2.{1 + i}:8080"} for i in range(storage)
        ]
    else:
        nodes = [{"pool": f"node{i}", "worker": None} for i in range(storage)]
        nodes += [{"pool": None, "worker": f"http://127.0.1.{1 + i}:8080"} for i in range(storage)]
    return Cluster.from_dict({"nodes": nodes})


def zero_counters():
    return {"tx": 0, "rx": 0}


def in_process_mode(name, cluster, store, mbit):
    workers = {}
    for node in cluster.worker_nodes:
        own = cluster.nodes[cluster.hosts[node]].pool
        workers[node] = DurableWorker(
            node,
            NodeStore(store, own, mbit),
            cluster.pools,
            counters=zero_counters,
            journal_pool=cluster.journal_pool(node),
        )
    models = replace(Models.uncalibrated(len(cluster.nodes)), compute=ComputeModel(functions=COSTS))
    client = Client(cluster, models, store=store, transport=InProcessTransport(workers))
    return api.Mode(name, client)


def placement(storage, copy):
    """Uneven: every other dataset on node 0, the rest round-robin over the others."""
    if copy % 2 == 0 or storage == 1:
        return (0,)
    return (1 + (copy // 2) % (storage - 1),)


def ingest(client, sources, copies, storage, resolution):
    names = []
    for copy in range(copies):
        path = sources[copy % len(sources)]
        name = f"droid-{resolution}-{copy:05d}"
        with open(path, "rb") as stream:
            droid_ingest.ingest_shard(
                client, stream, path.name, name, resolution, placement(storage, copy)
            )
        names.append(name)
    return names


def http(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=60) as response:
        return json.load(response)


def follow(server, job_id, timeout=1800):
    deadline = time.monotonic() + timeout
    while True:
        status = http("GET", f"{server}/jobs/{job_id}")
        if status["status"] in ("done", "failed"):
            return status
        if time.monotonic() > deadline:
            raise TimeoutError(f"{job_id} still {status['status']}")
        time.sleep(0.05)


def row(label, request, status):
    if status["status"] != "done":
        return [
            label,
            request["mode"],
            request["policy"],
            "failed",
            status.get("error", ""),
            "",
            "",
            "",
            "",
        ]
    kept = status.get("episodes_kept")
    return [
        label,
        request["mode"],
        request["policy"],
        f"{status['wall_seconds']:.2f}",
        f"{status['planning_seconds'] * 1e3:.1f}",
        f"{status['moved_bytes'] / 1e6:.2f}",
        f"{status['local_read_fraction']:.0%}",
        "" if kept is None else f"{kept}/{status['episodes_scanned']}",
        status["outputs_digest"][:12],
    ]


def table(rows):
    header = [
        "request",
        "mode",
        "policy",
        "wall s",
        "plan ms",
        "moved MB",
        "local reads",
        "kept",
        "outputs",
    ]
    widths = [max(len(str(line[i])) for line in [header, *rows]) for i in range(len(header))]
    lines = [header, ["-" * width for width in widths], *rows]
    return "\n".join(
        "  ".join(str(cell).ljust(width) for cell, width in zip(line, widths)).rstrip()
        for line in lines
    )


def run_requests(base, only_mode=None, digests_file=None):
    """Send every request of REQUESTS (those of `only_mode`, if given) to the API at `base`,
    print the table; True if all finished and each kind of request gave the same outputs
    everywhere, including the runs recorded in `digests_file` by earlier invocations."""
    rows = []
    digests = {}
    if digests_file and digests_file.exists():
        digests = {
            label: set(found) for label, found in json.loads(digests_file.read_text()).items()
        }
    passed = True
    for label, request in REQUESTS:
        if only_mode and request["mode"] != only_mode:
            continue
        request = {**request, "verify": True}
        job = http("POST", f"{base}/jobs", request)
        status = follow(base, job["job_id"])
        rows.append(row(label, job, status))
        if status["status"] != "done":
            print(f"  {job['job_id']}: {label} failed: {status.get('error')}", flush=True)
            passed = False
            continue
        digests.setdefault(label, set()).add(status["outputs_digest"])
        print(
            f"  {job['job_id']}: {label} in {job['mode']} under {job['policy']}: done", flush=True
        )
    print()
    print(table(rows))
    print()
    if digests_file:
        digests_file.write_text(
            json.dumps({label: sorted(found) for label, found in digests.items()})
        )
    for label, found in digests.items():
        same = "identical" if len(found) == 1 else f"DIFFERENT ({len(found)} digests)"
        print(f"{label}: outputs {same} across modes and policies; every run verified")
        passed &= len(found) == 1
    print("DEMO PASSED" if passed else "DEMO FAILED")
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--nodes", type=int, default=4, help="storage nodes (default 4)")
    parser.add_argument("--copies", type=int, default=8, help="datasets to ingest (default 8)")
    parser.add_argument(
        "--shard", type=Path, action="append", help="a real DROID RLDS shard file; repeat"
    )
    parser.add_argument(
        "--link-mbit", type=float, default=400, help="emulated link rate; 0 disables"
    )
    parser.add_argument("--resolution", type=int, default=128, help="ingest bound and frame size")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--serve", action="store_true", help="keep the API up after the requests")
    parser.add_argument("--state-dir", type=Path, help="write each finished job's record here")
    parser.add_argument(
        "--server",
        help="send the requests to this running API (modes cs and disagg) instead of "
        "building the in-process cluster",
    )
    parser.add_argument("--only-mode", help="with --server: only the requests of this mode")
    parser.add_argument(
        "--digests", type=Path, help="with --server: compare and record output digests here"
    )
    args = parser.parse_args()
    if args.server:
        print(f"API on {args.server}\n")
        passed = run_requests(args.server.rstrip("/"), args.only_mode, args.digests)
        return 0 if passed else 1
    if args.nodes < 2:
        parser.error("--nodes must be at least 2")
    sources = args.shard or [FIXTURE]
    cs = mode_cluster(args.nodes, False)
    disagg = mode_cluster(args.nodes, True)
    store = MemoryStore(set(cs.pools) | set(disagg.pools))
    modes = [
        in_process_mode("cs", cs, store, args.link_mbit),
        in_process_mode("disagg", disagg, store, args.link_mbit),
    ]
    started = time.perf_counter()
    names = ingest(modes[0].client, sources, args.copies, args.nodes, args.resolution)
    stored = sum(ref.size for name in names for ref in modes[0].client.dataset(name).shards)
    held = sum(1 for copy in range(args.copies) if placement(args.nodes, copy) == (0,))
    print(
        f"cluster: {args.nodes} storage nodes; cs = a worker on each, disagg = {args.nodes} "
        f"compute-only nodes; emulated link {args.link_mbit:g} Mbit/s"
    )
    print(
        f"ingested {len(names)} datasets, {stored / 1e6:.1f} MB, in "
        f"{time.perf_counter() - started:.1f} s; node 0 holds {held} of them"
    )
    service = api.Service(modes, names, policy="data-local", state_dir=args.state_dir)
    server = api.serve(service, "127.0.0.1", args.port)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"API on {base}  (try: bin/cstore-client --server {base} --keywords cup)\n")
    passed = run_requests(base)
    if passed and args.serve:
        print(f"\nThe API stays up on {base}; Ctrl-C to stop.")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    server.shutdown()
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
