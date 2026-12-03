"""Lunar data-file segments (true-node discontinuity markers), the trusted file manifest and the fetch tool."""
import os
import shutil

import pytest
import swisseph as swe
from fastapi.testclient import TestClient

from mercurybear_ephemeris import core, fetch, files, segments
from mercurybear_ephemeris.app import app

c = TestClient(app)
needs_files = pytest.mark.skipif(not core.FILE_CHECK["verified"], reason="needs the verified default data files")
DSEG_P2 = 27.554551431            # segment length located from the Moon's velocity jumps (true_node_probe.py)


# ------------------------------------------------------------------ lunar segments
@needs_files
def test_segments_from_the_file_header():
    r = c.post("/v1/lunar_segments", json={"start_jd": 2460000.5, "end_jd": 2460366.5})
    assert r.status_code == 200
    j = r.json()
    f = j["file"]
    assert abs(f["segment_days"] - DSEG_P2) < 1e-8 and f["jpl_de"] == 441 and f["file_length"] == f["actual_length"]
    b = j["boundaries"]
    assert len(b) in (13, 14) and j["ephemeris_source"]["used"] == ["swiss_files"]
    for x, y in zip(b, b[1:]):
        assert y["index"] == x["index"] + 1 and abs(y["segment_start_tt"] - x["segment_start_tt"] - f["segment_days"]) < 1e-9
    assert all(abs(x["node_step_arcsec"]) < 0.6 for x in b)


@needs_files
def test_node_step_is_at_the_marked_instant_and_nowhere_else():
    j = c.post("/v1/lunar_segments", json={"start_jd": 2417180.0, "end_jd": 2417240.0}).json()
    big = max(j["boundaries"], key=lambda x: abs(x["node_step_arcsec"]))
    assert abs(big["node_step_ut"] - 2417201.7) < 0.01 and abs(big["node_step_arcsec"]) > 0.1
    with core.source_context("swiss_files"):
        at = segments.node_step(big["node_step_ut"])
        off = [segments.node_step(big["node_step_ut"] + d) for d in (-0.01, -1e-4, 1e-4, 0.01)]
    assert abs(at - big["node_step_deg"]) < 1e-12
    assert all(abs(x) < abs(at) / 50 for x in off)                  # smooth on both sides
    # the library node speed is wrong while its stencil straddles the step, and fine outside the window
    lo, hi = big["speed_window_ut"]
    t = big["node_step_ut"]

    def err(x):
        v = swe.calc_ut(x, swe.TRUE_NODE, swe.FLG_SWIEPH | swe.FLG_SPEED)[0][3]
        side = 1 if x > t else -1
        h = 5e-4
        l0, l1, l2 = (swe.calc_ut(x + side * k * h, swe.TRUE_NODE, swe.FLG_SWIEPH)[0][0] for k in (0, 1, 2))
        return abs(v - side * (-3 * l0 + 4 * l1 - l2) / (2 * h))
    core.thread_ready()
    assert err(t + 5e-5) > 0.01 and err(hi + 1e-4) < 1e-4 and err(lo - 1e-4) < 1e-4


@needs_files
def test_segment_requests_are_bounded_and_strict():
    assert c.post("/v1/lunar_segments", json={"start_jd": 2451545.0, "end_jd": 2451545.0 + 4000}).status_code == 422
    r = c.post("/v1/lunar_segments", json={"start_jd": 2369915.5, "end_jd": 2369935.5})
    assert r.status_code == 422 and r.json()["error"] == "source_out_of_range"


# ------------------------------------------------------------------ manifest and fetch tool
def test_manifest_is_complete_and_pinned():
    m = files.manifest()
    assert m["default_set"] in m["sets"] and m["sets"][m["default_set"]]["status"] == "default"
    for sid, s in m["sets"].items():
        assert len(s["upstream_commit"]) == 40 and s["upstream_tag"] and s["retrieved"]
        assert set(s["files"]) == set(m["required"] + m["optional"])
        for name, f in s["files"].items():
            assert len(f["sha256"]) == 64 and len(f["git_blob"]) == 40 and f["size"] > 0 and len(f["since_commit"]) == 40
        assert files.file_url(m, sid, "x").startswith("https://raw.githubusercontent.com/aloistr/swisseph/" + s["upstream_commit"])
    assert fetch.FILES == {n: v["sha256"] for n, v in m["sets"][m["default_set"]]["files"].items()}
    assert "master" not in fetch.BASE


@needs_files
def test_data_directory_verification():
    r = files.inspect(core.EPHE_PATH)
    assert r["verified"] and r["file_set"] == files.manifest()["default_set"] and not r["problems"]


@needs_files
def test_fetch_accepts_the_pinned_files_and_rejects_anything_else(tmp_path, monkeypatch, capsys):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    for n in fetch.FILES:
        shutil.copy(os.path.join(core.EPHE_PATH, n), mirror / n)
    monkeypatch.setattr(fetch, "BASE", mirror.as_uri() + "/")            # a mirror, as callers of 0.1.0 do
    assert fetch.fetch(str(tmp_path / "ok")) == files.manifest()["default_set"]
    assert files.inspect(tmp_path / "ok")["verified"]
    p = mirror / "semo_18.se1"
    data = bytearray(p.read_bytes())
    data[5000] ^= 0xFF
    p.write_bytes(bytes(data))
    dest = tmp_path / "bad"
    with pytest.raises(SystemExit, match="checksum mismatch for semo_18.se1"):
        fetch.fetch(str(dest))
    assert not (dest / "semo_18.se1").exists() and not (dest / "semo_18.se1.part").exists()
    with pytest.raises(SystemExit, match="unknown ephemeris file set"):
        fetch.fetch(str(dest), "latest")
    fetch.main(["--list"])
    assert "sweph-v2.10.04" in capsys.readouterr().out
