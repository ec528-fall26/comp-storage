#!/usr/bin/env bash
# The final system on real Ceph, on one Linux machine: no Docker, no lab, no cloud.
#
#   sudo cephdag/infra/onehost.sh up        # Ceph (1 mon, 1 mgr, N OSDs), pools, workers
#   sudo cephdag/infra/onehost.sh ingest    # DROID fixture copies into RADOS
#   sudo cephdag/infra/onehost.sh api       # the API on 127.0.0.1:8000, in the background
#   sudo cephdag/infra/onehost.sh demo      # the scripted requests against that API
#   sudo cephdag/infra/onehost.sh straggler # slow node 0 and rerun one request per policy
#   sudo cephdag/infra/onehost.sh down      # stop everything and delete DIR
#
# Ubuntu 24.04 packages (Ceph 19.2.3):
#   sudo apt-get install -y --no-install-recommends ceph-mon ceph-osd ceph-mgr ceph-common python3-rados
#
# Each storage node is one OSD with a sparse file as its BlueStore device and its own
# single-copy pool node<i>, pinned to it by a CRUSH rule, as in the lab. Workers run as
# separate processes, each on its own loopback address: cs workers on 127.0.2.x (one per
# storage node), disagg workers on 127.0.1.x (compute-only). Both sets run at once; the
# API serves both modes. All of it shares one machine, so times say nothing about a
# network; moved bytes are counted from stored sizes.
#
# Settings (environment): ONEHOST_DIR (default /var/tmp/cephdag-onehost), NODES (3),
# OSD_GIB (6, sparse), COPIES (6), PORT (8000), PYTHON (a python3 that can import rados).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CEPHDAG="$(cd "$HERE/.." && pwd)"
DIR="${ONEHOST_DIR:-/var/tmp/cephdag-onehost}"
NODES="${NODES:-3}"
OSD_GIB="${OSD_GIB:-6}"
COPIES="${COPIES:-6}"
PORT="${PORT:-8000}"
CONF="$DIR/ceph.conf"
VENV="$DIR/venv"

say() { printf '[onehost] %s\n' "$*"; }
die() { printf '[onehost] error: %s\n' "$*" >&2; exit 1; }
ceph_() { "${CEPH_CLI[@]}" --conf "$CONF" --connect-timeout 10 "$@"; }
CEPH_CLI=(ceph)

need_root() { [[ $EUID -eq 0 ]] || die "run as root (Ceph daemons and their data directory)"; }

python_with_rados() {
  local candidate
  for candidate in "${PYTHON:-}" python3.12 /usr/bin/python3 python3; do
    [[ -n "$candidate" ]] || continue
    if command -v "$candidate" >/dev/null && "$candidate" -c 'import rados' 2>/dev/null; then
      command -v "$candidate"
      return
    fi
  done
  die "no python3 imports rados; install python3-rados (apt) or set PYTHON"
}

venv() {
  # The ceph command is Python; where python3 is not the one python3-rados was built for,
  # run it with one that is.
  if ! ceph --version >/dev/null 2>&1; then
    CEPH_CLI=("$(python_with_rados)" "$(command -v ceph)")
  fi
  if [[ ! -x "$VENV/bin/python" ]]; then
    say "creating $VENV (with the system's rados bindings) and installing the DROID dependencies"
    "$(python_with_rados)" -m venv --system-site-packages "$VENV"
    "$VENV/bin/pip" install -q -r "$CEPHDAG/requirements-onehost.txt"
  fi
  "$VENV/bin/python" -c 'import rados, numpy, av, PIL, pyarrow'
}

wait_for() {  # wait_for SECONDS DESCRIPTION COMMAND...
  local seconds=$1 what=$2
  shift 2
  for _ in $(seq "$seconds"); do
    if "$@" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  die "timed out waiting for $what"
}

osds_up() {
  [[ "$(ceph_ osd stat -f json | grep -o '"num_up_osds":[0-9]*' | cut -d: -f2)" == "$NODES" ]]
}

pgs_clean() {
  ceph_ pg stat -f json | "$VENV/bin/python" -c '
import json, sys
s = json.load(sys.stdin)["pg_summary"]
states = {x["name"]: x["num"] for x in s.get("num_pg_by_state", [])}
sys.exit(0 if s["num_pgs"] and states.get("active+clean") == s["num_pgs"] else 1)'
}

