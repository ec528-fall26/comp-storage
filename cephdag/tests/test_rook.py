"""experiments.rook: configuration, manifests and the pods' commands for a Rook cluster.

The whole of infra/rook.sh is exercised by hand against real Ceph through
tests/rook_emulation.py (see its docstring); these tests cover the pieces.
"""

import io
import json
from pathlib import Path
import tarfile
import unittest

from cephdag.cluster import Cluster
from experiments import rook

ROOT = Path(__file__).resolve().parents[1]
STORAGE = [
    ("ip-172-31-0-165", "172.31.0.165"),
    ("ip-172-31-2-190", "172.31.2.190"),
    ("ip-172-31-4-192", "172.31.4.192"),
]


class CephConfigTests(unittest.TestCase):
    def test_mon_endpoints_in_rooks_format(self):
        self.assertEqual(
            rook.mon_hosts("a=10.0.0.1:6789,b=10.0.0.2:6789,c=10.0.0.3:6789"),
            "10.0.0.1:6789,10.0.0.2:6789,10.0.0.3:6789",
        )
        self.assertEqual(rook.mon_hosts("a=10.0.0.1:3300"), "10.0.0.1:3300")
        self.assertEqual(rook.mon_hosts("mon-x=[fd00::1]:6789"), "[fd00::1]:6789")
        for bad in ("", "a=", "a=host.example:6789", "a=10.0.0.1"):
            with self.assertRaises(ValueError, msg=bad):
                rook.mon_hosts(bad)

    def test_conf_and_keyring_name_the_user(self):
        conf = rook.ceph_conf("a=10.0.0.1:6789")
        self.assertIn("mon_host = 10.0.0.1:6789", conf)
        self.assertIn("[client.cephdag]\nkeyring = /etc/cephdag/keyring", conf)
        key = "AQBkb0FnAAAAABAA" + "x" * 24
        self.assertEqual(rook.keyring(key), f"[client.cephdag]\n\tkey = {key}\n")
        with self.assertRaises(ValueError):
            rook.keyring("not a key\n[client.admin]")


class ClusterFileTests(unittest.TestCase):
    def setUp(self):
        self.files = rook.cluster_files(STORAGE, "172.31.13.98")

    def test_cs_has_a_worker_on_every_storage_node(self):
        cs = Cluster.from_dict(self.files["cs"])
        self.assertEqual(cs.pools, ("cephdag-n0", "cephdag-n1", "cephdag-n2"))
        self.assertEqual(cs.hosts, (0, 1, 2))
        self.assertEqual(cs.nodes[2].worker, "http://172.31.4.192:18080")
        self.assertEqual((cs.metadata_pool, cs.ceph_name), ("cephdag-n0", "client.cephdag"))
        self.assertEqual(cs.ceph_conf, "/etc/cephdag/ceph.conf")

    def test_disagg_puts_as_many_workers_on_the_compute_node_sharing_its_host(self):
        disagg = Cluster.from_dict(self.files["disagg"])
        self.assertEqual(disagg.storage_nodes, (0, 1, 2))
        self.assertEqual(disagg.worker_nodes, (3, 4, 5))
        self.assertEqual(disagg.hosts, (0, 1, 2, 3, 3, 3))
        self.assertEqual(disagg.interface_nodes, (3,))
        self.assertEqual(
            [disagg.nodes[n].worker for n in disagg.worker_nodes],
            [f"http://172.31.13.98:{port}" for port in (18081, 18082, 18083)],
        )

    def test_node_map_and_placement(self):
        self.assertEqual(rook.node_map(STORAGE)["ip-172-31-2-190"], 1)
        self.assertEqual(rook.placement_pattern(3), "0,0,1,2")
        self.assertEqual(rook.placement_pattern(4), "0,0,0,1,2,3")
        self.assertEqual(rook.placement_pattern(1), "0")


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.items = {
            item["kind"]: item for item in rook.manifests("quay.io/ceph/ceph:v19.2.3", 3)["items"]
        }

    def test_the_three_workloads(self):
        self.assertEqual(set(self.items), {"DaemonSet", "StatefulSet", "Deployment"})
        self.assertEqual(self.items["StatefulSet"]["spec"]["replicas"], 3)
        spec = self.items["DaemonSet"]["spec"]["template"]["spec"]
        self.assertEqual(spec["nodeSelector"], {"cstore/role": "storage"})
        for kind in ("StatefulSet", "Deployment"):
            self.assertEqual(
                self.items[kind]["spec"]["template"]["spec"]["nodeSelector"],
                {"cstore/role": "compute"},
            )
        only = rook.manifests("image", 3, only=["api"])["items"]
        self.assertEqual([item["kind"] for item in only], ["Deployment"])

    def test_pods_run_the_ceph_image_on_the_host_network_with_code_and_config(self):
        for item in self.items.values():
            spec = item["spec"]["template"]["spec"]
            self.assertTrue(spec["hostNetwork"])
            self.assertEqual(spec["dnsPolicy"], "ClusterFirstWithHostNet")
            (init,) = spec["initContainers"]
            (main,) = spec["containers"]
            self.assertEqual({init["image"], main["image"]}, {"quay.io/ceph/ceph:v19.2.3"})
            self.assertIn("experiments.rook setup", init["command"][-1])
            env = {e["name"]: e for e in main["env"]}
            self.assertEqual(env["PYTHONPATH"]["value"], "/app/vendor:/app")
            self.assertEqual(
                env["NODE_NAME"]["valueFrom"]["fieldRef"]["fieldPath"], "spec.nodeName"
            )
            sources = spec["volumes"][2]["projected"]["sources"]
            self.assertEqual(
                [list(s.values())[0]["name"] for s in sources], ["cephdag-config", "cephdag-ceph"]
            )
            self.assertEqual(
                item["spec"]["selector"]["matchLabels"],
                item["spec"]["template"]["metadata"]["labels"],
            )

    def test_workers_have_equal_resources_in_both_modes(self):
        limits = [
            self.items[kind]["spec"]["template"]["spec"]["containers"][0]["resources"]
            for kind in ("DaemonSet", "StatefulSet")
        ]
        self.assertEqual(limits[0], limits[1])
        self.assertEqual(limits[0]["limits"], {"cpu": "2", "memory": "4Gi"})
        # Several disagg workers share the compute node: no host ports to collide.
        compute = self.items["StatefulSet"]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(compute["ports"], [])

    def test_the_ingest_job(self):
        job = rook.ingest_job(
            "image", "cephdag-ingest-1", "550-552", "0,0,1,2", 128, "cstore/role=compute"
        )
        spec = job["spec"]["template"]["spec"]
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        command = spec["containers"][0]["command"]
        self.assertEqual(command[:3], ["python3", "-m", "experiments.droid_ingest"])
        self.assertIn("/etc/cephdag/cluster-cs.json", command)
        self.assertNotIn("--source-dir", command)  # streams from GCS, MD5 checked

    def test_selectors_must_be_key_value(self):
        with self.assertRaises(ValueError):
            rook.manifests("image", 3, storage_selector="storage")


class PodCommandTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.directory = tempfile.TemporaryDirectory()
        config = Path(self.directory.name)
        (config / "nodes.json").write_text(json.dumps(rook.node_map(STORAGE)))
        for mode, data in rook.cluster_files(STORAGE, "172.31.13.98").items():
            (config / f"cluster-{mode}.json").write_text(json.dumps(data))
        (config / "datasets.txt").write_text("droid-128-00002\n")
        self.config = str(config)

    def tearDown(self):
        self.directory.cleanup()

    def test_a_storage_pod_runs_its_nodes_worker(self):
        command = rook.worker_command("cs", self.config, {"NODE_NAME": "ip-172-31-4-192"})
        self.assertEqual(command[command.index("--node") + 1], "2")
        self.assertIn(f"{self.config}/cluster-cs.json", command)
        self.assertEqual(command[command.index("--interface") + 1], "auto")
        with self.assertRaises(RuntimeError):
            rook.worker_command("cs", self.config, {"NODE_NAME": "ip-172-31-13-98"})

    def test_a_compute_pod_takes_the_node_of_its_ordinal(self):
        command = rook.worker_command("disagg", self.config, {"POD_NAME": "cephdag-compute-1"})
        self.assertEqual(command[command.index("--node") + 1], "4")
        with self.assertRaises(RuntimeError):
            rook.worker_command("disagg", self.config, {"POD_NAME": "cephdag-compute-3"})

    def test_the_api_serves_both_modes_with_models_it_writes(self):
        import tempfile

        with tempfile.TemporaryDirectory() as models:
            command = rook.api_command(self.config, models)
            self.assertTrue((Path(models) / "models-disagg.json").exists())
        modes = [command[i + 1] for i, part in enumerate(command) if part == "--mode"]
        self.assertEqual([mode.split(":")[0] for mode in modes], ["cs", "disagg"])
        self.assertEqual(command[command.index("--datasets") + 1], "droid-128-00002")
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")

    def test_the_api_needs_datasets(self):
        (Path(self.config) / "datasets.txt").write_text("\n")
        with self.assertRaises(RuntimeError):
            rook.api_command(self.config, self.config + "/models")


class CodeTests(unittest.TestCase):
    def test_the_archive_fits_a_configmap_and_holds_what_the_pods_run(self):
        data = rook.code_archive(ROOT)
        self.assertLess(len(data), 900 * 2**10)  # a ConfigMap holds at most 1 MiB
        names = tarfile.open(fileobj=io.BytesIO(data)).getnames()
        for name in (
            "cephdag/api.py",
            "cephdag/worker.py",
            "experiments/rook.py",
            "experiments/droid_ingest.py",
            "bin/cstore-client",
            *rook.LOCKS,
        ):
            self.assertIn(name, names)
        self.assertFalse(any("__pycache__" in name or name.startswith("tests/") for name in names))

    def test_the_lock_pins_pip(self):
        version, digest = rook.locked(ROOT / rook.LOCKS[0], "pip")
        self.assertEqual(version, "25.2")
        self.assertEqual(len(digest), 64)


class DefaultInterfaceTests(unittest.TestCase):
    def test_the_default_routes_interface(self):
        import tempfile

        from cephdag.worker import default_interface

        table = (
            "Iface\tDestination\tGateway\tFlags\n"
            "cni0\t002A0A0A\t00000000\t0001\n"
            "ens5\t00000000\t01001FAC\t0003\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".route") as routes:
            routes.write(table)
            routes.flush()
            self.assertEqual(default_interface(routes.name), "ens5")
            routes.seek(0)
            routes.write("Iface\tDestination\n")
            routes.truncate()
            routes.flush()
            with self.assertRaises(RuntimeError):
                default_interface(routes.name)


if __name__ == "__main__":
    unittest.main()
