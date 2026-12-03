"""Which trusted set (ephemeris_files.json) do the files on the upstream branch currently match?

    python scripts/upstream_check.py [--ref master] [--out upstream.json]

Downloads the four files from the upstream repository at --ref, hashes them and reports, per file, the trusted sets
with the same size and SHA-256. A file that matches no set means upstream has published something new: it is
reported (a GitHub Actions warning in CI) and must be traced to an upstream commit and release before it can become
a new set. The exit status is 0 either way; this check never changes what the build uses.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from mercurybear_ephemeris import files  # noqa: E402

RAW = "https://raw.githubusercontent.com/aloistr/swisseph/{ref}/ephe/{name}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", default="master")
    ap.add_argument("--out")
    a = ap.parse_args()
    m = files.manifest()
    res = {"ref": a.ref, "checked": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
           "files": {}}
    for name in m["required"] + m["optional"]:
        url = RAW.format(ref=a.ref, name=name)
        try:
            data = urllib.request.urlopen(url, timeout=60).read()
        except OSError as e:
            res["files"][name] = {"url": url, "error": str(e)}
            continue
        digest = hashlib.sha256(data).hexdigest()
        sets = sorted(s for s, v in m["sets"].items() if v["files"][name]["sha256"] == digest and v["files"][name]["size"] == len(data))
        res["files"][name] = {"url": url, "size": len(data), "sha256": digest,
                              "git_blob": hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest(), "matches_sets": sets}
        line = f"{name:14s} {len(data):8d} {digest[:16]}  " + (", ".join(sets) if sets else "NO TRUSTED SET")
        print(line)
        if not sets:
            print(f"::warning::upstream {a.ref} {name} matches no trusted set (sha256 {digest}); trace it to an upstream "
                  "commit and release before adding a set to ephemeris_files.json")
    if a.out:
        with open(a.out, "w") as f:
            json.dump(res, f, indent=1)


if __name__ == "__main__":
    main()
