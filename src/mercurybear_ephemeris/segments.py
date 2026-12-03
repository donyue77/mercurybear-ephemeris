"""Segment boundaries of the compressed lunar data file and the true-node discontinuities they cause.

The lunar file stores the Moon as one Chebyshev series per segment of fixed length. Position is continuous across a
segment boundary only to the fit tolerance and velocity is not constrained at all. The true (osculating) node is built
from the Moon's position and velocity, so its longitude has a small step at every boundary; the library's node speed
(a quadratic through t - 1e-4 d, t, t + 1e-4 d) is wrong while that stencil straddles a step.

Numbers only:
  segment_start_tt   tfstart + n * dseg of the Moon in the file header (TT; read from the file, not fitted)
  node_step_ut       the instant at which the node longitude steps: the node at TT instant T uses the Moon at
                     T - light time, so T = segment start + light time; UT = T - delta T
  node_step_arcsec   right-side minus left-side linear extrapolation of the node longitude at node_step_ut
  speed_window_ut    instants whose library node speed uses positions on both sides of the step
                     (node_step_ut +- 1e-4 d plus a margin)

Nothing here smooths or replaces a value; the markers tell a caller where a continuous model does not hold.
"""
from __future__ import annotations

import os
import struct

import swisseph as swe

from . import core

VERSION = "lunar_segments_v1"
NODE_STENCIL_DAYS = 1e-4            # half-width of the library's node-speed stencil (NODE_CALC_INTV of the library)
WINDOW_MARGIN_DAYS = 2e-6
AU_LIGHT_DAYS = 149597870.700 / 299792.458 / 86400.0
MAX_SPAN_DAYS = 3660.0
_TEST_ENDIAN = 0x616263


def read_lunar_constants(path: str) -> dict:
    """File-level and Moon constants from the header of a semo_*.se1 file: DE number, file range, and for the Moon
    the segment start, end and length, and the number of Chebyshev coefficients per segment."""
    with open(path, "rb") as f:
        data = f.read(4096)
    pos = 0
    for _ in range(3):                                   # version, file name, copyright lines (CR LF terminated)
        pos = data.index(b"\r\n", pos) + 2
    for end in ("<", ">"):
        if struct.unpack_from(end + "i", data, pos)[0] == _TEST_ENDIAN:
            break
    else:
        raise ValueError("not a Swiss Ephemeris data file (byte-order test failed)")
    i32, f64, i16 = end + "i", end + "d", end + "h"
    p = pos + 4
    flen = struct.unpack_from(i32, data, p)[0]
    denum = struct.unpack_from(i32, data, p + 4)[0]
    tfstart, tfend = struct.unpack_from(end + "2d", data, p + 8)
    p += 24
    nplan = struct.unpack_from(i16, data, p)[0]
    nb = 2
    if nplan > 256:
        nb, nplan = 4, nplan % 256
    p += 2
    ipl = [struct.unpack_from(i16 if nb == 2 else i32, data, p + k * nb)[0] for k in range(nplan)]
    p += nb * nplan + 4                                  # planet numbers, CRC
    p += 5 * 8                                           # general constants
    if ipl[0] != 1:
        raise ValueError(f"first body in file is {ipl[0]}, not the Moon")
    p += 4                                               # index position
    iflg, ncoe = data[p], data[p + 1]
    p += 2 + 4                                           # flags, number of coefficients, normalisation
    moon = struct.unpack_from(end + "10d", data, p)
    return {"file_length": flen, "actual_length": os.path.getsize(path), "jpl_de": denum, "file_start_tt": tfstart,
            "file_end_tt": tfend, "bodies": ipl, "moon_start_tt": moon[0], "moon_end_tt": moon[1],
            "segment_days": moon[2], "coefficients_per_segment": ncoe, "flags": iflg}


def _node_lon(t_ut: float) -> float:
    return core.calc(t_ut, "true_node")[0]


def node_step_ut(segment_start_tt: float) -> float:
    dist = core.calc(segment_start_tt - core.deltat(segment_start_tt), "moon")[2]      # geocentric distance, AU
    T = segment_start_tt + dist * AU_LIGHT_DAYS
    return T - swe.deltat(T - swe.deltat(T))


def node_step(t_ut: float, eps: float = 2e-6) -> float:
    """Right minus left linear extrapolation of the node longitude to t_ut (degrees)."""
    l1, l2 = _node_lon(t_ut - eps), _node_lon(t_ut - 2 * eps)
    r1, r2 = _node_lon(t_ut + eps), _node_lon(t_ut + 2 * eps)
    return ((2 * r1 - r2) - (2 * l1 - l2) + 180.0) % 360.0 - 180.0


def lunar_segments(start_ut: float, end_ut: float, measure: bool = True) -> dict:
    """Boundaries of the lunar file's segments whose node step falls in [start_ut, end_ut]."""
    if not end_ut > start_ut:
        raise core.CalcError("end must be after start")
    if end_ut - start_ut > MAX_SPAN_DAYS:
        raise core.CalcError(f"at most {MAX_SPAN_DAYS} days per request")
    path = os.path.join(core.EPHE_PATH, "semo_18.se1")
    c = core.current()
    if c is not None:
        c.check_range(start_ut, "lunar_segments")
        c.check_range(end_ut, "lunar_segments")
    if not os.path.exists(path):
        raise core.SourceError("source_unavailable", "lunar data file semo_18.se1 not present", 503)
    k = read_lunar_constants(path)
    t0, d = k["moon_start_tt"], k["segment_days"]
    # light time (~1.3 s) and delta T (~1 min) shift the step by much less than a segment
    n_lo = max(1, int((start_ut + core.deltat(start_ut) - t0) // d) - 1)
    n_hi = int((end_ut + core.deltat(end_ut) - t0) // d) + 1
    rows = []
    for n in range(n_lo, n_hi + 1):
        tb = t0 + n * d
        if tb >= k["moon_end_tt"]:
            break
        tu = node_step_ut(tb)
        if not start_ut <= tu <= end_ut:
            continue
        row = {"index": n, "segment_start_tt": tb, "node_step_ut": tu,
               "speed_window_ut": [tu - NODE_STENCIL_DAYS - WINDOW_MARGIN_DAYS, tu + NODE_STENCIL_DAYS + WINDOW_MARGIN_DAYS]}
        if measure:
            s = node_step(tu)
            row.update(node_step_deg=s, node_step_arcsec=s * 3600, node_lon_ut=_node_lon(tu))
        rows.append(row)
    return {"version": VERSION, "file": {"name": "semo_18.se1", **k},
            "method": {"segment_start": "moon_start_tt + index * segment_days, both read from the file header",
                       "node_step_ut": "segment start + light time (Moon distance) - delta T",
                       "node_step": "right minus left linear extrapolation, eps 2e-6 d" if measure else None,
                       "speed_window": f"library node speed uses t +- {NODE_STENCIL_DAYS} d; margin {WINDOW_MARGIN_DAYS} d"},
            "boundaries": rows}
