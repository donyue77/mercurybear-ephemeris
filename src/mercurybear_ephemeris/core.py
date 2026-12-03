"""Astronomical computations on top of the Swiss Ephemeris.

Everything here is pure astronomy: time scales, positions of planets and points,
house cusps, the horizon, fixed stars and the instants of astronomical events.
No astrological judgement lives in this package.

The search routines (sign ingresses, stations, exact angular separations,
syzygies) sample a function on a fixed step and refine sign changes by
bisection. Step sizes, guards and tolerances are parameters so that callers
get reproducible instants.
"""
from __future__ import annotations

import os
import threading
from functools import lru_cache

import swisseph as swe

from . import files

# ------------------------------------------------------------------ ephemeris files
_ENV_PATH = os.environ.get("SE_EPHE_PATH")
EPHE_PATH = _ENV_PATH or os.path.join(os.getcwd(), "ephe")
EPHE_PATH_FROM = "SE_EPHE_PATH" if _ENV_PATH else "default ./ephe"
_HAS_FILES = os.path.isdir(EPHE_PATH) and any(f.endswith(".se1") for f in os.listdir(EPHE_PATH))

#: flags used for every position unless a request asks otherwise (the configured default source)
FLAGS = (swe.FLG_SWIEPH if _HAS_FILES else swe.FLG_MOSEPH) | swe.FLG_SPEED
EPHEMERIS = "swiss" if _HAS_FILES else "moshier"

# The library keeps its state (data path, open files, caches) per thread. A path set in one thread is not seen by
# another: a worker thread that never called set_ephe_path searches $SE_EPHE_PATH or the library's compiled-in
# default and, finding no files, silently computes with the analytical ephemeris. Every thread therefore sets the
# path once before its first computation (thread_ready), and every position checks the flags the library returns.
_tls = threading.local()
_thread_lock = threading.Lock()
_thread_count = 0


def thread_ready() -> None:
    global _thread_count
    if getattr(_tls, "ready", False):
        return
    swe.set_ephe_path(EPHE_PATH)
    _tls.ready = True
    with _thread_lock:
        _thread_count += 1


def threads_initialised() -> int:
    return _thread_count


thread_ready()

#: verification of the data files against the trusted sets (files.py / ephemeris_files.json), taken at start-up
FILE_CHECK = files.inspect(EPHE_PATH)


def _file_ranges() -> dict:
    """Range, JPL DE number and creation line of the files the library actually opens (probe in this thread)."""
    out: dict = {}
    if not _HAS_FILES:
        return out
    for body in (swe.SUN, swe.MOON, swe.CHIRON):
        try:
            swe.calc_ut(2451545.0, body, swe.FLG_SWIEPH)
        except swe.Error:
            pass
    for ifno in range(3):
        path, start, end, denum = swe.get_current_file_data(ifno)
        if path and start:
            name = os.path.basename(path)
            out[name] = {"start_jd": start, "end_jd": end, "jpl_de": denum,
                         "header": files.header(os.path.join(EPHE_PATH, name))}
    return out


FILE_RANGES = _file_ranges()
_pl, _mo = FILE_RANGES.get("sepl_18.se1"), FILE_RANGES.get("semo_18.se1")
#: instants (JD UT) covered by both the planetary and the lunar file; None without them
RANGE: tuple[float, float] | None = ((max(_pl["start_jd"], _mo["start_jd"]), min(_pl["end_jd"], _mo["end_jd"]))
                                     if _pl and _mo else None)

