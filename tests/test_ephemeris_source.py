"""Ephemeris source reporting and strict source requests (in-process).

Normal files, out-of-range instants, explicit Moshier, cache isolation, per-thread library state and the health probe.
Server-level scenarios (missing path, missing or tampered files, many worker threads) are in test_ephemeris_server.py.
"""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import swisseph as swe
from fastapi.testclient import TestClient

from mercurybear_ephemeris import core, files
from mercurybear_ephemeris.app import app

c = TestClient(app)
needs_files = pytest.mark.skipif(not core.FILE_CHECK["verified"], reason="needs the verified default data files")
OUT = 2369915.5                     # 1776: before the data files
IN = [2451545.0, 2460000.25, 2433477.5416666665]
SW = swe.FLG_SWIEPH | swe.FLG_SPEED


def raw(jd, name, flags=SW):
    """Reference value straight from the library, in a thread that set the data path (steady state)."""
    out = {}

    def run():
        swe.set_ephe_path(core.EPHE_PATH)
        out["v"] = swe.calc_ut(jd, core.BODIES[name], flags)
    t = threading.Thread(target=run)
    t.start()
    t.join()
    return out["v"]


# ------------------------------------------------------------------ health and report
@needs_files
def test_health_healthy_has_the_fields_of_0_1_0():
    r = c.get("/v1/health").json()
    assert r == {"status": "ok", "version": r["version"], "swisseph": swe.version, "ephemeris": "swiss"}


@needs_files
def test_ephemeris_report_names_files_set_range_and_thread():
    r = c.get("/v1/ephemeris").json()
    m = files.manifest()
    assert r["status"] == "ok" and r["problems"] == [] and r["library"] == swe.version
    assert r["file_set"] == m["default_set"] and r["files_verified"] is True
    assert r["file_set_info"]["upstream_tag"] == "v2.10.3bfinal"
    for name in m["required"]:
        f = r["files"][name]
        assert f["sha256"] == m["sets"][m["default_set"]]["files"][name]["sha256"] and f["header"].startswith("Created for")
    assert r["supported_range_jd"] == pytest.approx(m["sets"][m["default_set"]]["range_jd"], abs=1e-6)
    assert r["opened_files"]["semo_18.se1"]["jpl_de"] == 441
    probe = r["this_thread"]["bodies"]
    assert {probe[n]["source"] for n in ("sun", "moon", "true_node", "chiron")} == {"swiss_files"}
    assert r["sources"]["swiss_files"]["available"] and r["sources"]["moshier"]["explicit_only"]


# ------------------------------------------------------------------ strict requests
@needs_files
def test_strict_positions_same_values_and_a_report():
    req = {"jd_ut": IN, "bodies": ["sun", "moon", "true_node", "mean_node", "chiron"]}
    legacy = c.post("/v1/positions", json=req).json()
    strict = c.post("/v1/positions", json=req | {"ephemeris_source": "swiss_files"}).json()
    rep = strict.pop("ephemeris_source")
    assert "ephemeris_source" not in legacy and strict == legacy
    assert rep["requested"] == "swiss_files" and rep["id"] == "swiss_files" and rep["used"] == ["swiss_files"]
    assert rep["fallback"] is False and rep["files_verified"] is True and rep["file_set"] == "sweph-v2.10.3bfinal"
    assert rep["requested_flags"] == SW and all(f & swe.FLG_SWIEPH for f in rep["returned_flags"])
    assert rep["checked_values"] == len(IN) * 5 and rep["limitations"]
    for i, jd in enumerate(IN):
        assert strict["positions"]["moon"][i] == list(raw(jd, "moon")[0])


