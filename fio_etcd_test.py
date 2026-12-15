#!/usr/bin/env python3
"""
Automates the Red Hat KB test "How to use 'fio' to check etcd disk
performance in OpenShift":

    oc debug node/<master> -- chroot /host podman run \
        --volume /var/lib/etcd:/var/lib/etcd:Z quay.io/cloud-bulldozer/etcd-perf

The image runs a tailored fio job (rw=write, ioengine=sync,
fdatasync=1, size=100m, bs=8000) against the node's etcd data dir
and reports the 99th percentile of fsync latency against the 10 ms
recommendation for etcd.

Usage:
    ./fio_etcd_test.py                       # auto-pick a master node
    ./fio_etcd_test.py control01.example.com
    ./fio_etcd_test.py --context admin --timeout 600 control01.example.com

Exit codes: 0 = PASS, 1 = WARN/FAIL (fsync p99 above threshold),
            2 = environment/runtime error.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

DEFAULT_IMAGE = "quay.io/cloud-bulldozer/etcd-perf"
THRESHOLD_NS = 10_000_000          # 10 ms, per etcd perf docs
MASTER_LABELS = (                  # labels identifying a control-plane node
    "node-role.kubernetes.io/master",
    "node-role.kubernetes.io/control-plane",
)


# --------------------------------------------------------------------------
# pretty-print helpers
# --------------------------------------------------------------------------

class Style:
    """ANSI colors; disabled automatically when not a TTY or NO_COLOR set."""

    def __init__(self, enabled):
        self.on = enabled

    def __call__(self, text, code):
        return f"\033[{code}m{text}\033[0m" if self.on else text

    def bold(self, t):     return self(t, "1")
    def dim(self, t):      return self(t, "2")
    def cyan(self, t):     return self(t, "36")
    def green(self, t):    return self(t, "32;1")
    def red(self, t):      return self(t, "31;1")
    def yellow(self, t):   return self(t, "33;1")
    def blue(self, t):     return self(t, "34;1")


def human_ns(ns):
    """Render a nanosecond count with sensible units."""
    if ns >= 1_000_000_000:
        return f"{ns / 1_000_000_000:.3f} s"
    if ns >= 1_000_000:
        return f"{ns / 1_000_000:.3f} ms"
    if ns >= 1_000:
        return f"{ns / 1_000:.2f} \u00b5s"
    return f"{ns} ns"


def fmt_duration(secs):
    secs = int(round(secs))
    if secs < 60:
        return f"{secs}s"
    m, s = divmod(secs, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


# --------------------------------------------------------------------------
# output parsing
# --------------------------------------------------------------------------

def extract_json_objects(text):
    """Return every balanced {...} substring that parses as JSON."""
    found = []
    i = 0
    n = len(text)
    while i < n:
        start = text.find("{", i)
        if start < 0:
            break
        depth = 0
        in_str = False
        esc = False
        j = start
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        blob = text[start:j + 1]
                        try:
                            found.append(json.loads(blob))
                        except (ValueError, TypeError):
                            pass
                        break
            j += 1
        i = j + 1 if j < n else n
    return found


def dig(obj, *names):
    """Case-insensitive recursive key lookup; returns list of (path, value)."""
    hits = []

    def walk(o, path):
        if isinstance(o, dict):
            for k, v in o.items():
                kl = str(k).lower().replace(" ", "_")
                if any(nm in kl for nm in names):
                    hits.append((path + [str(k)], v))
                walk(v, path + [str(k)])
        elif isinstance(o, list):
            for idx, v in enumerate(o):
                walk(v, path + [str(idx)])

    walk(obj, [])
    return hits


PCT_KEYS = (("p99", ("99.00th", "99.000000")),
            ("p99.9", ("99.90th", "99.900000")),
            ("p99.99", ("99.99th", "99.990000")))


def pick_pcts(pct):
    """Pull the p99/p99.9/p99.99 values out of a fio percentile map."""
    out = {}
    for lbl, names in PCT_KEYS:
        for nm in names:
            if nm in pct:
                out[lbl] = pct[nm]
                break
    return out


def parse_report(text):
    """Pull the interesting bits out of the container's raw output."""
    report = {
        "verdict_line": None,     # the image's own INFO/WARN verdict
        "verdict_ok": None,       # True/False if determinable
        "fsync_p99_ns": None,     # authoritative number from the image
        "json": None,             # largest parsed JSON object
        "params": {},             # global options (rw, ioengine, ...)
        "stats": {},              # iops / bw / latencies, best effort
    }

    # --- authoritative verdict + p99 from the image's own lines -------------
    m = re.search(r"99th percentile of fsync is\s+(\d+)\s*ns", text)
    if m:
        report["fsync_p99_ns"] = int(m.group(1))

    for pat in (r"(INFO|WARN):\s*99th percentile of the fsync[^\n]*",):
        m = re.search(pat, text)
        if m:
            line = m.group(0)
            report["verdict_line"] = line.strip()
            report["verdict_ok"] = bool(re.search(r"within the recommended", line))
            break

    # --- JSON payload --------------------------------------------------------
    objs = extract_json_objects(text)
    if objs:
        biggest = max(objs, key=lambda o: len(json.dumps(o)))
        report["json"] = biggest

        gopt = biggest.get("global options") or {}
        if isinstance(gopt, dict):
            report["params"] = {k.lower(): str(v) for k, v in gopt.items()}
        for key in ("fio version", "time", "timestamp"):
            if key in biggest:
                report["params"][key] = str(biggest[key])

        stats = report["stats"]
        # IOPS/BW: prefer the WRITE section, fall back to any iops+bw dict
        for path, val in dig(biggest, "write"):
            if isinstance(val, dict) and "iops" in val and "bw" in val:
                stats["iops"] = val.get("iops")
                stats["bw_kibs"] = val.get("bw")
                stats["bw_bytes"] = val.get("bw_bytes")
                break
        if "iops" not in stats:
            for path, val in dig(biggest, "read"):
                if isinstance(val, dict) and val.get("iops"):
                    stats["iops"] = val.get("iops")
                    stats["bw_kibs"] = val.get("bw")
                    stats["bw_bytes"] = val.get("bw_bytes")
                    break
        # Read bandwidth (zero for the KB's write-only job, but report it)
        for path, val in dig(biggest, "read"):
            if isinstance(val, dict) and "bw" in val and "iops" in val:
                stats["read_bw_kibs"] = val.get("bw")
                stats["read_bw_bytes"] = val.get("bw_bytes")
                break

        # Latency percentiles: collect every *percentile* dict, classify by path
        lat_dicts = []

        def collect(o, path):
            if isinstance(o, dict):
                if isinstance(o.get("percentile"), dict):
                    lat_dicts.append((path, o))
                for k, v in o.items():
                    collect(v, path + [str(k)])
            elif isinstance(o, list):
                for i, v in enumerate(o):
                    collect(v, path + [str(i)])

        collect(biggest, [])

        def to_us(v, ns_basis):
            return v / 1000.0 if ns_basis else float(v)

        clat_taken = False
        for path, val in lat_dicts:
            p = ".".join(path).lower()
            ns_basis = str(path[-1]).lower().endswith("_ns")
            if "sync" in p:
                bucket = stats.setdefault("fsync", {})
                bucket.update({k: to_us(v, ns_basis)
                               for k, v in pick_pcts(val["percentile"]).items()})
                if "mean" in val:
                    bucket.setdefault("mean_us", to_us(val["mean"], ns_basis))
            elif "clat" in p and not clat_taken:
                clat_taken = True
                bucket = stats.setdefault("clat", {})
                bucket.update({k: to_us(v, ns_basis)
                               for k, v in pick_pcts(val["percentile"]).items()})
                if "mean" in val:
                    bucket.setdefault("mean_us", to_us(val["mean"], ns_basis))

    return report


