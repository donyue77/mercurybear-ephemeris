# Experimental API (branch `claude/quirky-brahmagupta-t14s3y`)

Status: **experimental, not released, not deployed.** Everything below is opt-in.
Requests that do not use these features receive the same responses as version
0.1.0 (byte for byte; a healthy `GET /v1/health` keeps its four fields). The only
exception is deliberate: when a value silently fell back to another ephemeris
source, or the data files are not a verified set, an `ephemeris_source` report is
**added** (no existing field changes; see below). The service version string is
unchanged; feature availability is announced by `GET /v1/capabilities`.

Data files and their provenance: [`EPHEMERIS_FILES.md`](EPHEMERIS_FILES.md).

The service still returns numbers only. Root finding works inside brackets the
caller supplies; deciding which brackets exist, and what a root means, is the
caller's business.

## Discovering the features

`GET /v1/capabilities` (404 on servers without these features)

```json
{"service_version": "0.1.0", "experimental": true,
 "features": {
   "positions_derivatives_v1": {"endpoint": "POST /v1/positions", "parameter": "derivatives: 2",
     "default_step_days": 0.01, "step_range_days": [0.0001, 0.5], "max_instants_times_bodies": 100000,
     "fields": ["speed", "speed_difference", "acceleration", "quality"]},
   "roots_v1": {"endpoint": "POST /v1/roots", "kinds": ["longitude", "separation", "speed", "relative_speed"],
     "max_jobs": 2000, "max_bracket_days": 3660.0, "max_iterations": 200, "default_deadline_ms": 10000,
     "max_deadline_ms": 60000, "tolerance_range_days": [1e-09, 1.0], "unwrap_sample_days": 2.0,
     "speed_sources": ["library", "central_difference"], "central_difference_step_days": 0.0006944444444444445},
   "ephemeris_source_v1": {"endpoints": ["POST /v1/positions", "POST /v1/chart", "POST /v1/events", "POST /v1/search",
     "POST /v1/roots", "POST /v1/lunar_segments"], "parameter": "ephemeris_source", "values": ["moshier", "swiss_files"],
     "report": "response field ephemeris_source", "errors": {"source_out_of_range": 422, "source_unavailable": 503,
     "source_unverified": 503, "source_fallback": 503}, "detail": "GET /v1/ephemeris"},
   "lunar_segments_v1": {"endpoint": "POST /v1/lunar_segments", "max_span_days": 3660.0, ...}}}
```

Older servers ignore unknown request fields, so a client must check
`/v1/capabilities` (or the presence of the `derivatives` / `ephemeris_source` key
in the response) before relying on a feature.

## Ephemeris source (`ephemeris_source_v1`)

### What was wrong in 0.1.0

* The library keeps its state (data path, open files) **per thread**. The service
  set the data path once in the main thread, while requests run in worker
  threads. Without `SE_EPHE_PATH` in the environment (e.g. files only in the
  default `./ephe`) every worker thread silently computed with the analytical
  (Moshier) ephemeris, and `/v1/health` still said `"swiss"`.
* Outside the data files' range (1800-01-01 to 2400-01-10) the library silently
  used the analytical ephemeris; responses still said `"swiss"`.
* With library 2.10.03 a fresh thread's tidal acceleration is unset until it opens
  its first data file, so the **first computation of each worker thread** used a
  slightly different Delta T before 1955 (Moon up to 0.17″ in 1800, Sun 0.012″;
  zero after 1955). Results depended on which thread served the request.
