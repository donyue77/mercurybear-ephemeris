"""Investigate isolated anomalies of the true (osculating) lunar node.

Background: callers sampling POST /v1/positions for `true_node` on a 0.05-day grid
found isolated instants where the reported longitude speed disagrees with the
derivative of the reported longitude, and isolated "spikes" in finite-difference
derivatives, apparently about every 303 days.

What this script measures (all numbers come from the library and data files
actually loaded by the service):

1. Environment: library version, data files and ranges, the flags the service
   uses, and the flags the library returns (to detect a silent Moshier fallback).
2. Lunar data file segment boundaries. Within the compressed lunar ephemeris the
   Moon is a Chebyshev series per fixed-length segment. Position is continuous
   across segments only to the fit tolerance and velocity is not constrained at
   all. The true node is the osculating node built from the Moon's position AND
   velocity, so it inherits a small step at every segment boundary. The script
   locates two boundaries, derives the segment length, and then measures the
   node step at every boundary of the file.
3. The library's node speed is a quadratic fit through node positions at
   t - 1e-4 d, t, t + 1e-4 d (evaluated at the right end of the stencil). When the
   stencil straddles a boundary the step is divided by 2e-4 d and the reported
   speed is wrong. The script reproduces the 1900-2100 scan on a 0.05-day grid and
   attributes every anomaly to its distance from the nearest boundary.
4. A boundary-aware reference speed (one-sided differences that never straddle a
   boundary) and a comparison with the Moshier (analytical, continuous) node.
5. Per-thread library state: the data path set in the main thread does not reach
   worker threads (they rely on the SE_EPHE_PATH environment variable or fall back
   to Moshier), and the first node evaluation in a fresh thread differs slightly.

Usage:
    SE_EPHE_PATH=./ephe python scripts/true_node_probe.py [--out probe.json] [--quick]
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import threading
import time

import swisseph as swe

PATH = os.environ.get("SE_EPHE_PATH") or os.path.join(os.getcwd(), "ephe")
swe.set_ephe_path(PATH)
FLAGS = swe.FLG_SWIEPH | swe.FLG_SPEED                 # the service's flags (core.FLAGS with data files present)
NODE_INTV = 1e-4                                       # library constant for the node speed stencil (sweph.h)
MIN = 1 / 1440


def wrap(x: float) -> float:
    return (x + 180.0) % 360.0 - 180.0


def node(t_ut: float, flags: int = FLAGS) -> tuple:
    xx, ret = swe.calc_ut(t_ut, swe.TRUE_NODE, flags)
    return xx, ret


def lon(t_ut: float, flags: int = swe.FLG_SWIEPH) -> float:
    return swe.calc_ut(t_ut, swe.TRUE_NODE, flags)[0][0]


# ------------------------------------------------------------------ 1. environment
def environment() -> dict:
    files = []
    for i in range(5):
        p, a, b, de = swe.get_current_file_data(i)
        if p:
            files.append({"slot": i, "file": os.path.basename(p), "start_jd": a, "end_jd": b, "denum": de})
    probe = {}
    for jd in (2378500.5, 2415020.5, 2451545.0, 2488069.5, 2597600.5, 2369915.5, 2598000.5):  # inside / outside file range
        _, ret = node(jd)
        probe[str(jd)] = {"retflag": ret, "swieph": bool(ret & swe.FLG_SWIEPH), "moseph": bool(ret & swe.FLG_MOSEPH)}
    return {"library_version": swe.version, "python": platform.python_version(), "ephe_path_has_files": sorted(os.listdir(PATH)),
            "service_flags": {"value": FLAGS, "SWIEPH": True, "SPEED": True}, "files_loaded": files,
            "retflag_by_instant": probe,
            "node_speed_stencil_days": NODE_INTV}


# ------------------------------------------------------------------ 2. boundaries
RAW = (swe.FLG_SWIEPH | swe.FLG_SPEED | swe.FLG_J2000 | swe.FLG_EQUATORIAL | swe.FLG_XYZ | swe.FLG_TRUEPOS | swe.FLG_NONUT
       | swe.FLG_NOABERR | swe.FLG_NOGDEFL)          # geometric J2000 Moon: the argument is the data file's own time
AU_LIGHT_DAYS = 149597870.700 / 299792.458 / 86400.0


def moon_velocity_step(t_est: float, half: float, h: float) -> float:
    """TT instant of the largest jump of the Moon's raw velocity vector near t_est (a segment boundary of the data file)."""
    n = int(2 * half / h)
    ts = [t_est - half + i * h for i in range(n + 1)]
    V = [swe.calc(t, swe.MOON, RAW)[0] for t in ts]
    d = [math.sqrt(sum((V[i + 1][k] - V[i][k]) ** 2 for k in (3, 4, 5))) for i in range(n)]
    med = statistics.median(d)
    i = max(range(n), key=lambda k: abs(d[k] - med))
    return (ts[i] + ts[i + 1]) / 2


