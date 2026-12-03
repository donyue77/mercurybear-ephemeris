"""The service as a real process: data path missing, default ./ephe without SE_EPHE_PATH under concurrent requests,
one data file missing, a tampered file (checksum mismatch), and files replaced after start-up.

Each test starts `uvicorn mercurybear_ephemeris.app:app` in a subprocess (uvicorn runs synchronous endpoints in a
pool of worker threads, which is where the per-thread library state matters).
"""
import os
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from mercurybear_ephemeris import core, files

needs_files = pytest.mark.skipif(not core.FILE_CHECK["verified"], reason="needs the verified default data files")
JDS = [2451545.0, 2460000.25, 2433477.5416666665, 2415020.5]
NAMES = files.manifest()["required"] + files.manifest()["optional"]


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, cwd, env_path):
        self.port = _port()
        env = {k: v for k, v in os.environ.items() if k != "SE_EPHE_PATH"}
        if env_path is not None:
            env["SE_EPHE_PATH"] = str(env_path)
        self.p = subprocess.Popen([sys.executable, "-m", "uvicorn", "mercurybear_ephemeris.app:app", "--port", str(self.port),
                                   "--log-level", "warning"], cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.url = f"http://127.0.0.1:{self.port}"
        for _ in range(200):
            try:
                if httpx.get(self.url + "/v1/health", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.05)
        self.p.kill()
        raise RuntimeError(self.p.stdout.read().decode())

    def get(self, path):
        return httpx.get(self.url + path, timeout=30)

    def post(self, path, body):
        return httpx.post(self.url + path, json=body, timeout=60)

    def close(self):
        self.p.terminate()
        self.p.wait(10)


@pytest.fixture
def serve():
    started = []

    def start(cwd, env_path):
        s = Server(cwd, env_path)
        started.append(s)
        return s
    yield start
    for s in started:
        s.close()


def copy_files(dst, skip=()):
    dst.mkdir(exist_ok=True)
    for n in NAMES:
        if n not in skip:
            shutil.copy(os.path.join(core.EPHE_PATH, n), dst / n)
    return dst


def expected(body):
    from fastapi.testclient import TestClient
    from mercurybear_ephemeris.app import app
    return TestClient(app).post("/v1/positions", json=body).json()["positions"]


@needs_files
def test_default_path_without_environment_variable_many_threads(serve, tmp_path):
    """OI-P033-03: SE_EPHE_PATH unset, files in ./ephe. In 0.1.0 worker threads silently used Moshier."""
    copy_files(tmp_path / "ephe")
    s = serve(tmp_path, None)
    body = {"jd_ut": JDS, "bodies": ["sun", "moon", "true_node", "chiron"]}
    want = expected(body)

    def one(i):
        if i % 4 == 0:
            return "health", s.get("/v1/health").json()
        r = s.post("/v1/positions", body | {"ephemeris_source": "swiss_files"})
        return "positions", r.status_code, r.json()
    with ThreadPoolExecutor(16) as ex:
        res = list(ex.map(one, range(96)))
    for r in res:
        if r[0] == "health":
            assert r[1] == {"status": "ok", "version": r[1]["version"], "swisseph": r[1]["swisseph"], "ephemeris": "swiss"}
        else:
            assert r[1] == 200 and r[2]["ephemeris_source"]["used"] == ["swiss_files"] and r[2]["positions"] == want
    rep = s.get("/v1/ephemeris").json()
    assert rep["data_path_from"] == "default ./ephe" and rep["threads_initialised"] > 2 and rep["files_verified"]


@needs_files
def test_missing_path(serve, tmp_path):
    s = serve(tmp_path, tmp_path / "nonexistent")
    h = s.get("/v1/health").json()
    assert h["status"] == "degraded" and h["ephemeris"] == "moshier" and "ephemeris_files_missing" in h["problems"]
    r = s.post("/v1/positions", {"jd_ut": JDS, "bodies": ["moon"], "ephemeris_source": "swiss_files"})
    assert r.status_code == 503 and r.json()["error"] == "source_unavailable"
    legacy = s.post("/v1/positions", {"jd_ut": JDS, "bodies": ["moon"]}).json()       # 0.1.0 behaviour, now not silent
    assert legacy["ephemeris"] == "moshier" and legacy["ephemeris_source"]["id"] == "moshier"
    m = s.post("/v1/positions", {"jd_ut": JDS, "bodies": ["moon"], "ephemeris_source": "moshier"})
    assert m.status_code == 200 and m.json()["positions"] == legacy["positions"]
    assert s.get("/v1/ephemeris").json()["sources"]["swiss_files"]["available"] is False


@needs_files
def test_lunar_file_missing(serve, tmp_path):
    d = copy_files(tmp_path / "e", skip=("semo_18.se1",))
    s = serve(tmp_path, d)
    h = s.get("/v1/health").json()
    assert h["status"] == "degraded" and h["ephemeris"] == "moshier"
    assert "files:missing:semo_18.se1" in h["problems"] and any(p.startswith("thread_fallback") for p in h["problems"])
    r = s.post("/v1/positions", {"jd_ut": JDS, "bodies": ["sun"], "ephemeris_source": "swiss_files"})
    assert r.status_code == 503 and r.json()["error"] == "source_unverified"
    body = {"jd_ut": JDS, "bodies": ["sun", "moon", "true_node"]}
    legacy = s.post("/v1/positions", body).json()
    assert legacy["ephemeris"] == "swiss"                                             # 0.1.0 field unchanged ...
    rep = legacy["ephemeris_source"]                                                  # ... but not silent
    assert rep["files_verified"] is False and "missing:semo_18.se1" in rep["file_problems"]
    assert "not conclusive" in rep["evidence"]
    # library quirk: the Moon comes from the analytical theory although its returned flag names the data files;
    # only the true node's flag shows the fallback
    assert set(rep["fallback_detail"]) == {"true_node"}
    assert legacy["positions"]["moon"] != expected(body)["moon"]


@needs_files
def test_checksum_mismatch(serve, tmp_path):
    d = copy_files(tmp_path / "e")
    p = d / "sepl_18.se1"
    data = bytearray(p.read_bytes())
    data[-1000] ^= 0x01                                                               # one bit in the coefficient area
    p.write_bytes(bytes(data))
    s = serve(tmp_path, d)
    h = s.get("/v1/health").json()
    assert h["status"] == "degraded" and "files:unverified:sepl_18.se1" in h["problems"]
    r = s.post("/v1/chart", {"jd_ut": JDS[0], "lat": 0, "lon": 0, "ephemeris_source": "swiss_files"})
    assert r.status_code == 503 and r.json()["error"] == "source_unverified"
    legacy = s.post("/v1/positions", {"jd_ut": JDS, "bodies": ["sun"]}).json()
    assert legacy["ephemeris_source"]["files_verified"] is False
    assert "unverified:sepl_18.se1" in legacy["ephemeris_source"]["file_problems"]
    rep = s.get("/v1/ephemeris").json()
    assert rep["file_set"] is None and rep["files"]["sepl_18.se1"]["matches_sets"] == []


@needs_files
def test_files_replaced_after_start(serve, tmp_path):
    d = copy_files(tmp_path / "e")
    s = serve(tmp_path, d)
    body = {"jd_ut": JDS, "bodies": ["sun"], "ephemeris_source": "swiss_files"}
    assert s.post("/v1/positions", body).status_code == 200
    p = d / "seas_18.se1"
    tmp = d / "seas.tmp"
    shutil.copy(p, tmp)
    os.replace(tmp, p)                                                                # same bytes, new file
    r = s.post("/v1/positions", body)
    assert r.status_code == 503 and "changed_since_start:seas_18.se1" in r.json()["detail"]
    assert "files:changed_since_start:seas_18.se1" in s.get("/v1/health").json()["problems"]