up() {
  need_root
  for tool in ceph ceph-mon ceph-osd ceph-mgr ceph-authtool monmaptool; do
    command -v "$tool" >/dev/null || die "$tool missing; see the apt-get line at the top of this script"
  done
  [[ ! -e "$DIR/ceph.conf" ]] || die "$DIR already holds a cluster; run '$0 down' first"
  mkdir -p "$DIR"/{run,log,mon,mgr,osd,keyring}
  venv
  local fsid
  fsid="$(cat /proc/sys/kernel/random/uuid)"
  cat > "$CONF" <<EOF
[global]
fsid = $fsid
mon_initial_members = a
mon_host = [v2:127.0.0.1:3300,v1:127.0.0.1:6789]
public_network = 127.0.0.0/8
auth_cluster_required = cephx
auth_service_required = cephx
auth_client_required = cephx
osd_pool_default_size = 1
osd_pool_default_min_size = 1
mon_allow_pool_size_one = true
mon_allow_pool_delete = true
osd_pool_default_pg_autoscale_mode = off
run_dir = $DIR/run
admin_socket = $DIR/run/\$cluster-\$name.asok
log_file = $DIR/log/\$name.log
mon_cluster_log_file = $DIR/log/cluster.log
mon_data = $DIR/mon/\$cluster-\$id
mgr_data = $DIR/mgr/\$cluster-\$id
osd_data = $DIR/osd/\$cluster-\$id
keyring = $DIR/keyring/\$name.keyring
osd_memory_target = 1073741824
osd_memory_target_autotune = false
bluestore_block_size = $((OSD_GIB * 1024 * 1024 * 1024))
bluestore_compression_mode = none
ms_bind_ipv6 = false
# Keep each OSD under its own CRUSH host n<i> instead of moving it under the hostname.
osd_crush_update_on_start = false
[client.admin]
keyring = $DIR/keyring/client.admin.keyring
EOF
  say "monitor and manager"
  ceph-authtool --create-keyring "$DIR/keyring/mon.a.keyring" --gen-key -n mon. --cap mon 'allow *' >/dev/null
  ceph-authtool --create-keyring "$DIR/keyring/client.admin.keyring" --gen-key -n client.admin \
    --cap mon 'allow *' --cap osd 'allow *' --cap mgr 'allow *' --cap mds 'allow *' >/dev/null
  ceph-authtool "$DIR/keyring/mon.a.keyring" --import-keyring "$DIR/keyring/client.admin.keyring" >/dev/null
  monmaptool --create --addv a '[v2:127.0.0.1:3300,v1:127.0.0.1:6789]' --fsid "$fsid" "$DIR/monmap" >/dev/null
  ceph-mon --conf "$CONF" --mkfs -i a --monmap "$DIR/monmap" --keyring "$DIR/keyring/mon.a.keyring" \
    --setuser root --setgroup root
  ceph-mon --conf "$CONF" -i a --setuser root --setgroup root
  wait_for 60 "the monitor" ceph_ status
  mkdir -p "$DIR/mgr/ceph-a"
  ceph_ auth get-or-create mgr.a mon 'allow profile mgr' osd 'allow *' mds 'allow *' \
    -o "$DIR/keyring/mgr.a.keyring"
  ceph-mgr --conf "$CONF" -i a --setuser root --setgroup root
  local i uuid
  for ((i = 0; i < NODES; i++)); do
    say "storage node $i: OSD $i, pool node$i"
    uuid="$(cat /proc/sys/kernel/random/uuid)"
    [[ "$(ceph_ osd create "$uuid" "$i")" == "$i" ]] || die "unexpected OSD id"
    mkdir -p "$DIR/osd/ceph-$i"
    ceph-authtool --create-keyring "$DIR/keyring/osd.$i.keyring" --gen-key -n "osd.$i" >/dev/null
    ceph_ auth add "osd.$i" mon 'allow profile osd' mgr 'allow profile osd' osd 'allow *' \
      -i "$DIR/keyring/osd.$i.keyring"
    ceph-osd --conf "$CONF" --mkfs -i "$i" --osd-uuid "$uuid" --setuser root --setgroup root \
      >"$DIR/log/osd-mkfs.$i.log" 2>&1 || die "OSD $i mkfs failed; see $DIR/log/osd-mkfs.$i.log"
    ceph_ osd crush add "osd.$i" "$(awk "BEGIN {print $OSD_GIB / 1024}")" root=default "host=n$i" >/dev/null
    ceph-osd --conf "$CONF" -i "$i" --setuser root --setgroup root
  done
  wait_for 120 "$NODES OSDs up" osds_up
  for ((i = 0; i < NODES; i++)); do
    ceph_ osd crush rule create-replicated "pin$i" "n$i" osd >/dev/null
    ceph_ osd pool create "node$i" 16 16 replicated "pin$i" >/dev/null 2>&1
    ceph_ osd pool set "node$i" size 1 --yes-i-really-mean-it >/dev/null 2>&1
    ceph_ osd pool set "node$i" min_size 1 >/dev/null 2>&1
    ceph_ osd pool application enable "node$i" cephdag >/dev/null 2>&1
  done
  ceph_ osd set noscrub >/dev/null 2>&1
  ceph_ osd set nodeep-scrub >/dev/null 2>&1
  wait_for 180 "placement groups active+clean" pgs_clean
  (cd "$CEPHDAG" && "$VENV/bin/python" -m experiments.onehost config --dir "$DIR" --nodes "$NODES")
  check_placement
  workers start
  say "up: $NODES storage nodes; ceph --conf $CONF status"
}

check_placement() {
  # Every pool's objects must land on its own node's OSD, as the scheduler assumes.
  local i primary
  for ((i = 0; i < NODES; i++)); do
    primary="$(ceph_ osd map "node$i" placement-probe -f json | grep -o '"acting_primary":[0-9-]*' | cut -d: -f2)"
    [[ "$primary" == "$i" ]] || die "pool node$i maps to OSD $primary, not OSD $i"
  done
  say "placement: pool node<i> is on OSD i for every i"
}

