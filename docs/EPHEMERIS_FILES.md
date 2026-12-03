# Ephemeris data files: trusted sets, provenance and change log

The service reads four data files from the Astrodienst repository
(<https://github.com/aloistr/swisseph>, directory `ephe/`): `sepl_18.se1`
(planets), `semo_18.se1` (Moon), `seas_18.se1` (main asteroids), all
1800–2400, and `sefstars.txt` (fixed stars). They are not stored in this
repository. `src/mercurybear_ephemeris/ephemeris_files.json` lists the
**trusted sets**; the fetch tool and the service accept nothing else.

## Trusted sets (2026-12-03)

| set | status | upstream tag | upstream commit | library release |
| --- | --- | --- | --- | --- |
| `sweph-v2.10.3bfinal` | **default** | `v2.10.3bfinal` | `f4dcd18e8005dde95fd8a8d2312ed12f9accd1b0` (identical files at `43c9fe54fc1255a6a83dcb5f4364218ab4034e39`) | 2.10.03 |
| `sweph-v2.10.04` | candidate (not used by default) | `v2.10.04` | `06678c788c5e944fae05c808113d55b88ece3733` | 2.10.04 |

| file | default: size / SHA-256 / git blob / since | candidate: size / SHA-256 / git blob / since |
| --- | --- | --- |
| `sepl_18.se1` | 484061 / `ca1393ce…99a66` / `786702cd…` / cae9ecd, 2026-05-29 | 864591 / `9f057b31…59eb0` / `7a804636…` / bab4682, 2026-11-21 |
| `semo_18.se1` | 1304771 / `1ca07bd6…ca4f7` / `5427d9f8…` / cae9ecd, 2026-05-29 | identical to the default |
| `seas_18.se1` | 223004 / `a2cd8fc3…8b2e2` / `8f900cab…` / cae9ecd, 2026-05-29 | 240041 / `911a60ed…e7d89` / `7c7283e8…` / bab4682, 2026-11-21 |
| `sefstars.txt` | 136618 / `18b0dcaf…517c6` / `0c6a40a8…` / bb65079, 2025-03-23 | 136787 / `a9e3fbc1…55599` / `6effcdee…` / a6036cf, 2026-11-27 |

Full values: `ephemeris_files.json`. Both sets were retrieved on 2026-12-03 from
`https://raw.githubusercontent.com/aloistr/swisseph/<commit>/ephe/<file>`.

## How the files are checked

* **Fetch** (`mercurybear-ephemeris-fetch [DEST] [--set ID]`): downloads from the
  fixed commit of the set (never a moving branch) and checks size, SHA-256 and
  the git blob id (SHA-1 of `blob <size>\0<content>`, the id the upstream git tree
  records). A mismatch deletes the download and fails. There is no option to
  accept an unknown checksum. `--list` prints the sets. Callers of 0.1.0 that set
  `fetch.BASE` to a mirror still get the default set's checks.
* **Service**: at start-up `files.inspect()` hashes the files in the data
  directory and names the trusted set they all belong to. A missing, unknown or
  mixed file makes the files unverified: requests with
  `ephemeris_source: swiss_files` fail with `503 source_unverified`, health is
  `degraded`. Before each strict request the files' size, mtime and inode are
  compared with the start-up snapshot (a replaced file also fails).
* **CI** (`.github/workflows/ci.yml`): the test job fetches the default set;
  the `candidate-files` job fetches the candidate set with its own pinned
  checksums and runs the numerical comparison below (evidence only); the
  `upstream-drift` job (informational) reports which set the files on upstream
  `master` currently match (`scripts/upstream_check.py`); a file that matches no
  set is a warning and is never accepted automatically.

## Provenance of the 2026-11 re-release

The fetch tool of 0.1.0 downloaded from upstream `master` and checked SHA-256
values recorded on 2026-10-18. Upstream then replaced the files:

* Commit `bab4682a1822be3c107b0d671aeabd0f1d832dc6` (2026-11-21, by the upstream
  maintainer, "compressed ephemeris update") replaced all `sepl*.se1` and
  `seas*.se1` files (`sepl_18.se1` 484061 → 864591 bytes; `semo*.se1` unchanged).
  The new headers read "Created for Astrodienst in Switzerland 2026/11/21 …,
  based on JPL Ephemeris DE441" (asteroids: 2026/11/18).
* Commit `a6036cfcb1d30aa2830faaf20bbee7d6b00ad676` (2026-11-27) changed
  `sefstars.txt`: a stale second "Virgo Cluster" record and a "Proxima Centauri"
  record carrying alpha Centauri's data were commented out.
* The upstream release notes for 2.10.04 (`doc/swephprg.md`, "Changes from
  version 2.10.03 to 2.10.04") describe the new planetary files as storing
  Mercury, Venus, the Earth-Moon barycentre, Mars, Jupiter and Saturn with a finer
  resolution (largest deviation from DE441 0.3–1.2 mas for the Sun and planets,
  1.7 mas for the Moon), say that all `sepl*.se1` files must be replaced together
  (with a mix of old and new planetary files, libraries before 2.10.04 can compute
  wrong Jupiter and Saturn positions near the boundary of two files; this service
  uses a single planetary file), and that the main asteroids now come from JPL's
  SB441-N16 (Chiron and Pholus recomputed).
* The annotated tag `v2.10.04` (2026-12-01, tagged by the maintainer) contains
  exactly the candidate blobs; the lightweight tag `v2.10.3bfinal` (2026-08-01)
  contains exactly the default blobs. Downloads from the pinned commits hash to the
  git blob ids in those trees.
* The binding used here, `pyswisseph==2.10.3.2`, is the latest on PyPI and wraps
  library 2.10.03; the candidate files were published for 2.10.04. Library
  2.10.03 reads them (same file format, `SWISSEPH 3`); the comparison below was
  made with it.

## Numerical comparison: default vs candidate (library 2.10.03)

`python scripts/ephe_compare.py DIR_DEFAULT DIR_CANDIDATE --step 2.3` (one process
per set; 95,284 instants per body, 1800-01-02 to 2400-01-09; every value came
from the data files in both runs). Longitude differences in arcseconds:

| body | max | p99 | median |
| --- | --- | --- | --- |
| Sun | 0.0030 | 0.0015 | 0.0004 |
| Moon | 1.0e-7 | 3.7e-8 | 7.8e-9 |
| true node, mean node, mean apogee | 0 (bit-identical) | 0 | 0 |
| Mercury | 0.0041 | 0.0019 | 0.0004 |
| Venus | 0.0105 | 0.0043 | 0.0004 |
| Mars | 0.0057 | 0.0026 | 0.0003 |
| Jupiter | 0.0014 | 0.0008 | 0.0002 |
| Saturn | 0.0015 | 0.0009 | 0.0002 |
| Uranus, Neptune, Pluto | ≤ 0.0001 | ≤ 0.0001 | ≤ 0.00001 |
| Chiron | 0.029 | 0.024 | 0.004 |
| Ceres | 9.02 | 6.72 | 0.86 |
| Pallas | 11.47 | 5.73 | 0.76 |
| Juno | 5.96 | 3.07 | 0.27 |
| Vesta | 8.02 | 5.17 | 1.19 |

Fixed stars at J2000 differ by less than 1e-6″, except "Virgo Cluster", which
moves by 4107″ (1.14°: the stale record is no longer the one returned by name).

Consequence: switching the default would change main-asteroid positions by up to
about 11″ and planetary positions by up to 0.01″, so callers that keep reference
outputs at 1e-9° would see differences. The candidate is recorded for review and
is **not** the default.

## Change log

| date | event |
| --- | --- |
| 2026-05-29 | upstream `cae9ecd`: "latest DE441 se1 and se3 files with small fixes at file transitions" (the default set's `.se1` files) |
| 2026-10-18 | version 0.1.0: fetch tool downloads from upstream `master`, SHA-256 of the then-current files recorded |
| 2026-11-21 | upstream `bab4682` re-releases `sepl*` and `seas*`; downloads from `master` fail the checksum (CI red) |
| 2026-11-27 | upstream `a6036cf` changes `sefstars.txt` |
| 2026-12-01 | upstream tag `v2.10.04` |
| 2026-12-02 | a deployment pins its download to commit `43c9fe5` (same files as the default set) as a workaround |
| 2026-12-03 | this branch: `ephemeris_files.json` with the default and the candidate set, pinned commits, git blob ids; CI fetches the pinned default; candidate comparison and upstream drift check in CI |

## Adding or changing a set

1. Trace the files to an upstream commit and, where possible, a release tag that
   contains exactly those blobs; read the commit message and release notes.
2. Record size, SHA-256, git blob id, the commit that introduced each file, the
   retrieval date and the upstream tag in a **new** set (never edit a set in
   place).
3. Run `scripts/ephe_compare.py` against the current default and record the
   result here.
4. Change `default_set` only after review; downstream reference outputs must be
   regenerated as a separate, reviewed step.
