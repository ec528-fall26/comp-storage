# Design document, part 3: the final system

*Final version (12/09). Part 1, the slice API on one CephFS storage node, is
[design-document.md](design-document.md). Part 2, the eight-node lab and its
schedulers, is [design-document-multinode.md](design-document-multinode.md). This part
joins them: one HTTP API in front of the multi-node scheduler.*

## Reproduction guide

Shell commands start at the repository root unless a step says otherwise.

| Goal | Where | Needs | Time |
| --- | --- | --- | --- |
| See the whole request path work | [Local demo](#1-local-demo-any-machine) | Python 3.9–3.13 | 2 min |
| Run it on real Ceph | [One host](#2-real-ceph-on-one-linux-host) | Ubuntu 24.04, root | 5 min |
| Run it on the eight-node lab | [Lab](#3-the-eight-node-lab) | The part 2 lab, set up and calibrated | 1 h+ |
| Measure straggler nodes | [Experiment F3](#f3-a-straggler-node) | One host or the lab | 2 min / hours |
| Run the tests | [Tests](#tests) | Python 3.9, Rust | 2 min |

## Final scope

The proposal's final milestone: *refined conversion and locality policies, with broader
evaluation across raw DROID → RLDS and RLDS → LeRobot; reproduce separate-compute and
storage-node execution comparisons for both workloads, verify equivalent outputs, and
present runtime and network-transfer graphs, including placement overhead and the
effects of arithmetic intensity and straggler nodes.*

| Milestone item | State | Where |
| --- | --- | --- |
| A serverless API that places work by where the data is | **Built.** One API submits keyword slices and DROID preprocessing to the multi-node scheduler, under any of its policies, in either mode | this document, `cephdag/cephdag/api.py` |
| Both modes on matching inputs, equivalent outputs | **Built and checked** in memory and on real Ceph (one host): every request kind gives one output digest across modes and policies, and every run is verified independently | [F1](#f1-the-request-path-end-to-end) |
| Runtime and network graphs; arithmetic intensity; placement overhead | **Measured in Demo 3** on the lab (part 2, experiments 1–6). Each API job now also reports its planning time and bytes moved | part 2 |
| Straggler nodes | **Experiment built and piloted** on one host; the lab run is still to do | [F3](#f3-a-straggler-node) |
| RLDS → LeRobot | The pipeline of part 2 (decode, resize, FFV1 video, frame statistics, Parquet), and Hugging Face's converter on CephFS from Demo 2 | parts 1, 2 |
| Raw DROID → RLDS | **Not built** | [Limitations](#limitations) |
| Kubernetes and Rook | **Not built** in this branch; the lab runs Ceph in Docker | [Limitations](#limitations) |

**What changed since Demo 3.** Demo 3 had two systems that did not talk to each other:
the keyword-slice API on one storage node (part 1) and the scheduler on eight (part 2).
The keyword slice is now a function of the scheduler, so a slice runs in parallel on
every node that holds data, can feed the preprocessing pipeline in the same request, and
is placed by the same policies. The API that accepted only slices now accepts all three
kinds of request, and `bin/cstore-client` talks to either API.

## Architecture

```mermaid
flowchart LR
    C["bin/cstore-client<br/>(user's machine)"] -- "HTTP: POST /jobs, GET /jobs/id" --> A
    subgraph N0["node 0"]
        A["API<br/>cephdag/api.py"] --> G["graph builder<br/>droid_workload.py"]
        G --> K["coordinator<br/>+ policy"]
    end
    K -- "HTTP: /submit, /state, /ack" --> W0 & W1 & W2
    subgraph S0["storage node 0"]
        W0["worker"] --- P0[("pool node0<br/>OSD 0")]
    end
    subgraph S1["storage node 1"]
        W1["worker"] --- P1[("pool node1<br/>OSD 1")]
    end
    subgraph S2["storage node 2"]
        W2["worker"] --- P2[("pool node2<br/>OSD 2")]
    end
```

In mode `cs` (computational storage) every storage node runs a worker, as drawn. In
mode `disagg` the storage nodes only store, and the same number of compute-only nodes run
the workers, so every input and output crosses the network. Both modes use the same Ceph
cluster and the same datasets.

### A request, step by step

1. **Client** (`bin/cstore-client`). Asks `GET /health` which API it is talking to,
   sends `POST /jobs`, follows the job and prints the result. Standard library only.
2. **API** (`cephdag/cephdag/api.py`, in node 0). Checks the request, queues it and runs
   jobs one at a time. Standard library only, so it runs in the lab image unchanged.
3. **Graph builder** (`cephdag/experiments/droid_workload.py`). Reads each dataset's
   partition index from RADOS and builds a static task graph: one `keyword_slice` per
   partition, the four pipeline tasks per partition (or one fused task), or both.
4. **Coordinator and policy** (part 2, unchanged). At every event the policy decides
   which ready task runs on which worker and where each output is stored.
5. **Workers** (part 2). Read inputs from RADOS, run the function, write each output to
   the pool the policy chose, publish a completion record.
6. **Summary.** The API counts, from stored sizes, the bytes each task read and wrote on
   another host, and reports them with wall time, planning time and an output digest.
   With `keep: final` (the default) it then removes intermediate objects (frames, state,
   slices that fed the pipeline).

The data never passes through the API or the client.

### The request

```
POST   /jobs        {"keywords": ["put", "mug"]}                                     202 {"job_id", "status", ...}
                    {"function": "preprocess", "policy": "heft", "mode": "disagg"}
                    {"function": "slice-preprocess", "keywords": ["mug"], "resolution": 64}
GET    /jobs/<id>   {"status": "queued" | "running" | "done" | "failed", ...measurements when done}
GET    /jobs        every job, newest first
DELETE /jobs/<id>   remove a finished job's outputs
GET    /cluster     modes, nodes, served datasets, functions, policies
GET    /health      {"ok": true, "backend": "cephdag"}
```

| Field | Meaning | Default |
| --- | --- | --- |
| `function` | `slice`, `preprocess` or `slice-preprocess` | `slice` when `keywords` is given |
| `keywords` | every kept episode's instruction contains all of them | required for the slice functions |
| `datasets` | which served datasets to read | all |
| `policy` | any scheduler of part 2: `data-local`, `fifo-hash`, `heft`, `heft-cc`, `stealing`, `greedy-wait`, `lp-plan2`, `beam-4`, ... | `--policy` of the server, `data-local` |
| `mode` | a mode the server was started with, e.g. `cs`, `disagg` | the first |
| `resolution` | frame size for preprocessing, 16 up to the bound the data was partitioned for | that bound (128) |
| `fused` | one `droid_fused` task per partition | false |
| `verify` | after the run, check the outputs independently (reads them back) | false |
| `keep` | `final` removes intermediates; `all` keeps them | `final` |

A finished job reports `wall_seconds`, `planning_seconds`, `moved_bytes` (read and written
on another host), `local_read_fraction`, per node the tasks run and bytes read locally and
remotely and stored, `outputs_digest`, and for slices `episodes_kept`,
`episodes_scanned`, `bytes_scanned`, `bytes_out` and the kept episodes. Unknown fields,
bad values, datasets not served and unknown policies are refused with 400 or 404 and a
reason; a request for a mode whose workers do not answer fails before any task runs and
says which mode to start.

### Code map (final additions)

| Path | Contents |
| --- | --- |
| `cephdag/cephdag/api.py` | the API: request checks, the job queue, summaries, HTTP |
| `cephdag/cephdag/droid.py` | `keyword_slice@1`, keyword normalization and matching |
| `cephdag/experiments/droid_ingest.py` | also records DROID's two alternative phrasings |
| `cephdag/experiments/droid_workload.py` | slice graphs, slice summary and check; `verify` follows a sliced source |
| `cephdag/experiments/local_demo.py` | the whole path in one process, or the scripted requests against a running API |
| `cephdag/experiments/straggler.py` | experiment F3 |
| `cephdag/experiments/onehost.py`, `cephdag/infra/onehost.sh` | real Ceph on one host |
| `cephdag/infra/lab-api.sh` | the API on the eight-node lab |
| `cephdag/cephdag/worker.py` | `--interface none` for workers that share a host |
| `cephdag/tests/test_api.py` | 27 tests: slice, graphs, API, HTTP, client, demo, straggler helpers |
| `bin/cstore-client` | the client for both APIs |

## Design decisions

* **The slice became a scheduler function, not a second service.** In part 1 a slice
  read every shard on the one storage node, one request at a time. As a function over
  partitions, it runs wherever the policy puts it, in parallel, and its output is an
  ordinary `episodes` object that the pipeline consumes. A slice and its preprocessing
  are one graph, so the policy can keep each partition's chain on one node.
* **Same matching rule as part 1.** Whole words, ignoring case, all keywords, in the
  instruction or either alternative phrasing. A test runs both implementations on the
  same strings. Ingest now records the alternatives; an object of episodes without them
  has exactly the bytes it had before, so earlier datasets and digests stay valid, and
  older datasets are matched on their primary instruction only.
* **No `max_episodes`.** Part 1 stopped after N matches because it read shards one after
  another. The scheduler scans every partition at once, so a cap would only hide work
  already done; the API refuses the field instead of ignoring it.
* **The planner assumes a slice keeps everything** until it has run (ratio 1). The
  pipeline after a slice is therefore estimated, and its memory reserved, exactly as
  without the slice: an upper bound that can never push a task over the worker's
  512 MiB. Once a slice finishes, its real size replaces the estimate.
* **One job at a time.** A worker holds one task and the coordinator refuses to start
  on a cluster with an active job. Queuing in the API keeps requests from failing on each
  other; the scheduler parallelizes within a job.
* **Bytes are counted from stored sizes.** Every input a task read from another host's
  pool and every output it wrote to one, once each. That is exact for the application's
  traffic on any setup; interface counters (also reported, `network_tx_bytes`) add
  Ceph's own traffic but mean nothing when nodes share a machine.
* **Standard library only, in node 0.** The lab image has no FastAPI; the API uses the
  same `http.server` as the workers, binds to 127.0.0.1 unless told otherwise, and
  bounds request bodies to 64 KiB.

## Setup and experiments

### 1. Local demo (any machine)

Python 3.9 to 3.13, about 210 MB of packages (NumPy, PyAV, Pillow, PyArrow), no Ceph, no
Docker, no network beyond pip.

```bash
cd cephdag
python3 -m venv /tmp/cstore-final
/tmp/cstore-final/bin/pip install -r requirements-onehost.txt
/tmp/cstore-final/bin/python -m experiments.local_demo
```

It builds four storage nodes in both modes over one in-memory store, ingests eight
copies of the DROID fixture (three real episodes from shard 00217, cut short; node 0
holds half the copies), starts the API on 127.0.0.1:8000 and sends eight requests through
it. Expected output, after about 10 s (times and some local fractions vary from run to
run; the byte counts of the `disagg` rows, the kept counts and the last lines do not):

```
request           mode    policy      wall s  plan ms  moved MB  local reads  kept  outputs
----------------  ------  ----------  ------  -------  --------  -----------  ----  ------------
slice             cs      data-local  0.05    0.4      1.20      88%          8/24  2602ea878af8
slice             disagg  fifo-hash   0.09    0.2      12.16     0%           8/24  2602ea878af8
preprocess        cs      data-local  1.06    2.4      5.21      90%                0859515742c8
preprocess        cs      heft        0.96    4.2      4.02      93%                0859515742c8
preprocess        disagg  fifo-hash   1.05    1.2      83.94     0%                 0859515742c8
preprocess        disagg  heft        1.07    5.0      83.94     0%                 0859515742c8
slice-preprocess  cs      heft        0.33    6.8      0.64      97%          8/24  3affb3fce84c
slice-preprocess  disagg  heft        0.44    4.0      34.42     0%           8/24  3affb3fce84c

slice: outputs identical across modes and policies; every run verified
preprocess: outputs identical across modes and policies; every run verified
slice-preprocess: outputs identical across modes and policies; every run verified
DEMO PASSED
```

Storage here is memory and the network is emulated (a remote read or write waits
size ÷ 400 Mbit/s), so the times show nothing about Ceph; the byte counts are exact. Add
`--serve` to keep the API up afterwards and try the client from another terminal:

```bash
bin/cstore-client --keywords cup
bin/cstore-client --function slice-preprocess --keywords cup --mode disagg --policy heft --verify
```

### 2. Real Ceph on one Linux host

Ubuntu 24.04 and root. Our test VM had 2 vCPUs and 7 GB of RAM; the OSDs' files are sparse.

```bash
sudo apt-get install -y --no-install-recommends ceph-mon ceph-osd ceph-mgr ceph-common python3-rados
sudo cephdag/infra/onehost.sh up       # about 1 min: Ceph 19.2.3, 3 OSDs, pools node0..2, 6 workers
sudo cephdag/infra/onehost.sh ingest   # 6 copies of the fixture into RADOS, half on node 0
sudo cephdag/infra/onehost.sh api      # the API on 127.0.0.1:8000
sudo cephdag/infra/onehost.sh demo     # the eight requests, about 10 s
sudo cephdag/infra/onehost.sh down     # stop everything, delete /var/tmp/cephdag-onehost
```

`up` gives every storage node its own OSD and a single-copy pool pinned to it by a CRUSH
rule, as the lab does, and fails unless pool `node<i>` maps to OSD `i`. Workers are
separate processes, each on its own loopback address. `demo` ends with the same table
shape and `DEMO_PASSED`; our run (2026-11-23, 2 vCPU VM) is in
[final/onehost-demo-output.txt](final/onehost-demo-output.txt). Every job record is kept
in `/var/tmp/cephdag-onehost/jobs/`, with `"storage_backend": "ceph-rados"`.

### 3. The eight-node lab

After sections 3.1–3.3 of part 2 (lab built, bootstrapped, calibrated in both modes),
from `comp-storage/cephdag` in the same shell:

```bash
infra/lab-api.sh deploy            # this commit's code into every container; workers restarted
infra/lab-api.sh ingest 550-552    # three DROID shards already downloaded in part 2, section 3.4
infra/lab-api.sh start cs          # the API in cephdag8-n0, on 172.30.144.10:8000
../bin/cstore-client --server "$(infra/lab-api.sh url)" --keywords put,mug
infra/lab-api.sh demo              # the eight requests, half in each mode
```

The lab runs one mode's workers at a time, so `demo` runs the `cs` requests, switches the
lab to `disagg`, runs the rest, and compares their output digests through
`$DEMO_RESULTS/api/demo-digests.json`. Job records are kept in
`$DEMO_RESULTS/api/jobs/`. *Not yet run on the lab* (the lab host is Aakash's); the same
commands ran on the one-host cluster.

### F1. The request path end to end

*Claim:* any of the three requests, under any policy, in either mode, goes from the
client to the workers beside the data and back, and gives the same outputs.

*Run:* the local demo, or `onehost.sh demo`. *Checks:* every job is verified after its
run: a slice by filtering every partition again from its input and comparing the kept
pieces byte for byte, the pipeline by the sampled checks of part 2 (videos decoded back
against the frames, statistics recomputed, Parquet read back, frames re-derived from the
source JPEGs). *Result:* both passed (outputs above); the in-memory demo gives the same
digests on Python 3.9 and 3.13.

### F2. Slice and preprocessing on the lab

*Claim to test:* on the shaped 400 Mbit/s links of the lab, the slice moves almost
nothing in `cs` and its whole input in `disagg`, and the slice-then-preprocess request
moves only the slice's outputs. *Run:* `infra/lab-api.sh demo` with shards 550–552.
*Status:* to run.

### F3. A straggler node

*Question:* when one storage node is slower than the others, how do the policies cope?
A locality-first policy may queue work on the slow node; a model-based one plans with
models calibrated on an even cluster and is not told which node is slow.

*Run:* node 0 (its OSD and its worker) at 1, 0.5 and 0.25 of its normal CPU, the same
preprocessing request under five policies, three repeats each.

```bash
# the lab, in cephdag/: docker update --cpus on cephdag8-n0; 45 runs over the served shards
infra/lab-api.sh straggler
# one host: a CPU cgroup holding node 0's OSD and worker, 1 CPU at speed 1
sudo cephdag/infra/onehost.sh straggler --resolution 64
```

Output: `rows.jsonl`, `summary.md` and `straggler.png` under the output folder. Every
run's outputs must have one digest; the throttle is restored at the end, also after a
failure.

*Pilot on one host* (2026-11-23, 2 vCPU VM, everything on one machine, 18 small
partitions; [records](final/pilot-straggler-onehost/summary.md)). Medians of three; wall
s / MB moved / tasks on the slow node, out of 24:

| policy | speed 1 | speed 0.5 | speed 0.25 |
|---|---:|---:|---:|
| data-local | 0.57 / 1.2 / 9 | 0.60 / 1.2 / 9 | 0.91 / 1.9 / 6 |
| fifo-hash | 0.57 / 13.7 / 9 | 0.58 / 13.7 / 9 | 0.94 / 13.7 / 6 |
| heft | 0.58 / 0.7 / 8 | 0.60 / 0.7 / 8 | 1.39 / 0.7 / 8 |
| stealing | 0.65 / 0.0 / 12 | 0.77 / 0.0 / 12 | 1.48 / 0.0 / 12 |
| greedy-wait | 0.76 / 0.0 / 12 | 0.88 / 0.0 / 12 | 1.46 / 0.0 / 12 |

![Pilot: wall time and bytes moved per policy as node 0 slows.](final/pilot-straggler-onehost/straggler.png)

What the pilot suggests, to be checked on the lab: the policies that place by their
models (`heft`, `stealing`, `greedy-wait`) kept the same share of tasks on the slow node
however slow it got and became 1.9 to 2.4 times slower at speed 0.25; the two that take
whichever worker is free (`data-local`, `fifo-hash`) gave it fewer tasks and became 1.6
times slower. The jobs last
about a second, so these are differences of a few hundred milliseconds on one shared
machine: a check that the experiment works, not a result.

### Tests

```bash
cd cephdag
uv python install 3.9 && uv venv -p 3.9 .venv          # or python3.9 -m venv .venv
uv pip install --python .venv/bin/python numpy==2.0.2
uv pip install --python .venv/bin/python -r requirements-droid.txt
cargo build --release --offline --manifest-path native/Cargo.toml
.venv/bin/python -m unittest discover -s tests -t .
```

Expect 290 tests, three skipped without the full DROID shard (part 2). The 27 new ones
are in `tests/test_api.py`.

## Limitations

* **The lab runs are still to do.** F1 ran in memory and on real Ceph on one machine;
  F2 and the lab half of F3 have not run.
* **Raw DROID → RLDS is not built.** The proposal named it as the second workload. Raw
  DROID is 8.7 TB of HDF5 trajectories and stereo video; this branch has no reader for it.
* **No Kubernetes or Rook.** Ceph runs in Docker containers (lab) or as plain processes
  (one host). A Rook deployment was written separately (Demo 3 patch 3) and never run;
  it is not in this branch.
* **Inputs are placed once,** at ingest (a node pattern). The proposal's colocation of
  related inputs is not built; the policies place tasks and outputs only.
* **Policies do not learn that a node is slow.** Their models are calibrated once on an
  even cluster (see F3).
* **One job at a time,** and the API's job list lives in memory (finished jobs are also
  written to `--state-dir`); a restarted API forgets queued jobs.
* **No authentication.** The API binds to 127.0.0.1 by default; on the lab it listens on
  node 0's private address.
* **The CephFS half (part 1) stays separate.** It still runs Hugging Face's converter
  and the TFRecord slice on one storage node; the scheduler runs the pipeline of part 2.
