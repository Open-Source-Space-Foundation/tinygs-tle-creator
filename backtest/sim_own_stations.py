"""Simulate a Doppler fit from our own two stations (Borrego, TXST) logging a
per-frame frequency offset, against real CelesTrak Electra TLEs.

Truth orbit = the CelesTrak TLE nearest each cutoff T (propagated). Reference =
the newest CelesTrak TLE at least --ref-age-h older than T. Synthetic frames
every --cadence-s while truth elevation > 10 deg, fe = Doppler + station bias
(fixed per station per pass, +-2 kHz) + white noise --noise-hz.
"""

import argparse
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tinygs_tle"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fit_tle as F
from doppler_vs_celestrak import along_track_s, load_tles

STATIONS = {"borrego": (33.2128, -116.402, 0.3), "txst": (29.888, -97.941, 0.2)}


def elev(sat, jd, r_ecef):
    jd0 = math.floor(jd - 0.5) + 0.5
    _e, r, _ = sat.sgp4(jd0, jd - jd0)
    rs = F.ecef_to_teme(r_ecef, jd)
    d = np.asarray(r) - rs
    up = rs / np.linalg.norm(rs)
    return math.degrees(math.asin(np.dot(d, up) / np.linalg.norm(d)))


def synth(truth, jd_a, jd_b, cadence_s, noise, rng, stations):
    obs = []
    step = 30 / 86400
    for name in stations:
        lat, lon, alt = STATIONS[name]
        r_ecef = F.geodetic_to_ecef(lat, lon, alt)
        jd = jd_a
        npass = 0
        while jd < jd_b:
            if elev(truth, jd, r_ecef) > 10:
                npass += 1
                bias = rng.uniform(-2000, 2000)
                while jd < jd_b and elev(truth, jd, r_ecef) > 10:
                    jd0 = math.floor(jd - 0.5) + 0.5
                    obs.append(
                        {
                            "t": (jd - 2440587.5) * 86400,
                            "jd": jd0,
                            "fr": jd - jd0,
                            "station": f"{name}-{npass}",
                            "r_ecef": r_ecef,
                            "bias": bias,
                        }
                    )
                    jd += cadence_s / 86400
            jd += step
    if not obs:
        return obs
    dop = F.predicted_doppler_hz(truth, obs)
    for o, d in zip(obs, dop):
        o["fe"] = float(d + o["bias"] + rng.normal(0, noise))
    return obs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--tles",
        required=True,
        help="CelesTrak Electra TLE history, any number of 2-line sets",
    )
    ap.add_argument("--ref-age-h", type=float, default=72)
    ap.add_argument("--window-h", type=float, default=24)
    ap.add_argument("--cadence-s", type=float, default=10)
    ap.add_argument("--noise-hz", type=float, default=50)
    ap.add_argument("--stations", default="borrego,txst")
    ap.add_argument("--fit", default="dM,dn")
    ap.add_argument("--since", type=float, default=2461345.5)  # 2026-11-15
    args = ap.parse_args()
    rng = np.random.default_rng(1)
    tles = load_tles(args.tles)
    hs = [0, 24, 48, 72]
    res_ref = {h: [] for h in hs}
    res_fit = {h: [] for h in hs}
    nobs = []
    for i, (ep, _, _, truth) in enumerate(tles):
        if ep < args.since:
            continue
        refs = [x for x in tles if x[0] <= ep - args.ref_age_h / 24]
        if not refs:
            continue
        ref = refs[-1][3]
        obs = synth(
            truth,
            ep - args.window_h / 24,
            ep,
            args.cadence_s,
            args.noise_hz,
            rng,
            args.stations.split(","),
        )
        if len(obs) < 10:
            continue
        nobs.append(len(obs))
        try:
            r, _st, b, _work, _rej = F.sigma_clip_fit(
                ref, obs, args.fit.split(","), +1, min_station_obs=5
            )
        except SystemExit:
            continue
        fitsat = F.build_satrec(ref, dict(zip(args.fit.split(","), r.x)))
        for h in hs:
            jd = ep + h / 24
            later = [x for x in tles if x[0] >= ep]
            tr = min(later, key=lambda x: abs(x[0] - jd))
            if abs(tr[0] - jd) > 0.75:
                continue
            res_ref[h].append(abs(along_track_s(ref, tr[3], jd)))
            res_fit[h].append(abs(along_track_s(fitsat, tr[3], jd)))
    print(
        f"own stations {args.stations}, ref age >= {args.ref_age_h} h, window {args.window_h} h, "
        f"cadence {args.cadence_s} s, noise {args.noise_hz} Hz, obs/fit median {int(np.median(nobs))}"
    )
    for h in hs:
        a, b = np.array(res_ref[h]), np.array(res_fit[h])
        if len(a):
            print(
                f"  +{h:3d} h n={len(a):2d}  ref {np.median(a):6.1f} {np.percentile(a, 90):6.1f}   "
                f"fit {np.median(b):6.2f} {np.percentile(b, 90):6.2f}"
            )


if __name__ == "__main__":
    main()
