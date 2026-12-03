"""Trusted ephemeris data file sets (ephemeris_files.json) and verification of a data directory.

Pure file checks (size, SHA-256, git blob id, header text); no ephemeris computation here.
A directory is *verified* when every required file is present and all files named in the
manifest match one and the same trusted set. Files that the manifest does not name are
reported as `unlisted` and never count as verified.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

MANIFEST_PATH = Path(__file__).with_name("ephemeris_files.json")


def manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text())


def sha256(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def git_blob(path: str | os.PathLike) -> str:
    """Git blob id (SHA-1 of "blob <size>\\0<content>"): the id the upstream repository's tree records for the file."""
    data = Path(path).read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def header(path: str | os.PathLike) -> str | None:
    """Creation line of a Swiss Ephemeris .se1 file (third header line), e.g. 'Created for ... 2026/05/26, based on ... DE441.'"""
    try:
        with open(path, "rb") as f:
            head = f.read(400)
    except OSError:
        return None
    lines = [x.strip() for x in head.replace(b"\r", b"").split(b"\n")[:3]]
    if len(lines) < 3 or not lines[0].startswith(b"SWISSEPH"):
        return None
    return lines[2].decode("latin-1", "replace")


def file_url(m: dict, set_id: str, name: str, base: str | None = None) -> str:
    if base:
        return base + name
    return m["upstream"]["raw_url"].format(commit=m["sets"][set_id]["upstream_commit"], name=name)


def inspect(directory: str | os.PathLike | None) -> dict:
    """Verify the files in `directory` against the manifest.

    Returns {"directory_exists", "files": {name: {...}}, "file_set", "verified", "problems", "stat"}; `stat` is a
    snapshot (size, mtime_ns, inode) used to detect files replaced after start-up.
    """
    m = manifest()
    names = m["required"] + m["optional"]
    out: dict = {"directory_exists": bool(directory) and os.path.isdir(directory), "files": {}, "file_set": None,
                 "verified": False, "problems": [], "stat": {}, "unlisted": []}
    if not out["directory_exists"]:
        out["problems"].append("ephemeris_directory_missing")
        return out
    present = set(os.listdir(directory))
    out["unlisted"] = sorted(f for f in present if f.endswith((".se1", ".txt")) and f not in names)
    candidates = set(m["sets"])
    for name in names:
        p = os.path.join(directory, name)
        if name not in present:
            out["files"][name] = {"present": False}
            if name in m["required"]:
                out["problems"].append(f"missing:{name}")
            continue
        st = os.stat(p)
        digest = sha256(p)
        matches = sorted(s for s, v in m["sets"].items() if v["files"].get(name, {}).get("sha256") == digest
                         and v["files"][name]["size"] == st.st_size)
        out["stat"][name] = [st.st_size, st.st_mtime_ns, st.st_ino]
        out["files"][name] = {"present": True, "size": st.st_size, "sha256": digest, "matches_sets": matches,
                              "header": header(p) if name.endswith(".se1") else None}
        if not matches:
            out["problems"].append(f"unverified:{name}")
        candidates &= set(matches)
    if not out["problems"]:
        if candidates:
            # prefer the default set when the files are identical in several sets (e.g. an unchanged lunar file)
            out["file_set"] = m["default_set"] if m["default_set"] in candidates else sorted(candidates)[0]
            out["verified"] = True
        else:
            out["problems"].append("mixed_sets")
    return out


def changed_since(snapshot: dict, directory: str | os.PathLike) -> list[str]:
    """Names of files whose (size, mtime_ns, inode) differ from the snapshot taken by inspect()."""
    changed = []
    for name, old in snapshot.items():
        try:
            st = os.stat(os.path.join(directory, name))
        except OSError:
            changed.append(name)
            continue
        if [st.st_size, st.st_mtime_ns, st.st_ino] != old:
            changed.append(name)
    return changed