def first_node_step(t0: float, days: float = 40.0, h: float = 1e-3) -> float:
    n = int(days / h)
    L = [lon(t0 + i * h) for i in range(n + 1)]
    d2 = [wrap(L[i + 1] - L[i]) - wrap(L[i] - L[i - 1]) for i in range(1, n)]
    i = max(range(len(d2)), key=lambda k: abs(d2[k]))
    return t0 + (i + 1) * h


def node_jump(t_ut: float, eps: float = 2e-6) -> float:
    """Step of the node longitude at t_ut: right-side linear extrapolation minus left-side extrapolation."""
    l1, l2 = lon(t_ut - eps), lon(t_ut - 2 * eps)
    r1, r2 = lon(t_ut + eps), lon(t_ut + 2 * eps)
    return wrap((2 * r1 - r2) - (2 * l1 - l2))


def node_step_ut(tb_tt: float) -> float:
    """The node at TT instant T uses the Moon at T - light time, so its step is at T = tb + light time; UT = TT - delta T."""
    dist = swe.calc(tb_tt, swe.MOON, swe.FLG_SWIEPH | swe.FLG_TRUEPOS)[0][2]
    T = tb_tt + dist * AU_LIGHT_DAYS
    return T - swe.deltat(T - swe.deltat(T))


def boundaries() -> dict:
    """Segment length from located velocity steps of the Moon, then the node step at every boundary of the lunar file."""
    moon_file = next(f for f in environment()["files_loaded"] if f["file"].startswith("semo"))
    a, b = moon_file["start_jd"], moon_file["end_jd"]
    t_node = first_node_step(2417180.0)                                  # a node step found blindly (UT)
    t_tt = moon_velocity_step(t_node + swe.deltat(t_node) - 1.4e-5, half=1e-3, h=2e-6)
    n1 = round((t_tt - a) / 27.5545)
    t_tt = moon_velocity_step(t_tt, half=1e-5, h=1e-7)
    dseg = (t_tt - a) / n1
    checks = []
    for n in (1, 2000, 4000, 6000, n1 + 6500):
        pred = a + n * dseg
        got = moon_velocity_step(pred, half=3e-4, h=1e-6)
        checks.append({"n": n, "predicted_tt": pred, "located_tt": got, "difference_days": got - pred})
    rows = []
    t = time.time()
    for n in range(1, int((b - a) / dseg)):
        tb = a + n * dseg
        tu = node_step_ut(tb)
        rows.append((n, tu, node_jump(tu), tb))
    js = sorted(abs(r[2]) for r in rows)
    pct = lambda p: js[min(len(js) - 1, int(len(js) * p))]
    biggest = sorted(rows, key=lambda r: -abs(r[2]))[:15]
    return {"file": moon_file, "segment_days": dseg, "segment_index_used": n1, "segment_start_tt_used": t_tt,
            "blind_node_step_ut": t_node, "segment_checks": checks, "count": len(rows),
            "jump_arcsec_abs": {"median": pct(0.5) * 3600, "p90": pct(0.9) * 3600, "p99": pct(0.99) * 3600, "max": js[-1] * 3600},
            "jumps_over_0.01_arcsec": sum(1 for x in js if x * 3600 > 0.01),
            "largest": [{"n": r[0], "jd_ut": r[1], "segment_start_tt": r[3], "jump_deg": r[2], "jump_arcsec": r[2] * 3600}
                        for r in biggest],
            "seconds": round(time.time() - t, 1), "_rows": rows}


