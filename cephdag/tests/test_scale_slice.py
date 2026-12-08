"""experiments/scale_slice.py against the in-process cluster of experiments/local_demo.py."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from cephdag import api
from cephdag.storage import MemoryStore
from experiments import local_demo, scale_slice


class ScaleSliceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cs = local_demo.mode_cluster(3, False)
        disagg = local_demo.mode_cluster(3, True)
        cls.store = MemoryStore(set(cs.pools) | set(disagg.pools))
        modes = [
            local_demo.in_process_mode("cs", cs, cls.store, 0),
            local_demo.in_process_mode("disagg", disagg, cls.store, 0),
        ]
        cls.names = local_demo.ingest(modes[0].client, [local_demo.FIXTURE], 5, 3, 128)
        cls.server = api.serve(api.Service(modes, cls.names, state_dir=None), "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def run_driver(self, *argv):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["scale_slice", "--server", self.base, *argv]):
            with contextlib.redirect_stdout(out):
                code = scale_slice.main()
        return code, out.getvalue()

    def test_batches_in_both_modes_then_resume_and_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.jsonl"
            code, text = self.run_driver("--keywords", "Cup", "--batch", "2", "--out", str(path))
            self.assertEqual(code, 0, text)
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(len(records), 6)  # 3 batches x 2 modes
            # the modes take turns to go first
            self.assertEqual([r["mode"] for r in records[:4]], ["cs", "disagg", "disagg", "cs"])
            self.assertTrue(all(r["removed_bytes"] == r["output_bytes"] for r in records))
            self.assertIn("outputs identical in every mode: 3 of 3 batches", text)
            summary = json.loads((Path(directory) / "run-summary.json").read_text())
            cs, disagg = summary["modes"]["cs"], summary["modes"]["disagg"]
            self.assertEqual(cs["datasets"], 5)
            self.assertEqual(cs["input_bytes"], disagg["input_bytes"])
            self.assertEqual(cs["episodes_kept"], disagg["episodes_kept"])
            self.assertEqual(disagg["local_read_fraction"], 0.0)
            self.assertEqual(disagg["moved_read_bytes"], disagg["input_bytes"])
            self.assertLess(cs["moved_bytes"], disagg["moved_bytes"])

            code, text = self.run_driver("--keywords", "cup", "--batch", "2", "--out", str(path))
            self.assertEqual(code, 0, text)
            self.assertEqual(len(path.read_text().splitlines()), 6)  # nothing ran again

            code, text = self.run_driver("--keywords", "cup", "--out", str(path), "--report")
            self.assertEqual(code, 0, text)
            self.assertIn("3 of 3 batches", text)

    def test_report_without_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "none.jsonl"
            code, text = self.run_driver("--keywords", "cup", "--out", str(path), "--report")
            self.assertEqual(code, 1)
            self.assertIn("no finished jobs", text)


if __name__ == "__main__":
    unittest.main()