@needs_files
@pytest.mark.parametrize("path,body", [
    ("/v1/positions", {"jd_ut": [OUT], "bodies": ["sun"]}),
    ("/v1/chart", {"jd_ut": OUT, "lat": 25.0, "lon": 121.5}),
    ("/v1/search", {"jobs": [{"fn": {"type": "speed", "a": "mercury"}, "start": OUT, "end": OUT + 30, "step": 1}]}),
    ("/v1/events", {"start_jd": OUT, "end_jd": OUT + 40, "lunations": True}),
    ("/v1/roots", {"jobs": [{"kind": "longitude", "a": "sun", "lon": 0.0, "t0": OUT, "t1": OUT + 400}]}),
])
def test_strict_out_of_range_is_an_explicit_error(path, body):
    r = c.post(path, json=body | {"ephemeris_source": "swiss_files"})
    assert r.status_code == 422, r.text
    j = r.json()
    assert j["error"] == "source_out_of_range" and j["ephemeris_source"]["requested"] == "swiss_files"


@needs_files
def test_legacy_out_of_range_keeps_values_but_reports_the_fallback():
    r = c.post("/v1/positions", json={"jd_ut": [OUT, IN[0]], "bodies": ["moon", "mean_node"]}).json()
    xx, ret = raw(OUT, "moon")
    assert ret & swe.FLG_MOSEPH                                   # the library silently used the analytical ephemeris
    assert r["positions"]["moon"][0] == list(xx) and r["ephemeris"] == "swiss"     # 0.1.0 fields and values unchanged
    rep = r["ephemeris_source"]
    assert rep["requested"] == "default" and rep["fallback"] is True and rep["id"] == "mixed"
    assert rep["fallback_detail"] == {"moon": {"count": 1, "first_jd": OUT, "last_jd": OUT, "source": "moshier"}}
    assert set(rep["used"]) == {"swiss_files", "moshier"}


@needs_files
def test_explicit_moshier_is_its_own_source():
    req = {"jd_ut": IN, "bodies": ["sun", "moon", "true_node"], "ephemeris_source": "moshier"}
    r = c.post("/v1/positions", json=req).json()
    rep = r["ephemeris_source"]
    assert r["ephemeris"] == "moshier" and rep["id"] == "moshier" and rep["used"] == ["moshier"] and not rep["fallback"]
    assert "file_set" not in rep and any("analytical" in x for x in rep["limitations"])
    for i, jd in enumerate(IN):
        assert r["positions"]["true_node"][i] == list(raw(jd, "true_node", swe.FLG_MOSEPH | swe.FLG_SPEED)[0])
    sw = c.post("/v1/positions", json=req | {"ephemeris_source": "swiss_files"}).json()
    assert sw["positions"]["moon"] != r["positions"]["moon"]
    # asteroids: orbit still from seas_18.se1, the Earth from the analytical ephemeris; the library reports Moshier
    ch = c.post("/v1/positions", json={"jd_ut": IN, "bodies": ["chiron"], "ephemeris_source": "moshier"}).json()
    assert ch["ephemeris_source"]["used"] == ["moshier"] and ch["positions"]["chiron"][0] == list(
        raw(IN[0], "chiron", swe.FLG_MOSEPH | swe.FLG_SPEED)[0])


@needs_files
def test_cache_is_isolated_per_source_and_never_holds_fallback_values():
    jd = IN[1] + 0.123
    core._lon_speed.cache_clear()
    with core.source_context("swiss_files"):
        a = core.lon_speed(jd, "moon")
    with core.source_context("moshier"):
        b = core.lon_speed(jd, "moon")
    with core.source_context("swiss_files"):
        assert core.lon_speed(jd, "moon") == a
    assert a != b and core._lon_speed.cache_info().currsize == 2
    with core.source_context(None) as ctx:                        # 0.1.0 behaviour, outside the files' range
        core.lon_speed(OUT, "moon")
        core.lon_speed(OUT, "moon")
    assert ctx.fallback["moon"][0] == 2 and core._lon_speed.cache_info().currsize == 2     # not cached
    with pytest.raises(core.SourceError):
        with core.source_context("swiss_files"):
            core.lon_speed(OUT, "moon")


