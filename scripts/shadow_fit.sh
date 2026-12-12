#!/usr/bin/env bash
# Shadow Doppler fit for Electra. Fits dM,dn on the last 3 days of TinyGS
# packet details, starting from the CelesTrak TLE the stations hold, then
# scores every earlier fit against that TLE. Nothing here is read by a station.
#
#   scripts/shadow_fit.sh REF DETAILS_DIR OUT_ROOT
#
# REF is a CelesTrak TLE (2/3-line or gpredict .sat). Writes
# OUT_ROOT/fits/<UTC stamp>/{ref.tle,69795-doppler.tle,fit_report.*},
# OUT_ROOT/latest.tle and OUT_ROOT/score.tsv. A run with too few
# observations writes no fit directory and still scores the earlier fits.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PY="${TINYGS_PYTHON:-python3}"
ref=$1 details=$2 root=$3

dir="$root/fits/$(date -u +%Y%m%dT%H%MZ)"
mkdir -p "$dir"
grep -hoE '^(TLE1=|TLE2=)?[12] [0-9].*' "$ref" | sed 's/^TLE[12]=//' >"$dir/ref.tle"
"$PY" "$REPO/tinygs_tle/fit_tle.py" --details-dir "$details" --out "$dir" \
  --ref-tle "$dir/ref.tle" --fit dM,dn --since-days 3 --min-obs 30 \
  --output-stem 69795-doppler --name "PROVES ELECTRA (DOPPLER FIT)"
if [[ -f $dir/fit_report.json ]]; then
  cp "$dir/69795-doppler.tle" "$root/latest.tle"
else
  rm -rf "$dir"
fi
"$PY" "$REPO/tinygs_tle/score_fits.py" --fits-root "$root/fits" --truth "$ref" --out "$root/score.tsv"
