#!/usr/bin/env bash
# One paced batch of TinyGS station profile pages for the stations that decoded
# Electra (tinygs_station_batch.py): at most TINYGS_STATIONS_MAX_PER_RUN pages
# (default 5, hard cap 25), one a minute at the fastest. Shares the details
# batch's lockfile, so the two never run at once. Nothing here is scheduled;
# it runs only when a human dispatches it.
#
# Queue source: Electra packet details on the data volume plus, when set, the
# archive clone's copy (TINYGS_ARCHIVE_CLONE). Profiles land in
# $ROOT/electra/stations/ and are write-once. While the URL template is unverified
# (tinygs_station_profile.TEMPLATE_VERIFIED) they go to stations/_pilot/ and count as not cached.
#
# Pages load anonymously. The login (TINYGS_AUTH_STATE) is used only with TINYGS_STATIONS_USE_AUTH=1;
# whether a station page needs it is a pilot question. The shared .challenge-backoff (also set by the
# Electra scraper) blocks the run for 24 h. _pilot and _list captures stay on the volume (cloud.sh
# never archives them); read a pilot's JSON key paths in the job log.
#
# Exit: tinygs_station_batch.py's exit code (1 stopped on a challenge, 5 stopped on another failure,
# 4 refused inside a back-off window or past the daily cap, nothing loaded), 3 drive missing.
{ # whole script parsed before it runs
set -euo pipefail
JOB=stations
# shellcheck source=scripts/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/lib.sh"

MAX_PER_RUN="${TINYGS_STATIONS_MAX_PER_RUN:-5}"
SPACING_S="${TINYGS_STATIONS_SPACING_S:-60}"
KEY=electra

guard
start_job_log stations

if [[ -n "$(find "$ROOT/.challenge-backoff" -mmin -1440 2>/dev/null)" ]]; then
  log "stations: .challenge-backoff is under 24 h old, not loading station pages"
  exit 4
fi

log "=== stations start root=$ROOT"
mkdir -p "$ROOT/$KEY/details" "$ROOT/$KEY/stations"
args=(--details-dir "$ROOT/$KEY/details" --out-dir "$ROOT/$KEY/stations"
  --state "$ROOT/.stations_state.json" --lockfile "$ROOT/.details_batch.lock"
  --max-per-run "$MAX_PER_RUN" --spacing-s "$SPACING_S")
if [[ -n "${TINYGS_ARCHIVE_CLONE:-}" && -d "$TINYGS_ARCHIVE_CLONE/$KEY" ]]; then
  args+=(--details-dir "$TINYGS_ARCHIVE_CLONE/$KEY/details" --seen-dir "$TINYGS_ARCHIVE_CLONE/$KEY/stations")
fi
[[ -n "${TINYGS_STATIONS_LIST_PAGE:-}" ]] && args+=(--list-page "$TINYGS_STATIONS_LIST_PAGE")
[[ -n "${TINYGS_STATIONS_URL_TEMPLATE:-}" ]] && args+=(--url-template "$TINYGS_STATIONS_URL_TEMPLATE")

before="$(find "$ROOT/$KEY/stations" -type f -name '*.json' | wc -l | tr -d ' ')"
rc=0
[[ "${TINYGS_STATIONS_USE_AUTH:-}" == 1 ]] || AUTH_ARGS=()
py tinygs_station_batch.py "${args[@]}" ${AUTH_ARGS[@]+"${AUTH_ARGS[@]}"} || rc=$?
after="$(find "$ROOT/$KEY/stations" -type f -name '*.json' | wc -l | tr -d ' ')"

ok=false
[[ $rc -eq 0 ]] && ok=true
write_atomic "$ROOT/status/stations.json" <<EOS
{"job":"stations","time_utc":"$(utc_iso)","ok":$ok,"exit_code":$rc,"stations_before":$before,"stations_after":$after,"new_stations":$((after - before))}
EOS

log "=== stations end rc=$rc new_stations=$((after - before))"
summary "rc=$rc new_stations=$((after - before))"
exit "$rc"
}
