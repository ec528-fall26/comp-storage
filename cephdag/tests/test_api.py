"""The keyword slice and the HTTP API in front of the coordinator.

Everything runs in process on the DROID fixture (tests/fixtures/droid-mini.tfrecord):
three real episodes, instructions "Close the upper drawer", "" and "Move the cup away
from you".
"""

import dataclasses
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from cephdag import api, coordinator, droid
from cephdag.client import Client
from cephdag.model import ComputeModel, Models
from experiments import droid_ingest, droid_workload
from tests.helpers import cs_nodes, disagg_nodes, role_lab
from tests.test_droid import MEASURED, MINI

REPO = Path(__file__).resolve().parents[2]
CLIENT = REPO / "bin" / "cstore-client"
CEPHFS_SLICE = REPO / "src" / "cstore" / "functions" / "droid_rlds_slice.py"


def encode_varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def field(number, payload):
    return encode_varint(number << 3 | 2) + encode_varint(len(payload)) + payload


def with_features(record, texts):
    """The record with more bytes features (tf.train.Example merges repeated messages)."""
    entries = b"".join(
        field(1, field(1, key.encode()) + field(2, field(1, field(1, text.encode()))))
        for key, text in texts.items()
    )
    return record + field(1, entries)


def tfrecord(records):
    return b"".join(struct.pack("<Q", len(r)) + bytes(4) + r + bytes(4) for r in records)


def two_modes(storage=3):
    """(cs client, disagg client, store) over one in-memory store."""
    compute = ComputeModel(functions=MEASURED)
    cs, store, cs_transport = role_lab(cs_nodes(storage))
    disagg, _, disagg_transport = role_lab(disagg_nodes(storage, storage), store)
    cs_client = Client(
        cs,
        dataclasses.replace(Models.uncalibrated(storage), compute=compute),
        store=store,
        transport=cs_transport,
    )
    disagg_client = Client(
        disagg,
        dataclasses.replace(Models.uncalibrated(2 * storage), compute=compute),
        store=store,
        transport=disagg_transport,
    )
    return cs_client, disagg_client, store


def ingest_copies(client, count, placements=None):
    names = []
    for copy in range(count):
        name = f"droid-128-{copy:05d}"
        with MINI.open("rb") as stream:
            droid_ingest.ingest_shard(
                client,
                stream,
                "fixture.tfrecord",
                name,
                128,
                droid_ingest.CyclicPlacement(placements[copy] if placements else (copy,)),
            )
        names.append(name)
    return names


