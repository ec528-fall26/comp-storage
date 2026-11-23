#!/usr/bin/env bash
# The final API on the eight-node lab, after the setup of docs/design-document-multinode.md
# (sections 3.1 to 3.3: lab up, bootstrapped, calibrated in both modes). Run from
# comp-storage/cephdag, with DEMO_LAB and DEMO_RESULTS set as in section 3.1.
#
#   infra/lab-api.sh deploy             # this commit's code into every container; restart workers
#   infra/lab-api.sh ingest 550-552     # DROID shards from $DEMO_RESULTS/droid/raw
#   infra/lab-api.sh start [cs|disagg]  # workers of that mode, then the API in node 0
#   infra/lab-api.sh demo               # the scripted requests (switches modes itself)
#   infra/lab-api.sh straggler          # slow node 0's container, every policy, cs mode
#   infra/lab-api.sh stop               # stop the API (the lab keeps running)
#
# The API listens on node 0's lab address, port $PORT (default 8000); the host reaches it
# over the lab's Docker network:   ../bin/cstore-client --server "$(infra/lab-api.sh url)" --keywords put,mug
#
# Settings (environment): SHARDS_PLACEMENT (node pattern for ingest, default 0,0,0,0,1,2,3,4,
# i.e. about half on node 0), RESOLUTION (128), PORT (8000), SPEEDS, POLICIES, REPEATS.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CEPHDAG="$(cd "$HERE/.." && pwd)"
: "${DEMO_LAB:?set DEMO_LAB as in section 3.1 of docs/design-document-multinode.md}"
: "${DEMO_RESULTS:?set DEMO_RESULTS as in section 3.1 of docs/design-document-multinode.md}"
DEMO_LAB="$(realpath "$DEMO_LAB")"
PORT="${PORT:-8000}"
RESOLUTION="${RESOLUTION:-128}"
LAB_PY=(python3 "$CEPHDAG/infra/lab.py" --lab "$DEMO_LAB")

say() { printf '[lab-api] %s\n' "$*"; }
die() { printf '[lab-api] error: %s\n' "$*" >&2; exit 1; }

lab_value() {  # lab_value EXPRESSION: evaluate against infra.lab's Lab for $DEMO_LAB
  (cd "$CEPHDAG" && python3 -c "
import sys; sys.path.insert(0, 'infra')
from lab import Lab
lab = Lab.load('$DEMO_LAB')
print($1)")
}

NAME="$(lab_value 'lab.name')"
NODE0="$(lab_value 'lab.container(0)')"
URL="http://$(lab_value 'lab.address(0)'):$PORT"
in_node0() { docker exec "$NODE0" "$@"; }

deploy() {
  local record
  record="$DEMO_RESULTS/deploy/final-$(git -C "$CEPHDAG" rev-parse --short HEAD).json"
  mkdir -p "$(dirname "$record")"
  python3 "$CEPHDAG/../docs/demo3-cephdag/deploy_code.py" "$NAME" "$CEPHDAG" "$record"
  # Workers import their functions at start: restart them to load keyword_slice.
  "${LAB_PY[@]}" stop-workers
  "${LAB_PY[@]}" mode cs --functions cephdag.droid
  say "deployed $(git -C "$CEPHDAG" rev-parse --short HEAD); record $record"
}

ingest() {
  [[ $# -gt 0 ]] || die "name the shards, e.g. 550-552"
  local shards
  for shards in "$@"; do
    in_node0 python3 -m experiments.droid_ingest --shards "$shards" --resolution "$RESOLUTION" \
      --placement "${SHARDS_PLACEMENT:-0,0,0,0,1,2,3,4}" --source-dir /results/droid/raw \
      --cluster "cephdag/clusters/$NAME-cs.json"
  done
}

datasets() {
  # Every ingested DROID dataset whose source file is in $DEMO_RESULTS/droid/raw.
  local names=() shard
  for file in "$DEMO_RESULTS"/droid/raw/droid_101-train.tfrecord-*-of-02048; do
    [[ -e "$file" ]] || continue
    shard="${file##*tfrecord-}"
    shard="${shard%%-of-*}"
    names+=("droid-$RESOLUTION-$shard")
  done
  [[ ${#names[@]} -gt 0 ]] || die "no shards in $DEMO_RESULTS/droid/raw"
  in_node0 python3 - "cephdag/clusters/$NAME-cs.json" "${names[@]}" <<'PY'
import sys
from cephdag.client import Client
client = Client(sys.argv[1])
found = []
for name in sys.argv[2:]:
    try:
        client.dataset(name)
        client.store.get_manifest(client.cluster.metadata_pool, f"datasets/{name}/droid.json")
        found.append(name)
    except client.store.not_found:
        pass
client.store.close()
print(",".join(found))
PY
}

start() {
  local mode="${1:-cs}" served
  "${LAB_PY[@]}" mode "$mode" --functions cephdag.droid
  served="${DATASETS:-$(datasets)}"
  [[ -n "$served" ]] || die "no ingested datasets; run '$0 ingest SHARDS' first"
  stop >/dev/null 2>&1 || true
  in_node0 mkdir -p /results/api
  docker exec -d "$NODE0" bash -c "cd /app && exec python3 -m cephdag.api \
    --mode cs:cephdag/clusters/$NAME-cs.json:/results/calibration/$NAME-cs/models.json \
    --mode disagg:cephdag/clusters/$NAME-disagg.json:/results/calibration/$NAME-disagg/models.json \
    --datasets '$served' --host 0.0.0.0 --port $PORT --state-dir /results/api/jobs \
    >> /results/api/api.log 2>&1"
  for _ in $(seq 60); do
    if curl -sf --noproxy '*' "$URL/health" >/dev/null; then
      say "API on $URL (mode $mode running; log $DEMO_RESULTS/api/api.log); datasets: $served"
      return
    fi
    sleep 1
  done
  die "the API did not answer; see $DEMO_RESULTS/api/api.log"
}

stop() {
  if in_node0 pkill -f '^python3 -m cephdag.api'; then
    say "API stopped"
  else
    say "API was not running"
  fi
}

demo() {
  # Requests for one mode fail while the other mode's workers run, so run each mode's half.
  local digests="$DEMO_RESULTS/api/demo-digests.json" status=0
  rm -f "$digests"
  start cs
  (cd "$CEPHDAG" && NO_PROXY='*' python3 -m experiments.local_demo --server "$URL" \
    --only-mode cs --digests "$digests") || status=1
  "${LAB_PY[@]}" mode disagg --functions cephdag.droid
  (cd "$CEPHDAG" && NO_PROXY='*' python3 -m experiments.local_demo --server "$URL" \
    --only-mode disagg --digests "$digests") || status=1
  "${LAB_PY[@]}" mode cs --functions cephdag.droid
  return "$status"
}

straggler() {
  start cs
  (cd "$CEPHDAG" && NO_PROXY='*' python3 -m experiments.straggler --server "$URL" \
    --throttle "docker:$NODE0" --speeds "${SPEEDS:-1,0.5,0.25}" \
    --policies "${POLICIES:-data-local,fifo-hash,heft,stealing,greedy-wait}" \
    --repeats "${REPEATS:-3}" --output "$DEMO_RESULTS/straggler" "$@")
}

case "${1:-}" in
  deploy) deploy ;;
  ingest) shift; ingest "$@" ;;
  start) shift; start "$@" ;;
  stop) stop ;;
  demo) demo ;;
  straggler) shift; straggler "$@" ;;
  url) echo "$URL" ;;
  *) sed -n '2,19p' "$0"; exit 2 ;;
esac
