# Doppler TLE backtest

Can a TLE fitted from Doppler track Electra better than the CelesTrak TLE the
stations already have? These two scripts answer that against real CelesTrak
element sets.

The error metric is along-track offset in seconds of flight: how early or late
the satellite arrives against the truth orbit. This is the same as the pass
timing error at AOS to within a second. Truth is the CelesTrak set whose epoch
is nearest the evaluation time and later than the fit cutoff.

## Scripts

`doppler_vs_celestrak.py` replays the TinyGS per-station `frequency_error`
archive. For each cutoff time T it takes the newest CelesTrak set at least
`--ref-age-h` older than T as the reference, fits `dM,dn` with
`fit_tle.sigma_clip_fit` on observations in the last `--window-h` hours, and
compares both the reference and the fit with truth at T + 0 h to T + 7 d.

```sh
python backtest/doppler_vs_celestrak.py \
  --details <tinygs-archive>/electra/details \
  --tles electra-tles.txt --window-h 72 --ref-age-h 168 --sign -1
```

`sim_own_stations.py` asks what our own two stations would give if the ground
radio logged a frequency offset for every frame. It synthesizes frames every
10 s above 10° elevation at Borrego and TXST from a real CelesTrak orbit, adds
a random bias per pass (±2 kHz) and white noise, and fits the same way. This is
a model: the truth orbit is SGP4 itself, so it shows the best case.

```sh
python backtest/sim_own_stations.py --tles electra-tles.txt \
  --ref-age-h 72 --window-h 24 --noise-hz 50
```

## Results (2026-12-12)

Data: 1,208 TinyGS packets with 4,822 station receptions, 2026-10-06 to
10-28 (the archive stops there). 94 CelesTrak Electra sets, 08-26 to 12-10.
Values are |along-track error| in seconds, median / p90.

### TinyGS Doppler, measured (October)

| Reference age at T | Window | Age 0: CelesTrak | Age 0: fit | +24 h: CelesTrak | +24 h: fit |
|---|---|---|---|---|---|
| ≥ 0 h (newest set) | 48 h | 0.1 / 1.0 | 6.0 / 24 | 0.7 / 4.2 | 11 / 45 |
| ≥ 48 h | 72 h | 2.1 / 9.0 | 5.7 / 24 | 6.2 / 20 | 8.6 / 27 |
| ≥ 72 h | 72 h | 5.9 / 21 | 6.7 / 20 | 15 / 33 | 10 / 19 |
| ≥ 120 h | 72 h | 27 / 55 | 7.1 / 18 | 37 / 74 | 11 / 23 |
| ≥ 168 h | 72 h | 51 / 70 | 7.1 / 23 | 56 / 91 | 13 / 24 |

The TinyGS fit has a floor of about 6-7 s median and 20 s p90. It is worse
than any CelesTrak set younger than about 2 days and better than any set older
than about 3 days. Other windows (24 h, 48 h, 120 h) and fitting `dM` alone
land in the same range.

### Own stations with a frequency-offset log, simulated (Nov 15 to Dec 10 orbits)

| Reference age | Noise | Age 0: CelesTrak | Age 0: fit | +24 h: CelesTrak | +24 h: fit |
|---|---|---|---|---|---|
| ≥ 30 h | 50 Hz | 1.6 / 7.4 | 0.3 / 1.4 | 5.3 / 19 | 2.4 / 9.7 |
| ≥ 72 h | 50 Hz | 11 / 39 | 0.5 / 1.8 | 23 / 68 | 4.5 / 13 |
| ≥ 72 h | 300 Hz | 11 / 39 | 1.2 / 3.6 | 23 / 68 | 5.3 / 15 |
| ≥ 168 h | 50 Hz | 61 / 151 | 0.8 / 2.4 | 73 / 198 | 7.9 / 16 |
| ≥ 72 h, Dec 1-10 only | 50 Hz | 13 / 41 | 0.8 / 2.1 | 28 / 75 | 7.8 / 13 |

The fit error grows quickly after the cutoff, because `dn` from one day of data
does not fix the drag model. A fitted TLE needs a refit every day.

## Data gaps

- The TinyGS detail fetch stopped on 2026-10-28. The packet list the scraper
  still saves has no per-station frequency error.
- TinyGS has had no Electra frames since 2026-12-09 15:41Z.
- Neither GRC v1 nor v2 logs a frequency offset per frame. The SX1276 has a
  documented frequency-error register (0x28-0x2A in LoRa mode). The SX126x has
  an undocumented one that RadioLib reads in `getFrequencyError`.

## Shadow fit

`scripts/shadow_fit.sh REF DETAILS_DIR OUT_ROOT` runs the fit for real. It
fits `dM,dn` on the last 3 days of details from the CelesTrak TLE the
stations hold, writes `OUT_ROOT/fits/<stamp>/` and `OUT_ROOT/latest.tle`, and
then `tinygs_tle/score_fits.py` scores every earlier fit against that TLE in
`OUT_ROOT/score.tsv`. Each row has `fit_s` (the fit's along-track error) and
`ref_s` (the error of the CelesTrak set it started from). The fit should
replace CelesTrak only once `fit_s` is reliably below `ref_s`.