def wait(service, job_id, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        job = service.get(job_id)
        if job["status"] in ("done", "failed"):
            return job
        if time.monotonic() > deadline:
            raise TimeoutError(job)
        time.sleep(0.01)


def fixture_partition(client):
    with MINI.open("rb") as stream:
        dataset, _ = droid_ingest.ingest_shard(
            client, stream, "fixture.tfrecord", "one", 128, droid_ingest.CyclicPlacement((0,))
        )
    return client.read(dataset.shards[0])


class KeywordSliceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cs, _, _ = two_modes()
        cls.partition = fixture_partition(cs)

    def kept(self, keywords):
        (sliced,) = droid.keyword_slice([self.partition], {"keywords": keywords}, [0])
        droid_workload.check_slice(self.partition, sliced, droid.normalize_keywords(keywords))
        header, _ = droid.unpack(sliced, "episodes")
        return [entry["instruction"] for entry in header["episodes"]], header["slice"]

    def test_whole_words_ignoring_case_and_all_of_them(self):
        self.assertEqual(self.kept(["cup"])[0], ["Move the cup away from you"])
        self.assertEqual(self.kept(["MOVE", "Cup"])[0], ["Move the cup away from you"])
        self.assertEqual(
            self.kept(["the"])[0], ["Close the upper drawer", "Move the cup away from you"]
        )
        self.assertEqual(self.kept(["cups"])[0], [])
        self.assertEqual(self.kept(["cup", "drawer"])[0], [])

    def test_kept_episodes_are_unchanged_and_the_header_records_the_scan(self):
        names, record = self.kept(["drawer"])
        self.assertEqual(names, ["Close the upper drawer"])
        self.assertEqual(record, {"keywords": ["drawer"], "scanned": 3, "scanned_episodes": 3})

    def test_an_empty_slice_is_a_valid_episodes_object_for_the_pipeline(self):
        (sliced,) = droid.keyword_slice([self.partition], {"keywords": ["zebra"]}, [0])
        frames, state = droid.decode_resize([sliced], {"resolution": 32}, [0, 0])
        self.assertEqual(droid.read_frames(frames)[1].shape, (0, 32, 32, 3))
        self.assertEqual(droid.read_state(state)[1].shape, (0, droid.STATE_COLUMNS))
        self.assertTrue(droid.state_parquet([state], {}, [0])[0])

    def test_alternative_instructions_match_and_are_kept(self):
        header, state, images = droid.unpack_episodes(self.partition)
        cameras = len(header["cameras"])
        episodes = []
        row = 0
        for entry in header["episodes"]:
            steps = entry["steps"]
            episode = {
                **entry,
                "state": state[row : row + steps],
                "images": [bytes(v) for v in images[row * cameras : (row + steps) * cameras]],
            }
            if entry["instruction"] == "":
                episode["alternatives"] = ["Wipe the table"]
            episodes.append(episode)
            row += steps
        data = droid.pack_episodes(header["source"], episodes)
        (sliced,) = droid.keyword_slice([data], {"keywords": ["wipe"]}, [0])
        kept = droid.unpack(sliced, "episodes")[0]["episodes"]
        self.assertEqual([entry["alternatives"] for entry in kept], [["Wipe the table"]])
        droid_workload.check_slice(data, sliced, ["wipe"])

    def test_objects_without_alternatives_keep_their_bytes(self):
        header, state, images = droid.unpack_episodes(self.partition)
        self.assertTrue(all("alternatives" not in entry for entry in header["episodes"]))
        (everything,) = droid.keyword_slice([self.partition], {"keywords": ["the"]}, [0])
        self.assertNotIn(b"alternatives", everything)

    def test_ingest_records_the_other_phrasings(self):
        with MINI.open("rb") as stream:
            records = list(droid_ingest.records(stream))
        extended = with_features(
            records[1],
            {
                "steps/language_instruction_2": "Put the marker in the mug",
                "steps/language_instruction_3": "",
            },
        )
        stream = io.BytesIO(tfrecord([records[0], extended]))
        episodes = [
            droid_ingest.parse_episode(record, index)
            for index, record in enumerate(droid_ingest.records(stream))
        ]
        self.assertEqual(episodes[0]["alternatives"], [])
        self.assertEqual(episodes[1]["instruction"], "")
        self.assertEqual(episodes[1]["alternatives"], ["Put the marker in the mug"])

    def test_keywords_are_normalized_and_bounded(self):
        self.assertEqual(droid.normalize_keywords([" Put", "mug ", "put", ""]), ["put", "mug"])
        for bad in ([], [""], "put", [1], ["x" * 65], [f"w{i}" for i in range(17)]):
            with self.assertRaises(ValueError, msg=bad):
                droid.normalize_keywords(bad)

    @unittest.skipUnless(CEPHFS_SLICE.exists(), "CephFS slice source absent")
    def test_the_same_rule_as_the_cephfs_slice(self):
        spec = importlib.util.spec_from_file_location("droid_rlds_slice", CEPHFS_SLICE)
        cephfs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cephfs)
        texts = [
            "Put the mug in the sink",
            "put mug",
            "Put the mugs away",
            "Output the mug",
            "PUT-MUG",
            "",
            "mug",
            "Pick up the cup and put it in the mug",
        ]
        for keywords in (["put", "mug"], ["mug"], ["put"], ["cup", "mug"]):
            for text in texts:
                ours = droid.matcher(keywords)({"instruction": text})
                theirs = cephfs.matches([text] if text else [], keywords)
                self.assertEqual(ours, theirs, (keywords, text))


