"""Compare positions computed from two directories of ephemeris data files (e.g. the default and the candidate set).

    python scripts/ephe_compare.py DIR_A DIR_B [--step DAYS] [--out compare.json]

Each directory is evaluated in its own process (the library keeps one set of open files per thread and process).
For every body and instant from 1800-01-02 to 2400-01-09 (every --step days) the script records longitude, latitude,
distance and longitude speed with the data-file flags, and the returned flags; it then reports, per body, the largest
and typical differences (arcsec, and per century) and any instant that did not come from the data files. Fixed stars
are compared at a few epochs. Numbers only; nothing is judged.
"""
from __future__ import annotations

import argparse
import array
import json
import math
import os
import subprocess
import sys
import tempfile
import time

BODIES = ["sun", "moon", "mercury", "venus", "mars", "jupiter", "saturn", "uranus", "neptune", "pluto",
          "true_node", "mean_node", "mean_lilith", "chiron", "ceres", "pallas", "juno", "vesta"]
STARS = ["Aldebaran", "Regulus", "Spica", "Antares", "Fomalhaut", "Algol", "Sirius", "Vega", "Polaris",
         "Virgo Cluster", "Proxima Centauri", "Alpheratz", "Galactic Center"]
STAR_JDS = [2378500.5, 2451545.0, 2461041.5, 2597600.5]
START, END = 2378497.5, 2597650.5


def dump(directory: str, out: str, step: float) -> None:
    import swisseph as swe
    swe.set_ephe_path(directory)
    ids = {"sun": swe.SUN, "moon": swe.MOON, "mercury": swe.MERCURY, "venus": swe.VENUS, "mars": swe.MARS,
           "jupiter": swe.JUPITER, "saturn": swe.SATURN, "uranus": swe.URANUS, "neptune": swe.NEPTUNE, "pluto": swe.PLUTO,
           "true_node": swe.TRUE_NODE, "mean_node": swe.MEAN_NODE, "mean_lilith": swe.MEAN_APOG, "chiron": swe.CHIRON,
           "ceres": swe.CERES, "pallas": swe.PALLAS, "juno": swe.JUNO, "vesta": swe.VESTA}
    n = int((END - START) / step) + 1
    meta = {"library": swe.version, "files": [], "not_swieph": {}, "stars": {}}
    fl = swe.FLG_SWIEPH | swe.FLG_SPEED
    for name in BODIES:
        a = array.array("d")
        bad = 0
        for i in range(n):
            xx, ret = swe.calc_ut(START + i * step, ids[name], fl)
            a.extend((xx[0], xx[1], xx[2], xx[3]))
            bad += not ret & swe.FLG_SWIEPH
        with open(os.path.join(out, name + ".bin"), "wb") as f:
            a.tofile(f)
        meta["not_swieph"][name] = bad
    for k in range(5):
        p, s, e, de = swe.get_current_file_data(k)
        if p:
            meta["files"].append({"file": os.path.basename(p), "start_jd": s, "end_jd": e, "jpl_de": de})
    for star in STARS:
        row = []
        for jd in STAR_JDS:
            try:
                xx, full, _ = swe.fixstar2_ut(star, jd, swe.FLG_SWIEPH)
                row.append([full, xx[0], xx[1]])
            except swe.Error as e:
                row.append(["error: " + str(e)[:120], None, None])
        meta["stars"][star] = row
    with open(os.path.join(out, "meta.json"), "w") as f:
        json.dump(meta, f)


def _stats(xs: list[float]) -> dict:
    s = sorted(xs)
    if not s:
        return {}
    q = lambda p: s[min(len(s) - 1, int(p * len(s)))]
    return {"median": q(0.5), "p99": q(0.99), "max": s[-1]}


