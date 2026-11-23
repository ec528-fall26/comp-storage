"""Configuration and data for infra/onehost.sh: real Ceph on one machine.

    python3 -m experiments.onehost config --dir DIR --nodes 3
    python3 -m experiments.onehost ingest --dir DIR --copies 6 [--shard FILE ...]

`config` writes DIR/cluster-cs.json (a worker on each storage node), DIR/cluster-disagg.json
(storage-only nodes and as many compute-only nodes) and DIR/models.json. Every worker
listens on its own loopback address, so the scheduler sees each as a separate host;
the bytes they move are counted from stored sizes, not from an interface.

`ingest` writes the DROID fixture (or the given RLDS shard files) into the cluster's
pools as datasets, with the uneven placement of experiments.local_demo, and lists their
names in DIR/datasets.txt.
"""

import argparse
from dataclasses import replace
import json
from pathlib import Path

from cephdag.client import Client
from cephdag.cluster import Cluster
from cephdag.model import ComputeModel, Models
from experiments.local_demo import COSTS, FIXTURE, ingest, placement

CS_PORT = 8080


def cluster_files(nodes, ceph_conf):
    cs = [{"pool": f"node{i}", "worker": f"http://127.0.2.{1 + i}:{CS_PORT}"} for i in range(nodes)]
    disagg = [{"pool": f"node{i}", "worker": None} for i in range(nodes)]
    disagg += [{"pool": None, "worker": f"http://127.0.1.{1 + i}:{CS_PORT}"} for i in range(nodes)]
    common = {"metadata_pool": "node0", "ceph_conf": str(ceph_conf), "namespace": "cephdag"}
    return {"cs": {"nodes": cs, **common}, "disagg": {"nodes": disagg, **common}}


def models(count):
    return replace(Models.uncalibrated(count), compute=ComputeModel(functions=COSTS))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["config", "ingest"])
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--nodes", type=int, default=3)
    parser.add_argument("--copies", type=int, default=6)
    parser.add_argument("--shard", type=Path, action="append")
    parser.add_argument("--resolution", type=int, default=128)
    args = parser.parse_args()
    directory = args.dir.resolve()
    if args.action == "config":
        for mode, data in cluster_files(args.nodes, directory / "ceph.conf").items():
            (directory / f"cluster-{mode}.json").write_text(json.dumps(data, indent=1))
            count = len(data["nodes"])
            (directory / f"models-{mode}.json").write_text(json.dumps(models(count).to_dict()))
        print(f"wrote cluster and models files for {args.nodes} storage nodes to {directory}")
        return
    cluster = Cluster.load(directory / "cluster-cs.json")
    client = Client(cluster, directory / "models-cs.json")
    names = ingest(
        client, args.shard or [FIXTURE], args.copies, len(cluster.storage_nodes), args.resolution
    )
    (directory / "datasets.txt").write_text(",".join(names) + "\n")
    held = sum(
        1 for copy in range(args.copies) if placement(len(cluster.storage_nodes), copy) == (0,)
    )
    stored = sum(ref.size for name in names for ref in client.dataset(name).shards)
    print(f"ingested {len(names)} datasets into RADOS ({stored / 1e6:.1f} MB); node 0 holds {held}")
    client.store.close()


if __name__ == "__main__":
    main()
