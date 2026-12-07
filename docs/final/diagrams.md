# What was built: the final system in diagrams

*Final version (12/09). Companion to [part 3, the final system](../design-document-final.md).*

Six Mermaid diagrams of the final system, as it ran on the Rook cluster on AWS on
2026-12-07. GitHub renders them on this page; rendered copies for slides are in
[`docs/figures/`](../figures/) (`final-1-system.png` to `final-6-where.png`). The Mermaid
sources can also be pasted into <https://mermaid.live>.

Colours: blue is control (the API and coordinator), amber the workers and the functions they
run, green data in Ceph, grey what you run, purple Rook. Thick green arrows stay on one node;
dotted red arrows cross the network.

## Contents

- [1. The system, as deployed on Rook](#1-the-system-as-deployed-on-rook)
- [2. A request, step by step](#2-a-request-step-by-step)
- [3. The work: DROID tasks for one partition](#3-the-work-droid-tasks-for-one-partition)
- [4. Where the bytes go: preprocessing shard 2 in both modes](#4-where-the-bytes-go-preprocessing-shard-2-in-both-modes)
- [5. Bringing it up and running it](#5-bringing-it-up-and-running-it)
- [6. One codebase, four places it runs](#6-one-codebase-four-places-it-runs)

## 1. The system, as deployed on Rook

What runs where on the AWS cluster of 2026-12-07, and the path of a request (① to ⑥).
In mode **cs** the coordinator sends each task to the worker on the storage node whose pool
holds its input, so reads and writes stay on that node (thick green arrows). In mode
**disagg** the same tasks go to three workers on the compute node, which stores nothing, so
every read and write crosses the network (dotted red arrows). Both sets of workers run at
the same time; each request picks a mode.

```mermaid
flowchart TB
  classDef ctl fill:#dbeafe,stroke:#1d4ed8,color:#0b1f4d
  classDef work fill:#fef3c7,stroke:#b45309,color:#422006
  classDef store fill:#dcfce7,stroke:#15803d,color:#052e16
  classDef ext fill:#f3f4f6,stroke:#6b7280,color:#111827
  classDef rook fill:#ede9fe,stroke:#6d28d9,color:#2e1065

  subgraph MAC["Your Mac"]
    AWSUP["infra/aws/up.sh + infra/deploy.sh<br/>(Demo 3 Rook setup)"]:::ext
    COPY["rsync cephdag/ + bin/,<br/>ssh to the compute node"]:::ext
  end
  GCS[("Google Cloud Storage<br/>DROID 1.0.1 RLDS, public<br/>shard 2: 649 MB, 39 episodes")]:::ext

  subgraph CN["Compute node · k3s server · our pods in namespace cephdag, Rook in rook-ceph"]
    OP["Rook operator + toolbox<br/>(runs Ceph on the storage nodes)"]:::rook
    RS["infra/rook.sh (kubectl)<br/>up · ingest · api · client · demo · down"]:::ext
    CLIENT["bin/cstore-client"]:::ext
    API["<b>cephdag-api</b> · Deployment<br/>HTTP API on 127.0.0.1:18000<br/>job queue → graph builder →<br/>coordinator + placement policy"]:::ctl
    DW["<b>cephdag-compute</b> · StatefulSet<br/>3 workers for mode <b>disagg</b><br/>2 CPU / 4 GiB each, no storage"]:::work
    JOB["<b>cephdag-ingest</b> · Job<br/>splits the shard into 21 partitions<br/>(≤ 64 MiB), ≈ half to node 0"]:::work
  end

  subgraph STORAGE["3 storage nodes · k3s agents · Ceph 19.2.3 under Rook: mons, 3 OSDs per node on raw EBS disks"]
    subgraph SN2["Storage node 2"]
      W2["worker · mode <b>cs</b><br/>DaemonSet pod"]:::work
      P2[("pool <b>cephdag-n2</b>")]:::store
    end
    subgraph SN1["Storage node 1"]
      W1["worker · mode <b>cs</b><br/>DaemonSet pod"]:::work
      P1[("pool <b>cephdag-n1</b>")]:::store
    end
    subgraph SN0["Storage node 0"]
      W0["worker · mode <b>cs</b><br/>DaemonSet pod, 2 CPU / 4 GiB"]:::work
      P0[("pool <b>cephdag-n0</b><br/>≈ half the partitions")]:::store
    end
  end

  AWSUP -- "① launch EC2; install k3s, Rook, Ceph" --> OP
  COPY -- "② copy the code, log in" --> RS
  RS -. "creates the pools, a Ceph user, the pods" .-> API
  GCS -- "③ ingest: stream the shard, MD5 checked" --> JOB
  CLIENT <-- "④ POST /jobs (keywords, function, policy, mode)<br/>⑥ result: episodes kept, where each task ran, bytes moved" --> API
  API -- "⑤ mode cs: each task to the worker beside its data" --> W0
  API --> W1
  API --> W2
  API -- "⑤ mode disagg" --> DW
  W0 == "same node:<br/>no network" ==> P0
  W1 == "same node" ==> P1
  W2 == "same node" ==> P2
  DW -. "every read and write<br/>crosses the network" .-> P0
  DW -.-> P1
  DW -.-> P2

  linkStyle 9,10,11 stroke:#15803d,stroke-width:3px
  linkStyle 12,13,14 stroke:#dc2626,stroke-width:2px
```

Rendered: [`final-1-system.png`](../figures/final-1-system.png)

## 2. A request, step by step

The keyword slice from the first run on Rook: 4 of 39 episodes kept, 1.18 s, 64.3 MB moved
between nodes. Steps 8 to 13 repeat until every task has finished; a preprocessing request
runs the same loop over more tasks. The data never passes through the API or the client.

```mermaid
sequenceDiagram
  autonumber
  actor U as You · bin/cstore-client
  participant A as cephdag-api<br/>(queue, checks, summary)
  participant C as Coordinator + policy<br/>(in the API pod)
  participant W as Workers<br/>(storage nodes in cs,<br/>compute node in disagg)
  participant R as Ceph RADOS<br/>pools cephdag-n0..n2

  U->>A: GET /health
  A-->>U: {"ok": true, "backend": "cephdag"}
  U->>A: POST /jobs {"keywords": ["put", "mug"], "policy": "data-local", "mode": "cs"}
  Note over A,C: Checks every field: unknown fields, bad values, datasets not served or unknown policies get 400 or 404 with a reason.
  A-->>U: 202 {"job_id": "slice-12b29fd5de60", "status": "queued"}
  Note over A,C: Jobs run one at a time, in order.
  A->>R: read datasets/droid-128-00002/droid.json (where the 21 partitions are)
  A->>C: task graph: 21 × keyword_slice (+ decode → video, stats, parquet for preprocessing)
  A->>W: POST /state to every worker of the mode
  Note over A,W: A mode whose workers do not answer fails here, before any task runs.
  loop until every task has finished
    C->>C: policy decides: which ready task, on which worker, each output to which pool
    C->>W: POST /submit (task, where its inputs are, output pools)
    W->>R: read the inputs (from its own node's pool: no network)
    W->>W: run the function, e.g. keyword_slice
    W->>R: write the outputs to the chosen pools, then a completion record
    C->>W: POST /state, then /ack (collect finished tasks)
  end
  C-->>A: wall time, planning time, where every task ran and every output went
  Note over A,C: Summary from stored sizes: bytes moved between nodes, per node and in total, local-read fraction, output digest. With verify, re-checks the outputs independently.
  A->>R: remove intermediate objects (keep "final")
  U->>A: GET /jobs/slice-12b29fd5de60 (polls)
  A-->>U: done · 4 of 39 episodes kept · 1.18 s · 64.3 MB moved
```

Rendered: [`final-2-request.png`](../figures/final-2-request.png)

## 3. The work: DROID tasks for one partition

Every request is a graph of these tasks, one chain per partition (21 for shard 2). A
**slice** request runs `keyword_slice` only; **preprocess** runs the pipeline from
`decode_resize`; **slice-preprocess** runs both, chained, so only the matching episodes are
decoded. With `fused: true` the pipeline is one task per partition.

```mermaid
flowchart TB
  classDef obj fill:#dcfce7,stroke:#15803d,color:#052e16
  classDef fn fill:#fef3c7,stroke:#b45309,color:#422006
  classDef note fill:#f8fafc,stroke:#94a3b8,color:#334155,stroke-dasharray:4 3

  P[("<b>episodes</b> · one partition (≤ 64 MiB) in its node's pool: per step, 14 robot-state values and JPEGs from 3 cameras; per episode, the instruction and its alternative phrasings")]:::obj

  SL["<b>keyword_slice@1</b> · request <b>slice</b><br/>keeps the episodes whose instruction has every keyword as a whole word (the Demo 3 CephFS rule)"]:::fn

  D["<b>decode_resize@1</b><br/>JPEG → RGB, 128 × 128"]:::fn
  F[("<b>frames</b> · raw pixels<br/>≈ 2.2 × the partition")]:::obj
  S[("<b>state</b> · float64")]:::obj

  V["<b>encode_video@1</b><br/>FFV1, lossless, bit-exact;<br/>one video per camera per episode"]:::fn
  FS["<b>frame_stats@1</b><br/>exact per-frame channel<br/>sums and sums of squares"]:::fn
  PQ["<b>state_parquet@1</b><br/>episode, step,<br/>instruction, state"]:::fn
  VO[("<b>video</b>")]:::obj
  SO[("<b>stats</b>")]:::obj
  PO[("<b>parquet</b>")]:::obj

  P --> SL
  SL -- "matching episodes only, bytes unchanged<br/>(request <b>slice-preprocess</b> continues)" --> D
  P -- "request <b>preprocess</b>" --> D
  D --> F & S
  F --> V --> VO
  F --> FS --> SO
  S --> PQ --> PO

  FUSED["<b>droid_fused@1</b> (fused: true)<br/>decode, video, stats and parquet in one task:<br/>frames and state stay in memory, never stored;<br/>same output bytes as the four tasks"]:::note
  D ~~~ FUSED
```

Rendered: [`final-3-pipeline.png`](../figures/final-3-pipeline.png)

## 4. Where the bytes go: preprocessing shard 2 in both modes

Measured on Rook on 2026-12-07 (one run per mode and policy): preprocessing the 646.5 MB
shard at 128 × 128 moved 5,457 MB between nodes in mode disagg and 79 to 88 MB in mode cs.
The totals are measured; ① to ③ are the pipeline's own sizes, and ④ is what remains of the
measured total. The frames are 2.2 times the input; in disagg they are written to a storage
node and read back twice (by `encode_video` and `frame_stats`), which is why the traffic
reaches 8.4 times the input. In cs they never leave the node unless the policy moves a task.
Outputs were byte-identical in both modes.

```mermaid
flowchart LR
  classDef obj fill:#dcfce7,stroke:#15803d,color:#052e16
  classDef fn fill:#fef3c7,stroke:#b45309,color:#422006
  classDef total fill:#fee2e2,stroke:#b91c1c,color:#450a0a
  classDef good fill:#dcfce7,stroke:#15803d,color:#052e16

  subgraph CS["Mode cs: each task on the storage node that holds its partition"]
    direction LR
    cP[("partition")]:::obj
    cD["decode_resize"]:::fn
    cF[("frames + state")]:::obj
    cE["encode_video, frame_stats,<br/>state_parquet"]:::fn
    cO[("outputs")]:::obj
    cT["<b>79–88 MB moved</b> (measured)<br/>98% less: only the reads and writes<br/>the policy placed off the node"]:::good
    cP -- "same node" --> cD -- "same node" --> cF -- "same node" --> cE -- "same node" --> cO
    cO ~~~ cT
  end

  subgraph DIS["Mode disagg: workers on the compute node (no storage there)"]
    direction LR
    dP[("partitions<br/>on the storage nodes<br/>646.5 MB")]:::obj
    dD["decode_resize<br/>(compute node)"]:::fn
    dF[("frames + state<br/>on the storage nodes")]:::obj
    dE["encode_video, frame_stats,<br/>state_parquet (compute node)"]:::fn
    dO[("outputs<br/>on the storage nodes")]:::obj
    dT["<b>5,457 MB moved</b> (measured)<br/>≈ 8.4 × the input"]:::total
    dP == "① 0.65 GB: input" ==> dD
    dD == "② 1.45 GB: frames" ==> dF
    dF == "③ 2.90 GB: frames, read twice" ==> dE
    dE == "④ ≈ 0.46 GB: outputs" ==> dO
    dO ~~~ dT
  end

  linkStyle 0,1,2,3 stroke:#15803d,stroke-width:2px
  linkStyle 5,6,7,8 stroke:#dc2626,stroke-width:3px
```

Rendered: [`final-4-bytes.png`](../figures/final-4-bytes.png)

## 5. Bringing it up and running it

The commands, in order. The first three steps are your Demo 3 Rook setup; the rest is
`cephdag/infra/rook.sh`, run on the compute node. `up` stops with the reason if a pool is not
on its node's disks or a worker does not answer, and can be run again after a fix.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 520, "rankSpacing": 38, "nodeSpacing": 30}}}%%
flowchart TB
  classDef mac fill:#f3f4f6,stroke:#6b7280,color:#111827
  classDef step fill:#dbeafe,stroke:#1d4ed8,color:#0b1f4d
  classDef made fill:#ffffff,stroke:#94a3b8,color:#334155
  classDef check fill:#fef9c3,stroke:#a16207,color:#422006
  classDef done fill:#dcfce7,stroke:#15803d,color:#052e16

  subgraph MAC["On your Mac · once per cluster"]
    A["<b>infra/aws/up.sh</b> · 4 × m6i.2xlarge, 3 raw 20 GB disks per storage node, SSH open to your network only"]:::mac
    B["<b>infra/deploy.sh</b> · k3s server + 3 agents, Rook v1.19.7, CephCluster with Ceph 19.2.3 on host networking"]:::mac
    C["<b>rsync</b> cephdag/ + bin/ to the compute node, then <b>ssh</b> in"]:::mac
    A --> B --> C
  end

  subgraph UPS["infra/rook.sh up · on the compute node · safe to run again"]
    UP["find the storage nodes (label cstore/role=storage), the compute node, and the Ceph image Rook runs"]:::step
    POOLS["through Rook's toolbox: pool <b>cephdag-n‹i›</b> per storage node, with a CRUSH rule rooted at that node; Ceph user <b>client.cephdag</b> allowed only those pools"]:::made
    CONF["Secret <b>cephdag-ceph</b> (ceph.conf from Rook's mon endpoints + key) · ConfigMaps <b>cephdag-config</b> (cluster files, node map, datasets) and <b>cephdag-code</b> (the code, 100 KB)"]:::made
    PODS["DaemonSet <b>cephdag-storage</b> (mode cs) + StatefulSet <b>cephdag-compute</b> (mode disagg); an init container unpacks the code and installs the lab's hash-locked wheels from PyPI"]:::made
    CHK["checks every pool maps to its node's OSDs and all 6 workers answer; otherwise stops with the reason"]:::check
    UP --> POOLS --> CONF --> PODS --> CHK
  end

  subgraph RUN["Use it · on the compute node"]
    ING["<b>infra/rook.sh ingest 2</b> · a Job streams shard 2 from Google Cloud Storage, checks its MD5, writes 21 partitions into the pools (≈ half on node 0)"]:::step
    API["<b>infra/rook.sh api</b> · Deployment: writes the scheduler's models and serves every ingested dataset on 127.0.0.1:18000"]:::step
    USE["<b>infra/rook.sh client --keywords put,mug</b> · <b>infra/rook.sh demo</b>: 8 requests in both modes → DEMO PASSED"]:::done
    DOWN["<b>infra/rook.sh down</b> removes the namespace, pools, rules and user (Rook's own pools untouched); then <b>infra/aws/down.sh</b> on your Mac"]:::mac
    ING --> API --> USE --> DOWN
  end

  C --> UP
  CHK --> ING
```

Rendered: [`final-5-bringup.png`](../figures/final-5-bringup.png)

## 6. One codebase, four places it runs

The same code (`cephdag/`) runs in memory on any laptop, on real Ceph on one Linux host,
on the eight-node Docker lab of Demo 3, and on Rook on AWS. All but the lab have run the
eight demo requests end to end with identical outputs in both modes.

```mermaid
flowchart LR
  classDef code fill:#dbeafe,stroke:#1d4ed8,color:#0b1f4d
  classDef ran fill:#dcfce7,stroke:#15803d,color:#052e16
  classDef notyet fill:#fef9c3,stroke:#a16207,color:#422006

  CODE["<b>One codebase</b> (cephdag/)<br/>HTTP API · task graphs · coordinator · workers<br/>12 placement policies, plus beam search and MCTS in Rust<br/>DROID functions: keyword_slice, decode_resize, encode_video, frame_stats, state_parquet"]:::code

  L1["<b>Local demo</b> · any laptop<br/>experiments/local_demo.py<br/>in-memory storage, emulated network<br/>✔ DEMO PASSED (10 s)"]:::ran
  L2["<b>Real Ceph on one Linux host</b><br/>infra/onehost.sh<br/>Ceph 19.2.3 from Ubuntu, 3 OSDs<br/>✔ DEMO PASSED, straggler pilot"]:::ran
  L3["<b>Eight-node lab</b> (Docker, one host)<br/>infra/lab-api.sh<br/>where Demo 3's measurements ran<br/>✘ not run with the final API yet"]:::notyet
  L4["<b>Rook on AWS</b> (k3s, 4 VMs)<br/>infra/rook.sh<br/>Ceph run by Rook on real disks<br/>✔ DEMO PASSED, 2026-12-07"]:::ran

  CODE --> L1 & L2 & L3 & L4
```

Rendered: [`final-6-where.png`](../figures/final-6-where.png)
