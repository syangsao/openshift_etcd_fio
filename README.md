# openshift_etcd_fio

Automated **etcd disk-performance testing** for OpenShift masters, based on the
Red Hat knowledge-base solution
*"How to use 'fio' to check etcd disk performance in OpenShift"*.

etcd requires its WAL fsyncs to complete quickly: the etcd performance
documentation recommends the **99th percentile of fdatasync be under 10 ms**
for production workloads. Slow disks show up as `took too long` errors in etcd
logs, web-console alerts, and eventually cluster instability.

This repo packages the KB’s manual procedure into one script that runs the
test, parses the results, prints a verdict, and archives everything.

## Quick start

Prerequisites: `oc` logged into an OpenShift 4.x cluster with permission to
create pods on master nodes (e.g. `cluster-admin`), and Python 3 on the
workstation running the script.

```bash
# get the script
git clone https://github.com/syangsao/openshift_etcd_fio.git
cd openshift_etcd_fio

# run against a master node (omit the node to auto-pick one)
./fio_etcd_test.py --context admin <your-master-node>
```

Takes about a minute and prints a color-coded verdict; exit code `0` means
the disk meets etcd’s requirement (fsync p99 < 10 ms). More detail:
[Usage](#usage) · [Example output](#example-output) ·
[Interpreting the results](#interpreting-the-results)

## What the test does

1. `oc debug node/<master>` creates a privileged debug pod on the target master.
2. Inside it, `chroot /host podman run --volume /var/lib/etcd:/var/lib/etcd:Z
   quay.io/cloud-bulldozer/etcd-perf` runs a purpose-built fio job against the
   node’s real etcd data directory:
   `rw=write`, `ioengine=sync`, `fdatasync=1`, `size=100m`, `bs=8000`,
   60-second runtime.
3. The container prints a full fio JSON report plus verdict lines comparing
   **fsync p99** against the 10 ms threshold.
4. This script parses that output, renders a colored report, saves the raw log
   and a JSON summary under `results/`, and exits `0` (pass) / `1` (threshold
   exceeded) / `2` (runtime error).

## Requirements

- `oc` logged into the target cluster, with permission to create pods on
  master nodes (e.g. `cluster-admin`).
- Master nodes able to pull `quay.io/cloud-bulldozer/etcd-perf` from the
  internet (or a mirror — override with `--image`; if the mirror needs
  credentials, see the KB article’s comments about `--authfile`).
- Python 3.8+ on the workstation running the script (standard library only,
  no pip installs).

## Usage

```bash
# auto-pick a master node from the current kube context
./fio_etcd_test.py

# specific node and context
./fio_etcd_test.py --context admin <your-master-node>

# longer timeout, no live streaming of container output
./fio_etcd_test.py --timeout 600 --quiet <your-master-node>

# re-render a previously captured log without touching the cluster
./fio_etcd_test.py --replay results/fio-etcd-master-01.example.com-20261215-094525.log
```

### Flags

| Flag | Default | Purpose |
|---|---|---|
| `node` (positional) | auto-detected first master | target master node |
| `--context` | current kube context | `oc` context to use |
| `--image` | `quay.io/cloud-bulldozer/etcd-perf` | container image (mirror-friendly) |
| `--timeout` | `900` | seconds before the run is killed and debug pods cleaned up |
| `--log-dir` | `results` | where raw logs and JSON summaries are written |
| `--quiet` | off | do not stream container output live |
| `--no-color` | off | disable ANSI colors |
| `--replay FILE` | — | re-parse an existing raw log instead of running the test |

### Exit codes

- `0` — fsync p99 within the 10 ms threshold (**PASS**)
- `1` — p99 above threshold (**WARN**)
- `2` — environment/runtime error (cluster unreachable, image pull failure, …)

## Example output

Sample run against a 3-master OCP 4.20 cluster (hostnames sanitized, exit code 0):

```text
┌──────────────────────────────────────────────────────────────────┐
│         etcd DISK PERFORMANCE TEST · cloud-bulldozer fio         │
├──────────────────────────────────────────────────────────────────┤
  Cluster       api.example.com
  Context       admin
  Node          master-01.example.com
  Image         quay.io/cloud-bulldozer/etcd-perf
  Started       2026-12-15 09:45:25
  Duration      1m 03s
  logfile       results/fio-etcd-master-01.example.com-20261215-094525.log
├─────────────────────────  Test settings  ────────────────────────┤
  rw=write, ioengine=sync, fdatasync=1, size=100m, bs=8000,
  directory=/var/lib/etcd, fio fio-3.35
├────────────────────────────  Results  ───────────────────────────┤
  IOPS          15881
  Read BW       0 Mbps
  Write BW      1016 Mbps (121 MiB/s)
  clat          avg 30.77 µs  p99 44.80 µs  p99.9 77.31 µs  p99.99 436.22 µs
  fsync         avg 30.58 µs  p99 41.22 µs  p99.9 63.23 µs  p99.99 117.25 µs
  fsync p99     41.22 µs  ≤ 10 ms

  ✅ PASS  the disk meets the etcd latency requirement.
├──────────────────────────────────────────────────────────────────┤
  Note: point-in-time snapshot — cross-check Prometheus etcd
  metrics (wal_fsync_duration_seconds p99 < 10 ms) over days.
  Raw log: results/fio-etcd-master-01.example.com-20261215-094525.log
└──────────────────────────────────────────────────────────────────┘
```

## How it works

- Builds and runs
  `oc [--context ctx] debug node/<node> -- sh -c 'chroot /host podman run …'`.
- Streams stdout/stderr live, tee-ing everything into
  `results/fio-etcd-<node>-<timestamp>.log`.
- Extracts the embedded fio JSON (balanced-brace scan, tolerant of interleaved
  progress output) and the `INFO:`/`WARN:` verdict lines; independently
  recomputes the verdict from the p99 value as a cross-check.
- On timeout: kills the local process and deletes any leftover `debug-*` pods
  on the node.
- Writes a machine-readable
  `results/fio-etcd-<node>-<timestamp>.json` summary next to the raw log.

## Interpreting the results

- **Pass criterion:** fsync p99 ≤ 10 ms (the etcd recommendation cited by the
  KB article).
- A passing fio run does **not** prove etcd is healthy long-term. Other I/O
  loads, CPU starvation, or network latency can degrade etcd independently, and
  fio runs at high scheduling priority that may flatter the disk. Per the KB
  article, cross-check over hours/days with Prometheus:

  ```promql
  histogram_quantile(0.99, rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))
  histogram_quantile(0.99, rate(etcd_disk_backend_commit_duration_seconds_bucket[5m]))
  ```

  Both should stay comfortably below `0.01` (seconds).

## Comparing runs

`compare_results.py` parses every artifact in `results/` — raw logs plus
their JSON summaries — and prints one row per run in chronological order:
when, node, IOPS, write/read bandwidth, clat & fsync p99, and verdict,
with the fsync-p99 spread across runs underneath.

```bash
./compare_results.py                     # scan ./results
./compare_results.py --dir path         # a different directory
./compare_results.py run1.log run2.log  # specific files
./compare_results.py --markdown         # GitHub-flavored table
```

Exit codes mirror the test script: `0` all runs passed, `1` any WARN,
`2` nothing parsable found. It lives next to `fio_etcd_test.py` and
reuses its parser, so both tools interpret results identically.

## Repository layout

```text
fio_etcd_test.py         the automation script
compare_results.py        run-to-run comparison table
results/                  example run artifacts (raw log + JSON summary)
```