# ------------------------------------------------------------------ ephemeris sources
SOURCE_BITS = swe.FLG_SWIEPH | swe.FLG_MOSEPH | swe.FLG_JPLEPH
#: sources a request may ask for with `ephemeris_source`
SOURCES = {"swiss_files": swe.FLG_SWIEPH, "moshier": swe.FLG_MOSEPH}
SOURCE_OF_BITS = {swe.FLG_SWIEPH: "swiss_files", swe.FLG_MOSEPH: "moshier", swe.FLG_JPLEPH: "jpl_file"}
CONFIGURED_SOURCE = "swiss_files" if _HAS_FILES else "moshier"
SOURCE_REPORT_VERSION = "ephemeris_source_v1"
LIMITATIONS = {
    "swiss_files": [
        "compressed JPL DE441 files sepl_18/semo_18/seas_18: planets and Moon 1800-01-01 to 2400-01-10, main asteroids to "
        "2400-12-21; outside this range a request for swiss_files fails",
        "upstream precision of the compressed files: up to 1.2 mas (Sun, planets) and 1.7 mas (Moon) from DE441",
        "true node and osculating apogee: small steps at the start of every 27.55-day segment of the lunar file "
        "(measured up to 0.52 arcsec for the true node, 1800-2400); the library speed is wrong within about 9 s of a step",
        "library 2.10.03: near file and segment boundaries a result can depend on what the same thread computed before "
        "(fixed upstream in 2.10.04); observed effect on the true node about 1e-4 arcsec",
    ],
    "moshier": [
        "analytical ephemeris (Moshier, adjusted to DE404): planets within about 1 arcsec, Moon a few arcsec of JPL",
        "true node differs from the file-based value by up to about 70 arcsec; main asteroids (chiron, ceres, pallas, "
        "juno, vesta) still take their orbits from seas_18.se1 (with the Earth from the analytical ephemeris) and fail "
        "without that file",
        "an explicit research option with its own source id: never a substitute for swiss_files results and never "
        "cached with them",
    ],
}


class SourceError(ValueError):
    """The requested ephemeris source cannot produce this result. code: source_unavailable | source_unverified |
    source_out_of_range | source_fallback; http: suggested status."""

    def __init__(self, code: str, detail: str, http: int):
        super().__init__(detail)
        self.code, self.detail, self.http = code, detail, http


