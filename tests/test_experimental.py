"""Experimental, opt-in features: derivatives=2 on /v1/positions, GET /v1/capabilities, POST /v1/roots."""
import time

import pytest
from fastapi.testclient import TestClient

from mercurybear_ephemeris import core, experimental
from mercurybear_ephemeris.app import app

c = TestClient(app)
needs_files = pytest.mark.skipif(core.EPHEMERIS != "swiss", reason="values use the Swiss Ephemeris data files")
J2026 = core.julday(2026, 1, 1, 0.0)


def wrap(x):
    return (x + 180.0) % 360.0 - 180.0


def first_sign_change(f, t0, t1, step, guard=None):
    """First grid interval with a sign change; `guard` skips the +-180 wrap-around of an angle."""
    t, v = t0, f(t0)
    while t < t1:
        t2 = min(t + step, t1)
        v2 = f(t2)
        if (v > 0) != (v2 > 0) and (guard is None or (abs(v) < guard and abs(v2) < guard)):
            return t, t2
        t, v = t2, v2
    raise AssertionError("no sign change in test range")


def solve(*jobs, **kw):
    r = c.post("/v1/roots", json={"jobs": list(jobs), **kw})
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ compatibility
def test_health_fields_unchanged():
    """Healthy: exactly the fields of 0.1.0. Degraded (e.g. no data files): the same fields plus `problems`."""
    r = c.get("/v1/health").json()
    assert set(r) - {"problems"} == {"status", "version", "swisseph", "ephemeris"}
    assert ("problems" in r) == (r["status"] != "ok")


def test_positions_default_response_unchanged():
    """With verified data files the 0.1.0 response is unchanged; otherwise only an ephemeris_source report is added."""
    req = {"jd_ut": [2451545.0, 2451546.25], "bodies": ["sun", "moon", "true_node"]}
    old = {"ephemeris": core.EPHEMERIS, "errors": {},
           "positions": {n: [list(core.calc(t, n)) for t in req["jd_ut"]] for n in req["bodies"]}}
    r = c.post("/v1/positions", json=req)
    j = r.json()
    if core.FILE_CHECK["verified"]:
        assert j == old and list(j) == ["ephemeris", "positions", "errors"]
    else:
        assert list(j) == ["ephemeris", "positions", "errors", "ephemeris_source"] and {k: j[k] for k in old} == old
    assert c.post("/v1/positions", json=req | {"derivatives": 1}).content == r.content


def test_capabilities():
    f = c.get("/v1/capabilities").json()["features"]
    assert {"positions_derivatives_v1", "roots_v1"} <= set(f)
    assert f["roots_v1"]["max_jobs"] == experimental.MAX_JOBS


# ------------------------------------------------------------------ derivatives
@needs_files
def test_derivatives_values_and_labels():
    t = 2451545.0
    r = c.post("/v1/positions", json={"jd_ut": [t], "bodies": ["moon"], "derivatives": 2}).json()
    d = r["derivatives"]
    assert d["methods"]["speed"]["source"] == "library" and d["methods"]["acceleration"]["estimate"] is True
    assert d["methods"]["speed_difference"]["estimate"] is True
    v, vd, a, q = d["bodies"]["moon"]["points"][0]
    h = d["bodies"]["moon"]["step_days"]
    assert v == r["positions"]["moon"][0][3] and q == "ok"
    assert abs(a - (core.calc(t + h, "moon")[3] - core.calc(t - h, "moon")[3]) / (2 * h)) < 1e-12
    assert abs(vd - v) < 1e-3


@needs_files
def test_derivatives_flag_true_node_library_speed():
    """At this instant the library's node speed straddles a lunar data-segment boundary (see scripts/true_node_probe.py)."""
    r = c.post("/v1/positions", json={"jd_ut": [2417201.7, 2417202.7], "bodies": ["true_node"], "derivatives": 2}).json()
    b = r["derivatives"]["bodies"]["true_node"]
    assert b["points"][0][3] == "inconsistent" and b["points"][1][3] == "ok"
    chk = b["checks"]["0"]
    assert "speed" in chk["failed"] and chk["speed_alternative_is_estimate"]
    assert abs(chk["speed_alternative"] - (-0.0931)) < 5e-4          # library reports +0.1245
    # values are never replaced (the library's first node evaluation in a fresh worker thread can differ by ~1e-8)
    assert abs(r["positions"]["true_node"][0][3] - b["points"][0][0]) < 1e-6


