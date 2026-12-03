# Experimental API (branch `claude/quirky-brahmagupta-t14s3y`)

Status: **experimental, not released, not deployed.** Everything below is opt-in.
Requests that do not use these features receive the same responses as version
0.1.0 (byte for byte; `GET /v1/health` keeps its fields). The service version
string is unchanged; feature availability is announced by `GET /v1/capabilities`.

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
     "speed_sources": ["library", "central_difference"], "central_difference_step_days": 0.0006944444444444445}}}
```

Older servers ignore unknown request fields, so a client must check
`/v1/capabilities` (or the presence of the `derivatives` key in the response)
before relying on a feature.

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