# --------------------------------------------------------------------------
# oc plumbing
# --------------------------------------------------------------------------

def run_oc(args, timeout=None, capture=False):
    cmd = ["oc"] + args
    if capture:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    return subprocess.call(cmd, timeout=timeout)


def find_master_node(context):
    base = ["--context", context] if context else []
    rc, out, err = run_oc(base + ["get", "nodes", "-o", "json"],
                           timeout=60, capture=True)
    if rc != 0:
        raise RuntimeError(f"oc get nodes failed: {err.strip()}")
    nodes = json.loads(out).get("items", [])
    masters = []
    for nd in nodes:
        labels = (nd.get("metadata") or {}).get("labels") or {}
        if any(lb in labels for lb in MASTER_LABELS):
            masters.append(nd["metadata"]["name"])
    return sorted(masters)


def cleanup_debug_pods(context, node):
    """Best-effort removal of leftover debug pods on the node."""
    base = ["--context", context] if context else []
    rc, out, _ = run_oc(base + ["get", "pods", "-A", "-o",
                                "custom-columns=:metadata.namespace,:metadata.name,"
                                ":spec.nodeName", "--no-headers"],
                        timeout=30, capture=True)
    if rc != 0:
        return
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1].startswith("debug-") and parts[2] == node:
            run_oc(base + ["delete", "pod", "-n", parts[0], parts[1]],
                   timeout=30, capture=True)