class SourceContext:
    """Per-request record of the source asked for and the flags the library returned.

    requested None = a request without `ephemeris_source` (behaviour of version 0.1.0: the configured default,
    fallbacks recorded but not refused); otherwise the request is strict and any other source raises SourceError.
    """

    __slots__ = ("requested", "strict", "src_bits", "flags", "returned", "fallback", "explicit", "checked")

    def __init__(self, requested: str | None):
        if requested is not None and requested not in SOURCES:
            raise CalcError(f"unknown ephemeris_source '{requested}'; known: {sorted(SOURCES)}")
        self.requested = requested
        self.strict = requested is not None
        self.src_bits = SOURCES[requested or CONFIGURED_SOURCE]
        self.flags = self.src_bits | swe.FLG_SPEED
        self.returned: dict[int, int] = {}
        self.fallback: dict[str, list] = {}
        self.explicit: dict[str, str] = {}
        self.checked = 0

    def check_range(self, jd: float, what: str) -> None:
        if self.strict and self.src_bits == swe.FLG_SWIEPH and (RANGE is None or not RANGE[0] <= jd <= RANGE[1]):
            raise SourceError("source_out_of_range", f"{what} at JD {jd} is outside the range of the verified data "
                                                     f"files {list(RANGE) if RANGE else None}", 422)

    def note(self, ret: int, what: str, jd: float) -> None:
        self.checked += 1
        self.returned[ret] = self.returned.get(ret, 0) + 1
        got = ret & SOURCE_BITS
        if got != self.src_bits:
            if self.strict:
                raise SourceError("source_fallback", f"{what} at JD {jd}: the library returned "
                                                     f"{SOURCE_OF_BITS.get(got, got)} instead of {self.requested}", 503)
            f = self.fallback.setdefault(what, [0, jd, jd, SOURCE_OF_BITS.get(got, str(got))])
            f[0] += 1
            f[1], f[2] = min(f[1], jd), max(f[2], jd)

    def used(self) -> list[str]:
        return sorted({SOURCE_OF_BITS.get(r & SOURCE_BITS, str(r & SOURCE_BITS)) for r in self.returned}
                      | set(self.explicit.values()))

    def nominal(self) -> bool:
        """True when no value fell back to another source and the server runs on verified files (an explicit choice
        the request itself made, such as eclipse_before_moshier, is not an anomaly)."""
        return (not self.fallback and CONFIGURED_SOURCE == "swiss_files" and files_ok()[0]
                and self.src_bits == swe.FLG_SWIEPH)

    def report(self) -> dict:
        name = self.requested or CONFIGURED_SOURCE
        ok, problems = files_ok()
        ident = "mixed" if self.fallback else name
        if name == "swiss_files" and not ok and not self.fallback:
            ident = "swiss_files_unverified"
        out = {"version": SOURCE_REPORT_VERSION, "requested": self.requested or "default", "id": ident,
               "used": self.used(), "fallback": bool(self.fallback), "requested_flags": self.flags,
               "returned_flags": sorted(self.returned), "checked_values": self.checked, "library": swe.version}
        if name == "swiss_files":
            out.update(file_set=FILE_CHECK["file_set"], files_verified=ok,
                       supported_range_jd=list(RANGE) if RANGE else None,
                       evidence="returned flags and a verified file set" if ok else
                       "returned flags only: not conclusive without a verified file set (library 2.10.03 returns the "
                       "analytical Moon with the data-file flag when semo_18.se1 is missing)")
            if problems:
                out["file_problems"] = problems
        if self.fallback:
            out["fallback_detail"] = {k: {"count": v[0], "first_jd": v[1], "last_jd": v[2], "source": v[3]}
                                      for k, v in self.fallback.items()}
        if self.explicit:
            out["explicit"] = dict(self.explicit)
        out["limitations"] = sorted({x for s in out["used"] for x in LIMITATIONS.get(s, [])} | set(LIMITATIONS[name]))
        return out


def files_ok() -> tuple[bool, list[str]]:
    """(verified and unchanged since start-up, problems)."""
    problems = list(FILE_CHECK["problems"])
    changed = files.changed_since(FILE_CHECK["stat"], EPHE_PATH) if FILE_CHECK["directory_exists"] else []
    problems += [f"changed_since_start:{n}" for n in changed]
    return FILE_CHECK["verified"] and not changed, problems


def current() -> SourceContext | None:
    return getattr(_tls, "ctx", None)


class source_context:
    """`with source_context(requested) as ctx:` for the duration of one request in the current thread."""

    def __init__(self, requested: str | None):
        self.ctx = SourceContext(requested)

    def __enter__(self) -> SourceContext:
        thread_ready()
        c = self.ctx
        if c.strict and c.src_bits == swe.FLG_SWIEPH:
            err = None
            ok, problems = files_ok()
            if not _HAS_FILES:
                err = SourceError("source_unavailable", f"no ephemeris data files ({EPHE_PATH_FROM})", 503)
            elif not ok:
                err = SourceError("source_unverified", "ephemeris data files are not a verified trusted set: "
                                  + ", ".join(problems), 503)
            if err is not None:
                err.report = c.report()
                raise err
        self.prev = getattr(_tls, "ctx", None)
        _tls.ctx = c
        return c

    def __exit__(self, exc_type, exc, tb):
        _tls.ctx = self.prev
        if isinstance(exc, SourceError) and not hasattr(exc, "report"):
            exc.report = self.ctx.report()
        return False


def flags(extra: int = 0) -> int:
    """Flags of the current request's source (the configured default outside a request) plus `extra`."""
    c = current()
    return (c.flags if c is not None else FLAGS) | extra


PROBE_JD = 2451545.0