workers() {
  local action=$1 i node log="$DIR/log/workers.log"
  pkill -f "cephdag.worker --cluster $DIR/" 2>/dev/null || true
  [[ "$action" == start ]] || return 0
  cd "$CEPHDAG"
  for ((i = 0; i < NODES; i++)); do
    nohup "$VENV/bin/python" -m cephdag.worker --cluster "$DIR/cluster-cs.json" --node "$i" \
      --functions cephdag.droid --interface none >>"$log" 2>&1 &
  done
  for ((i = 0; i < NODES; i++)); do
    node=$((NODES + i))
    nohup "$VENV/bin/python" -m cephdag.worker --cluster "$DIR/cluster-disagg.json" --node "$node" \
      --functions cephdag.droid --interface none >>"$log" 2>&1 &
  done
  local urls
  urls="$(grep -ho 'http://[0-9.:]*' "$DIR/cluster-cs.json" "$DIR/cluster-disagg.json" | sort -u)"
  for url in $urls; do
    wait_for 60 "worker $url" curl -sf --noproxy '*' -X POST -d '{"keys": []}' "$url/state"
  done
  say "workers: $NODES on storage nodes (cs), $NODES compute-only (disagg); log $log"
}

ingest() {
  need_root
  venv
  [[ ! -s "$DIR/datasets.txt" ]] || { say "already ingested: $(cat "$DIR/datasets.txt")"; return; }
  local shards=()
  for shard in "$@"; do shards+=(--shard "$(realpath "$shard")"); done
  (cd "$CEPHDAG" && "$VENV/bin/python" -m experiments.onehost ingest --dir "$DIR" --copies "$COPIES" "${shards[@]}")
}

api() {
  need_root
  [[ -s "$DIR/datasets.txt" ]] || die "nothing ingested yet; run '$0 ingest' first"
  pkill -f "cephdag.api --mode cs:$DIR/" 2>/dev/null || true
  cd "$CEPHDAG"
  nohup "$VENV/bin/python" -m cephdag.api \
    --mode "cs:$DIR/cluster-cs.json:$DIR/models-cs.json" \
    --mode "disagg:$DIR/cluster-disagg.json:$DIR/models-disagg.json" \
    --datasets "$(cat "$DIR/datasets.txt")" --port "$PORT" --state-dir "$DIR/jobs" \
    >>"$DIR/log/api.log" 2>&1 &
  wait_for 60 "the API" curl -sf --noproxy '*' "http://127.0.0.1:$PORT/health"
  say "API on http://127.0.0.1:$PORT (log $DIR/log/api.log); try: bin/cstore-client --server http://127.0.0.1:$PORT --keywords cup"
}

demo() {
  venv
  (cd "$CEPHDAG" && NO_PROXY='*' "$VENV/bin/python" -m experiments.local_demo --server "http://127.0.0.1:$PORT")
}

straggler() {
  # Node 0 (its OSD and its worker) in a CPU cgroup at each speed, every policy, through the API.
  need_root
  venv
  "$VENV/bin/python" -c 'import matplotlib' 2>/dev/null || "$VENV/bin/pip" install -q matplotlib
  local osd worker
  osd="$(pgrep -f "ceph-osd --conf $CONF -i 0 " | head -1)"
  worker="$(pgrep -f "cephdag.worker --cluster $DIR/cluster-cs.json --node 0 " | head -1)"
  [[ -n "$osd" && -n "$worker" ]] || die "node 0's OSD or worker is not running"
  (cd "$CEPHDAG" && NO_PROXY='*' "$VENV/bin/python" -m experiments.straggler \
    --server "http://127.0.0.1:$PORT" --throttle "cgroup:$osd,$worker" \
    --base-cpus "${BASE_CPUS:-1}" --speeds "${SPEEDS:-1,0.5,0.25}" \
    --policies "${POLICIES:-data-local,fifo-hash,heft,stealing,greedy-wait}" \
    --repeats "${REPEATS:-3}" --output "$DIR/straggler" "$@")
}

down() {
  need_root
  pkill -f "cephdag.api --mode cs:$DIR/" 2>/dev/null || true
  workers stop
  pkill -f "ceph-(mon|mgr|osd) --conf $CONF" 2>/dev/null || true
  sleep 2
  pkill -9 -f "ceph-(mon|mgr|osd) --conf $CONF" 2>/dev/null || true
  [[ "$DIR" == /var/tmp/* || -n "${ONEHOST_DIR:-}" ]] || die "refusing to delete $DIR"
  rm -rf "$DIR"
  say "stopped and removed $DIR"
}

case "${1:-}" in
  up) up ;;
  ingest) shift; ingest "$@" ;;
  api) api ;;
  demo) demo ;;
  straggler) shift; straggler "$@" ;;
  down) down ;;
  status) venv; ceph_ status; ceph_ df ;;
  *) sed -n '2,21p' "$0"; exit 2 ;;
esac