def test_derivative_limits():
    assert c.post("/v1/positions", json={"jd_ut": [2451545.0], "bodies": ["sun"], "derivatives": 3}).status_code == 422
    assert c.post("/v1/positions", json={"jd_ut": [2451545.0], "bodies": ["sun"], "derivatives": 2,
                                         "derivative_step": 2.0}).status_code == 422
    n = experimental.MAX_DERIV_POINTS // 2 + 1
    big = {"jd_ut": [2451545.0 + i * 1e-3 for i in range(n)], "bodies": ["sun", "moon"], "derivatives": 2}
    assert c.post("/v1/positions", json=big).status_code == 422


# ------------------------------------------------------------------ roots
@needs_files
def test_longitude_root_across_0_360():
    t0, t1 = J2026 + 78, J2026 + 80                     # the Sun passes 0 deg on 2026-03-20
    r = solve({"id": "eq", "kind": "longitude", "a": "sun", "lon": 0.0, "t0": t0, "t1": t1})["results"][0]
    assert r["converged"] and r["quality"] == "ok" and r["error"] is None and r["id"] == "eq"
    assert abs(wrap(core.calc(r["jd_ut"], "sun")[0])) < 1e-6
    assert abs(r["jd_ut"] - core.sun_crossing(0.0, t0)) * 86400 < 0.05
    assert r["bracket"][1] - r["bracket"][0] <= 1e-7 and r["utc"].startswith("2026-03-20T14:4")
    # same instant through lon + angle and through a target expressed beyond 360
    r2 = solve({"kind": "longitude", "a": "sun", "lon": 350.0, "angle": 10.0, "t0": t0, "t1": t1},
               {"kind": "longitude", "a": "sun", "lon": 720.0, "t0": t0, "t1": t1})["results"]
    assert all(abs(x["jd_ut"] - r["jd_ut"]) * 86400 < 0.01 for x in r2)


@needs_files
def test_separation_wrap_and_both_directions():
    f = lambda t: wrap(core.calc(t, "moon")[0] - core.calc(t, "sun")[0] - 90)
    lo, hi = first_sign_change(f, J2026, J2026 + 40, 0.5, guard=90)
    a = solve({"kind": "separation", "a": "moon", "b": "sun", "angle": 90, "t0": lo, "t1": hi},
              {"kind": "separation", "a": "moon", "b": "sun", "angle": -270, "t0": lo, "t1": hi},
              {"kind": "separation", "a": "sun", "b": "moon", "angle": -90, "t0": lo, "t1": hi})["results"]
    assert all(x["converged"] for x in a)
    assert max(x["jd_ut"] for x in a) - min(x["jd_ut"] for x in a) < 2e-7
    assert a[0]["direction"] == 1 and a[2]["direction"] == -1
    # conjunction where lon_moon - lon_sun wraps through 0/360
    g = lambda t: wrap(core.calc(t, "moon")[0] - core.calc(t, "sun")[0])
    lo, hi = first_sign_change(g, J2026, J2026 + 40, 0.5, guard=90)
    r = solve({"kind": "separation", "a": "moon", "b": "sun", "t0": lo - 3, "t1": hi + 3})["results"][0]
    assert r["converged"] and abs(g(r["jd_ut"])) < 1e-6


