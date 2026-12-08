#!/usr/bin/env bash
# The final system on a Rook-managed Ceph cluster, as Kubernetes workloads.
#
# Run from comp-storage/cephdag, where kubectl reaches the cluster. On a k3s server:
#   export KUBECTL="sudo k3s kubectl"
#
#   infra/rook.sh up               pools, Ceph user, config and code; workers of both modes
#   infra/rook.sh ingest 550-552   stream DROID shards from GCS into the pools (Job)
#   infra/rook.sh ingest 0-199 200-399   one Job per range, all at once
#   infra/rook.sh api              (re)start the API with every ingested dataset
#   infra/rook.sh demo             the scripted requests, both modes, in the API pod
#   infra/rook.sh client ARGS...   bin/cstore-client in the API pod, e.g. --keywords put,mug
#   infra/rook.sh status           pods, pools and the API's health
#   infra/rook.sh down [--keep-pools]
#
# What it needs from the cluster: a CephCluster in $ROOK_NAMESPACE with Rook's toolbox
# (deployment rook-ceph-tools), storage nodes labelled $STORAGE_SELECTOR that run OSDs,
# and a compute node labelled $COMPUTE_SELECTOR. Every storage node gets a pool
# cephdag-n<i> pinned to its CRUSH host (made through the toolbox, as infra/onehost.sh
# does; Rook leaves pools it did not create alone) and a worker pod; the compute node
# gets as many worker pods (mode disagg) and the API. Pods run the Ceph image the
# CephCluster runs, plus this checkout's code (ConfigMap cephdag-code) and the lab's
# hash-locked wheels from PyPI; the client.cephdag key may use only the cephdag pools.
#
# Settings (environment), with their defaults:
#   KUBECTL=kubectl  ROOK_NAMESPACE=rook-ceph  NAMESPACE=cephdag
#   STORAGE_SELECTOR=cstore/role=storage  COMPUTE_SELECTOR=cstore/role=compute
#   CEPH_IMAGE (the CephCluster's)  REPLICAS=1 (copies per pool, all on its node)
#   WORKER_CPUS=2  WORKER_MEMORY=4Gi  RESOLUTION=128  PLACEMENT (about half on node 0)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CEPHDAG="$(cd "$HERE/.." && pwd)"
read -r -a KUBE <<< "${KUBECTL:-kubectl}"
ROOK_NAMESPACE="${ROOK_NAMESPACE:-rook-ceph}"
NAMESPACE="${NAMESPACE:-cephdag}"
STORAGE_SELECTOR="${STORAGE_SELECTOR:-cstore/role=storage}"
COMPUTE_SELECTOR="${COMPUTE_SELECTOR:-cstore/role=compute}"
REPLICAS="${REPLICAS:-1}"
WORKER_CPUS="${WORKER_CPUS:-2}"
WORKER_MEMORY="${WORKER_MEMORY:-4Gi}"
RESOLUTION="${RESOLUTION:-128}"
API="http://127.0.0.1:18000"

say() { printf '[rook] %s\n' "$*"; }
die() { printf '[rook] error: %s\n' "$*" >&2; exit 1; }
k() { "${KUBE[@]}" "$@"; }
kn() { "${KUBE[@]}" -n "$NAMESPACE" "$@"; }
tools() { "${KUBE[@]}" -n "$ROOK_NAMESPACE" exec deploy/rook-ceph-tools -- "$@"; }
rookpy() { (cd "$CEPHDAG" && python3 -m experiments.rook "$@"); }
json() {  # json EXPRESSION < JSON: evaluate a Python expression on the parsed input `d`
  python3 -c "import json, sys; d = json.load(sys.stdin); print($1)"
}

check_cluster() {
  command -v python3 >/dev/null || die "python3 is needed (standard library only)"
  k get cephcluster -n "$ROOK_NAMESPACE" >/dev/null 2>&1 \
    || die "no CephCluster in namespace $ROOK_NAMESPACE (or kubectl cannot reach the cluster; KUBECTL='${KUBE[*]}')"
  tools ceph health >/dev/null 2>&1 \
    || die "Rook's toolbox does not answer; apply it: deploy/examples/toolbox.yaml of your Rook release"
}

storage_nodes() {  # NAME=IP per storage node, sorted by name: node i is line i
  k get nodes -l "$STORAGE_SELECTOR" -o json | json '"\n".join(sorted(
    n["metadata"]["name"] + "=" + next(a["address"] for a in n["status"]["addresses"] if a["type"] == "InternalIP")
    for n in d["items"]))'
}

compute_ip() {
  k get nodes -l "$COMPUTE_SELECTOR" -o json | json 'next(a["address"]
    for n in sorted(d["items"], key=lambda n: n["metadata"]["name"])[:1]
    for a in n["status"]["addresses"] if a["type"] == "InternalIP")'
}

