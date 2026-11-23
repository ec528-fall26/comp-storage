# Straggler node 0

Request: `{"function": "preprocess", "mode": "cs", "resolution": 64}`, 3 repeat(s), medians.

| policy | speed 1: wall s / MB moved / tasks on slow node | speed 0.5: wall s / MB moved / tasks on slow node | speed 0.25: wall s / MB moved / tasks on slow node |
|---|---:|---:|---:|
| data-local | 0.57 / 1.2 / 9 | 0.60 / 1.2 / 9 | 0.91 / 1.9 / 6 |
| fifo-hash | 0.57 / 13.7 / 9 | 0.58 / 13.7 / 9 | 0.94 / 13.7 / 6 |
| heft | 0.58 / 0.7 / 8 | 0.60 / 0.7 / 8 | 1.39 / 0.7 / 8 |
| stealing | 0.65 / 0.0 / 12 | 0.77 / 0.0 / 12 | 1.48 / 0.0 / 12 |
| greedy-wait | 0.76 / 0.0 / 12 | 0.88 / 0.0 / 12 | 1.46 / 0.0 / 12 |

Outputs: identical in every run.