def probe() -> dict:
    """Compute in the calling thread (for a request: its worker thread) with the configured default flags and report
    what the library returned, i.e. what this thread can actually do, not only what was configured at start-up."""
    thread_ready()
    out = {"thread": threading.current_thread().name, "jd_ut": PROBE_JD, "requested_flags": FLAGS, "bodies": {}}
    for name in ("sun", "moon", "true_node", "chiron"):
        try:
            _, ret = swe.calc_ut(PROBE_JD, BODIES[name], FLAGS)
            out["bodies"][name] = {"returned_flags": ret, "source": SOURCE_OF_BITS.get(ret & SOURCE_BITS, str(ret))}
        except swe.Error as e:
            out["bodies"][name] = {"error": str(e)[:200]}
    return out


def health_state() -> dict:
    """{"ok", "ephemeris" ("swiss" | "moshier", what this thread actually computes with), "problems", "probe"}."""
    p = probe()
    got = [p["bodies"][n].get("source") for n in ("sun", "moon", "true_node")]
    actual = "swiss" if all(s == "swiss_files" for s in got) else "moshier"
    problems = []
    if not _HAS_FILES:
        problems.append("ephemeris_files_missing")
    else:
        ok, fp = files_ok()
        problems += [f"files:{x}" for x in fp]
        if actual != "swiss":
            problems.append("thread_fallback:" + ",".join(f"{n}={s}" for n, s in zip(("sun", "moon", "true_node"), got)))
        if "error" in p["bodies"]["chiron"]:
            problems.append("asteroids_unavailable")
    return {"ok": not problems, "ephemeris": actual, "problems": problems, "probe": p}


def _utc(jd: float) -> str:
    y, m, d, h = revjul(jd)
    mi = round(h * 60)
    return f"{y:04d}-{m:02d}-{d:02d}T{mi // 60:02d}:{mi % 60:02d}Z"


def ephemeris_report() -> dict:
    """Everything GET /v1/ephemeris reports: library, data files and their verification, the opened files' ranges,
    the calling thread's probe, the sources a request can ask for, and the fallback policy."""
    h = health_state()
    ok, problems = files_ok()
    m = files.manifest()
    fs = FILE_CHECK["file_set"]
    fs_info = None
    if fs:
        e = m["sets"][fs]
        fs_info = {k: e[k] for k in ("status", "upstream_tag", "upstream_commit", "library_release", "jpl_de", "retrieved")}
        fs_info["repository"] = m["upstream"]["repository"]
    files_out = {n: {k: v for k, v in f.items()} for n, f in FILE_CHECK["files"].items()}
    swiss_ok = _HAS_FILES and ok and h["ephemeris"] == "swiss"
    return {
        "version": SOURCE_REPORT_VERSION, "status": "ok" if h["ok"] else "degraded", "problems": h["problems"],
        "library": swe.version, "configured_source": CONFIGURED_SOURCE, "configured_flags": FLAGS,
        "data_path_from": EPHE_PATH_FROM,
        "file_set": fs, "file_set_info": fs_info, "files_verified": ok, "files": files_out,
        "unlisted_files": FILE_CHECK["unlisted"], "opened_files": FILE_RANGES,
        "supported_range_jd": list(RANGE) if RANGE else None,
        "supported_range_utc": [_utc(RANGE[0]), _utc(RANGE[1])] if RANGE else None,
        "this_thread": h["probe"], "threads_initialised": threads_initialised(),
        "sources": {
            "swiss_files": {"available": swiss_ok, "flags": swe.FLG_SWIEPH, "limitations": LIMITATIONS["swiss_files"]},
            "moshier": {"available": True, "explicit_only": True, "flags": swe.FLG_MOSEPH,
                        "limitations": LIMITATIONS["moshier"]},
        },
        "policy": {
            "request_parameter": "ephemeris_source: swiss_files | moshier (POST /v1/positions, /v1/chart, /v1/events, "
                                 "/v1/search, /v1/roots)",
            "strict": "a request with ephemeris_source gets values from exactly that source or an error: 422 "
                      "source_out_of_range, 503 source_unavailable | source_unverified | source_fallback; the response "
                      "carries an ephemeris_source report",
            "default": "a request without ephemeris_source behaves as in version 0.1.0 (configured default source); "
                       "when a value fell back to another source or the files are not verified, the response also "
                       "carries an ephemeris_source report with fallback details",
            "cache": "values computed with another source than the one asked for are never cached",
        },
    }