def compare(a_dir: str, b_dir: str, step: float) -> dict:
    out = {"step_days": step, "start_jd": START, "end_jd": END, "bodies": {}, "seconds": {}}
    tmp = {}
    for tag, d in (("a", a_dir), ("b", b_dir)):
        t = time.time()
        tmp[tag] = tempfile.mkdtemp(prefix=f"ephe_{tag}_")
        subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--dump", d, tmp[tag], "--step", str(step)], check=True)
        out["seconds"][tag] = round(time.time() - t, 1)
    meta = {t: json.load(open(os.path.join(tmp[t], "meta.json"))) for t in tmp}
    out["library"] = meta["a"]["library"]
    out["files"] = {"a": meta["a"]["files"], "b": meta["b"]["files"]}
    n = int((END - START) / step) + 1
    for name in BODIES:
        arr = {}
        for t in tmp:
            x = array.array("d")
            with open(os.path.join(tmp[t], name + ".bin"), "rb") as f:
                x.fromfile(f, 4 * n)
            arr[t] = x
        A, B = arr["a"], arr["b"]
        dlon, dlat, ddist, dspd, cent = [], [], [], [], {}
        worst = (0.0, None)
        for i in range(n):
            dl = ((B[4 * i] - A[4 * i] + 180.0) % 360.0 - 180.0) * 3600
            dlon.append(abs(dl))
            dlat.append(abs(B[4 * i + 1] - A[4 * i + 1]) * 3600)
            ddist.append(abs(B[4 * i + 2] - A[4 * i + 2]) / abs(A[4 * i + 2]) if A[4 * i + 2] else 0.0)
            dspd.append(abs(B[4 * i + 3] - A[4 * i + 3]))
            c = 1800 + int((START + i * step - 2378496.5) / 36524.25) * 100
            cent[c] = max(cent.get(c, 0.0), abs(dl))
            if abs(dl) > worst[0]:
                worst = (abs(dl), START + i * step)
        out["bodies"][name] = {"lon_arcsec": _stats(dlon), "lat_arcsec": _stats(dlat), "dist_relative": _stats(ddist),
                               "speed_deg_per_day": _stats(dspd), "lon_max_jd": worst[1],
                               "lon_max_arcsec_by_century": {str(k): v for k, v in sorted(cent.items())},
                               "identical_points": sum(1 for x in dlon if x == 0.0), "points": n,
                               "not_from_files": {"a": meta["a"]["not_swieph"][name], "b": meta["b"]["not_swieph"][name]}}
    stars = {}
    for star in STARS:
        rows = []
        for (na, la, ba), (nb, lb, bb), jd in zip(meta["a"]["stars"][star], meta["b"]["stars"][star], STAR_JDS):
            rows.append({"jd": jd, "name_a": na, "name_b": nb,
                         "lon_arcsec": None if la is None or lb is None else ((lb - la + 180) % 360 - 180) * 3600,
                         "lat_arcsec": None if ba is None or bb is None else (bb - ba) * 3600})
        stars[star] = rows
    out["stars"] = stars
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("a", nargs="?")
    ap.add_argument("b", nargs="?")
    ap.add_argument("--step", type=float, default=2.3)
    ap.add_argument("--out")
    ap.add_argument("--dump", nargs=2, metavar=("DIR", "OUT"), help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.dump:
        dump(a.dump[0], a.dump[1], a.step)
        return
    res = compare(a.a, a.b, a.step)
    res["dirs"] = {"a": os.path.abspath(a.a), "b": os.path.abspath(a.b)}
    print("%-12s %12s %10s %10s %10s %11s  max at JD" % ("body", "max dlon(as)", "p99", "median", "dlat(as)", "dspeed"))
    for name, s in res["bodies"].items():
        print(f"{name:12s} {s['lon_arcsec']['max']:12.6f} {s['lon_arcsec']['p99']:10.6f} {s['lon_arcsec']['median']:10.6f} "
              f"{s['lat_arcsec']['max']:10.6f} {s['speed_deg_per_day']['max']:11.3e}  {s['lon_max_jd']}")
    for star, rows in res["stars"].items():
        print(f"star {star:18s}", "; ".join(f"{r['name_a']} -> {r['name_b']}: {r['lon_arcsec']}" for r in rows[1:2]))
    if a.out:
        with open(a.out, "w") as f:
            json.dump(res, f, indent=1)
        print("written", a.out)


if __name__ == "__main__":
    main()