def run_fio_test(context, node, image, timeout_s, logfh, live):
    """Launch the etcd-perf container via oc debug; stream + tee output."""
    remote = (f"chroot /host podman run --rm "
              f"--volume /var/lib/etcd:/var/lib/etcd:Z {image}")
    cmd = ["oc"]
    if context:
        cmd += ["--context", context]
    cmd += ["debug", f"node/{node}", "--", "sh", "-c", remote]

    env = os.environ.copy()
    env["NO_COLOR"] = "1"           # keep container output uncolored
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, env=env)

    def pump():
        for line in proc.stdout:
            logfh.write(line)
            logfh.flush()
            if live:
                sys.stdout.write(line)
                sys.stdout.flush()

    import threading
    t = threading.Thread(target=pump, daemon=True)
    t.start()

    deadline = time.time() + timeout_s
    try:
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise subprocess.TimeoutExpired
            try:
                rc = proc.wait(timeout=min(remaining, 5))
                break
            except subprocess.TimeoutExpired:
                continue             # still running; recheck deadline
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        cleanup_debug_pods(context, node)
        raise
    finally:
        t.join(timeout=5)

    # drain anything left in the pipe
    try:
        rest = proc.stdout.read()
        if rest:
            logfh.write(rest)
            logfh.flush()
            if live:
                sys.stdout.write(rest)
                sys.stdout.flush()
    except Exception:
        pass
    return rc


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

WIDTH = 68