# ------------------------------------------------------------------ 3. grid scan
def grid_scan(start: float, end: float, step: float, bnd_ut: list[float]) -> dict:
    n = int(round((end - start) / step))
    anomalies, not_swieph = [], 0
    worst_ok = 0.0
    t = time.time()
    for i in range(n + 1):
        jd = start + i * step
        xx, ret = node(jd)
        if not ret & swe.FLG_SWIEPH:
            not_swieph += 1
        j = bisect.bisect_left(bnd_ut, jd)
        near = min((abs(bnd_ut[q] - jd) for q in (j - 1, j) if 0 <= q < len(bnd_ut)), default=math.inf)
        vref = ref_speed(jd, near_bnd=[bnd_ut[q] for q in (j - 1, j) if 0 <= q < len(bnd_ut)])
        err = xx[3] - vref
        if abs(err) > 1e-4:
            d1 = wrap(lon(jd + MIN) - lon(jd - MIN)) / (2 * MIN)
            d10 = wrap(lon(jd + 10 * MIN) - lon(jd - 10 * MIN)) / (20 * MIN)
            anomalies.append({"jd_ut": jd, "reported": xx[3], "reference": vref, "error": err, "d1min": d1, "d10min": d10,
                              "distance_to_boundary_days": near})
        else:
            worst_ok = max(worst_ok, abs(err))
    return {"start": start, "end": end, "step": step, "points": n + 1, "points_not_swieph": not_swieph,
            "anomaly_threshold_deg_per_day": 1e-4, "anomalies": anomalies, "count": len(anomalies),
            "all_within_stencil_of_boundary": all(a["distance_to_boundary_days"] <= NODE_INTV + 1e-6 for a in anomalies),
            "max_abs_error_elsewhere": worst_ok, "seconds": round(time.time() - t, 1)}


def ref_speed(jd: float, near_bnd: list[float], h: float = 5e-4) -> float:
    """Speed from node longitudes on a stencil that never straddles a boundary (second-order differences)."""
    lo, hi = jd - 2 * h, jd + 2 * h
    inside = [b for b in near_bnd if lo < b < hi]
    if not inside:
        return wrap(lon(jd + h) - lon(jd - h)) / (2 * h)
    b = inside[0]
    if b > jd:   # boundary to the right: one-sided to the left
        L0, L1, L2 = lon(jd), lon(jd - h), lon(jd - 2 * h)
        return (3 * L0 - 4 * L1 + L2) / (2 * h)
    L0, L1, L2 = lon(jd), lon(jd + h), lon(jd + 2 * h)
    return (-3 * L0 + 4 * L1 - L2) / (2 * h)