BODIES = {
    "sun": swe.SUN, "moon": swe.MOON, "mercury": swe.MERCURY, "venus": swe.VENUS, "mars": swe.MARS,
    "jupiter": swe.JUPITER, "saturn": swe.SATURN, "uranus": swe.URANUS, "neptune": swe.NEPTUNE, "pluto": swe.PLUTO,
    "true_node": swe.TRUE_NODE, "mean_node": swe.MEAN_NODE, "mean_lilith": swe.MEAN_APOG,
    "chiron": swe.CHIRON, "ceres": swe.CERES, "pallas": swe.PALLAS, "juno": swe.JUNO, "vesta": swe.VESTA,
}
HOUSE_SYSTEMS = set("PKORCAEWBMTUVXHGYNIiLQS")
MINUTE = 1 / 1440


class CalcError(ValueError):
    pass


def body_id(name: str) -> int:
    try:
        return BODIES[name]
    except KeyError:
        raise CalcError(f"unknown body '{name}'; known: {sorted(BODIES)}") from None


# ------------------------------------------------------------------ time
def julday(year: int, month: int, day: int, hour: float) -> float:
    return swe.julday(year, month, day, hour, swe.GREG_CAL)


def revjul(jd: float) -> tuple[int, int, int, float]:
    return swe.revjul(jd, swe.GREG_CAL)


def deltat(jd_ut: float) -> float:
    """Delta T in days."""
    return swe.deltat(jd_ut)


# ------------------------------------------------------------------ positions
def calc(jd_ut: float, name: str, flags: int | None = None) -> tuple[float, ...]:
    """(lon, lat, dist, speed_lon, speed_lat, speed_dist); equatorial when flags include FLG_EQUATORIAL.

    flags default to the current request's source (core.flags()). Inside a request the flags the library returns
    are recorded, and a strict request fails when they name another source."""
    thread_ready()
    c = current()
    if flags is None:
        flags = c.flags if c is not None else FLAGS
    ipl = body_id(name)
    if c is not None:
        c.check_range(jd_ut, name)
    xx, ret = swe.calc_ut(jd_ut, ipl, flags)
    if c is not None:
        c.note(ret, name, jd_ut)
    return tuple(xx)


class _Uncached(Exception):
    """Carries a value that must not enter the cache (computed with another source than the one asked for)."""

    def __init__(self, value):
        self.value = value


@lru_cache(maxsize=200_000)
def _lon_speed(jd_ut: float, name: str, flags: int) -> tuple[float, float, int]:
    thread_ready()
    xx, ret = swe.calc_ut(jd_ut, body_id(name), flags)
    v = (norm360(xx[0]), xx[3], ret)
    if ret & SOURCE_BITS != flags & SOURCE_BITS:
        raise _Uncached(v)
    return v


def lon_speed(jd_ut: float, name: str) -> tuple[float, float]:
    """Ecliptic longitude normalised to [0, 360) and longitude speed (deg/day).

    Cached per (instant, body, flags of the source asked for); a value the library computed with another source is
    returned (and recorded) but never cached."""
    c = current()
    if c is not None:
        c.check_range(jd_ut, name)
    try:
        lon, v, ret = _lon_speed(jd_ut, name, c.flags if c is not None else FLAGS)
    except _Uncached as e:
        lon, v, ret = e.value
    if c is not None:
        c.note(ret, name, jd_ut)
    return lon, v


def norm360(x: float) -> float:
    x = x % 360.0
    return x + 360.0 if x < 0 else x