@needs_files
def test_events_explicit_moshier_search_is_reported_not_refused():
    body = {"eclipse_before": 2460000.5, "eclipse_before_moshier": True}
    legacy = c.post("/v1/events", json=body).json()
    strict = c.post("/v1/events", json=body | {"ephemeris_source": "swiss_files"}).json()
    rep = strict.pop("ephemeris_source")
    assert "ephemeris_source" not in legacy and strict == legacy
    assert rep["explicit"] == {"eclipse_before.solar.search": "moshier", "eclipse_before.lunar.search": "moshier"}
    assert rep["fallback"] is False and "moshier" in rep["used"]


@needs_files
def test_strict_chart_search_roots_and_stars():
    ch = c.post("/v1/chart", json={"jd_ut": IN[0], "lat": 25.0, "lon": 121.5, "fixed_stars": ["Regulus"],
                                   "ephemeris_source": "swiss_files"}).json()
    assert ch["ephemeris"] == "swiss" and ch["ephemeris_source"]["used"] == ["swiss_files"]
    assert "star:Regulus" not in ch["ephemeris_source"].get("fallback_detail", {})
    s = c.post("/v1/search", json={"jobs": [{"fn": {"type": "speed", "a": "mercury"}, "start": IN[1], "end": IN[1] + 120,
                                             "step": 1}], "ephemeris_source": "swiss_files"}).json()
    assert s["results"][0]["roots"] and s["ephemeris_source"]["fallback"] is False
    ro = c.post("/v1/roots", json={"jobs": [{"kind": "longitude", "a": "sun", "lon": 0.0, "t0": IN[1], "t1": IN[1] + 200}],
                                   "ephemeris_source": "swiss_files"}).json()
    assert ro["results"][0]["quality"] == "ok" and ro["ephemeris_source"]["used"] == ["swiss_files"]


def test_unknown_source_is_rejected():
    assert c.post("/v1/positions", json={"jd_ut": IN, "bodies": ["sun"], "ephemeris_source": "jpl"}).status_code == 422


def test_capabilities_announce_source_and_segments():
    f = c.get("/v1/capabilities").json()["features"]
    assert f["ephemeris_source_v1"]["values"] == ["moshier", "swiss_files"] and "lunar_segments_v1" in f


# ------------------------------------------------------------------ per-thread library state
@needs_files
def test_fresh_threads_use_the_files_without_the_environment_variable(monkeypatch):
    """The bug of 0.1.0: without SE_EPHE_PATH a worker thread silently used the analytical ephemeris."""
    monkeypatch.delenv("SE_EPHE_PATH", raising=False)
    got = {}

    def unfixed():                     # what a worker thread of 0.1.0 did: no set_ephe_path in this thread
        got["unfixed"] = swe.calc_ut(IN[0], swe.MOON, SW)[1]

    def fixed(k):
        with core.source_context("swiss_files") as ctx:
            got[k] = (core.calc(IN[0], "moon"), ctx.returned)
    ts = [threading.Thread(target=unfixed)] + [threading.Thread(target=fixed, args=(k,)) for k in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert got["unfixed"] & swe.FLG_MOSEPH                     # the control reproduces the silent fallback
    for k in range(8):
        xx, returned = got[k]
        assert xx == raw(IN[0], "moon")[0] and all(r & swe.FLG_SWIEPH for r in returned)


@needs_files
def test_health_probe_matches_results_in_every_thread():
    def work(i):
        h = core.health_state()
        with core.source_context("swiss_files") as ctx:
            v = core.calc(IN[i % 3], "true_node")
        return h["ephemeris"], h["ok"], ctx.used(), v, threading.current_thread().name
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(work, range(64)))
    assert {r[0] for r in res} == {"swiss"} and all(r[1] for r in res) and {tuple(r[2]) for r in res} == {("swiss_files",)}
    assert len({r[4] for r in res}) > 1
    for i, r in enumerate(res):
        assert r[3] == raw(IN[i % 3], "true_node")[0]
