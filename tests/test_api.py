import json
import os
import threading
from pathlib import Path

import pytest
import swisseph as swe
from fastapi.testclient import TestClient

from mercurybear_ephemeris import core
from mercurybear_ephemeris.app import SOURCE_URL, app

c = TestClient(app)
REF = json.loads((Path(__file__).parent / "reference.json").read_text())["cases"]
needs_files = pytest.mark.skipif(core.EPHEMERIS != "swiss", reason="reference values use the Swiss Ephemeris data files")


def raw_bodies(case: dict, steady: bool) -> dict:
    """The reference request's bodies computed directly with the library in a new thread, in the service's order.

    steady=False: the thread relies on SE_EPHE_PATH and never calls set_ephe_path, as worker threads of version 0.1.0
    did. With library 2.10.03 its tidal acceleration is unset until the first data file opens, so the first computation
    of the thread uses a slightly different Delta T (pre-1955 instants only). tests/reference.json was captured that
    way (TestClient runs every request in a new thread). steady=True: set_ephe_path first, as every thread now does."""
    out = {}

    def run():
        if steady:
            swe.set_ephe_path(core.EPHE_PATH)
        jd = case["request"]["jd_ut"]
        for n in case["request"]["bodies"]:
            xx, _ = swe.calc_ut(jd, core.BODIES[n], swe.FLG_SWIEPH | swe.FLG_SPEED)
            swe.calc_ut(jd, core.BODIES[n], swe.FLG_SWIEPH | swe.FLG_SPEED | swe.FLG_EQUATORIAL)
            out[n] = (xx[0], xx[1], xx[3])
    t = threading.Thread(target=run)
    t.start()
    t.join()
    return out


@needs_files
@pytest.mark.parametrize("case", REF, ids=[x["case"] for x in REF])
def test_reference_positions_and_cusps(case):
    """Every value equals tests/reference.json, except where the old value came from the first computation of a fresh
    worker thread (see raw_bodies): there the old value must be reproduced exactly by that first-call computation and
    the service must give the steady value. Any other difference fails (unexplained differences: 0)."""
    r = c.post("/v1/chart", json=case["request"]).json()
    exp = case["expect"]
    first_call = steady = None
    for name, (lon, lat, speed) in exp["bodies"].items():
        b = r["bodies"][name]
        if abs(b["lon"] - lon) <= 1e-9 and abs(b["lat"] - lat) <= 1e-9 and abs(b["speed_lon"] - speed) <= 1e-9:
            continue
        assert os.environ.get("SE_EPHE_PATH") and core.revjul(case["request"]["jd_ut"])[0] < 1955, name
        first_call = first_call or raw_bodies(case, steady=False)
        steady = steady or raw_bodies(case, steady=True)
        assert max(abs(a - e) for a, e in zip(first_call[name], (lon, lat, speed))) <= 1e-12, name
        assert max(abs(a - e) for a, e in zip(steady[name], (b["lon"], b["lat"], b["speed_lon"]))) <= 1e-12, name
    h = r["houses"][case["request"]["house_systems"][0]]
    assert h["used"] == exp["used"]
    assert all(abs(a - b) <= 1e-9 for a, b in zip(h["cusps"], exp["cusps"]))
    assert abs(r["asc"] - exp["asc"]) <= 1e-9 and abs(r["mc"] - exp["mc"]) <= 1e-9


def test_source_header_and_link():
    r = c.get("/v1/health")
    assert r.status_code == 200 and r.headers["X-Source-Code"] == SOURCE_URL
    assert c.get("/source").json()["license"] == "AGPL-3.0-only"


@pytest.mark.parametrize("local,offset,dst", [("1950-07-15T10:00", 9.0, 1.0), ("1975-07-01T09:30", 9.0, 1.0), ("1980-07-01T09:30", 8.0, 0.0)])
def test_taiwan_daylight_saving_time(local, offset, dst):
    r = c.post("/v1/time", json={"local": local, "timezone": "Asia/Taipei"}).json()
    assert (r["utc_offset_hours"], r["dst_offset_hours"]) == (offset, dst)
    assert r["utc"].startswith(f"{local[:11]}{int(local[11:13]) - int(offset):02d}:{local[14:16]}")


def test_polar_house_fallback():
    r = c.post("/v1/chart", json={"utc": "1980-01-05T11:00:00Z", "lat": 69.65, "lon": 18.95, "house_systems": ["P"]}).json()
    assert r["houses"]["P"]["used"] == "O" and "failed" in r["houses"]["P"] and r["warnings"]
    r = c.post("/v1/chart", json={"utc": "1980-01-05T11:00:00Z", "lat": 69.65, "lon": 18.95, "house_systems": ["P"], "fallback": None}).json()
    assert "error" in r["houses"]["P"]


@needs_files
def test_events_2026():
    r = c.post("/v1/events", json={"start": "2026-01-01T00:00:00Z", "end": "2027-01-01T00:00:00Z", "eclipses": True,
                                   "sun_crossings": [0], "stations": ["mercury"]}).json()
    ecl = [(e["kind"], core.revjul(e["jd"])[:3], e["type"]) for e in r["eclipses"]]
    assert ("solar_eclipse", (2026, 2, 17), "annular") in ecl and ("solar_eclipse", (2026, 8, 12), "total") in ecl
    assert ("lunar_eclipse", (2026, 3, 3), "total") in ecl and ("lunar_eclipse", (2026, 8, 28), "partial") in ecl
    equinox = r["sun_crossings"][0]["jd"]
    assert abs(equinox - core.julday(2026, 3, 20, 14 + 46 / 60)) * 1440 < 1.0          # 2026-03-20 14:46 UT
    assert len([s for s in r["stations"] if s["direction"] == "retrograde"]) == 3        # Mercury turns retrograde three times


@needs_files
def test_lunations_and_search_agree():
    r = c.post("/v1/events", json={"start": "2026-10-01T00:00:00Z", "end": "2026-11-01T00:00:00Z", "lunations": True}).json()
    new = next(e for e in r["lunations"] if e["kind"] == "new_moon")
    assert abs(new["jd"] - core.julday(2026, 10, 10, 15 + 50 / 60)) * 1440 < 2
    s = c.post("/v1/search", json={"jobs": [{"fn": {"type": "separation", "a": "moon", "b": "sun"}, "start": new["jd"] - 1,
                                             "end": new["jd"] + 1, "step": 0.1, "guard": 20}],
                                   "syzygy": [{"before": new["jd"] + 3}]}).json()
    assert abs(s["results"][0]["roots"][0] - new["jd"]) * 1440 < 1
    assert s["syzygy"][0]["kind"] == "new_moon" and abs(s["syzygy"][0]["jd"] - new["jd"]) * 1440 < 1


def test_positions_batch_and_errors():
    r = c.post("/v1/positions", json={"jd_ut": [2451545.0, 2451546.0], "bodies": ["sun", "mars"]}).json()
    assert len(r["positions"]["sun"]) == 2 and len(r["positions"]["sun"][0]) == 6
    assert c.post("/v1/positions", json={"jd_ut": [2451545.0], "bodies": ["vulcan"]}).status_code == 422