def diff180(x: float) -> float:
    """Signed angle in (-180, 180]."""
    return (x + 180) % 360 - 180


def obliquity(jd_ut: float) -> dict:
    """True and mean obliquity, nutation (no data file involved)."""
    thread_ready()
    xx, _ = swe.calc_ut(jd_ut, swe.ECL_NUT)
    return {"true": xx[0], "mean": xx[1], "nutation_lon": xx[2], "nutation_obl": xx[3]}


def houses(jd_ut: float, lat: float, lon: float, system: str) -> dict:
    """House cusps (sidereal time and obliquity only; no data file involved)."""
    if system not in HOUSE_SYSTEMS:
        raise CalcError(f"unknown house system '{system}'")
    thread_ready()
    try:
        cusps, ascmc = swe.houses_ex(jd_ut, lat, lon, system.encode())
    except swe.Error as e:
        return {"error": str(e)}
    return {"cusps": list(cusps[:12]), "ascmc": list(ascmc)}


def altitude(jd_ut: float, lat: float, lon: float, ecl_lon: float, ecl_lat: float) -> float:
    """True altitude above the horizon of an ecliptic position (no refraction, sea level)."""
    return swe.azalt(jd_ut, swe.ECL2HOR, (lon, lat, 0), 0, 0, (ecl_lon, ecl_lat, 1))[1]


def fixed_star(name: str, jd_ut: float) -> dict:
    """Star position from the star file; the Earth's position for aberration comes from the request's source."""
    thread_ready()
    c = current()
    # requests without ephemeris_source keep the library's default flag of version 0.1.0
    fl = c.src_bits if (c is not None and c.strict) else swe.FLG_SWIEPH
    if c is not None:
        c.check_range(jd_ut, f"star:{name}")
    try:
        xx, full, ret = swe.fixstar2_ut(name, jd_ut, fl)
        mag = swe.fixstar2_mag(name)[0]
    except swe.Error as e:
        return {"error": str(e)}
    if c is not None:
        c.note(ret, f"star:{name}", jd_ut)
    return {"name": full, "lon": xx[0], "lat": xx[1], "dist": xx[2], "mag": mag}


# ------------------------------------------------------------------ searching
def bisect(f, a: float, b: float, tol: float = MINUTE / 4) -> float:
    fa = f(a)
    for _ in range(60):
        if b - a <= tol:
            break
        m = (a + b) / 2
        fm = f(m)
        if (fm > 0) == (fa > 0):
            a, fa = m, fm
        else:
            b = m
    return (a + b) / 2


def separation_fn(a: str, b: str | None = None, lon: float | None = None, offset: float = 0.0):
    """f(t) = diff180(lon_a(t) - X - offset) with X = lon_b(t), or a fixed longitude."""
    if b is not None:
        return lambda t: diff180(lon_speed(t, a)[0] - lon_speed(t, b)[0] - offset)
    if lon is None:
        raise CalcError("separation needs a second body or a fixed longitude")
    return lambda t: diff180(lon_speed(t, a)[0] - lon - offset)


def speed_fn(a: str):
    return lambda t: lon_speed(t, a)[1]


def scan(f, start: float, step: float, end: float | None = None, max_steps: int | None = None,
         guard: float | None = None, first: bool = False, tol: float = MINUTE / 4) -> list[float]:
    """Sample f from `start` and bisect every sign change.

    Bounded (end given): walk forward to `end`, clamping the last step.
    Unbounded (max_steps given): walk `max_steps` steps of `step` (may be negative) and stop at the first root.
    `guard` ignores sign changes where |f| is not below the guard on both sides (wrap-around at ±180).
    """
    ok = (lambda u, v: True) if guard is None else (lambda u, v: abs(u) < guard and abs(v) < guard)
    roots: list[float] = []
    t, fv = start, f(start)
    if end is not None:
        while t < end:
            t2 = min(t + step, end)
            f2 = f(t2)
            if (fv > 0) != (f2 > 0) and ok(fv, f2):
                roots.append(bisect(f, t, t2, tol))
                if first:
                    break
            t, fv = t2, f2
        return roots
    if max_steps is None:
        raise CalcError("scan needs either end or max_steps")
    for _ in range(max_steps):
        t2 = t + step
        f2 = f(t2)
        if (fv > 0) != (f2 > 0) and ok(fv, f2):
            lo, hi = sorted((t, t2))
            return [bisect(f, lo, hi, tol)]
        t, fv = t2, f2
    return roots