def render(report, meta, st):
    def rule(l, r, fill="\u2500", title=None):
        if title:
            side = (WIDTH - 2 - len(title)) // 2
            bar = fill * side + " " + title + " " + fill * (WIDTH - 2 - side - len(title))
            return l + bar[:WIDTH - 2] + r
        return l + fill * (WIDTH - 2) + r

    def row(label, value, vstyle=None):
        vstyle = vstyle or (lambda x: x)
        label_s = st.dim(f"{label:<14}")
        return "  " + label_s + vstyle(str(value))

    out = []
    out.append(st.blue(rule("\u250c", "\u2510")))
    title = " etcd DISK PERFORMANCE TEST \u00b7 cloud-bulldozer fio "
    out.append(st.blue("\u2502") + st.bold(title.center(WIDTH - 2)) + st.blue("\u2502"))
    out.append(st.blue(rule("\u251c", "\u2524")))

    for k, v in meta.items():
        out.append(row(k, v))

    out.append(st.blue(rule("\u251c", "\u2524", title=" Test settings ")))
    p = report["params"]
    param_bits = []
    for key in ("rw", "ioengine", "fdatasync", "size", "bs", "directory"):
        if key in p:
            param_bits.append(f"{key}={p[key]}")
    if p.get("fio version"):
        param_bits.append(f"fio {p['fio version']}")
    for chunk in _wrap(", ".join(param_bits), WIDTH - 4):
        out.append("  " + st.cyan(chunk))

    out.append(st.blue(rule("\u251c", "\u2524", title=" Results ")))
    s = report["stats"]
    if s.get("iops") is not None:
        out.append(row("IOPS", f"{s['iops']:.0f}"))

    def fmt_bw(bytes_per_s, kibs_per_s):
        """Bandwidth in Mbps, with MiB/s alongside to avoid ambiguity."""
        if bytes_per_s:
            return (f"{bytes_per_s * 8 / 1e6:.0f} Mbps "
                    f"({bytes_per_s / 1_048_576:.0f} MiB/s)")
        if kibs_per_s is not None:
            return f"{kibs_per_s * 8 / 1024:.0f} Mbps"
        return None

    rd = fmt_bw(s.get("read_bw_bytes"), s.get("read_bw_kibs"))
    wr = fmt_bw(s.get("bw_bytes"), s.get("bw_kibs"))
    if rd is not None:
        out.append(row("Read BW", rd))
    if wr is not None:
        out.append(row("Write BW", wr))

    def lat_row(label, bucket):
        cells = []
        for key, name in (("mean_us", "avg"), ("p99", "p99"),
                          ("p99.9", "p99.9"), ("p99.99", "p99.99")):
            if key in bucket:
                v = bucket[key]
                cells.append(f"{name} {v:.2f} \u00b5s" if isinstance(v, (int, float)) else f"{name} {v}")
        if cells:
            out.append(row(label, "  ".join(cells)))

    lat_row("clat", s.get("clat", {}))
    lat_row("fsync", s.get("fsync", {}))

    ns = report["fsync_p99_ns"]
    if ns is not None:
        verdict_ok = report["verdict_ok"]
        if verdict_ok is None:                      # compute ourselves
            verdict_ok = ns <= THRESHOLD_NS
        mark = st.green("\u2705 PASS") if verdict_ok else st.red("\u274c WARN")
        val = human_ns(ns)
        cmp_ = "\u2264" if verdict_ok else ">"
        out.append(row("fsync p99", f"{val}  {cmp_} 10 ms",
                       st.green if verdict_ok else st.red))
        out.append("")
        if verdict_ok:
            out.append("  " + mark + "  " + st.green(
                "the disk meets the etcd latency requirement."))
        else:
            out.append("  " + mark + "  " + st.red(
                "fsync p99 exceeds the 10 ms etcd recommendation."))
            out.append("  " + st.yellow("Faster disks are recommended to host etcd."))
    else:
        out.append(row("fsync p99", st.yellow("not found in output"), st.yellow))
        if report["verdict_line"]:
            out.append("  " + st.dim(report["verdict_line"]))

    out.append(st.blue(rule("\u251c", "\u2534")))
    note = ("Note: point-in-time snapshot \u2014 cross-check Prometheus etcd "
            "metrics (wal_fsync_duration_seconds p99 < 10 ms) over days.")
    for chunk in _wrap(note, WIDTH - 4):
        out.append("  " + st.yellow(chunk))
    if meta.get("logfile"):
        out.append("  " + st.dim(f"Raw log: {meta['logfile']}"))
    out.append(st.blue(rule("\u2514", "\u2518")))
    return "\n".join(out)


