import json, sys
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

records = [json.loads(l) for l in open(sys.argv[1])]
# the early run's last batch (shards 200-209) repeats datasets of the full run: leave it out
records = [r for r in records if not (r["batches"] == 5 and len(r["datasets"]) == 10)]
first = lambda r: int(r["datasets"][0][-5:])
every = sorted({first(r) for r in records})
by = {(first(r), r["mode"]): r for r in records}
batches = [b for b in every if len(by[(b, "cs")]["datasets"]) == 50]  # the 10-shard batch would read as a drop
x = list(range(1, len(batches) + 1))
CS, DG, TEXT, MUTED, GRID = "#257de0", "#f47230", "#191919", "#666666", "#e6e6e6"
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10, "text.color": TEXT,
                     "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED})
fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.2), dpi=160)
panels = [
    ("Data moved between machines, per batch", "GB", lambda r: r["moved_bytes"] / 1e9,
     lambda m: f"{sum(by[(b, m)]['moved_bytes'] for b in every) / 1e9:,.0f} GB in all"),
    ("Job time, per batch", "seconds", lambda r: r["wall_seconds"],
     lambda m: f"{sum(by[(b, m)]['wall_seconds'] for b in every) / 60:,.1f} min in all"),
]
for ax, (title, unit, value, total) in zip(axes, panels):
    for mode, color, name in (("disagg", DG, "disagg"), ("cs", CS, "cs")):
        y = [value(by[(b, mode)]) for b in batches]
        ax.plot(x, y, color=color, linewidth=2, marker="o", markersize=4.5,
                markeredgecolor="white", markeredgewidth=1, zorder=3)
        ax.annotate(f"{name}: {total(mode)}", (1, max(y) if mode == "disagg" else (max(y) if unit == "GB" else min(y))),
                    xytext=(0, 9 if (mode == "disagg" or unit == "GB") else -16),
                    textcoords="offset points", ha="left", color=TEXT, fontsize=9.5)
    ax.set_title(title, loc="left", fontsize=11, color=TEXT, pad=10)
    ax.set_ylabel(unit)
    ax.set_xlabel("batch of 50 shards")
    ax.set_ylim(0, max(value(by[(b, "disagg")]) for b in batches) * 1.2)
    ax.set_xlim(0.5, len(x) + 0.5)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#bdbdbd")
    ax.tick_params(length=0)
fig.suptitle("Slicing 1.14 TB of DROID for \"put mug\" on the Rook cluster, each batch in both modes (2026-12-08)",
             x=0.01, ha="left", fontsize=11.5, color=TEXT)
fig.text(0.01, 0.01, "Totals include a last batch of 10 shards, not drawn. One run per batch; the modes took turns going first.",
         ha="left", fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.04, 1, 0.95))
fig.savefig(sys.argv[2], facecolor="white")
