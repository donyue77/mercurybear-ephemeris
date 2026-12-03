"""Experimental numerics (opt-in): derivative estimates for /v1/positions and bracketed root finding (/v1/roots).

Nothing here changes the behaviour of the existing endpoints: callers must ask for it
(`derivatives: 2` on /v1/positions, or POST /v1/roots). Everything is plain numerics on
top of core.calc(); there are no rules about what a root or a station means.

Derivative estimates
    speed            the longitude speed returned by the ephemeris library (positions[..][3])
    speed_difference (x(t+h) - x(t-h)) / 2h of the longitude: an ESTIMATE
    acceleration     (v(t+h) - v(t-h)) / 2h of the library speed: an ESTIMATE
    quality          "ok" when two consistency checks pass, "inconsistent" otherwise:
                       |speed - speed_difference|          <= 1e-5 + 2e-5 * |speed|         (deg/day)
                       |acceleration - second difference|  <= 5e-3 + 1e-2 * |acceleration|  (deg/day^2)
                     For an inconsistent point the response also carries one-sided speed
                     estimates (second order, two step sizes per side) and, when exactly one
                     side is self-consistent, that side's value as `speed_alternative`.
                     The checks are heuristics, not proofs; values are never replaced.

Root finding (bracketed)
    The caller gives a bracket [t0, t1] in which it has established a sign change. The server
    only solves inside the bracket; it never searches outside and never claims uniqueness.
    kinds: longitude       F = U_a(t) - lon - angle          (mod 360, unwrapped continuously)
           separation      F = U_a(t) - U_b(t) - angle       (mod 360, unwrapped continuously)
           speed           F = speed_a(t)
           relative_speed  F = speed_a(t) - speed_b(t)
    Unwrapping samples the bracket every UNWRAP_STEP days; consecutive samples differ by less
    than 180 degrees for every supported body, so U is continuous. After unwrapping exactly one
    multiple of 360 must lie between F(t0) and F(t1), otherwise the job fails with
    "invalid_bracket".
"""
from __future__ import annotations

import math
import time

import swisseph as swe

from . import core

POS_DERIV_VERSION = "positions_derivatives_v1"
ROOTS_VERSION = "roots_v1"
DEFAULT_STEP = 0.01                    # days
STEP_RANGE = (1e-4, 0.5)
MAX_DERIV_POINTS = 100_000             # instants x bodies with derivatives=2
ONE_SIDED = (5e-4, 1e-3)               # days, the two step sizes of the one-sided estimates
MAX_JOBS = 2000
MAX_BRACKET_DAYS = 3660.0
MAX_ITER = 200
DEFAULT_DEADLINE_MS = 10_000
MAX_DEADLINE_MS = 60_000
TOL_RANGE = (1e-9, 1.0)                # days
UNWRAP_STEP = 2.0                      # days; max relative motion of supported bodies is far below 90 deg per 2 days
DIFF_STEP = 1 / 1440                   # days; step of the central-difference speed option of /v1/roots


def wrap180(x: float) -> float:
    return (x + 180.0) % 360.0 - 180.0


def speed_tolerance(v: float) -> float:
    return 1e-5 + 2e-5 * abs(v)


def accel_tolerance(a: float) -> float:
    return 5e-3 + 1e-2 * abs(a)


# ------------------------------------------------------------------ derivatives
def _one_sided(t: float, name: str, flags: int, side: int, h: float) -> float:
    """Second-order one-sided difference of the first coordinate: side=-1 uses t, t-h, t-2h; side=+1 uses t, t+h, t+2h."""
    x0 = core.calc(t, name, flags)[0]
    x1 = x0 + wrap180(core.calc(t + side * h, name, flags)[0] - x0)
    x2 = x0 + wrap180(core.calc(t + 2 * side * h, name, flags)[0] - x0)
    return side * (-3 * x0 + 4 * x1 - x2) / (2 * h)