@needs_files
def test_station_and_relative_speed_roots():
    lo, hi = first_sign_change(lambda t: core.calc(t, "mercury")[3], J2026, J2026 + 200, 1.0)
    r = solve({"kind": "speed", "a": "mercury", "t0": lo, "t1": hi},
              {"kind": "speed", "a": "mercury", "t0": lo, "t1": hi, "speed_source": "central_difference"})["results"]
    assert all(x["converged"] for x in r) and abs(core.calc(r[0]["jd_ut"], "mercury")[3]) < 1e-8
    assert abs(r[0]["jd_ut"] - r[1]["jd_ut"]) * 86400 < 120          # the two speed definitions differ slightly
    rel = lambda t: core.calc(t, "mars")[3] - core.calc(t, "venus")[3]
    lo, hi = first_sign_change(rel, J2026, J2026 + 800, 1.0)
    x = solve({"kind": "relative_speed", "a": "mars", "b": "venus", "t0": lo, "t1": hi})["results"][0]
    assert x["converged"] and lo <= x["jd_ut"] <= hi and abs(rel(x["jd_ut"])) < 1e-7


@needs_files
def test_invalid_brackets():
    res = solve({"id": 1, "kind": "longitude", "a": "sun", "lon": 0.0, "t0": J2026, "t1": J2026 + 10},      # no crossing
                {"id": 2, "kind": "longitude", "a": "moon", "lon": 0.0, "t0": J2026, "t1": J2026 + 60},     # two cycles
                {"id": 3, "kind": "speed", "a": "sun", "t0": J2026, "t1": J2026 + 1},
                {"id": 4, "kind": "longitude", "a": "sun", "lon": 0.0, "t0": J2026 + 1, "t1": J2026},
                {"id": 5, "kind": "longitude", "a": "sun", "lon": 0.0, "t0": J2026, "t1": J2026 + 4000},
                {"id": 6, "kind": "separation", "a": "sun", "t0": J2026, "t1": J2026 + 1},                  # no b
                {"id": 7, "kind": "longitude", "a": "vulcan", "lon": 0.0, "t0": J2026, "t1": J2026 + 1},
                {"id": 8, "kind": "longitude", "a": "sun", "lon": 0.0, "t0": J2026 + 78, "t1": J2026 + 80})["results"]
    assert [r["error"] for r in res] == ["invalid_bracket"] * 5 + ["calc_error"] * 2 + [None]
    assert "cycles" in res[1]["detail"] and res[7]["converged"]          # failures are isolated per job


@needs_files
def test_non_convergence_is_reported():
    r = solve({"kind": "speed", "a": "mercury", "t0": J2026 + 60, "t1": J2026 + 120, "tol": 1e-9, "max_iter": 2})
    x = r["results"][0]
    if x["error"] == "invalid_bracket":
        pytest.skip("bracket assumption changed")
    assert x["converged"] is False and x["error"] == "not_converged" and x["quality"] == "not_converged"
    assert x["bracket"][0] <= x["jd_ut"] <= x["bracket"][1] and x["iterations"] == 2


def test_root_limits():
    job = {"kind": "longitude", "a": "sun", "lon": 0.0, "t0": J2026, "t1": J2026 + 1}
    assert c.post("/v1/roots", json={"jobs": [job] * (experimental.MAX_JOBS + 1)}).status_code == 422
    assert c.post("/v1/roots", json={"jobs": [job], "deadline_ms": experimental.MAX_DEADLINE_MS + 1}).status_code == 422
    assert c.post("/v1/roots", json={"jobs": [job | {"tol": 1e-12}]}).status_code == 422
    assert c.post("/v1/roots", json={"jobs": [job | {"max_iter": 10_000}]}).status_code == 422
    assert c.post("/v1/roots", json={"jobs": [job | {"kind": "station"}]}).status_code == 422


def test_deadline_returns_partial_results():
    jobs = [{"id": i, "kind": "separation", "a": "moon", "b": "sun", "t0": J2026, "t1": J2026 + 3000} for i in range(400)]
    t = time.monotonic()
    r = solve(*jobs, deadline_ms=50)
    assert time.monotonic() - t < 5
    assert r["status"] == "deadline_exceeded" and len(r["results"]) == 400
    assert r["results"][-1]["error"] == "deadline_exceeded"
