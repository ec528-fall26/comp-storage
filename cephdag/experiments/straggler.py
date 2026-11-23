"""Straggler nodes: how each policy copes when one storage node runs slower.

Sends the same request through the API under every policy while one node's CPU is cut
to a fraction of its normal share, and records wall time, bytes moved between hosts and
where the tasks went. Host side, standard library only (Matplotlib optional, for the
chart).

    # the lab: slow node 0's container (its OSD and its worker) with docker update
    python3 -m experiments.straggler --server http://172.30.144.10:8000 \\
        --throttle docker:cephdag8-n0 --speeds 1,0.5,0.25 \\
        --policies data-local,fifo-hash,heft,stealing,greedy-wait --output results/straggler

    # one machine (infra/onehost.sh straggler): a cgroup holding node 0's OSD and worker
    python3 -m experiments.straggler --server http://127.0.0.1:8000 \\
        --throttle cgroup:PID,PID --base-cpus 1 --speeds 1,0.5,0.25 --output DIR

A speed of 1 is the node's normal share; 0.25 gives it a quarter of that. The policies
plan with the models calibrated for an even cluster, so none of them is told that a
node is slow: the experiment measures how each reacts to what it observes. Every run's
outputs must have the same digest, whatever the speed, policy or placement.

The throttle is always restored, also after a failure.
"""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

CGROUP_ROOTS = (Path("/sys/fs/cgroup"), Path("/sys/fs/cgroup/cpu"))
PERIOD_US = 100_000


def http(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=60) as response:
        return json.load(response)