def derivatives(jds: list[float], name: str, flags: int, h: float) -> dict:
    """[speed, speed_difference, acceleration, quality] per instant, plus details for inconsistent points."""
    points, checks = [], {}
    for i, t in enumerate(jds):
        xm, x0, xp = core.calc(t - h, name, flags), core.calc(t, name, flags), core.calc(t + h, name, flags)
        v = x0[3]
        vd = wrap180(xp[0] - xm[0]) / (2 * h)
        a = (xp[3] - xm[3]) / (2 * h)
        a2 = (wrap180(xp[0] - x0[0]) - wrap180(x0[0] - xm[0])) / (h * h)
        fail = []
        if abs(v - vd) > speed_tolerance(v):
            fail.append("speed")
        if abs(a - a2) > accel_tolerance(a):
            fail.append("acceleration")
        points.append([v, vd, a, "inconsistent" if fail else "ok"])
        if fail:
            sides = {}
            for side, key in ((-1, "left"), (1, "right")):
                e1, e2 = (_one_sided(t, name, flags, side, s) for s in ONE_SIDED)
                sides[key] = {"speed": e1, "speed_double_step": e2, "self_consistent": abs(e1 - e2) <= speed_tolerance(e1)}
            good = [k for k in ("left", "right") if sides[k]["self_consistent"]]
            alt, src = None, None
            if len(good) == 1:
                alt, src = sides[good[0]]["speed"], f"one_sided_difference_{good[0]}"
            elif len(good) == 2 and abs(sides["left"]["speed"] - sides["right"]["speed"]) <= speed_tolerance(v):
                alt, src = (sides["left"]["speed"] + sides["right"]["speed"]) / 2, "one_sided_difference_mean"
            checks[str(i)] = {"failed": fail, "speed_minus_difference": v - vd, "speed_tolerance": speed_tolerance(v),
                              "acceleration_minus_second_difference": a - a2, "acceleration_tolerance": accel_tolerance(a),
                              "one_sided": sides, "one_sided_steps_days": list(ONE_SIDED),
                              "speed_alternative": alt, "speed_alternative_source": src,
                              "speed_alternative_is_estimate": True}
    return {"step_days": h, "points": points, "checks": checks}


DERIVATIVE_METHODS = {
    "fields": ["speed", "speed_difference", "acceleration", "quality"],
    "speed": {"source": "library", "estimate": False,
              "description": "first-coordinate speed returned by the ephemeris library (identical to positions[body][i][3])"},
    "speed_difference": {"source": "central_difference", "estimate": True, "formula": "(x(t+h) - x(t-h)) / (2h), angle unwrapped"},
    "acceleration": {"source": "central_difference", "estimate": True, "formula": "(v(t+h) - v(t-h)) / (2h) of the library speed",
                     "unit": "deg/day^2"},
    "quality": {"ok": "both consistency checks passed",
                "inconsistent": "a consistency check failed; see checks[index] (values are not replaced)",
                "speed_check": "|speed - speed_difference| <= 1e-5 + 2e-5*|speed| deg/day",
                "acceleration_check": "|acceleration - (x(t+h) - 2x(t) + x(t-h))/h^2| <= 5e-3 + 1e-2*|acceleration| deg/day^2",
                "note": "heuristic checks; a passing check is not a proof of correctness"},
}


# ------------------------------------------------------------------ roots
class Deadline(Exception):
    pass


def _utc(jd: float) -> str:
    y, m, d, h = core.revjul(jd)
    ms = round(h * 3_600_000)
    if ms >= 86_400_000:            # rounding reached the next day
        y, m, d, _ = core.revjul(jd + 0.5 / 86400)
        ms = 0
    s, ms = divmod(ms, 1000)
    return f"{y:04d}-{m:02d}-{d:02d}T{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}.{ms:03d}Z"


