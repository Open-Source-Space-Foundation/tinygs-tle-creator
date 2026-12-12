"""Backtest: Doppler-fit TLE (TinyGS frequency_error) vs CelesTrak TLEs.

For each cutoff T: reference = newest CelesTrak TLE with epoch <= T - ref_age.
Fit dM,dn (and optionally ndot proxy via bstar) on TinyGS obs in [T-W, T].
Truth = CelesTrak TLE with epoch nearest the evaluation time t (must be after T).
Error = along-track offset of prediction vs truth, in seconds of flight.
"""

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tinygs_tle"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fit_tle as F
from sgp4.api import Satrec


def load_tles(path):
    with open(path) as fh:
        L = [ln.rstrip() for ln in fh if ln.startswith(("1 ", "2 "))]
    out = []
    for a, b in zip(L[0::2], L[1::2]):
        s = Satrec.twoline2rv(a, b)
        ep = s.jdsatepoch + s.jdsatepochF
        out.append((ep, a, b, s))
    out.sort(key=lambda x: x[0])
    # dedupe identical epochs
    ded = []
    for x in out:
        if ded and abs(ded[-1][0] - x[0]) < 1e-6:
            continue
        ded.append(x)
    return ded


def jd_of(dt):
    return F.jday(
        dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second + dt.microsecond / 1e6
    )


def unix_to_jd(t):
    return t / 86400.0 + 2440587.5


def along_track_s(pred, truth, jd):
    jd0, fr = math.floor(jd - 0.5) + 0.5, jd - (math.floor(jd - 0.5) + 0.5)
    e1, r1, _v1 = pred.sgp4(jd0, fr)
    e2, r2, v2 = truth.sgp4(jd0, fr)
    if e1 or e2:
        return float("nan")
    r1, r2, v2 = map(np.asarray, (r1, r2, v2))
    u = v2 / np.linalg.norm(v2)
    return float(np.dot(r1 - r2, u) / np.linalg.norm(v2))  # +ve = prediction ahead


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--details",
        required=True,
        help="TinyGS details dir (tinygs-archive electra/details)",
    )
    ap.add_argument(
        "--tles",
        required=True,
        help="CelesTrak Electra TLE history, any number of 2-line sets",
    )
    ap.add_argument("--window-h", type=float, default=48)
    ap.add_argument(
        "--ref-age-h", type=float, default=0, help="min age of the reference TLE at T"
    )
    ap.add_argument("--fit", default="dM,dn")
    ap.add_argument("--sign", type=int, default=0)
    ap.add_argument("--step-h", type=float, default=12)
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    tles = load_tles(args.tles)
    obs_all, _ = F.load_observations(args.details)
    obs_all.sort(key=lambda o: o["t"])
    t0, t1 = obs_all[0]["t"], obs_all[-1]["t"]
    fit_params = args.fit.split(",")
    horizons_h = [0, 12, 24, 48, 72, 120, 168]

    # resolve sign once on the full set using the nearest TLE as reference
    sign = args.sign
    if not sign:
        mid = (t0 + t1) / 2
        ref = min(tles, key=lambda x: abs(x[0] - unix_to_jd(mid)))[3]
        sl = [o for o in obs_all if abs(o["t"] - mid) < 2 * 86400]
        st = sorted({o["station"] for o in sl})
        cp = F.grid_search_dM(ref, sl, st, +1, n_grid=8)[0]
        cn = F.grid_search_dM(ref, sl, st, -1, n_grid=8)[0]
        sign = +1 if cp < cn else -1
        print(f"sign {sign:+d} (cost +{cp:.3g} / -{cn:.3g})", file=sys.stderr)

    rows = []
    T = t0 + args.window_h * 3600
    while T <= t1:
        jdT = unix_to_jd(T)
        cands = [x for x in tles if x[0] <= jdT - args.ref_age_h / 24]
        if not cands:
            T += args.step_h * 3600
            continue
        ref_ep, _l1, _l2, ref = cands[-1]
        win = [o for o in obs_all if T - args.window_h * 3600 <= o["t"] <= T]
        row = {
            "T": datetime.fromtimestamp(T, timezone.utc).isoformat()[:16],
            "ref_age_h": (jdT - ref_ep) * 24,
            "n_obs": len(win),
            "n_sta": len({o["station"] for o in win}),
        }
        try:
            res, stations, _biases, work, _rej = F.sigma_clip_fit(
                ref, win, fit_params, sign
            )
            deltas = dict(zip(fit_params, res.x))
            fitsat = F.build_satrec(ref, deltas)
            row["rms_hz"] = float(np.sqrt(np.mean(res.fun**2)))
            row["n_used"] = len(work)
            row["passes"] = F.count_passes(work)
            cov = F.covariance(res, len(stations))
            row["sig"] = (
                {p: float(math.sqrt(cov[i, i])) for i, p in enumerate(fit_params)}
                if cov is not None
                else None
            )
        except SystemExit as e:
            row["error"] = str(e)
            fitsat = None
        errs = {}
        for h in horizons_h:
            jd = jdT + h / 24
            future = [x for x in tles if x[0] > jdT]  # truth must postdate the cutoff
            if not future:
                continue
            tr = min(future, key=lambda x: abs(x[0] - jd))
            if abs(tr[0] - jd) > 1.0:
                continue
            e_ref = along_track_s(ref, tr[3], jd)
            e_fit = along_track_s(fitsat, tr[3], jd) if fitsat else float("nan")
            errs[h] = (e_ref, e_fit, (tr[0] - jd) * 24)
        row["err"] = errs
        rows.append(row)
        T += args.step_h * 3600

    print(f"window {args.window_h} h, ref age >= {args.ref_age_h} h, fit {args.fit}")
    print(
        "T                 refage  nobs sta  rms  | "
        + " ".join(f"{'h' + str(h):>13s}" for h in horizons_h)
    )
    for r in rows:
        cells = []
        for h in horizons_h:
            if h in r["err"]:
                a, b, _ = r["err"][h]
                cells.append(f"{a:+6.1f}/{b:+6.1f}")
            else:
                cells.append(" " * 13)
        print(
            f"{r['T']} {r['ref_age_h']:6.1f} {r['n_obs']:5d} {r['n_sta']:3d} {r.get('rms_hz', float('nan')):5.0f} | "
            + " ".join(cells)
        )
    print("summary |err| s (ref / fit): median, p90")
    for h in horizons_h:
        a = np.array([abs(r["err"][h][0]) for r in rows if h in r["err"]])
        b = np.array([abs(r["err"][h][1]) for r in rows if h in r["err"]])
        b = b[~np.isnan(b)]
        if len(a):
            print(
                f"  +{h:3d} h n={len(a):2d}  ref {np.median(a):6.1f} {np.percentile(a, 90):6.1f}   fit {np.median(b):6.1f} {np.percentile(b, 90):6.1f}"
            )
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(
                {"args": vars(args), "sign": sign, "rows": rows},
                fh,
                indent=1,
                default=str,
            )


if __name__ == "__main__":
    main()
