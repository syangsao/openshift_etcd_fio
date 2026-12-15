#!/usr/bin/env python3
"""Compare fio etcd test runs recorded under results/.

Reads every run's raw log (plus its JSON summary when present), and
prints a side-by-side table: when, node, IOPS, write/read bandwidth,
clat & fsync p99, and the PASS/WARN verdict — followed by the fsync-p99
spread across all runs. Parsing reuses fio_etcd_test.parse_report so
both tools stay in lockstep.

Usage:
    ./compare_results.py                     # scan ./results
    ./compare_results.py --dir path         # scan a different directory
    ./compare_results.py a.log b.json ...   # explicit files
    ./compare_results.py --markdown         # GitHub-flavored table

Exit codes: 0 = all runs passed, 1 = at least one WARN,
            2 = nothing parsable found / usage error.
"""

import argparse
import json
import os
import re
import sys

try:
    from fio_etcd_test import Style, THRESHOLD_NS, parse_report
except ImportError:
    sys.exit("error: compare_results.py must live next to fio_etcd_test.py")

DASH = "\u2014"
TS_RE = re.compile(r"fio-etcd-(.+)-(\d{8}-\d{6})\.(?:log|json)$")


def mbps_from(bw_bytes, bw_kibs):
    """Bytes/s (preferred) or KiB/s -> Mb/s, or None if neither present."""
    if bw_bytes:
        return bw_bytes * 8 / 1e6
    if bw_kibs is not None:
        return bw_kibs * 1024 * 8 / 1e6
    return None


def load_run(log_path, json_path):
    """Build one comparable record from a log and/or summary json."""
    ref = log_path or json_path
    rec = {"file": os.path.basename(ref)}
    m = TS_RE.search(rec["file"])
    if m:
        ts = m.group(2)
        rec["node"] = m.group(1)
        rec["when"] = (f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} "
                       f"{ts[9:11]}:{ts[11:13]}:{ts[13:15]}")
        rec["sort"] = ts
    else:
        rec["node"], rec["when"], rec["sort"] = "?", "?", ""

    # Preferred source: the JSON summary the test script writes beside the
    # log. Raw log fills any gap (older summaries predate some fields).
    if json_path and os.path.exists(json_path):
        try:
            with open(json_path) as fh:
                summ = json.load(fh)
        except (OSError, ValueError):
            summ = None
        if summ:
            rec["fsync_p99_ns"] = summ.get("fsync_p99_ns")
            if summ.get("verdict") in ("PASS", "WARN"):
                rec["ok"] = summ["verdict"] == "PASS"
            st = summ.get("stats") or {}
            rec["iops"] = st.get("iops")
            rec["wr"] = mbps_from(st.get("bw_bytes"), st.get("bw_kibs"))
            if "read_bw_bytes" in st or "read_bw_kibs" in st:
                rec["rd"] = mbps_from(st.get("read_bw_bytes"),
                                      st.get("read_bw_kibs"))
            rec["clat_p99"] = (st.get("clat") or {}).get("p99")
            rec["fsync_p99"] = (st.get("fsync") or {}).get("p99")

    if log_path and os.path.exists(log_path):
        with open(log_path, errors="replace") as fh:
            rep = parse_report(fh.read())
        s = rep["stats"]
        if rec.get("fsync_p99_ns") is None:
            rec["fsync_p99_ns"] = rep["fsync_p99_ns"]
        if rec.get("iops") is None:
            rec["iops"] = s.get("iops")
        if rec.get("wr") is None:
            rec["wr"] = mbps_from(s.get("bw_bytes"), s.get("bw_kibs"))
        if "rd" not in rec and ("read_bw_bytes" in s
                                or "read_bw_kibs" in s):
            rec["rd"] = mbps_from(s.get("read_bw_bytes"),
                                  s.get("read_bw_kibs"))
        if rec.get("clat_p99") is None:
            rec["clat_p99"] = (s.get("clat") or {}).get("p99")
        if rec.get("fsync_p99") is None:
            rec["fsync_p99"] = (s.get("fsync") or {}).get("p99")
        if "ok" not in rec:
            if rep["verdict_ok"] is not None:
                rec["ok"] = rep["verdict_ok"]
            elif rep["fsync_p99_ns"] is not None:
                rec["ok"] = rep["fsync_p99_ns"] <= THRESHOLD_NS
    return rec


def discover(paths, directory):
    """Collect (log_path, json_path) pairs from explicit files or a dir."""
    if paths:
        cand = list(paths)
    else:
        if not os.path.isdir(directory):
            return None
        cand = [os.path.join(directory, f)
                for f in sorted(os.listdir(directory))
                if f.endswith((".log", ".json"))]
    stems = {}
    for p in cand:
        if not os.path.isfile(p):
            print(f"warning: skipping missing file: {p}", file=sys.stderr)
            continue
        base = re.sub(r"\.(log|json)$", "", p)
        kind = os.path.splitext(p)[1]
        stems.setdefault(base, {}).setdefault(kind, p)
    return [(v.get(".log"), v.get(".json")) for _, v in sorted(stems.items())]


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def _num(v, spec="{:.1f}"):
    return spec.format(v) if isinstance(v, (int, float)) else DASH


