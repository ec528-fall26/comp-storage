# Computational Storage — EC528 Final

**Team** — Aakash, Harshada, Ivan, Jeehan, Mason

**Mentors** — Alex Merenstein, Vasily Tarasov, Anthony Hsu, IBM Research

Preparing a robot-learning dataset means reading camera recordings and robot state,
transforming them, and writing the results back to storage. When workers run beside
the stored data, much of that traffic stays local. This project measures when that
saves time and how to schedule the work across multiple storage nodes.

## The final system

One HTTP API in front of a multi-node scheduler. A user asks for a keyword slice of
DROID, for DROID preprocessing, or for both; the scheduler places every task and every
output with the chosen policy, and workers run beside the data in Ceph. The same request
runs with workers on the storage nodes (`cs`) or on separate compute nodes (`disagg`), and
gives the same outputs.

```bash
cd cephdag
python3 -m venv /tmp/cstore-final
/tmp/cstore-final/bin/pip install -r requirements-onehost.txt
/tmp/cstore-final/bin/python -m experiments.local_demo      # ends with DEMO PASSED
```

That runs the whole request path in one process (Python 3.9–3.13). On real Ceph on one
Ubuntu machine: `sudo cephdag/infra/onehost.sh up`, `ingest`, `api`, `demo`. On the
eight-node lab: `cephdag/infra/lab-api.sh`. On Kubernetes with Rook: `cephdag/infra/rook.sh`.
Design, commands and results:
[part 3, the final system](docs/design-document-final.md); diagrams of what was built:
[docs/final/diagrams.md](docs/final/diagrams.md).

| Part | What it does | Design and reproduction |
| --- | --- | --- |
| Final: API over the scheduler | Slices and preprocesses DROID through one API, placed by the multi-node scheduler | [part 3](docs/design-document-final.md) |
| Keyword-slice API (Demo 3) | Accepts keywords over HTTP and filters DROID episodes on one CephFS storage node. Uses the job queue and worker from Demo 2. | [part 1](docs/design-document.md) |
| Multi-node scheduler (Demo 3) | Executes task graphs over Ceph RADOS, choosing where each task runs and where its outputs are stored. Evaluated on eight storage nodes emulated on one host. | [part 2](docs/design-document-multinode.md) |

## Start here

```bash
git clone --branch final-demo https://github.com/ec528-fall26/comp-storage.git
cd comp-storage
```

All commands in this README start at the repository root.

| Goal | Instructions |
| --- | --- |
| Run the final system | [Part 3](docs/design-document-final.md): local demo, real Ceph on one host, or the lab |
| Understand the Demo 3 presentation | [Team slides](slides/demo3_combined_v2.pptx) and the [ten-minute narrative](docs/demo3-narrative.md) |
| Recreate the published charts from the included measurements | Run the commands below. Requires Python and Matplotlib. |
| Run the multi-node code's local tests | Follow [local tests](docs/design-document-multinode.md#local-tests). Requires Python, NumPy, DROID dependencies, and Rust. |
| Rerun the multi-node experiments | Follow [lab setup](docs/design-document-multinode.md#3-setup), then [experiments](docs/design-document-multinode.md#4-experiments-and-results). Requires a Linux Docker host with sufficient CPU, memory, and disk. |
| Run the keyword-slice API or reproduce its AWS measurement | Follow [the API setup](docs/design-document.md#the-slice-api-demo-3) and [experiment 12](docs/design-document.md#experiment-12-in-place-vs-send-everything). |
| Check the original conversion pipeline locally | With Docker running, execute `bash experiments/00_smoke_local.sh`. Success ends with `SMOKE TEST PASSED`. |

### Recreate the published charts

The repository includes the experiment records used for the presentation. Recreating
their tables and charts takes those saved measurements as input.

```bash
python3 -m venv /tmp/demo3-figures-venv
/tmp/demo3-figures-venv/bin/python -m pip install matplotlib
/tmp/demo3-figures-venv/bin/python docs/demo3-cephdag/demo-data/make_figures.py \
    docs/demo3-cephdag/records/campaigns /tmp/demo3-figures
/tmp/demo3-figures-venv/bin/python docs/demo3-cephdag/demo-data/make_diagrams.py \
    /tmp/demo3-figures
```

Open `/tmp/demo3-figures/tables.md` and the generated PNGs. `checks.csv` reports
422 measured runs across 17 plotted campaigns, zero failed verifications, and one
output digest per comparison cell. Fonts and rendering can vary with the local
Matplotlib installation. The [results guide](docs/demo3-cephdag/README.md) maps the
tables and records to each experiment.

## Demo 3 results

| Experiment | Configuration | Measured result |
| --- | --- | --- |
| Keyword slice | Two AWS instances, six DROID shards | 33.4 s in place and 33.7 s on separate compute. Cross-host traffic fell from 6,127.5 MB to about 0.1 MB. |
| Compute intensity | Eight storage nodes, 16 workers per mode, 16 GiB of synthetic data | The plotted speedup fell from 5.60× to 1.08× as computation per byte increased. |
| DROID preprocessing | 496 GB in seven batches, eight workers per mode, stored intermediate frames | 5.85 h to 1.55 h, a 3.76× speedup. Network traffic fell from 4,107 GB to 6.2 GB. |
| Uneven data | 65 of 128 synthetic shards on one node | Link-aware HEFT cut the light-workload run from 45.5 s to 18.3 s. A one-time linear program with an improved dispatcher reduced it further in a subsequent campaign. |

The multi-node measurements use real Ceph in containers sharing one physical host,
with shaped network links. The design document records the policies, worker counts,
repeat counts, and limitations behind each comparison.

## Repository layout

| Path | Contents |
| --- | --- |
| `bin/cstore-client` | The client for both APIs |
| `src/cstore/` | Keyword-slice API on CephFS, queue, service, and worker |
| `src/worker/`, `src/third_party/` | Container environment and the LeRobot converter |
| `infra/`, `experiments/`, `tests/` | API/conversion deployment, experiments, and tests |
| `cephdag/` | The final API (`cephdag/api.py`), multi-node client, scheduler, workers, Rust planner, lab, campaigns, and tests |
| `docs/design-document-final.md` | The final system: design and reproduction |
| `docs/final/` | Records of the final system's runs |
| `docs/design-document.md` | API/conversion design and reproduction |
| `docs/design-document-multinode.md` | Multi-node design and reproduction |
| `docs/demo3-cephdag/` | Results, analyses, charts, slide sources, and source-history bundles |
| `docs/demo3-cephdag/records/` | Complete supplied experiment records, about 757 MB before Git compression |
| `slides/` | Current presentation files |

The raw DROID corpus is downloaded during lab setup. The included `records/` directory
contains measurements and execution traces. Earlier submissions are retained on the
`demo-1` and `demo-2` branches. The original scope is in the
[design proposal](docs/design-proposal.md).
