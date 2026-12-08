#!/usr/bin/env python3
"""Slice every dataset the API serves, in batches, in each mode, and total the results.

Run it where the API answers; on the Rook cluster that is the compute node, with the API on
127.0.0.1:18000. Each batch of datasets becomes one slice job per mode, the modes taking
turns to go first. Every finished job's record is appended to --out as one JSON line, so a
run that stops resumes where it left off. Each job's outputs are removed once its record is
saved (--keep-outputs keeps them). Standard library only.

    python3 experiments/scale_slice.py --keywords put,mug --out ~/scale-slice.jsonl
    python3 experiments/scale_slice.py --keywords put,mug --out ~/scale-slice.jsonl --report
"""

import argparse
import json
from pathlib import Path
import sys
import time
import urllib.request

MODES = "cs:data-local,disagg:fifo-hash"


def http(method, url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


def follow(server, job_id, timeout):
    deadline = time.monotonic() + timeout
    while True:
        status = http("GET", f"{server}/jobs/{job_id}")
        if status["status"] in ("done", "failed"):
            return status
        if time.monotonic() > deadline:
            raise TimeoutError(f"{job_id} still {status['status']} after {timeout:.0f} s")
        time.sleep(1)


def load(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def key(datasets, mode, keywords):
    return (tuple(datasets), mode, tuple(keywords))


def job_line(record):
    gb = 1e9
    return (
        f"batch {record['batch'] + 1}/{record['batches']} {record['mode']:<7}"
        f"{record['datasets_bytes'] / gb:9.1f} GB in {record['wall_seconds']:7.1f} s, "
        f"moved {record['moved_bytes'] / gb:9.2f} GB, "
        f"kept {record['episodes_kept']}/{record['episodes_scanned']} episodes"
    )


def run(server, names, args, modes, keywords, records):
    batches = [names[i : i + args.batch] for i in range(0, len(names), args.batch)]
    done = {
        key(r["datasets"], r["mode"], r["request"]["keywords"])
        for r in records
        if r["status"] == "done"
    }
    print(
        f"{len(names)} datasets in {len(batches)} batches of up to {args.batch}; "
        f"modes {', '.join(f'{m} ({p})' for m, p in modes)}; records in {args.out}",
        flush=True,
    )
    for index, batch in enumerate(batches):
        for mode, policy in modes if index % 2 == 0 else modes[::-1]:
            if key(batch, mode, keywords) in done:
                continue
            request = {
                "function": "slice",
                "keywords": keywords,
                "datasets": batch,
                "mode": mode,
                "policy": policy,
            }
            job = http("POST", f"{server}/jobs", request)
            status = follow(server, job["job_id"], args.job_timeout)
            record = {
                "batch": index,
                "batches": len(batches),
                "datasets": batch,
                **status,
                "mode": mode,
            }
            if status["status"] == "done" and not args.keep_outputs:
                removed = http("DELETE", f"{server}/jobs/{job['job_id']}", timeout=1800)
                record["removed_bytes"] = removed.get("removed_bytes")
            with args.out.open("a") as out:
                out.write(json.dumps(record) + "\n")
            records.append(record)
            if status["status"] != "done":
                print(f"batch {index + 1} {mode}: failed: {status.get('error')}", file=sys.stderr)
                return False
            print(job_line(record), flush=True)
    return True


def report(records, keywords):
    """Totals per mode over the finished jobs with these keywords, and whether each batch
    gave the same outputs in every mode. Returns (rows, summary)."""
    records = [r for r in records if r["status"] == "done" and r["request"]["keywords"] == keywords]
    modes = list(dict.fromkeys(r["mode"] for r in records))
    summary = {"keywords": keywords, "modes": {}}
    for mode in modes:
        mine = [r for r in records if r["mode"] == mode]
        scanned = sum(r["datasets_bytes"] for r in mine)
        wall = sum(r["wall_seconds"] for r in mine)
        summary["modes"][mode] = {
            "policy": mine[0]["policy"],
            "jobs": len(mine),
            "datasets": sum(len(r["datasets"]) for r in mine),
            "input_bytes": scanned,
            "episodes_scanned": sum(r["episodes_scanned"] for r in mine),
            "episodes_kept": sum(r["episodes_kept"] for r in mine),
            "output_bytes": sum(r["output_bytes"] for r in mine),
            "moved_bytes": sum(r["moved_bytes"] for r in mine),
            "moved_read_bytes": sum(r["moved_read_bytes"] for r in mine),
            "moved_write_bytes": sum(r["moved_write_bytes"] for r in mine),
            "network_tx_bytes": sum(r.get("network_tx_bytes") or 0 for r in mine),
            "wall_seconds": wall,
            "planning_seconds": sum(r["planning_seconds"] for r in mine),
            "tasks": sum(r["tasks"] for r in mine),
            "local_read_fraction": (
                sum(r["local_read_fraction"] * r["datasets_bytes"] for r in mine) / scanned
                if scanned
                else 0.0
            ),
        }
    batches = {}
    for r in records:
        batches.setdefault(tuple(r["datasets"]), {})[r["mode"]] = r["outputs_digest"]
    complete = [digests for digests in batches.values() if len(digests) == len(modes)]
    summary["batches_in_every_mode"] = len(complete)
    summary["batches_with_identical_outputs"] = sum(
        1 for digests in complete if len(set(digests.values())) == 1
    )
    header = [
        "mode",
        "policy",
        "jobs",
        "input GB",
        "kept",
        "moved GB",
        "NIC tx GB",
        "wall s",
        "GB/s",
        "local reads",
    ]
    rows = [header]
    for mode, m in summary["modes"].items():
        rows.append(
            [
                mode,
                m["policy"],
                str(m["jobs"]),
                f"{m['input_bytes'] / 1e9:,.1f}",
                f"{m['episodes_kept']:,}/{m['episodes_scanned']:,}",
                f"{m['moved_bytes'] / 1e9:,.2f}",
                f"{m['network_tx_bytes'] / 1e9:,.2f}",
                f"{m['wall_seconds']:,.0f}",
                f"{m['input_bytes'] / 1e9 / m['wall_seconds']:.2f}" if m["wall_seconds"] else "",
                f"{m['local_read_fraction']:.0%}",
            ]
        )
    return rows, summary


def table(rows):
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = []
    for row in rows:
        cells = zip(row, widths)
        lines.append(
            "  ".join(c.ljust(w) if i < 2 else c.rjust(w) for i, (c, w) in enumerate(cells))
        )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--server", default="http://127.0.0.1:18000")
    parser.add_argument("--keywords", required=True, help="comma-separated, e.g. put,mug")
    parser.add_argument("--out", type=Path, required=True, help="job records, one JSON per line")
    parser.add_argument("--batch", type=int, default=50, help="datasets per job (default 50)")
    parser.add_argument("--modes", default=MODES, help=f"mode:policy pairs (default {MODES})")
    parser.add_argument("--datasets", help="comma-separated subset (default: all served)")
    parser.add_argument("--job-timeout", type=float, default=7200, help="seconds per job")
    parser.add_argument("--keep-outputs", action="store_true", help="do not remove outputs")
    parser.add_argument("--report", action="store_true", help="only total the records in --out")
    args = parser.parse_args()
    if args.batch < 1:
        parser.error("--batch must be at least 1")
    server = args.server.rstrip("/")
    keywords = list(dict.fromkeys(w.strip().lower() for w in args.keywords.split(",") if w.strip()))
    modes = [tuple(pair.split(":", 1)) for pair in args.modes.split(",")]
    records = load(args.out)
    finished = True
    if not args.report:
        names = (
            args.datasets.split(",")
            if args.datasets
            else sorted(http("GET", f"{server}/cluster")["datasets"])
        )
        finished = run(server, names, args, modes, keywords, records)
    rows, summary = report(records, keywords)
    if len(rows) == 1:
        print("no finished jobs with these keywords yet")
        return 1
    print()
    print(table(rows))
    same = summary["batches_with_identical_outputs"]
    both = summary["batches_in_every_mode"]
    print(f"\noutputs identical in every mode: {same} of {both} batches")
    summary_path = args.out.with_name(args.out.stem + "-summary.json")
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"summary: {summary_path}")
    return 0 if finished and same == both else 1


if __name__ == "__main__":
    sys.exit(main())
