"""Download the Swiss Ephemeris data files (planets, moon, main asteroids 1800-2400, fixed stars).

    mercurybear-ephemeris-fetch [DEST] [--set SET_ID]     # default: $SE_EPHE_PATH or ./ephe, the default set
    mercurybear-ephemeris-fetch --list                     # trusted sets in ephemeris_files.json

Files come from the Astrodienst repository on GitHub at the fixed commit recorded for the set (never a moving
branch) and are checked against the size, SHA-256 and git blob id in ephemeris_files.json. A file that does not
match is deleted and the command fails; there is no option to accept an unknown checksum. They are never
committed to this repository.
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.request

from . import files as _files

_M = _files.manifest()
DEFAULT_SET = _M["default_set"]
_DEFAULT_BASE = _files.file_url(_M, DEFAULT_SET, "")
#: download location of the default set (a fixed commit). A caller may point it elsewhere (a mirror); the files
#: are still checked against the default set's size, SHA-256 and git blob id.
BASE = _DEFAULT_BASE
#: name -> SHA-256 of the default set (kept for callers of version 0.1.0)
FILES = {name: v["sha256"] for name, v in _M["sets"][DEFAULT_SET]["files"].items()}


def sha256(path: str) -> str:
    return _files.sha256(path)


def _ok(path: str, want: dict) -> tuple[bool, str]:
    size = os.path.getsize(path)
    if size != want["size"]:
        return False, f"size {size}, expected {want['size']}"
    got = _files.sha256(path)
    if got != want["sha256"]:
        return False, f"sha256 {got}, expected {want['sha256']}"
    blob = _files.git_blob(path)
    if blob != want["git_blob"]:
        return False, f"git blob {blob}, expected {want['git_blob']}"
    return True, ""


def fetch(dest: str, set_id: str | None = None) -> str:
    """Download (or confirm) every file of a trusted set into `dest`; returns the set id. Raises SystemExit on mismatch."""
    set_id = set_id or DEFAULT_SET
    if set_id not in _M["sets"]:
        raise SystemExit(f"unknown ephemeris file set '{set_id}'; known: {sorted(_M['sets'])}")
    entry = _M["sets"][set_id]
    base = BASE if (set_id == DEFAULT_SET and BASE != _DEFAULT_BASE) else None
    os.makedirs(dest, exist_ok=True)
    for name, want in entry["files"].items():
        path = os.path.join(dest, name)
        if os.path.exists(path) and _ok(path, want)[0]:
            print(f"ok       {name}  ({set_id})")
            continue
        url = _files.file_url(_M, set_id, name, base)
        tmp = path + ".part"
        urllib.request.urlretrieve(url, tmp)
        good, why = _ok(tmp, want)
        if not good:
            os.remove(tmp)
            raise SystemExit(f"checksum mismatch for {name} ({set_id}, {url}): {why}")
        os.replace(tmp, path)
        print(f"fetched  {name}  ({set_id}, upstream {entry['upstream_tag']} @ {entry['upstream_commit'][:12]})")
    return set_id


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="mercurybear-ephemeris-fetch",
                                 description="Download and verify the Swiss Ephemeris data files of a trusted set.")
    ap.add_argument("dest", nargs="?", default=os.environ.get("SE_EPHE_PATH") or os.path.join(os.getcwd(), "ephe"))
    ap.add_argument("--set", dest="set_id", default=None, help=f"trusted file set (default {DEFAULT_SET})")
    ap.add_argument("--list", action="store_true", help="list the trusted file sets and exit")
    a = ap.parse_args(argv)
    if a.list:
        for sid, v in _M["sets"].items():
            print(f"{sid:22s} {v['status']:10s} upstream {v['upstream_tag']} @ {v['upstream_commit'][:12]}  "
                  f"retrieved {v['retrieved']}")
        return
    fetch(a.dest, a.set_id)


if __name__ == "__main__":
    main()