ceph_image() {
  if [[ -n "${CEPH_IMAGE:-}" ]]; then
    echo "$CEPH_IMAGE"
  else
    k get cephcluster -n "$ROOK_NAMESPACE" -o jsonpath='{.items[0].spec.cephVersion.image}'
  fi
}

crush_host() {  # crush_host NODE_NAME: its host bucket in the CRUSH map (Rook writes . as -)
  local name="$1"
  tools ceph osd tree -f json | json "next((n['name'] for n in d['nodes'] if n['type'] == 'host'
    and n['name'] in ('$name', '$name'.replace('.', '-')) and n.get('children')), '')"
}

make_pools() {
  local -a nodes=("$@")
  local i name host existing caps=""
  existing="$(tools ceph osd pool ls)"
  if [[ "$REPLICAS" == 1 ]]; then
    tools ceph config set global mon_allow_pool_size_one true
  fi
  for i in "${!nodes[@]}"; do
    name="${nodes[$i]%%=*}"
    host="$(crush_host "$name")"
    [[ -n "$host" ]] || die "storage node $name has no CRUSH host with OSDs (ceph osd tree)"
    if ! grep -qx "cephdag-n$i" <<< "$existing"; then
      say "pool cephdag-n$i on $host (copies: $REPLICAS, failure domain osd)"
      tools ceph osd crush rule create-replicated "cephdag-pin$i" "$host" osd >/dev/null 2>&1 || true
      tools ceph osd pool create "cephdag-n$i" 32 32 replicated "cephdag-pin$i" >/dev/null
      tools ceph osd pool set "cephdag-n$i" size "$REPLICAS" --yes-i-really-mean-it >/dev/null
      tools ceph osd pool set "cephdag-n$i" min_size 1 >/dev/null
      tools ceph osd pool application enable "cephdag-n$i" cephdag >/dev/null
    fi
    check_pool "$i" "$host"
    caps="${caps:+$caps, }allow rwx pool=cephdag-n$i"
  done
  # Only the cephdag pools; caps follow the node count when up runs again.
  if tools ceph auth get-key client.cephdag >/dev/null 2>&1; then
    tools ceph auth caps client.cephdag mon 'allow r' osd "$caps" >/dev/null
  else
    tools ceph auth get-or-create-key client.cephdag mon 'allow r' osd "$caps" >/dev/null
  fi
}

check_pool() {  # check_pool INDEX HOST: the pool's objects land on that host's OSDs
  local osd location
  osd="$(tools ceph osd map "cephdag-n$1" placement-probe -f json | json 'd["acting_primary"]')"
  location="$(tools ceph osd find "$osd" -f json | json 'd["crush_location"].get("host", "")')"
  [[ "$location" == "$2" ]] || die "pool cephdag-n$1 maps to osd.$osd on host '$location', not $2"
}

wait_pgs() {  # wait_pgs COUNT: every placement group of cephdag-n0..COUNT-1 active+clean
  local i clean
  for _ in $(seq 120); do
    clean=1
    for ((i = 0; i < $1; i++)); do
      tools ceph pg ls-by-pool "cephdag-n$i" -f json 2>/dev/null \
        | json 'all(p["state"] == "active+clean" for p in d["pg_stats"]) and bool(d["pg_stats"])' \
        | grep -qx True || clean=0
    done
    [[ $clean == 1 ]] && return
    sleep 5
  done
  die "the cephdag pools' placement groups did not become active+clean"
}

config_map() {  # config_map DIR: cephdag-config from DIR, keeping the served datasets
  local dir="$1"
  kn get configmap cephdag-config -o jsonpath='{.data.datasets\.txt}' > "$dir/datasets.txt" 2>/dev/null || : > "$dir/datasets.txt"
  kn create configmap cephdag-config --from-file="$dir/cluster-cs.json" --from-file="$dir/cluster-disagg.json" \
    --from-file="$dir/nodes.json" --from-file="$dir/datasets.txt" --dry-run=client -o json | k apply -f - >/dev/null
}