class _Fn:
    """Function of time for one job, with evaluation counting and the deadline check."""

    def __init__(self, job, flags: int, deadline: float):
        self.job, self.flags, self.deadline, self.evals = job, flags, deadline, 0
        self.angular = job.kind in ("longitude", "separation")
        self.names = [job.a] + ([job.b] if job.kind in ("separation", "relative_speed") else [])
        for n in self.names:
            core.body_id(n)
        self.samples_t: list[float] = []
        self.samples_x: list[float] = []
        self.samples_u: list[float] = []

    def _raw(self, t: float) -> tuple[float, float]:
        """(angle or speed value, derivative or None)."""
        if time.monotonic() > self.deadline:
            raise Deadline()
        self.evals += 1
        j = self.job
        xa = core.calc(t, j.a, self.flags)
        if self.angular:
            if j.kind == "longitude":
                return xa[0] - j.lon - j.angle, xa[3]
            xb = core.calc(t, j.b, self.flags)
            return xa[0] - xb[0] - j.angle, xa[3] - xb[3]
        va = self._speed(t, j.a, xa)
        if j.kind == "relative_speed":
            return va - self._speed(t, j.b, core.calc(t, j.b, self.flags)), None
        return va, None

    def _speed(self, t: float, name: str, x0) -> float:
        if self.job.speed_source == "library":
            return x0[3]
        h = DIFF_STEP
        return wrap180(core.calc(t + h, name, self.flags)[0] - core.calc(t - h, name, self.flags)[0]) / (2 * h)

    def unwrap_setup(self, t0: float, t1: float):
        n = max(1, math.ceil((t1 - t0) / UNWRAP_STEP))
        hh = (t1 - t0) / n
        ts = [t0 + i * hh for i in range(n)] + [t1]
        u = None
        for t in ts:
            x, _ = self._raw(t)
            u = wrap180(x) if u is None else u + wrap180(x - self.samples_x[-1])
            self.samples_t.append(t)
            self.samples_x.append(x)
            self.samples_u.append(u)

    def __call__(self, t: float) -> tuple[float, float | None]:
        x, d = self._raw(t)
        if not self.angular:
            return x, d
        i = max(0, min(len(self.samples_t) - 1, _bisect_right(self.samples_t, t) - 1))
        return self.samples_u[i] + wrap180(x - self.samples_x[i]), d


def _bisect_right(a: list[float], x: float) -> int:
    lo, hi = 0, len(a)
    while lo < hi:
        m = (lo + hi) // 2
        if x < a[m]:
            hi = m
        else:
            lo = m + 1
    return lo


def _solve(F, a: float, b: float, fa: float, fb: float, tol: float, max_iter: int):
    """Bracketed hybrid: guarded Newton (when a derivative is available) with deliberate overshoot to close the
    bracket, else Illinois false position, with bisection whenever the bracket fails to halve. Returns
    (t, lo, hi, iterations, converged)."""
    it = 0
    side = 0
    x = a - fa * (b - a) / (fb - fa)
    if not (a < x < b):
        x = (a + b) / 2
    width_before = b - a
    since_halved = 0
    while it < max_iter:
        it += 1
        fx, dx = F(x)
        if fx == 0:
            return x, x, x, it, True
        if (fx > 0) == (fa > 0):
            a, fa = x, fx
            if side == -1:
                fb /= 2
            side = -1
        else:
            b, fb = x, fx
            if side == 1:
                fa /= 2
            side = 1
        if b - a <= tol:
            return None, a, b, it, True
        since_halved += 1
        if b - a <= width_before / 2:
            width_before, since_halved = b - a, 0
        xn = None
        if dx:                                             # Newton, overshooting by tol/2 once the step is small
            step = -fx / dx
            if abs(step) < tol / 2:
                step += math.copysign(tol / 2, step)
            xn = x + step
            if not (a < xn < b):
                xn = None
        if xn is None:
            xn = a - fa * (b - a) / (fb - fa) if fb != fa else (a + b) / 2
            if not (a < xn < b):
                xn = (a + b) / 2
        if since_halved >= 3:                             # guarantee progress
            xn = (a + b) / 2
            since_halved = 0
            width_before = b - a
        x = xn
    return None, a, b, it, False


