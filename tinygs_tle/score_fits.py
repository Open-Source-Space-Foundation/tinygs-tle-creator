#!/usr/bin/env python3
"""Score past Doppler fits against a newer CelesTrak TLE.

Usage:
    score_fits.py --fits-root DIR --truth FILE [--out DIR/score.tsv]

Each fit directory under --fits-root holds the fit TLE (`*.tle` other than
`ref.tle`), `ref.tle` (the CelesTrak set the fit started from) and
`fit_report.json`. For every fit whose data ends before the truth epoch, this
propagates the fit and its reference to the truth epoch and writes the
along-track offset of each from truth, in seconds (+ = predicted ahead).
`ref_s` is the CelesTrak-only baseline the fit has to beat.

Rows are keyed by (fit, truth epoch) and kept across runs, so the file grows
by one row per fit per new CelesTrak epoch.
"""

import argparse
import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sgp4.api import Satrec

FIELDS = [
    "fit",
    "data_end_utc",
    "truth_epoch_utc",
    "age_h",
    "ref_age_h",
    "fit_s",
    "ref_s",
]


def read_tle(path):
    lines = [ln.strip() for ln in Path(path).read_text().splitlines() if ln.strip()]
    if any(ln.startswith("TLE1=") for ln in lines):  # gpredict .sat
        kv = dict(ln.split("=", 1) for ln in lines if "=" in ln)
        l1, l2 = kv["TLE1"], kv["TLE2"]
    else:
        l1, l2 = [ln for ln in lines if ln[:2] in ("1 ", "2 ")][:2]
    return Satrec.twoline2rv(l1, l2)


def epoch_jd(sat):
    return sat.jdsatepoch + sat.jdsatepochF


def jd_iso(jd):
    return datetime.fromtimestamp(
        (jd - 2440587.5) * 86400.0, tz=timezone.utc
    ).isoformat(timespec="minutes")


def along_track_s(pred, truth, jd):
    """Along-track offset of `pred` from `truth` at `jd`, in seconds of flight."""
    jd0 = math.floor(jd - 0.5) + 0.5
    e1, r1, _ = pred.sgp4(jd0, jd - jd0)
    e2, r2, v2 = truth.sgp4(jd0, jd - jd0)
    if e1 or e2:
        return float("nan")
    v2 = np.asarray(v2)
    speed = np.linalg.norm(v2)
    return float(np.dot(np.asarray(r1) - np.asarray(r2), v2 / speed) / speed)


def iso_to_jd(iso):
    return datetime.fromisoformat(iso).timestamp() / 86400.0 + 2440587.5


def score(fit_dir, truth):
    """One score row for `fit_dir`, or None if its data ends after the truth epoch."""
    report = json.loads((fit_dir / "fit_report.json").read_text())
    data_end = iso_to_jd(report["data_span_utc"][1])
    t = epoch_jd(truth)
    if t <= data_end:
        return None
    fit_tle = next(p for p in sorted(fit_dir.glob("*.tle")) if p.name != "ref.tle")
    fit, ref = read_tle(fit_tle), read_tle(fit_dir / "ref.tle")
    return {
        "fit": fit_dir.name,
        "data_end_utc": jd_iso(data_end),
        "truth_epoch_utc": jd_iso(t),
        "age_h": f"{(t - data_end) * 24:.1f}",
        "ref_age_h": f"{(t - epoch_jd(ref)) * 24:.1f}",
        "fit_s": f"{along_track_s(fit, truth, t):+.1f}",
        "ref_s": f"{along_track_s(ref, truth, t):+.1f}",
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fits-root", required=True, type=Path)
    ap.add_argument(
        "--truth", required=True, help="newest CelesTrak TLE (.tle or gpredict .sat)"
    )
    ap.add_argument(
        "--out", type=Path, help="score TSV (default: <fits-root>/score.tsv)"
    )
    args = ap.parse_args()
    out = args.out or args.fits_root / "score.tsv"
    truth = read_tle(args.truth)

    rows = {}
    if out.exists():
        with out.open() as f:
            for r in csv.DictReader(f, delimiter="\t"):
                rows[(r["fit"], r["truth_epoch_utc"])] = r
    added = 0
    for fit_dir in sorted(
        p for p in args.fits_root.iterdir() if (p / "fit_report.json").exists()
    ):
        r = score(fit_dir, truth)
        if r and (r["fit"], r["truth_epoch_utc"]) not in rows:
            rows[(r["fit"], r["truth_epoch_utc"])] = r
            added += 1
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, FIELDS, delimiter="\t")
        w.writeheader()
        for key in sorted(rows):
            w.writerow(rows[key])
    print(f"score: {added} new rows, {len(rows)} total -> {out}")


if __name__ == "__main__":
    main()