class DockerThrottle:
    """`docker update --cpus` on one container; restores its original limit."""

    def __init__(self, container):
        self.container = container
        nano = subprocess.run(
            ["docker", "inspect", "-f", "{{.HostConfig.NanoCpus}}", container],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.base = int(nano) / 1e9
        if not self.base:
            raise RuntimeError(f"{container} has no CPU limit to scale; set one (lab.py up does)")

    def set(self, speed):
        cpus = max(0.01, self.base * speed)
        subprocess.run(
            ["docker", "update", "--cpus", f"{cpus:.3f}", self.container],
            check=True,
            capture_output=True,
        )
        return cpus

    def restore(self):
        self.set(1.0)


class CgroupThrottle:
    """A CPU cgroup (v2 cpu.max, or v1 cpu.cfs_quota_us) holding the given processes."""

    def __init__(self, pids, base_cpus, name="cephdag-straggler"):
        self.pids = pids
        self.base = base_cpus
        for root in CGROUP_ROOTS:
            if (root / "cgroup.controllers").exists() or (root / "cpu.cfs_period_us").exists():
                self.path = root / name
                break
        else:
            raise RuntimeError("no writable CPU cgroup hierarchy under /sys/fs/cgroup")
        self.path.mkdir(exist_ok=True)
        self.v2 = (self.path.parent / "cgroup.controllers").exists()
        if self.v2 and not (self.path / "cpu.max").exists():
            (self.path.parent / "cgroup.subtree_control").write_text("+cpu")
        self.parents = {}
        for pid in pids:
            self.parents[pid] = self._current(pid)
            (self.path / "cgroup.procs").write_text(str(pid))
            # A process's threads follow it in v2; in v1 each thread is placed separately.
            if not self.v2:
                for task in Path(f"/proc/{pid}/task").iterdir():
                    (self.path / "tasks").write_text(task.name)

    def _current(self, pid):
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            hierarchy, controllers, path = line.split(":", 2)
            if (self.v2 and hierarchy == "0") or "cpu" in controllers.split(","):
                return path
        return "/"

    def set(self, speed):
        cpus = self.base * speed
        quota = int(cpus * PERIOD_US)
        if self.v2:
            value = "max" if speed >= 1 and self.base <= 0 else f"{quota} {PERIOD_US}"
            (self.path / "cpu.max").write_text(value)
        else:
            (self.path / "cpu.cfs_period_us").write_text(str(PERIOD_US))
            (self.path / "cpu.cfs_quota_us").write_text(str(quota))
        return cpus

    def restore(self):
        if self.v2:
            (self.path / "cpu.max").write_text("max")
        else:
            (self.path / "cpu.cfs_quota_us").write_text("-1")
        root = self.path.parent
        for pid, parent in self.parents.items():
            target = root / parent.lstrip("/")
            procs = target / ("cgroup.procs" if self.v2 else "tasks")
            try:
                if self.v2:
                    procs.write_text(str(pid))
                else:
                    for task in Path(f"/proc/{pid}/task").iterdir():
                        procs.write_text(task.name)
            except OSError:
                pass  # the process has exited
        try:
            self.path.rmdir()
        except OSError:
            pass


def make_throttle(spec, base_cpus):
    kind, _, target = spec.partition(":")
    if kind == "docker" and target:
        return DockerThrottle(target)
    if kind == "cgroup" and target:
        return CgroupThrottle([int(pid) for pid in target.split(",")], base_cpus)
    raise ValueError("--throttle is docker:CONTAINER or cgroup:PID[,PID...]")


def run_once(server, request, timeout):
    job = http("POST", f"{server}/jobs", request)
    deadline = time.monotonic() + timeout
    while True:
        status = http("GET", f"{server}/jobs/{job['job_id']}")
        if status["status"] in ("done", "failed"):
            return status
        if time.monotonic() > deadline:
            raise TimeoutError(f"{job['job_id']} still {status['status']} after {timeout} s")
        time.sleep(0.1)


def row(speed, cpus, policy, repeat, status, slow_node):
    nodes = status["nodes"]
    tasks = sum(entry["tasks"] for entry in nodes.values())
    return {
        "speed": speed,
        "slow_node_cpus": round(cpus, 3),
        "policy": policy,
        "repeat": repeat,
        "job_id": status["job_id"],
        "wall_seconds": status["wall_seconds"],
        "planning_seconds": status["planning_seconds"],
        "moved_bytes": status["moved_bytes"],
        "local_read_fraction": status["local_read_fraction"],
        "tasks": tasks,
        "tasks_on_slow_node": nodes.get(str(slow_node), {}).get("tasks", 0),
        "outputs_digest": status["outputs_digest"],
    }


def median(rows, policy, speed, key):
    """The median of `key` over the repeats of one policy at one speed (the upper middle one
    for an even count), or None if there are none."""
    values = sorted(r[key] for r in rows if r["policy"] == policy and r["speed"] == speed)
    return values[len(values) // 2] if values else None


def summary_table(rows, speeds, policies):
    lines = [
        "| policy | "
        + " | ".join(f"speed {speed:g}: wall s / MB moved / tasks on slow node" for speed in speeds)
        + " |",
        "|---|" + "---:|" * len(speeds),
    ]
    for policy in policies:
        cells = []
        for speed in speeds:
            wall = median(rows, policy, speed, "wall_seconds")
            if wall is None:
                cells.append("")
                continue
            moved = median(rows, policy, speed, "moved_bytes") / 1e6
            slow = median(rows, policy, speed, "tasks_on_slow_node")
            cells.append(f"{wall:.2f} / {moved:.1f} / {slow}")
        lines.append(f"| {policy} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def chart(rows, speeds, policies, path):
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return False
    figure, (left, right) = plt.subplots(1, 2, figsize=(10, 4))
    for policy in policies:
        xs = [s for s in speeds if median(rows, policy, s, "wall_seconds") is not None]
        left.plot(
            xs, [median(rows, policy, s, "wall_seconds") for s in xs], marker="o", label=policy
        )
        right.plot(
            xs, [median(rows, policy, s, "moved_bytes") / 1e6 for s in xs], marker="o", label=policy
        )
    for axis, label in ((left, "wall time (s)"), (right, "bytes moved between hosts (MB)")):
        axis.set_xlabel("speed of the slow node (fraction of its normal CPU)")
        axis.set_ylabel(label)
        axis.invert_xaxis()
        axis.grid(alpha=0.3)
    left.legend(fontsize=8)
    figure.suptitle("One slow storage node: wall time and traffic per policy")
    figure.tight_layout()
    figure.savefig(path, dpi=150)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", required=True)
    parser.add_argument("--throttle", required=True, help="docker:CONTAINER or cgroup:PID[,PID]")
    parser.add_argument("--slow-node", type=int, default=0, help="cluster node that is slowed")
    parser.add_argument("--base-cpus", type=float, default=1.0, help="cgroup: CPUs at speed 1")
    parser.add_argument("--speeds", default="1,0.5,0.25")
    parser.add_argument("--policies", default="data-local,fifo-hash,heft,stealing,greedy-wait")
    parser.add_argument("--function", default="preprocess")
    parser.add_argument("--keywords", help="for the slice functions, comma-separated")
    parser.add_argument("--mode", default="cs")
    parser.add_argument("--resolution", type=int)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=7200)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    server = args.server.rstrip("/")
    speeds = [float(s) for s in args.speeds.split(",")]
    policies = [p.strip() for p in args.policies.split(",") if p.strip()]
    request = {"function": args.function, "mode": args.mode}
    if args.keywords:
        request["keywords"] = [k.strip() for k in args.keywords.split(",") if k.strip()]
    if args.resolution:
        request["resolution"] = args.resolution
    args.output.mkdir(parents=True, exist_ok=True)
    rows_path = args.output / "rows.jsonl"
    throttle = make_throttle(args.throttle, args.base_cpus)
    rows = []
    try:
        for speed in speeds:
            cpus = throttle.set(speed)
            print(f"node {args.slow_node} at speed {speed:g} ({cpus:.2f} CPUs)", flush=True)
            for repeat in range(args.repeats):
                for policy in policies:
                    status = run_once(server, {**request, "policy": policy}, args.timeout)
                    if status["status"] != "done":
                        raise RuntimeError(f"{policy} at speed {speed}: {status.get('error')}")
                    result = row(speed, cpus, policy, repeat, status, args.slow_node)
                    rows.append(result)
                    with rows_path.open("a") as out:
                        out.write(json.dumps(result) + "\n")
                    print(
                        f"  {policy:12s} {result['wall_seconds']:8.2f} s  "
                        f"{result['moved_bytes'] / 1e6:9.1f} MB moved  "
                        f"{result['tasks_on_slow_node']}/{result['tasks']} tasks on node {args.slow_node}",
                        flush=True,
                    )
    finally:
        throttle.restore()
    digests = {r["outputs_digest"] for r in rows}
    table = summary_table(rows, speeds, policies)
    (args.output / "summary.md").write_text(
        f"# Straggler node {args.slow_node}\n\nRequest: `{json.dumps(request)}`, "
        f"{args.repeats} repeat(s), medians.\n\n{table}\n\n"
        f"Outputs: {'identical in every run' if len(digests) == 1 else 'DIFFERENT'}.\n"
    )
    drew = chart(rows, speeds, policies, args.output / "straggler.png")
    print()
    print(table)
    print(
        f"\noutputs {'identical in every run' if len(digests) == 1 else 'DIFFERENT'}; "
        f"rows in {rows_path}" + (f", chart {args.output / 'straggler.png'}" if drew else "")
    )
    return 0 if len(digests) == 1 else 1


if __name__ == "__main__":
    sys.exit(main())