def solve_job(job, flags: int, deadline: float) -> dict:
    out = {"id": job.id, "kind": job.kind, "jd_ut": None, "utc": None, "bracket": None, "residual": None,
           "residual_unit": "deg" if job.kind in ("longitude", "separation") else "deg/day", "tolerance_days": job.tol,
           "iterations": 0, "evaluations": 0, "converged": False, "direction": None, "target": None, "quality": None, "error": None}
    try:
        if job.kind in ("separation", "relative_speed") and not job.b:
            raise core.CalcError(f"kind '{job.kind}' needs a second body 'b'")
        if job.kind == "longitude" and job.lon is None:
            raise core.CalcError("kind 'longitude' needs 'lon'")
        t0, t1 = job.t0, job.t1
        if not (t1 > t0):
            out.update(error="invalid_bracket", detail="t1 must be greater than t0")
            return out
        if t1 - t0 > MAX_BRACKET_DAYS:
            out.update(error="invalid_bracket", detail=f"bracket longer than {MAX_BRACKET_DAYS} days")
            return out
        F = _Fn(job, flags, deadline)
        if F.angular:
            F.unwrap_setup(t0, t1)
            u0, u1 = F.samples_u[0], F.samples_u[-1]
            ks = [k for k in range(math.ceil(min(u0, u1) / 360.0), math.floor(max(u0, u1) / 360.0) + 1)]
            if len(ks) != 1:
                out.update(error="invalid_bracket", evaluations=F.evals,
                           detail=("no sign change after unwrapping" if not ks else
                                   f"bracket spans {len(ks)} cycles after unwrapping; split it"),
                           endpoint_values=[u0, u1])
                return out
            c = 360.0 * ks[0]
            G = lambda t: (lambda r: (r[0] - c, r[1]))(F(t))
            g0, g1 = u0 - c, u1 - c
            out["target"] = c
        else:
            G = F
            g0, g1 = F(t0)[0], F(t1)[0]
        if g0 == 0 or g1 == 0:
            t = t0 if g0 == 0 else t1
            out.update(jd_ut=t, utc=_utc(t), bracket=[t, t], residual=0.0, converged=True, quality="ok",
                       direction=0, evaluations=F.evals)
            return out
        if (g0 > 0) == (g1 > 0):
            out.update(error="invalid_bracket", detail="no sign change at the bracket ends", endpoint_values=[g0, g1],
                       evaluations=F.evals)
            return out
        t, lo, hi, it, conv = _solve(G, t0, t1, g0, g1, job.tol, job.max_iter)
        if t is None:
            flo, _ = G(lo)
            fhi, _ = G(hi)
            t = lo - flo * (hi - lo) / (fhi - flo) if fhi != flo else (lo + hi) / 2
        fr, dr = G(t)
        quality = "ok" if conv else "not_converged"
        if conv and F.angular and dr is not None:
            expect = abs(dr) * max(hi - lo, job.tol) + 1e-9
            if abs(fr) > 10 * expect:
                quality = "discontinuity_suspected"
        out.update(jd_ut=t, utc=_utc(t), bracket=[lo, hi], residual=abs(fr), iterations=it, evaluations=F.evals,
                   converged=conv, direction=1 if g1 > g0 else -1, quality=quality,
                   error=None if conv else "not_converged")
    except Deadline:
        out.update(error="deadline_exceeded")
    except (core.CalcError, swe.Error) as e:
        out.update(error="calc_error", detail=str(e))
    return out


def capabilities(version: str) -> dict:
    return {
        "service_version": version,
        "experimental": True,
        "compatibility": "requests that do not use the features below get the same responses as before; only when a "
                         "value fell back to another ephemeris source, or the data files are not a verified set, is an "
                         "ephemeris_source report added (no existing field changes)",
        "features": {
            POS_DERIV_VERSION: {"endpoint": "POST /v1/positions", "parameter": "derivatives: 2",
                                "default_step_days": DEFAULT_STEP, "step_range_days": list(STEP_RANGE),
                                "max_instants_times_bodies": MAX_DERIV_POINTS, "fields": DERIVATIVE_METHODS["fields"]},
            ROOTS_VERSION: {"endpoint": "POST /v1/roots", "kinds": ["longitude", "separation", "speed", "relative_speed"],
                            "max_jobs": MAX_JOBS, "max_bracket_days": MAX_BRACKET_DAYS, "max_iterations": MAX_ITER,
                            "default_deadline_ms": DEFAULT_DEADLINE_MS, "max_deadline_ms": MAX_DEADLINE_MS,
                            "tolerance_range_days": list(TOL_RANGE), "unwrap_sample_days": UNWRAP_STEP,
                            "speed_sources": ["library", "central_difference"], "central_difference_step_days": DIFF_STEP},
            core.SOURCE_REPORT_VERSION: {
                "endpoints": ["POST /v1/positions", "POST /v1/chart", "POST /v1/events", "POST /v1/search",
                              "POST /v1/roots", "POST /v1/lunar_segments"],
                "parameter": "ephemeris_source", "values": sorted(core.SOURCES), "report": "response field ephemeris_source",
                "errors": {"source_out_of_range": 422, "source_unavailable": 503, "source_unverified": 503,
                           "source_fallback": 503},
                "detail": "GET /v1/ephemeris"},
            "lunar_segments_v1": {"endpoint": "POST /v1/lunar_segments",
                                  "purpose": "segment boundaries of the lunar data file and the true-node steps they cause",
                                  "max_span_days": 3660.0, "requires": "ephemeris_source swiss_files (implied)"},
        },
    }