def sign_index(lon: float) -> int:
    return int(norm360(lon) // 30)


def ingresses(start: float, end: float, bodies: list[str]) -> list[dict]:
    """Instants when bodies change zodiac sign (30-degree segment of ecliptic longitude)."""
    out = []
    for p in bodies:
        step = 0.25 if p == "moon" else 1.0
        t, s = start, sign_index(lon_speed(start, p)[0])
        while t < end:
            t2 = min(t + step, end)
            s2 = sign_index(lon_speed(t2, p)[0])
            if s2 != s:
                boundary = (s2 * 30) if (s2 - s) % 12 == 1 else (s * 30)
                jd = bisect(lambda x: diff180(lon_speed(x, p)[0] - boundary), t, t2)
                L, v = lon_speed(jd, p)
                out.append({"jd": jd, "body": p, "from_sign": s, "to_sign": s2, "lon": L, "speed": v})
            t, s = t2, s2
    return out


def stations(start: float, end: float, bodies: list[str]) -> list[dict]:
    """Instants when the longitude speed of a body changes sign."""
    out = []
    for p in bodies:
        t, v = start, lon_speed(start, p)[1]
        while t < end:
            t2 = min(t + 1.0, end)
            v2 = lon_speed(t2, p)[1]
            if (v > 0) != (v2 > 0):
                jd = bisect(speed_fn(p), t, t2)
                out.append({"jd": jd, "body": p, "direction": "retrograde" if v > 0 else "direct", "lon": lon_speed(jd, p)[0]})
            t, v = t2, v2
    return out


ANGLES = (0, 60, 90, 120, 180)


def aspects_exact(start: float, end: float, bodies: list[str], angles=ANGLES) -> list[dict]:
    """Instants of exact angular separation (0/60/90/120/180) between pairs of bodies."""
    out = []
    for i, a in enumerate(bodies):
        for b in bodies[i + 1:]:
            step = 0.1 if "moon" in (a, b) else 0.5
            for ang in angles:
                for sgn in ((1,) if ang in (0, 180) else (1, -1)):
                    for jd in scan(separation_fn(a, b, offset=sgn * ang), start, step, end=end, guard=20):
                        La, va = lon_speed(jd, a)
                        Lb, vb = lon_speed(jd, b)
                        out.append({"jd": jd, "a": a, "b": b, "angle": ang, "direction": sgn,
                                    "a_lon": La, "a_speed": va, "b_lon": Lb, "b_speed": vb})
    return out


def lunations(start: float, end: float) -> list[dict]:
    """New and full moons (exact Sun-Moon conjunction and opposition)."""
    return [{"jd": e["jd"], "kind": "new_moon" if e["angle"] == 0 else "full_moon", "moon_lon": e["b_lon"], "sun_lon": e["a_lon"]}
            for e in aspects_exact(start, end, ["sun", "moon"], (0, 180))]


ECL_TYPES = [(swe.ECL_TOTAL, "total"), (swe.ECL_ANNULAR, "annular"), (swe.ECL_PARTIAL, "partial"), (swe.ECL_PENUMBRAL, "penumbral")]


def eclipse_type(flag: int) -> str:
    if hasattr(swe, "ECL_ANNULAR_TOTAL") and flag & swe.ECL_ANNULAR_TOTAL == swe.ECL_ANNULAR_TOTAL:
        return "hybrid"
    for bit, k in ECL_TYPES:
        if flag & bit:
            return k
    return "unknown"


def _eclipse(kind: str, jd: float, flag: int) -> dict:
    sun, moon = lon_speed(jd, "sun")[0], lon_speed(jd, "moon")[0]
    nn = norm360(calc(jd, "true_node")[0])
    near = "north" if abs(diff180(sun - nn)) <= 90 else "south"
    return {"jd": jd, "kind": kind, "type": eclipse_type(flag), "flags": flag, "sun_lon": sun, "moon_lon": moon, "node": near}


def _search_flags(*jds: float) -> int:
    """Flags for the library's own eclipse and crossing searches. They do not report which source they used, so a
    strict request checks the instants against the verified range instead (and _eclipse checks the positions)."""
    thread_ready()
    c = current()
    if c is not None:
        for jd in jds:
            c.check_range(jd, "search")
    return flags()


def eclipses(start: float, end: float, kinds=("solar", "lunar")) -> list[dict]:
    """Solar and lunar eclipses with maximum in [start, end]."""
    out = []
    fl = _search_flags(start, end)
    if "solar" in kinds:
        t = start
        while True:
            flag, tret = swe.sol_eclipse_when_glob(t, fl, 0, False)[:2]
            if tret[0] > end or tret[0] <= 0:
                break
            out.append(_eclipse("solar_eclipse", tret[0], flag))
            t = tret[0] + 20
    if "lunar" in kinds:
        t = start
        while True:
            flag, tret = swe.lun_eclipse_when(t, fl, 0, False)[:2]
            if tret[0] > end or tret[0] <= 0:
                break
            out.append(_eclipse("lunar_eclipse", tret[0], flag))
            t = tret[0] + 20
    return out


def eclipse_before(jd: float, kind: str, moshier: bool = False) -> dict | None:
    """The last solar or lunar eclipse before jd. `moshier` = search with the analytical ephemeris (an explicit
    option of version 0.1.0); the positions in the result still come from the request's source."""
    if moshier:
        thread_ready()
        fl = swe.FLG_MOSEPH
        c = current()
        if c is not None:
            c.explicit[f"eclipse_before.{kind}.search"] = "moshier"
    else:
        fl = _search_flags(jd)
    try:
        if kind == "solar":
            flag, tret = swe.sol_eclipse_when_glob(jd, fl, 0, True)[:2]
            return _eclipse("solar_eclipse", tret[0], flag)
        flag, tret = swe.lun_eclipse_when(jd, fl, 0, True)[:2]
        return _eclipse("lunar_eclipse", tret[0], flag)
    except swe.Error:
        return None


def sun_crossing(lon: float, start: float) -> float:
    """First instant after `start` when the Sun reaches the given ecliptic longitude."""
    t = swe.solcross_ut(lon, start, _search_flags(start))
    c = current()
    if c is not None:
        c.check_range(t, "sun")
        calc(t, "sun")                   # records the source of the Sun's position at the crossing
    return t


def syzygy_before(jd: float) -> dict:
    """The last new or full moon before jd (whichever came last)."""
    def elong(t):
        return (lon_speed(t, "moon")[0] - lon_speed(t, "sun")[0]) % 360

    e0 = elong(jd)
    target = 0.0 if e0 < 180 else 180.0
    back = ((e0 - target) % 360) / 12.19
    lo, hi = jd - back - 1.5, jd
    f = lambda t: ((elong(t) - target + 180) % 360) - 180
    for _ in range(60):
        mid = (lo + hi) / 2
        if f(mid) < 0:
            lo = mid
        else:
            hi = mid
    t = (lo + hi) / 2
    return {"jd": t, "kind": "new_moon" if target == 0 else "full_moon", "moon_lon": lon_speed(t, "moon")[0]}