* With the lunar file missing, library 2.10.03 returns the analytical Moon but
  keeps the data-file flag on it (only the true node's flag shows the fallback):
  returned flags alone are not conclusive evidence.

### What the service does now

* Every thread sets the data path before its first computation (all threads use
  the files and the same tidal acceleration; results no longer depend on the
  thread).
* The data files are verified at start-up against the trusted sets of
  `ephemeris_files.json` (size and SHA-256 of `sepl_18.se1`, `semo_18.se1`,
  `seas_18.se1`, `sefstars.txt`, all from one set) and re-checked (size, mtime,
  inode) before every strict request.
* Every position records the flags the library returns.

### Request parameter

`ephemeris_source`: `swiss_files` | `moshier` on `POST /v1/positions`,
`/v1/chart`, `/v1/events`, `/v1/search`, `/v1/roots` (`/v1/lunar_segments`
always uses `swiss_files`).

* `swiss_files` (what a research client should send): every value must come from
  the verified data files. Otherwise the whole request fails, never partly:
  `422 source_out_of_range` (an instant outside the files' range),
  `503 source_unavailable` (no data files), `503 source_unverified` (files not a
  verified set, or replaced since start-up), `503 source_fallback` (the library
  returned another source). Error body: `{"detail", "error", "ephemeris_source"}`.
* `moshier`: the analytical ephemeris as an explicit research option, with its
  own source id and limitations (planets within about 1″, Moon a few arcsec,
  true node up to ~70″ from the file-based value; main asteroids still take their
  orbit from `seas_18.se1`). Never mixed with or substituted for `swiss_files`.
* Omitted: behaviour of 0.1.0 (the configured default source). Healthy responses
  are unchanged; when a value fell back, or the files are not verified, the
  response gets an `ephemeris_source` report with `fallback_detail` (the 0.1.0
  field `ephemeris` keeps its old meaning: the configured default).
* `eclipse_before_moshier: true` (an explicit option of 0.1.0) is reported under
  `ephemeris_source.explicit` and is not an error.

### Report (`ephemeris_source` in the response)

```json
{"version": "ephemeris_source_v1", "requested": "swiss_files" | "moshier" | "default",
 "id": "swiss_files" | "moshier" | "mixed" | "swiss_files_unverified",
 "used": ["swiss_files"], "fallback": false, "requested_flags": 258, "returned_flags": [258],
 "checked_values": 15, "library": "2.10.03",
 "file_set": "sweph-v2.10.3bfinal", "files_verified": true, "supported_range_jd": [2378496.5, 2597651.359],
 "evidence": "returned flags and a verified file set",
 "fallback_detail": {"moon": {"count": 1, "first_jd": ..., "last_jd": ..., "source": "moshier"}},
 "explicit": {"eclipse_before.solar.search": "moshier"},
 "limitations": ["..."]}
```

`fallback_detail`, `explicit` and `file_problems` appear only when they apply.

### Cache

The position cache is keyed by (instant, body, flags of the source asked for); a
value the library computed with another source is returned (and reported) but
never cached.

### Health and `GET /v1/ephemeris`

`GET /v1/health` runs a probe (Sun, Moon, true node, Chiron at J2000) **in the
worker thread that serves the request**. Healthy: exactly the four fields of
0.1.0. Otherwise `status: "degraded"`, `ephemeris` = the source the probe actually
got, and `problems` (`ephemeris_files_missing`, `files:missing:<name>`,
`files:unverified:<name>`, `files:changed_since_start:<name>`,
`thread_fallback:...`, `asteroids_unavailable`).

`GET /v1/ephemeris`: library version, configured source and flags, where the data
path came from, every data file (size, SHA-256, matching trusted sets, header
line), the trusted set and its upstream tag and commit, the ranges and JPL DE
number of the files the library opened, the supported range, this thread's
probe, the number of threads initialised, the sources a request can ask for with
their limitations, and the fallback policy.

## `POST /v1/lunar_segments` (`lunar_segments_v1`)

Segment boundaries of the compressed lunar data file and the true-node steps they
cause; numbers only, nothing is smoothed.

Request: `{"start_jd": 2460000.5, "end_jd": 2460366.5, "measure": true}` (UT,
at most 3660 days; strict `swiss_files`).

```json
{"version": "lunar_segments_v1",
 "file": {"name": "semo_18.se1", "jpl_de": 441, "moon_start_tt": 2378487.555370702, "segment_days": 27.554551430949108,
          "coefficients_per_segment": 29, ...},
 "boundaries": [{"index": 1405, "segment_start_tt": 2417201.7001311854, "node_step_ut": 2417201.7000732394,
                 "speed_window_ut": [..., ...], "node_step_deg": 4.35e-05, "node_step_arcsec": 0.1567,
                 "node_lon_ut": ...}],
 "ephemeris_source": {...}}
```

* `segment_days` and `moon_start_tt` are read from the file header (not fitted);
  `segment_start_tt = moon_start_tt + index * segment_days`.
* `node_step_ut`: the node at TT instant T uses the Moon at T − light time, so the
  step is at T = segment start + light time; UT = T − Delta T.
* `node_step_deg`: right minus left linear extrapolation of the node longitude at
  `node_step_ut` (eps 2e-6 d).
* `speed_window_ut`: instants whose library node speed (quadratic through
  t ± 1e-4 d) straddles the step.

The caller decides what to do with the markers (for example: split search
intervals at `node_step_ut`, use one-sided differences inside `speed_window_ut`,
and never treat a sign change caused only by the step as a crossing).

## `POST /v1/positions` with `derivatives: 2`

Extra request fields: `derivatives` (1 = unchanged response, default; 2 = add
derivatives), `derivative_step` (days, 1e-4..0.5, default 0.01). With
`derivatives: 2`, instants x bodies is limited to 100 000.

The response keeps `ephemeris`, `positions` and `errors` exactly as before and
adds:

```json
"derivatives": {
  "version": "positions_derivatives_v1",
  "coordinate": "ecliptic longitude",            // "right ascension" when equatorial=true
  "methods": {...},                              // sources and formulas, see below
  "bodies": {
    "true_node": {
      "step_days": 0.01,
      "points": [[speed, speed_difference, acceleration, "ok" | "inconsistent"], ...],
      "checks": {"<index>": {...details for inconsistent points...}}
    }}}
```

| field | source | estimate | definition |
| --- | --- | --- | --- |
| `speed` | `library` | no | first-coordinate speed returned by the ephemeris library, identical to `positions[body][i][3]` |
| `speed_difference` | `central_difference` | **yes** | (x(t+h) − x(t−h)) / 2h of the longitude (angle unwrapped) |
| `acceleration` | `central_difference` | **yes** | (v(t+h) − v(t−h)) / 2h of the library speed, deg/day² |
| `quality` | consistency checks | — | `ok` when both checks pass, otherwise `inconsistent` |

Checks (heuristics, not proofs):

* speed: |speed − speed_difference| ≤ 1e-5 + 2e-5·|speed| deg/day
* acceleration: |acceleration − (x(t+h) − 2x(t) + x(t−h))/h²| ≤ 5e-3 + 1e-2·|acceleration| deg/day²

For an inconsistent point, `checks[index]` lists the failed checks, the
differences, and second-order one-sided speed estimates on each side
(steps 5e-4 d and 1e-3 d). A side is `self_consistent` when its two estimates
agree within the speed tolerance. When exactly one side is self-consistent its
value is given as `speed_alternative` (`speed_alternative_source` =
`one_sided_difference_left|right`, always an estimate); when both are and agree,
their mean; otherwise `null`. **Values are never replaced**: `speed` stays the
library value.

Cost: three library evaluations per instant and body (t−h, t, t+h), twelve more
for an inconsistent point.

Known behaviour this exposes (see `scripts/true_node_probe.py`):

* True node: the library builds the osculating node from the Moon's position and
  velocity. The compressed lunar ephemeris is a Chebyshev series per segment of
  27.5545514 days whose velocity is not continuous at segment starts, so the node
  longitude has a step at every segment start (1800–2400: median 0.05″, max 0.52″),
  and the library's node speed, a quadratic fit through t ± 1e-4 d, is wrong when
  that stencil straddles a step (errors up to ~0.57 deg/day within ±8.6 s of every
  segment start). These points are reported `inconsistent`; the steps in position
  remain (they are part of the model, not smoothed).
* The library's speed is not exactly the derivative of the library's apparent
  longitude: the difference is up to ~1e-4 deg/day for the Moon and ~1e-5 for
  Mercury and vanishes with the true-position flag (light-time handling). Both
  values are returned so the caller can choose.
* Near a planet's superior conjunction the apparent position includes solar light
  deflection, which changes quickly within a few hours; derivative estimates there
  can be `inconsistent` with the default step.

## `POST /v1/roots`

```json
{"jobs": [
   {"id": "a", "kind": "longitude", "a": "sun", "lon": 0.0, "angle": 0.0, "t0": 2461119.5, "t1": 2461121.5, "tol": 1e-7},
   {"id": "b", "kind": "separation", "a": "moon", "b": "sun", "angle": 90, "t0": ..., "t1": ...},
   {"id": "c", "kind": "speed", "a": "mercury", "t0": ..., "t1": ..., "speed_source": "central_difference"},
   {"id": "d", "kind": "relative_speed", "a": "mars", "b": "venus", "t0": ..., "t1": ...}],
 "deadline_ms": 10000}
```

| kind | function F(t) | unit of residual |
| --- | --- | --- |
| `longitude` | U_a(t) − lon − angle, solved for a multiple of 360 | deg |
| `separation` | U_a(t) − U_b(t) − angle, solved for a multiple of 360 | deg |
| `speed` | speed of a | deg/day |
| `relative_speed` | speed of a − speed of b | deg/day |

* `angle` is signed and taken modulo 360 (`-90` and `270` are the same target).
  Swapping `a` and `b` and negating `angle` gives the same root with the opposite
  `direction`.
* Unwrapping: for `longitude` and `separation` the bracket is sampled every
  2 days (and at both ends); successive samples move by far less than 180°, so
  U(t) = U(sample) + wrap180(x(t) − x(sample)) is continuous across 0/360.
  After unwrapping, **exactly one** multiple of 360 must lie between F(t0) and
  F(t1), else the job fails with `invalid_bracket` (no sign change, or more than
  one cycle in the bracket: split it).
* `speed_source`: `library` (default) or `central_difference` (step 1 minute, an
  estimate; matches the derivative of the returned longitude).
* `tol`: final bracket width in days (1e-9..1, default 1e-7 ≈ 0.0086 s);
  `max_iter` ≤ 200 (default 100).
* Solver: guarded Newton (derivative = library speed, for the angular kinds) with a
  deliberate overshoot of tol/2 to close the bracket, otherwise Illinois false
  position, and bisection whenever the bracket fails to halve in three steps.
  The returned root is always inside a bracket with a verified sign change.

Response:

```json
{"version": "roots_v1", "ephemeris": "swiss", "status": "complete" | "deadline_exceeded",
 "elapsed_ms": 1.2, "evaluations": 42,
 "results": [{"id": "a", "kind": "longitude", "jd_ut": 2461120.1152518, "utc": "2026-03-20T14:45:57.755Z",
              "bracket": [lo, hi], "residual": 1.7e-10, "residual_unit": "deg", "tolerance_days": 1e-7,
              "iterations": 3, "evaluations": 8, "converged": true, "direction": 1, "target": 0.0,
              "quality": "ok", "error": null}]}
```

* `converged` is true only when the final bracket is not wider than `tol` (or F
  is exactly zero). Otherwise `error: "not_converged"`, `quality: "not_converged"`,
  and the best estimate and current bracket are still returned.
* `quality: "discontinuity_suspected"` (angular kinds): the bracket converged but
  the residual is more than ten times what the derivative allows, i.e. F jumps
  across zero inside the final bracket (for example a true-node step).
* `direction`: +1 when F increases through the root, −1 when it decreases.
* `target`: the unwrapped multiple of 360 that was solved for.
* Per-job errors, isolated from the other jobs: `invalid_bracket` (with `detail`
  and `endpoint_values`), `calc_error` (unknown body, missing `b` or `lon`,
  library error), `not_converged`, `deadline_exceeded`.
* Limits: at most 2000 jobs, brackets up to 3660 days, `deadline_ms` ≤ 60000.
  The deadline is checked before every function evaluation; jobs not finished in
  time return `deadline_exceeded` and the response `status` is
  `deadline_exceeded` with all finished results included. This is the only
  cancellation mechanism.

## Tests

`tests/test_experimental.py`: unchanged default responses, capabilities, the
derivative fields and labels, the true-node flag, limits, longitude roots across
0/360, separations in both directions and across the wrap, station and
relative-speed roots, invalid brackets, non-convergence, request limits, and the
deadline with partial results.

`tests/test_ephemeris_source.py`: healthy health fields, the `/v1/ephemeris`
report, strict requests (same values plus a report), out-of-range errors on every
endpoint, the fallback report on requests without the parameter, explicit Moshier,
cache isolation, the explicit `eclipse_before_moshier` option, fresh threads
without `SE_EPHE_PATH` (with a control that reproduces the 0.1.0 fallback), and the
health probe against results in many threads.

`tests/test_ephemeris_server.py` (real uvicorn processes): default `./ephe`
without `SE_EPHE_PATH` under 96 concurrent requests, missing data path, missing
lunar file, a one-bit change in a data file (checksum), and a file replaced after
start-up.

`tests/test_segments_and_files.py`: segment constants from the file header, the
node step exactly at the marked instant and the library speed window, request
limits, the manifest, directory verification, and the fetch tool (pinned files
accepted from a mirror, a tampered file rejected and removed, unknown set).

`tests/test_api.py::test_reference_positions_and_cusps`: every difference from
`tests/reference.json` (captured with 0.1.0, one fresh thread per request) must be
reproduced exactly by a first-computation thread and match the steady value now
returned; any other difference fails.