up() {
  check_cluster
  local -a nodes
  mapfile -t nodes < <(storage_nodes)
  [[ ${#nodes[@]} -gt 0 && -n "${nodes[0]}" ]] || die "no nodes labelled $STORAGE_SELECTOR"
  local compute image tmp key storage_args=()
  compute="$(compute_ip)" || die "no node labelled $COMPUTE_SELECTOR"
  image="$(ceph_image)"
  say "${#nodes[@]} storage nodes (${nodes[*]}); compute node $compute; image $image"
  make_pools "${nodes[@]}"
  wait_pgs "${#nodes[@]}"
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' RETURN
  key="$(tools ceph auth get-key client.cephdag)"
  rookpy ceph-conf --endpoints "$(k -n "$ROOK_NAMESPACE" get configmap rook-ceph-mon-endpoints -o jsonpath='{.data.data}')" \
    --key "$key" --out "$tmp"
  for node in "${nodes[@]}"; do storage_args+=(--storage "$node"); done
  rookpy config "${storage_args[@]}" --compute "$compute" --out "$tmp"
  rookpy code --out "$tmp/code.tgz"
  k create namespace "$NAMESPACE" --dry-run=client -o json | k apply -f - >/dev/null
  kn create secret generic cephdag-ceph --from-file="$tmp/ceph.conf" --from-file="$tmp/keyring" \
    --dry-run=client -o json | k apply -f - >/dev/null
  config_map "$tmp"
  kn create configmap cephdag-code --from-file="$tmp/code.tgz" --dry-run=client -o json | k apply -f - >/dev/null
  local -a running=()
  kn get daemonset cephdag-storage >/dev/null 2>&1 && running+=(daemonset/cephdag-storage)
  kn get statefulset cephdag-compute >/dev/null 2>&1 && running+=(statefulset/cephdag-compute)
  rookpy manifests --image "$image" --storage-count "${#nodes[@]}" --only storage,compute \
    --storage-selector "$STORAGE_SELECTOR" --compute-selector "$COMPUTE_SELECTOR" \
    --worker-cpus "$WORKER_CPUS" --worker-memory "$WORKER_MEMORY" | k apply -f -
  # Workers that were already running restart to load the new code and configuration;
  # new ones start with it (restarting them too would install the wheels twice).
  if ((${#running[@]})); then kn rollout restart "${running[@]}" >/dev/null; fi
  say "waiting for the workers (the first start installs the wheels: a few minutes)"
  kn rollout status daemonset/cephdag-storage --timeout=20m
  kn rollout status statefulset/cephdag-compute --timeout=20m
  check_workers
  if kn get deployment cephdag-api >/dev/null 2>&1; then api; fi
  say "up; next: infra/rook.sh ingest 2"
}

check_workers() {  # every worker of both modes answers /state, asked from a storage worker pod
  kn exec daemonset/cephdag-storage -- python3 -c '
import json, urllib.request
for mode in ("cs", "disagg"):
    nodes = json.load(open(f"/etc/cephdag/cluster-{mode}.json"))["nodes"]
    for node in nodes:
        if node["worker"]:
            request = urllib.request.Request(node["worker"] + "/state", data=b"{\"keys\": []}",
                                             headers={"Content-Type": "application/json"})
            urllib.request.urlopen(request, timeout=10).read()
    count = sum(1 for node in nodes if node["worker"])
    print(f"mode {mode}: {count} workers answer")'
}

ingest() {
  [[ $# -gt 0 ]] || die "name the shards, e.g. infra/rook.sh ingest 550-552 (several ranges run at once)"
  check_cluster
  local image count placement shards name stamp current started
  local -a jobs=() pending=() still=() failed=()
  python3 - "$@" <<'EOF' || die "shard ranges must look like 2 or 0-199 and must not overlap"
import sys
seen = set()
for text in sys.argv[1:]:
    first, _, last = text.partition("-")
    shards = set(range(int(first), int(last or first) + 1))
    if not shards or seen & shards:
        sys.exit(1)
    seen |= shards
EOF
  image="$(ceph_image)"
  count="$(kn get configmap cephdag-config -o jsonpath='{.data.nodes\.json}' | json 'len(d)')" \
    || die "run infra/rook.sh up first"
  placement="${PLACEMENT:-$(rookpy placement "$count")}"
  stamp="$(date +%s)"
  for shards in "$@"; do
    name="cephdag-ingest-$stamp-${#jobs[@]}"
    say "ingest shards $shards (placement $placement) as job $name"
    rookpy ingest-job --image "$image" --name "$name" --shards "$shards" --placement "$placement" \
      --resolution "$RESOLUTION" --compute-selector "$COMPUTE_SELECTOR" | k apply -f - >/dev/null
    jobs+=("$name")
  done
  # Each pod installs the wheels first (a few minutes), then streams its shards.
  if [[ ${#jobs[@]} -eq 1 ]]; then
    kn wait --for=condition=ready pod -l job-name="$name" --timeout=20m >/dev/null 2>&1 || true
    kn logs -f "job/$name" || true
  else
    say "${#jobs[@]} jobs run at once; to watch one: ${KUBE[*]} -n $NAMESPACE logs -f job/${jobs[0]}"
  fi
  started=$SECONDS
  pending=("${jobs[@]}")
  while ((${#pending[@]})); do
    still=()
    for name in "${pending[@]}"; do
      if [[ "$(kn get job "$name" -o jsonpath='{.status.succeeded}')" == 1 ]]; then
        continue
      elif [[ -n "$(kn get job "$name" -o jsonpath='{.status.failed}')" ]]; then
        failed+=("$name")
      else
        still+=("$name")
      fi
    done
    if ((${#jobs[@]} > 1 && ${#still[@]} < ${#pending[@]})); then
      say "$((${#jobs[@]} - ${#still[@]})) of ${#jobs[@]} jobs finished after $(((SECONDS - started) / 60)) min"
    fi
    pending=("${still[@]}")
    ((${#pending[@]})) || break
    ((SECONDS - started < 6 * 3600)) || die "still running after 6 hours: ${pending[*]}"
    sleep 5
  done
  ((${#failed[@]} == 0)) || die "failed: ${failed[*]} (${KUBE[*]} -n $NAMESPACE logs job/${failed[0]});" \
    "run the same ingest again: shards already stored are skipped"
  current="$(kn get configmap cephdag-config -o jsonpath='{.data.datasets\.txt}')"
  current="$(python3 - "$RESOLUTION" "$current" "$@" <<'EOF'
import sys
resolution, current, ranges = sys.argv[1], sys.argv[2], sys.argv[3:]
names = [name for name in current.replace("\n", "").split(",") if name]
for text in ranges:
    first, _, last = text.partition("-")
    names += [f"droid-{resolution}-{s:05d}" for s in range(int(first), int(last or first) + 1)]
print(",".join(dict.fromkeys(names)))
EOF
)"
  kn patch configmap cephdag-config --type merge -p "{\"data\": {\"datasets.txt\": \"$current\"}}" >/dev/null
  say "$(awk -F, '{print NF}' <<< "$current") datasets served after the next api; next: infra/rook.sh api"
}

api() {
  check_cluster
  local image count existed=""
  image="$(ceph_image)"
  count="$(kn get configmap cephdag-config -o jsonpath='{.data.nodes\.json}' | json 'len(d)')"
  [[ -n "$(kn get configmap cephdag-config -o jsonpath='{.data.datasets\.txt}')" ]] \
    || die "no datasets yet: infra/rook.sh ingest SHARDS"
  kn get deployment cephdag-api >/dev/null 2>&1 && existed=1
  rookpy manifests --image "$image" --storage-count "$count" --only api \
    --compute-selector "$COMPUTE_SELECTOR" | k apply -f - >/dev/null
  if [[ -n "$existed" ]]; then kn rollout restart deployment/cephdag-api >/dev/null; fi
  kn rollout status deployment/cephdag-api --timeout=20m
  for _ in $(seq 60); do
    if kn exec deployment/cephdag-api -- python3 -c "import urllib.request; urllib.request.urlopen('$API/health', timeout=5)" 2>/dev/null; then
      say "API up on the compute node at $API (from there: ../bin/cstore-client --server $API ...)"
      say "or from here: infra/rook.sh client --keywords put,mug"
      return
    fi
    sleep 2
  done
  die "the API does not answer; kubectl -n $NAMESPACE logs deployment/cephdag-api"
}

client() {
  kn exec deployment/cephdag-api -- python3 bin/cstore-client --server "$API" "$@"
}

demo() {
  kn exec deployment/cephdag-api -- python3 -m experiments.local_demo --server "$API"
}

status() {
  kn get pods -o wide
  tools ceph df | grep -E 'POOL|cephdag-n' || true
  kn exec deployment/cephdag-api -- python3 -c "import urllib.request; print(urllib.request.urlopen('$API/cluster', timeout=5).read().decode())" 2>/dev/null \
    || say "the API is not running"
}

down() {
  k delete namespace "$NAMESPACE" --ignore-not-found --wait=true
  if [[ "${1:-}" == --keep-pools ]]; then
    say "kept the cephdag pools and client.cephdag"
    return
  fi
  local pool rule
  tools ceph config set mon mon_allow_pool_delete true
  for pool in $(tools ceph osd pool ls | grep -E '^cephdag-n[0-9]+$' || true); do
    tools ceph osd pool rm "$pool" "$pool" --yes-i-really-really-mean-it
  done
  tools ceph config set mon mon_allow_pool_delete false
  for rule in $(tools ceph osd crush rule ls | grep -E '^cephdag-pin[0-9]+$' || true); do
    tools ceph osd crush rule rm "$rule"
  done
  tools ceph auth del client.cephdag 2>/dev/null || true
  say "removed namespace $NAMESPACE, the cephdag pools, their CRUSH rules and client.cephdag"
}

case "${1:-}" in
  up) up ;;
  ingest) shift; ingest "$@" ;;
  api) api ;;
  demo) demo ;;
  client) shift; client "$@" ;;
  status) status ;;
  down) shift; down "$@" ;;
  *) sed -n '2,30p' "$0"; exit 2 ;;
esac