COLS = [
    ("Run",          lambda r: r["when"]),
    ("Node",         lambda r: r["node"]),
    ("IOPS",         lambda r: _num(r.get("iops"), "{:,.0f}")),
    ("Write Mb/s",   lambda r: _num(r.get("wr"), "{:.0f}")),
    ("Read Mb/s",    lambda r: _num(r.get("rd"), "{:.0f}")),
    ("clat p99 \u00b5s",  lambda r: _num(r.get("clat_p99"))),
    ("fsync p99 \u00b5s", lambda r: _num(r.get("fsync_p99"))),
    ("Verdict",      lambda r: ("PASS" if r["ok"] else "WARN")
                          if r.get("ok") is not None else "?"),
]


def _cells(records):
    return [[fn(r) for r in records] for _, fn in COLS]


def _widths(records):
    cells = _cells(records)
    return [max([len(hdr)] + [len(v) for v in cells[i]])
            for i, (hdr, _) in enumerate(COLS)]


def _verdict_style(st, txt):
    return {"PASS": st.green, "WARN": st.red}.get(txt, st.yellow)


def render_table(records, st):
    """Box-drawn table. Colors are applied AFTER padding: ANSI escapes
    would otherwise inflate len() and skew every column past its border."""
    cells = _cells(records)
    widths = _widths(records)
    seg = ["\u2500" * (w + 2) for w in widths]
    out = [st.blue("\u250c" + "\u252c".join(seg) + "\u2510")]

    hcells = [f" {h} ".ljust(w + 2) for (h, _), w in zip(COLS, widths)]
    # full grid: interior │ separators on every row so all lines are the
    # same length and the right edges stay flush with the corners
    out.append(st.blue("\u2502" + st.bold("\u2502".join(hcells)) + "\u2502"))
    out.append(st.blue("\u251c" + "\u253c".join(seg) + "\u2524"))

    for ri in range(len(records)):
        parts = []
        for i, (_, _) in enumerate(COLS):
            txt = cells[i][ri]
            shown = _verdict_style(st, txt)(txt) if i == len(COLS) - 1 else txt
            # pad from the PLAIN length; invisible ANSI escapes must not
            # skew alignment
            parts.append(f" {shown} " + " " * max(0, widths[i] - len(txt)))
        out.append(st.blue("\u2502" + "\u2502".join(parts) + "\u2502"))
    out.append(st.blue("\u2514" + "\u2534".join(seg) + "\u2518"))
    return "\n".join(out)


def render_markdown(records):
    hdr = [h for h, _ in COLS]
    lines = ["| " + " | ".join(hdr) + " |",
             "|" + "|".join("---" for _ in hdr) + "|"]
    cells = _cells(records)
    for ri in range(len(records)):
        lines.append("| " + " | ".join(cells[i][ri] for i in range(len(COLS)))
                     + " |")
    return "\n".join(lines)


def footer(records, st):
    p99s = [r["fsync_p99"] for r in records if r.get("fsync_p99") is not None]
    n_pass = sum(1 for r in records if r.get("ok") is True)
    n_warn = sum(1 for r in records if r.get("ok") is False)
    bits = [f"{len(records)} run(s)"]
    if p99s:
        lo, hi = min(p99s), max(p99s)
        bits.append(f"fsync p99 {lo:.1f}\u2013{hi:.1f} \u00b5s "
                    f"(spread {hi - lo:.1f})")
    bits.append(f"threshold {THRESHOLD_NS / 1e6:.0f} ms")
    bits.append(st.green(f"{n_pass} PASS") + " / "
                + (st.red(f"{n_warn} WARN") if n_warn else st.dim("0 WARN")))
    return "  \u00b7  ".join(bits)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("files", nargs="*",
                    help="specific log/summary files (default: scan --dir)")
    ap.add_argument("--dir", default=None,
                    help="directory to scan (default: results, relative to "
                        "cwd or to the script)")
    ap.add_argument("--markdown", action="store_true",
                    help="emit a GitHub-flavored table instead of the "
                         "terminal report")
    ap.add_argument("--no-color", action="store_true",
                    help="disable ANSI colors")
    args = ap.parse_args()

    st = Style(sys.stdout.isatty() and not args.no_color
               and not os.environ.get("NO_COLOR"))

    directory = args.dir or "results"
    if args.dir is None and not os.path.isdir(directory):
        # default dir absent -> fall back to the script's own directory
        # (allows running from anywhere else); an EXPLICIT --dir that
        # doesn't exist must fail loudly instead
        alt = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "results")
        if os.path.isdir(alt):
            directory = alt

    pairs = discover(args.files, directory)
    if pairs is None:
        print(f"error: no such directory: {directory}", file=sys.stderr)
        return 2

    records = [load_run(lp, jp) for lp, jp in pairs]
    # drop artifacts that yielded nothing comparable at all
    records = [r for r in records
               if r.get("fsync_p99_ns") is not None
               or r.get("iops") is not None
               or "ok" in r]
    if not records:
        print("error: no parsable fio runs found", file=sys.stderr)
        return 2
    records.sort(key=lambda r: r.get("sort") or "")

    print(render_markdown(records) if args.markdown
          else render_table(records, st))
    print()
    print(footer(records, st))

    return 1 if any(r.get("ok") is False for r in records) else 0


if __name__ == "__main__":
    sys.exit(main())