class GraphTests(unittest.TestCase):
    def setUp(self):
        cs, _, _ = two_modes()
        ingest_copies(cs, 2)
        partitions = droid_workload.load_partitions(cs, ["droid-128-00000", "droid-128-00001"])
        (self.wave,) = droid_workload.waves(partitions, float("inf"))

    def test_slice_only_and_with_the_pipeline(self):
        dataset, steps = self.wave.dataset, self.wave.steps
        only = droid_workload.build_slice_graph(dataset, ["cup"])
        self.assertEqual([task.function for task in only.tasks.values()], [droid.SLICE] * 2)
        piped = droid_workload.build_slice_graph(dataset, ["cup"], 128, steps)
        functions = [task.function for task in piped.tasks.values()]
        self.assertEqual(functions, [droid.SLICE, *droid.FUNCTIONS] * 2)
        fused = droid_workload.build_slice_graph(dataset, ["cup"], 128, steps, fused=True)
        self.assertEqual([t.function for t in fused.tasks.values()], [droid.SLICE, droid.FUSED] * 2)

    def test_the_pipeline_after_a_slice_is_estimated_as_without_it(self):
        dataset, steps = self.wave.dataset, self.wave.steps
        plain = [t for t in droid_workload.build_graph(dataset, 128, steps).tasks.values()]
        piped = [
            t
            for t in droid_workload.build_slice_graph(dataset, ["cup"], 128, steps).tasks.values()
            if t.function != droid.SLICE
        ]
        self.assertEqual([t.output_sizes for t in piped], [t.output_sizes for t in plain])
        self.assertEqual([t.memory for t in piped], [t.memory for t in plain])


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.cs, self.disagg, self.store = two_modes()
        self.names = ingest_copies(self.cs, 3, placements=[(0,), (0,), (1,)])
        self.service = api.Service(
            [api.Mode("cs", self.cs), api.Mode("disagg", self.disagg)], self.names
        )

    def run_job(self, request):
        job = wait(self.service, self.service.submit(request)["job_id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        return job

    def test_a_slice_moves_less_in_place_and_keeps_the_same_episodes(self):
        here = self.run_job({"keywords": ["cup"], "verify": True})
        there = self.run_job(
            {"keywords": ["cup"], "mode": "disagg", "policy": "fifo-hash", "verify": True}
        )
        self.assertEqual(here["outputs_digest"], there["outputs_digest"])
        self.assertEqual((here["episodes_kept"], here["episodes_scanned"]), (3, 9))
        self.assertEqual(here["kept"], there["kept"])
        self.assertLess(here["moved_bytes"], there["moved_bytes"])
        self.assertEqual(there["local_read_fraction"], 0.0)
        self.assertEqual(there["moved_read_bytes"], there["bytes_scanned"])
        self.assertEqual(there["moved_write_bytes"], there["bytes_out"])
        self.assertIn("slice_verification", here)

    def test_preprocessing_gives_the_same_outputs_in_both_modes_under_every_policy(self):
        digests = set()
        for mode, policy in (("cs", "data-local"), ("cs", "heft"), ("disagg", "fifo-hash")):
            job = self.run_job(
                {
                    "function": "preprocess",
                    "mode": mode,
                    "policy": policy,
                    "resolution": 32,
                    "verify": True,
                }
            )
            digests.add(job["outputs_digest"])
            self.assertEqual(job["verification"]["decoded"], job["verification"]["frames"])
            self.assertEqual(
                set(job["pipeline_outputs"]), {"droid-video", "droid-stats", "parquet"}
            )
        self.assertEqual(len(digests), 1)

    def test_slice_then_preprocess_removes_intermediates_unless_kept(self):
        final = self.run_job(
            {"function": "slice-preprocess", "keywords": ["cup"], "resolution": 32, "verify": True}
        )
        kept = self.run_job(
            {"function": "slice-preprocess", "keywords": ["cup"], "resolution": 32, "keep": "all"}
        )
        self.assertEqual(final["outputs_digest"], kept["outputs_digest"])
        self.assertGreater(final["intermediate_bytes_removed"], 0)
        self.assertEqual(kept["intermediate_bytes_removed"], 0)
        payloads = [
            key for _, key in self.store.objects if key.startswith(f"runs/{final['run_id']}/")
        ]
        self.assertEqual(len(payloads), final["outputs"])
        fused = self.run_job(
            {"function": "slice-preprocess", "keywords": ["cup"], "resolution": 32, "fused": True}
        )
        self.assertEqual(fused["outputs_digest"], final["outputs_digest"])

    def test_jobs_run_one_at_a_time_in_order(self):
        active = []
        peak = []
        original = coordinator.run

        def counting(*args, **kwargs):
            active.append(1)
            peak.append(len(active))
            try:
                return original(*args, **kwargs)
            finally:
                active.pop()

        with mock.patch.object(coordinator, "run", counting):
            ids = [
                self.service.submit({"keywords": [word]})["job_id"]
                for word in ("cup", "the", "drawer")
            ]
            jobs = [wait(self.service, job_id) for job_id in ids]
        self.assertEqual(max(peak), 1)
        self.assertEqual([job["episodes_kept"] for job in jobs], [3, 6, 3])
        self.assertEqual([job["job_id"] for job in self.service.list()["jobs"]][::-1], ids)

    def test_a_failed_job_reports_why_and_later_jobs_still_run(self):
        with mock.patch.object(
            coordinator, "run", side_effect=RuntimeError("worker 2 unreachable")
        ):
            failed = wait(self.service, self.service.submit({"keywords": ["cup"]})["job_id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("worker 2 unreachable", failed["error"])
        self.assertEqual(self.run_job({"keywords": ["cup"]})["episodes_kept"], 3)

    def test_a_mode_whose_workers_do_not_answer_fails_before_any_task(self):
        def unreachable(node, path, payload):
            raise OSError("connection refused")

        with mock.patch.object(self.disagg.transport, "post", side_effect=unreachable):
            failed = wait(
                self.service, self.service.submit({"keywords": ["cup"], "mode": "disagg"})["job_id"]
            )
        self.assertEqual(failed["status"], "failed")
        self.assertIn("Is mode disagg running?", failed["error"])
        self.assertNotIn("run_id", failed)

    def test_delete_removes_a_finished_jobs_outputs_once(self):
        job = self.run_job({"keywords": ["cup"]})
        removed = self.service.delete(job["job_id"])
        self.assertTrue(removed["outputs_removed"])
        self.assertEqual(removed["removed_bytes"], job["output_bytes"])
        self.assertEqual(self.service.delete(job["job_id"])["removed_bytes"], job["output_bytes"])
        with self.assertRaises(api.RequestError) as missing:
            self.service.delete("slice-000000000000")
        self.assertEqual(missing.exception.status, 404)

    def test_bad_requests_are_refused_with_a_reason(self):
        cases = [
            ([], 400, "JSON object"),
            ({}, 400, "function must be"),
            ({"keywords": ["cup"], "max_episodes": 2}, 400, "unknown fields: max_episodes"),
            ({"function": "preprocess", "keywords": ["cup"]}, 400, "keywords apply only"),
            ({"function": "slice"}, 400, "needs keywords"),
            ({"keywords": "cup"}, 400, "list of strings"),
            ({"keywords": ["cup"], "datasets": ["droid-128-99999"]}, 404, "not served"),
            ({"keywords": ["cup"], "datasets": []}, 400, "nonempty list"),
            ({"keywords": ["cup"], "policy": "fastest"}, 400, "unknown policy"),
            ({"keywords": ["cup"], "mode": "gpu"}, 400, "mode must be"),
            ({"keywords": ["cup"], "fused": True}, 400, "fused applies only"),
            ({"keywords": ["cup"], "resolution": 64}, 400, "resolution applies only"),
            ({"function": "preprocess", "resolution": 256}, 400, "between 16 and 128"),
            ({"function": "preprocess", "resolution": "64"}, 400, "an integer"),
            ({"function": "preprocess", "verify": "yes"}, 400, "true or false"),
            ({"keywords": ["cup"], "keep": "none"}, 400, "keep must be"),
        ]
        for body, status, message in cases:
            with self.assertRaises(api.RequestError, msg=body) as refused:
                self.service.submit(body)
            self.assertEqual(refused.exception.status, status, body)
            self.assertIn(message, str(refused.exception), body)
        self.assertEqual(self.service.list(), {"jobs": []})

    def test_dynamic_policy_names_are_accepted(self):
        for name in ("beam-4", "native-mcts-heuristic-128", "heft-cc", "lp-plan2"):
            self.assertEqual(
                self.service.parse({"keywords": ["cup"], "policy": name})["policy"], name
            )

    def test_finished_jobs_are_written_to_the_state_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            service = api.Service([api.Mode("cs", self.cs)], self.names, state_dir=directory)
            job = wait(service, service.submit({"keywords": ["cup"]})["job_id"])
            record = json.loads((Path(directory) / f"{job['job_id']}.json").read_text())
        self.assertEqual(record["status"], "done")
        self.assertEqual(record["episodes_kept"], 3)
        self.assertIn("final_outputs", record)
        self.assertNotIn("final_outputs", job)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cs, disagg, _ = two_modes()
        names = ingest_copies(cs, 2)
        cls.service = api.Service([api.Mode("cs", cs), api.Mode("disagg", disagg)], names)
        cls.server = api.serve(cls.service, "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def call(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        request = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def test_health_names_the_backend_and_the_cluster_is_described(self):
        self.assertEqual(self.call("GET", "/health"), (200, {"ok": True, "backend": "cephdag"}))
        status, cluster = self.call("GET", "/cluster")
        self.assertEqual(status, 200)
        self.assertEqual([mode["name"] for mode in cluster["modes"]], ["cs", "disagg"])
        self.assertEqual(cluster["modes"][1]["worker_nodes"], 3)

    def test_a_request_over_http(self):
        status, job = self.call("POST", "/jobs", {"keywords": ["the"]})
        self.assertEqual(status, 202)
        deadline = time.monotonic() + 60
        while job["status"] not in ("done", "failed") and time.monotonic() < deadline:
            time.sleep(0.02)
            _, job = self.call("GET", f"/jobs/{job['job_id']}")
        self.assertEqual((job["status"], job["episodes_kept"]), ("done", 4))
        self.assertNotIn("final_outputs", job)
        status, deleted = self.call("DELETE", f"/jobs/{job['job_id']}")
        self.assertEqual((status, deleted["outputs_removed"]), (200, True))

    def test_errors_are_json_with_a_status(self):
        self.assertEqual(self.call("POST", "/jobs", raw=b"{nope")[0], 400)
        self.assertEqual(self.call("POST", "/jobs", raw=b" " * (api.MAX_BODY + 1))[0], 413)
        self.assertEqual(self.call("GET", "/jobs/slice-0123456789ab")[0], 404)
        self.assertEqual(self.call("GET", "/jobs/../etc")[0], 404)
        self.assertEqual(self.call("PUT", "/jobs")[0], 405)
        status, body = self.call("POST", "/jobs", {"keywords": ["cup"], "policy": "zzz"})
        self.assertEqual(status, 400)
        self.assertIn("unknown policy", body["error"])

    def test_the_command_line_client(self):
        env = {**os.environ, "NO_PROXY": "*", "no_proxy": "*"}
        done = subprocess.run(
            [
                sys.executable,
                str(CLIENT),
                "--server",
                self.base,
                "--function",
                "slice-preprocess",
                "--keywords",
                "cup",
                "--resolution",
                "32",
                "--mode",
                "disagg",
                "--verify",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("episodes kept: 2 of 6 scanned", done.stdout)
        self.assertIn("0% of input bytes read locally", done.stdout)
        self.assertIn("verified", done.stdout)
        refused = subprocess.run(
            [
                sys.executable,
                str(CLIENT),
                "--server",
                self.base,
                "--keywords",
                "cup",
                "--max-episodes",
                "3",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--max-episodes is not supported", refused.stderr)


class LocalDemoTests(unittest.TestCase):
    def test_the_local_demo_passes(self):
        env = {**os.environ, "NO_PROXY": "*", "no_proxy": "*"}
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "experiments.local_demo",
                "--nodes",
                "2",
                "--copies",
                "2",
                "--port",
                "0",
                "--link-mbit",
                "0",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=600,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("DEMO PASSED", done.stdout)


if __name__ == "__main__":
    unittest.main()


class StragglerTests(unittest.TestCase):
    def test_rows_medians_and_the_table(self):
        from experiments import straggler

        status = {
            "job_id": "prep-0123456789ab",
            "wall_seconds": 2.0,
            "planning_seconds": 0.01,
            "moved_bytes": 3e6,
            "local_read_fraction": 0.9,
            "outputs_digest": "d",
            "nodes": {"0": {"tasks": 3}, "1": {"tasks": 5}},
        }
        rows = [
            straggler.row(speed, speed, "heft", repeat, {**status, "wall_seconds": wall}, 0)
            for speed, repeat, wall in ((1.0, 0, 1.0), (1.0, 1, 3.0), (1.0, 2, 2.0), (0.5, 0, 4.0))
        ]
        self.assertEqual((rows[0]["tasks"], rows[0]["tasks_on_slow_node"]), (8, 3))
        self.assertEqual(straggler.median(rows, "heft", 1.0, "wall_seconds"), 2.0)
        self.assertIsNone(straggler.median(rows, "heft", 0.25, "wall_seconds"))
        table = straggler.summary_table(rows, [1.0, 0.5, 0.25], ["heft", "fifo-hash"])
        self.assertIn("| heft | 2.00 / 3.0 / 3 | 4.00 / 3.0 / 3 |  |", table)
        self.assertIn("| fifo-hash |  |  |  |", table)

    def test_throttle_specs(self):
        from experiments import straggler

        for bad in ("docker", "cgroup:", "vm:1"):
            with self.assertRaises(ValueError):
                straggler.make_throttle(bad, 1.0)