# ------------------------------------------------------------------ 4. Moshier comparison
def moshier(start: float, end: float, step: float) -> dict:
    d, js = [], []
    n = int((end - start) / step)
    for i in range(n + 1):
        jd = start + i * step
        a = node(jd)[0][0]
        m, ret = swe.calc_ut(jd, swe.TRUE_NODE, swe.FLG_MOSEPH)
        d.append(wrap(a - m[0]) * 3600)
    s = sorted(abs(x) for x in d)
    return {"start": start, "end": end, "step": step, "points": n + 1,
            "swieph_minus_moseph_arcsec": {"median_abs": s[len(s) // 2], "p99_abs": s[int(len(s) * 0.99)], "max_abs": s[-1],
                                            "mean": statistics.fmean(d)}}


_THREAD_CHILD = r"""
import json, os, sys, threading, swisseph as swe
path = sys.argv[1]
swe.set_ephe_path(path)                      # as the service does: once, in the main thread, at import
F = swe.FLG_SWIEPH | swe.FLG_SPEED
out = {}
def run(key):
    xx, ret = swe.calc_ut(2417201.7, swe.TRUE_NODE, F)
    xx2, _ = swe.calc_ut(2417201.7, swe.TRUE_NODE, F)
    out[key] = {"lon_first": xx[0], "speed_first": xx[3], "lon_second": xx2[0], "retflag": ret,
                "moseph_fallback": bool(ret & swe.FLG_MOSEPH), "file": swe.get_current_file_data(1)[0]}
run("main_thread")
t = threading.Thread(target=run, args=("worker_thread",)); t.start(); t.join()
print(json.dumps(out))
"""


def thread_state() -> dict:
    """The library keeps its state per thread. The service sets the data path once in the main thread, while
    the web framework runs requests in worker threads. Measured in child processes: (a) with SE_EPHE_PATH set
    in the environment, (b) without it (path only given to set_ephe_path, e.g. the ./ephe default)."""
    res = {}
    for label, env in (("env_var_set", dict(os.environ, SE_EPHE_PATH=PATH)),
                       ("env_var_unset", {k: v for k, v in os.environ.items() if k != "SE_EPHE_PATH"} | {"HOME": "/nonexistent"})):
        r = subprocess.run([sys.executable, "-c", _THREAD_CHILD, PATH], env=env, capture_output=True, text=True, check=True)
        res[label] = json.loads(r.stdout)
    a = res["env_var_set"]
    res["first_node_call_difference_deg"] = a["worker_thread"]["lon_first"] - a["main_thread"]["lon_first"]
    return res


def aliasing(dseg: float, grid: float = 0.05) -> dict:
    """Why a 0.05-day grid sees the boundary effect in clusters about 303 days apart."""
    best = []
    for m in range(1, 40):
        r = (m * dseg) % grid
        best.append((min(r, grid - r), m))
    best.sort()
    r, m = best[0]
    return {"grid_days": grid, "segment_days": dseg, "best_multiple": m, "best_multiple_days": m * dseg,
            "phase_drift_per_multiple_days": r,
            "note": "a grid point falls within the 1e-4 d node-speed stencil of a boundary only when the boundary phase relative "
                    "to the grid is near 0; the phase repeats after m segments, hence the apparent period m*segment"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="true_node_probe.json")
    ap.add_argument("--quick", action="store_true", help="scan 1990-2010 only")
    ap.add_argument("--threads-only", action="store_true", help="only the per-thread state check")
    args = ap.parse_args()
    t0 = time.time()
    if args.threads_only:
        with open(args.out, "w") as f:
            json.dump({"environment": environment(), "thread_state": thread_state()}, f, indent=1)
        print("written", args.out)
        return
    out = {"environment": environment()}
    print("environment", json.dumps(out["environment"])[:400], flush=True)
    b = boundaries()
    rows = b.pop("_rows")
    out["boundaries"] = b
    print("segment_days", b["segment_days"], "count", b["count"], "jump_arcsec", b["jump_arcsec_abs"], flush=True)
    bnd_ut = [r[1] for r in rows]
    s, e = (2447892.5, 2455197.5) if args.quick else (2415020.5, 2488069.5)    # 1990-2010 / 1900-2100
    out["grid_scan"] = grid_scan(s, e, 0.05, bnd_ut)
    g = out["grid_scan"]
    print("grid anomalies", g["count"], "all within stencil", g["all_within_stencil_of_boundary"],
          "max error elsewhere", g["max_abs_error_elsewhere"], "not swieph", g["points_not_swieph"], flush=True)
    out["aliasing"] = aliasing(b["segment_days"])
    out["moshier"] = moshier(s, e, 1.0)
    out["thread_state"] = thread_state()
    out["boundary_steps"] = [{"n": r[0], "jd_ut": r[1], "jump_deg": r[2]} for r in rows]
    out["seconds"] = round(time.time() - t0, 1)
    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    print("written", args.out, "seconds", out["seconds"])


if __name__ == "__main__":
    sys.exit(main())
