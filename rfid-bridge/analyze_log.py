#!/usr/bin/env python3
"""Why do the values jump?  Reads a read_log/reads-*.csv written by the bridge and prints, per tag:
read rate, how often the strongest beam changes, RSSI spread inside one beam, RSSI resolution, gaps between reads,
and how the reader's own timestamps compare with the bridge clock.

usage:  python3 analyze_log.py read_log/reads-YYYYmmdd-HHMMSS.csv [--epc HEX] [--window 1.0]
"""
import csv
import statistics as st
import sys
from collections import Counter, defaultdict


def load(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                rows.append({"t": float(r["t_ms"]), "us": int(r["reader_us"]) if r["reader_us"] else None,
                             "batch": int(r["batch"]), "epc": r["epc"], "beam": int(r["beam"]), "rssi": float(r["rssi"]),
                             "phase": float(r["phase"]) if r["phase"] != "" else None})
            except (ValueError, KeyError):
                continue
    return rows


def pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * p))] if v else float("nan")


def report(rows, window_ms):
    span = (rows[-1]["t"] - rows[0]["t"]) / 1000 or 1
    print("reads %d over %.1f s = %.1f reads/s" % (len(rows), span, len(rows) / span))
    by = defaultdict(list)
    for r in rows:
        by[r["epc"]].append(r)
    print("tags seen: %d\n" % len(by))
    for epc, rs in sorted(by.items(), key=lambda kv: -len(kv[1]))[:6]:
        n = len(rs)
        t0, t1 = rs[0]["t"], rs[-1]["t"]
        dur = max((t1 - t0) / 1000, 0.001)
        gaps = [b["t"] - a["t"] for a, b in zip(rs, rs[1:])]
        beams = Counter(r["beam"] for r in rs)
        print("TAG %s   %d reads, %.2f reads/s, %d different beams" % (epc, n, n / dur, len(beams)))
        if gaps:
            print("  gap between reads (ms): median %.0f  p90 %.0f  max %.0f" % (st.median(gaps), pct(gaps, .9), max(gaps)))
        vals = [r["rssi"] for r in rs]
        print("  RSSI all reads: min %g  max %g  stdev %.2f dB   distinct values %d (reader gives whole dB)" % (
            min(vals), max(vals), st.pstdev(vals), len(set(vals))))
        # spread inside one beam = pure measurement noise (same beam, same tag)
        inb = []
        for b, c in beams.items():
            vv = [r["rssi"] for r in rs if r["beam"] == b]
            if len(vv) >= 4:
                inb.append((st.pstdev(vv), b, len(vv), min(vv), max(vv)))
        if inb:
            inb.sort(reverse=True)
            print("  RSSI spread inside ONE beam (noise): mean stdev %.2f dB, worst beam %d: stdev %.2f (%g..%g dBm, %d reads)" % (
                st.mean(x[0] for x in inb), inb[0][1], inb[0][0], inb[0][3], inb[0][4], inb[0][2]))
        # strongest beam per window
        wins = defaultdict(list)
        for r in rs:
            wins[int((r["t"] - t0) // window_ms)].append(r)
        top = []
        for k in sorted(wins):
            best = max(wins[k], key=lambda r: r["rssi"])
            top.append((best["beam"], best["rssi"], len(wins[k])))
        if len(top) > 1:
            changes = sum(1 for a, b in zip(top, top[1:]) if a[0] != b[0])
            tie = sum(1 for k in wins if sorted((r["rssi"] for r in wins[k]), reverse=True)[:2].count(max(r["rssi"] for r in wins[k])) > 1)
            print("  strongest beam per %.0f ms window: changed %d of %d times (%.0f%%); reads per window median %d; windows with a tie for strongest %d" % (
                window_ms, changes, len(top) - 1, 100 * changes / (len(top) - 1), st.median(w[2] for w in top), tie))
            print("  most often strongest: %s" % ", ".join("%d (%d×)" % kv for kv in Counter(w[0] for w in top).most_common(5)))
        # how far apart (in beams) are consecutive strongest beams
        ph = [r["phase"] for r in rs if r["phase"] is not None]
        if ph:
            print("  phase: %d reads, stdev %.1f deg" % (len(ph), st.pstdev(ph)))
        # reader clock vs bridge clock
        us = [(r["t"], r["us"]) for r in rs if r["us"]]
        if len(us) > 2:
            offs = [t - u / 1000 for t, u in us]
            print("  bridge time - reader time: median %.1f ms, jitter (stdev) %.1f ms" % (st.median(offs), st.pstdev(offs)))
        print()
    # batches
    sizes = Counter(r["batch"] for r in rows)
    print("reads per report message: median %d  max %d (reader sends reads in bursts, not evenly)" % (
        st.median(sizes.values()), max(sizes.values())))


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)
    path = args[0]
    epc = args[args.index("--epc") + 1].lower() if "--epc" in args else None
    win = float(args[args.index("--window") + 1]) * 1000 if "--window" in args else 1000.0
    data = load(path)
    if epc:
        data = [r for r in data if r["epc"].lower().startswith(epc)]
    if not data:
        print("no rows")
        sys.exit(1)
    report(data, win)