def _wrap(text, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return lines


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("node", nargs="?", help="target master node "
                    "(default: first master found in the cluster)")
    ap.add_argument("--context", default=os.environ.get("OC_CONTEXT"),
                    help="oc/kubectl context (default: current)")
    ap.add_argument("--image", default=DEFAULT_IMAGE,
                    help=f"container image (default: {DEFAULT_IMAGE})")
    ap.add_argument("--timeout", type=int, default=900,
                    help="max seconds for the test (default: 900)")
    ap.add_argument("--log-dir", default="results",
                    help="directory for raw logs (default: ./results)")
    ap.add_argument("--no-color", action="store_true",
                    help="disable ANSI colors")
    ap.add_argument("--quiet", action="store_true",
                    help="do not stream container output live")
    ap.add_argument("--replay", metavar="LOGFILE",
                    help="re-parse an existing raw log instead of running "
                         "the test")
    args = ap.parse_args()

    st = Style(sys.stdout.isatty() and not args.no_color
               and not os.environ.get("NO_COLOR"))

    if args.replay:
        with open(args.replay) as fh:
            text = fh.read()
        report = parse_report(text)
        m = re.search(r"fio-etcd-(.+)-\d{8}-\d{6}\.log$",
                      os.path.basename(args.replay))
        meta = {
            "Cluster": "?", "Context": "(replay)", "Node": m.group(1) if m else "?",
            "Image": "-", "Started": "-", "Duration": "-", "logfile": args.replay,
        }
        print(render(report, meta, st))
        if report["fsync_p99_ns"] is None:
            return 2
        return 0 if report["verdict_ok"] else 1

    if shutil.which("oc") is None:
        print("error: 'oc' not found in PATH", file=sys.stderr)
        return 2

    node = args.node
    if not node:
        try:
            masters = find_master_node(args.context)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        if not masters:
            print("error: no master/control-plane node found; "
                  "pass a node name explicitly", file=sys.stderr)
            return 2
        node = masters[0]
        print(f"# no node given; auto-selected master: {node}\n", file=sys.stderr)

    started = datetime.datetime.now()
    stamp = started.strftime("%Y%m%d-%H%M%S")
    os.makedirs(args.log_dir, exist_ok=True)
    logpath = os.path.join(args.log_dir, f"fio-etcd-{node}-{stamp}.log")

    # cluster identity for the header
    cluster_ctx = ""
    rc, out, _ = run_oc((["--context", args.context] if args.context else [])
                        + ["config", "view", "--minify",
                           "-o", "jsonpath={.clusters[0].cluster.server}"],
                        timeout=30, capture=True)
    if rc == 0:
        server = out.strip()
        m = re.match(r"https?://([^:/]+)", server)
        cluster_ctx = m.group(1) if m else server

    print(f"# running etcd fio test on {node} "
          f"(image {args.image}, timeout {args.timeout}s)\n", file=sys.stderr)

    t0 = time.time()
    try:
        with open(logpath, "w") as logfh:
            rc = run_fio_test(args.context, node, args.image, args.timeout,
                              logfh, live=not args.quiet)
    except subprocess.TimeoutError:
        print(f"\n# ERROR: test exceeded {args.timeout}s; killed and cleaned "
              f"up debug pods", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        cleanup_debug_pods(args.context, node)
        raise
    duration = time.time() - t0

    with open(logpath) as fh:
        text = fh.read()
    report = parse_report(text)

    # machine-readable summary alongside the raw log
    summary = {
        "node": node,
        "cluster": cluster_ctx,
        "context": args.context,
        "image": args.image,
        "started": started.isoformat(timespec="seconds"),
        "duration_s": round(duration, 1),
        "exit_code": rc,
        "fsync_p99_ns": report["fsync_p99_ns"],
        "threshold_ns": THRESHOLD_NS,
        "verdict": ("PASS" if report["verdict_ok"] else
                    "WARN" if report["fsync_p99_ns"] is not None else "UNKNOWN"),
        "params": report["params"],
        "stats": report["stats"],
        "verdict_line": report["verdict_line"],
    }
    jpath = os.path.splitext(logpath)[0] + ".json"
    with open(jpath, "w") as fh:
        json.dump(summary, fh, indent=2)

    meta = {
        "Cluster": cluster_ctx or "?",
        "Context": args.context or "(current)",
        "Node": node,
        "Image": args.image,
        "Started": started.strftime("%Y-%m-%d %H:%M:%S"),
        "Duration": fmt_duration(duration),
        "logfile": logpath,
    }
    print()
    print(render(report, meta, st))
    print(st.dim(f"summary:   {jpath}"))

    if report["fsync_p99_ns"] is None:
        return 2
    return 0 if report["verdict_ok"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)