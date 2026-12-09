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
| Run it on a Rook cluster | [Rook](#4-a-rook-managed-ceph-cluster-kubernetes) | Kubernetes with Rook, e.g. the Demo 3 AWS cluster | est. 15 min |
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
| Kubernetes and Rook | **Built and run:** the system runs as Kubernetes workloads beside a Rook-managed Ceph. On AWS on 2026-12-07 (3 storage nodes, a compute node) the eight demo requests passed, with identical outputs in both modes. On 2026-12-08 a slice of 1.14 TB in both modes moved 114× less data beside the storage and took 26% less time |  [Rook](#4-a-rook-managed-ceph-cluster-kubernetes) |

**What changed since Demo 3.** Demo 3 had two systems that did not talk to each other:
the keyword-slice API on one storage node (part 1) and the scheduler on eight (part 2).
The keyword slice is now a function of the scheduler, so a slice runs in parallel on
every node that holds data, can feed the preprocessing pipeline in the same request, and
is placed by the same policies. The API that accepted only slices now accepts all three
kinds of request, and `bin/cstore-client` talks to either API.

## Architecture

Six detailed diagrams of the system as it ran on Rook (what runs where, a request step by
step, the DROID tasks, where the bytes go, bring-up, where the code runs) are in
[final/diagrams.md](final/diagrams.md), with renders for slides in `figures/final-*.png`.
The sketch below is the short version.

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
| `cephdag/infra/rook.sh`, `cephdag/experiments/rook.py` | the system as Kubernetes workloads on a Rook cluster |
| `cephdag/tests/rook_emulation.py` | a stand-in for kubectl that runs `rook.sh` against the one-host Ceph |
| `cephdag/cephdag/cluster.py`, `storage.py` | `ceph_name`: the Ceph user a cluster file connects as |
| `cephdag/cephdag/worker.py` | `--interface none` for workers that share a host |
| `cephdag/tests/test_api.py` | 27 tests: slice, graphs, API, HTTP, client, demo, straggler helpers |
| `cephdag/tests/test_rook.py` | 17 tests: Rook configuration, manifests, pod commands, code archive |
| `cephdag/experiments/scale_slice.py` | slices every served dataset in batches, in both modes, and totals the results (the terabyte run) |
| `cephdag/tests/test_scale_slice.py` | 2 tests: that driver against the in-process cluster |
| `docs/final/terabyte/` | the terabyte run's job records and log |
| `docs/final/diagrams.md`, `docs/figures/final-*.png` | six Mermaid diagrams of the system, with renders |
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
shape and `DEMO PASSED`; our run (2026-11-23, 2 vCPU VM) is in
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

### 4. A Rook-managed Ceph cluster (Kubernetes)

The system as Kubernetes workloads beside a Ceph cluster that Rook runs: for example the
Demo 3 AWS cluster (`CEPH_BACKEND=rook STORAGE_NODES=3 infra/aws/up.sh`, then
`infra/deploy.sh`: k3s, Rook v1.19.7, Ceph 19.2.3 with host networking, nodes labelled
`cstore/role=storage` and `cstore/role=compute`). `rook.sh` needs only kubectl and
`python3` where it runs, so copy this branch's `cephdag/` and `bin/` to the compute
node and run it there:

```bash
# on your Mac, from a checkout of this branch, with the cluster up
rsync -az --exclude .venv --exclude target -e "ssh -i <your key>" cephdag bin ubuntu@<compute node>:final/
ssh -i <your key> ubuntu@<compute node>
cd final/cephdag
export KUBECTL="sudo k3s kubectl"
infra/rook.sh up             # several minutes the first time: image pull, wheels
infra/rook.sh ingest 2       # DROID shard 2 (649 MB) streamed from GCS, MD5 checked
infra/rook.sh api
infra/rook.sh client --keywords put,mug
infra/rook.sh demo           # the eight requests, both modes; ends with DEMO PASSED
infra/rook.sh down           # namespace, pools, CRUSH rules and key removed; Rook's own untouched
```

What `up` makes:

| Object | What | Why |
| --- | --- | --- |
| pools `cephdag-n<i>` | one per storage node, CRUSH rule rooted at that node's host, failure domain osd, `REPLICAS` copies (default 1) | the scheduler's model: a pool's objects are on one node |
| `client.cephdag` | `mon 'allow r'`, `osd 'allow rwx pool=cephdag-n0, ...'` | the pods never hold the admin key |
| namespace `cephdag` | Secret `cephdag-ceph` (ceph.conf from Rook's mon endpoints, the key), ConfigMaps `cephdag-config` (cluster files, node map, served datasets) and `cephdag-code` (this checkout's code, 100 KB) | no image to build or push |
| DaemonSet `cephdag-storage` | a worker on every storage node (mode `cs`), port 18080 | |
| StatefulSet `cephdag-compute` | as many workers on the compute node (mode `disagg`), ports 18081… | the same number of workers, each with the same CPU and memory (`WORKER_CPUS=2`, `WORKER_MEMORY=4Gi`) |
| Deployment `cephdag-api` | the API on the compute node, 127.0.0.1:18000 | both modes at once, no switching |

Every pod runs the Ceph image the CephCluster runs (Python 3.9 with the rados bindings,
already on the storage nodes), on the host network as Rook's daemons do. An init
container unpacks the code and installs the lab's hash-locked wheels from PyPI, after
fetching pip and checking it against the lock. The pools are made through Rook's
toolbox with the same commands as `onehost.sh`; Rook leaves pools it did not create
alone. `up` fails unless every pool maps to its own node's OSDs and every worker of both
modes answers. Rerunning `up` after a code change replaces the code and restarts the pods.

*A terabyte.* The disks `up.sh` gives a Rook cluster hold about 180 GB (three 20 GB disks
per storage node); `RAW_DISK_GB=250` gives 2.25 TB. `ingest` runs one Job per shard range,
all at once, so several ranges stream from GCS in parallel (one stream reached 66 MB/s).
`experiments/scale_slice.py` (standard library only) runs on the compute node against
the API. It slices every served dataset in batches (50 datasets per job) in both modes,
with the modes taking turns to go first. It saves each job's record as a JSON line, so a
stopped run resumes, and removes each job's outputs once the record is saved. At the end
it prints the totals per mode and whether each batch gave the same outputs in both modes.

```bash
# on your Mac: CEPH_BACKEND=rook STORAGE_NODES=3 RAW_DISK_GB=250 infra/aws/up.sh, infra/deploy.sh
# on the compute node, inside tmux:
infra/rook.sh up
PLACEMENT=0,1,2 infra/rook.sh ingest 0-209 210-419 420-629 630-839 840-1049 1050-1259
infra/rook.sh status         # the three pools' STORED add up to the input
infra/rook.sh api
python3 experiments/scale_slice.py --keywords put,mug --out ~/scale-slice.jsonl
```

`PLACEMENT=0,1,2` spreads the partitions evenly over the storage nodes, which keeps the
disks balanced; by default half of them go to node 0, as in the local demo.

*The terabyte run* (2026-12-08; the cluster of 12/07 rebuilt with 250 GB disks). Ingest
stored shards 0–1259, 1.14 TB in 58,733 episodes; the last 1,050 shards took 44 minutes as
seven jobs at once, each streaming about 40 MB/s from GCS. `scale_slice.py --keywords
put,mug` then sliced everything in 26 batches per mode (25 of 50 shards, one of 10):

| mode | policy | input | episodes kept | outputs | moved between machines | job time | GB/s | local reads |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| cs | data-local | 1,142.8 GB | 1,972 of 58,733 | 31.0 GB | 10.3 GB (0.9% of the input) | 24.2 min | 0.79 | 99% |
| disagg | fifo-hash | 1,142.8 GB | 1,972 of 58,733 | 31.0 GB | 1,173.9 GB (103%) | 32.9 min | 0.58 | 0% |

![Data moved and job time per batch in both modes](figures/final-7-terabyte.png)

Beside the data, the slice moved 114 times less: only the 1% of reads the scheduler sent
to another node, since every output stayed on the node that made it. Disaggregated, the
whole input crossed the network to the compute node and the outputs crossed back. Running
beside the data also took 26% less time, and the gap held in every batch: disagg took
1.30–1.41 times as long (median 1.35) over the 26 pairs, so unlike the single shard of
12/07 this time difference is not one run's noise. The outputs were identical in all 26
batches. Planning took about 0.2 s for a job of some 1,450 tasks (data-local) and
0.07 s (fifo-hash).

How to read it:
* Each batch ran once per mode, the modes taking turns to go first. A batch (about 45 GB,
  15 GB per storage node) is far larger than what the OSDs cache.
* The interface counters cover only the machines a mode's workers run on. In cs the storage
  nodes sent 11.8 GB against the 10.3 GB computed. In disagg the counter is the compute
  node's alone: it sent 1.08 times the outputs it wrote, and the 1.14 TB it received is not
  in it.
* The script first ran while only shards 0–209 were served (17:26–17:38, while one ingest
  stream was still writing; those batches' times match the rest). Its last batch, shards
  200–209, repeats data of the full run and is left out of the totals; the records of all
  54 jobs are in `final/terabyte/scale-slice.jsonl`.

*How it was tested.* `tests/rook_emulation.py` stands in for kubectl: toolbox commands
go to the one-host Ceph cluster (its CRUSH hosts play the storage nodes), objects are
kept as JSON, and each pod becomes a process running exactly its container's command
and environment from the manifests. With it, `up`, `ingest 217-219` (the fixture in
place of GCS), `api`, `client`, `demo` (`DEMO PASSED`) and `down` all ran against Ceph
19.2.3, with the workers and the API connected as `client.cephdag`. Rerunning `up` was
idempotent. The wheel install ran separately on CPython 3.9 against PyPI.

*First run on Rook* (2026-12-07, AWS us-east-1, 4 × m6i.2xlarge, Ceph 19.2.3 under Rook
v1.19.7 on k3s). `up` made the pools on the right nodes and started all six workers; `ingest 2`
wrote shard 2 as 21 partitions (648.7 MB in 9.8 s from GCS); the slice "put mug" kept 4 of 39
episodes, as in Demo 3, moving 64.3 MB between nodes (the nodes' interface counters: 66.1
MB); `demo` passed. One run per row:

| request | mode | policy | wall s | planning ms | moved MB | local reads |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| slice "cup" (6 of 39 kept) | cs | data-local | 1.03 | 1.9 | 64.33 | 90% |
| | disagg | fifo-hash | 1.56 | 1.0 | 746.92 | 0% |
| preprocess, 128 × 128 | cs | data-local | 29.75 | 11.4 | 79.08 | 98% |
| | cs | heft | 31.55 | 8.9 | 87.60 | 98% |
| | disagg | fifo-hash | 35.73 | 4.9 | 5,456.64 | 0% |
| | disagg | heft | 35.40 | 9.3 | 5,456.64 | 0% |
| slice "cup", then preprocess | cs | heft | 9.64 | 8.9 | 62.13 | 95% |
| | disagg | heft | 9.51 | 9.6 | 1,719.59 | 0% |

Running beside the data moved 91% less for the slice, 98% less for preprocessing and 96% less
for both, and preprocessing ran 12–16% faster. Each kind of request gave one output digest
across modes and policies, and every run was verified. In disagg the frames (2.2 × the input)
are written to a storage node and read back twice, so traffic reaches 8.4 × the input; see
[diagram 4](final/diagrams.md#4-where-the-bytes-go-preprocessing-shard-2-in-both-modes).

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

Expect 307 tests, three skipped without the full DROID shard (part 2). The 44 new ones
are in `tests/test_api.py` and `tests/test_rook.py`.

## Limitations

* **The lab runs are still to do.** F1 ran in memory and on real Ceph on one machine;
  F2 and the lab half of F3 have not run.
* **Raw DROID → RLDS is not built.** The proposal named it as the second workload. Raw
  DROID is 8.7 TB of HDF5 trajectories and stereo video; this branch has no reader for it.
* **Rook: few repeats.** The request rows of 12/07 are single runs; only the terabyte
  slice repeats (26 batches), and only for the slice. The Rook cluster itself comes from Demo 3 patch 3 (`up.sh`,
  `deploy.sh`), which is not in this branch.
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
