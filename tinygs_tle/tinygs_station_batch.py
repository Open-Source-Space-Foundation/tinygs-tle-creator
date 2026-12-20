#!/usr/bin/env python3
"""Fetch TinyGS station profile pages for stations that decoded Electra, slowly.

The queue is every distinct station (userId, name) in the Electra packet
details (tinygs_packet_detail.py output), skipping reports flagged `test` or
`crc_error`. Order is deterministic and varied: round-robin across radioChip
values and 60-degree longitude bins, so the first few pages of a pilot cover
different receivers and places.

Politeness is enforced in code, not by convention:
  * one worker, one lockfile shared with tinygs_details_batch.py (the two
    never overlap; pass the same --lockfile path);
  * --spacing-s below 60 and --max-per-run above 25 are rejected, not clamped;
  * a cached station (one JSON per NAME@USERID in --out-dir, or in --seen-dir)
    is never fetched again;
  * the first challenge or error stops the run at once. The state file then
    holds `backoff_until` (Retry-After if the server sent one, else 24 h,
    doubling per consecutive stop, capped at 7 days) and no run starts before it;
    a short Retry-After never shortens that back-off;
  * a capture counts as a profile only if some api.tinygs.com response has
    status 200 and a JSON body (an SPA answers 200 for any route, so the
    document status proves nothing); anything else stops the run uncached;
  * while profile.TEMPLATE_VERIFIED is False, captures go to OUT_DIR/_pilot/,
    which is not a cache: pilot pages are reviewed before anything counts;
  * the first fetch of a run waits one full --spacing-s, because the details
    collector may have loaded a page just before it released the lock;
  * --list-page URL loads one list page (e.g. a stations map) first, saves
    every api response, counts toward --max-per-run and the spacing, and is
    skipped once a list capture exists.

The state file (attempts, failures, last fetch time, backoff_until) lets a
queue of ~800 stations resume across days.

Exit: 0 clean (or nothing to do, or lock held), 1 this run stopped on a
challenge or error, 2 bad arguments, 4 refused to start inside a back-off
window (nothing was loaded, so callers must not treat it as a new stop).

Usage:
    tinygs_station_batch.py --details-dir DIR [--details-dir DIR ...]
                            [--out-dir data/stations] [--seen-dir DIR ...]
                            [--state data/stations_state.json]
                            [--lockfile data/.details_batch.lock]
                            [--max-per-run 5] [--spacing-s 60]
                            [--list-page URL] [--url-template URL]
                            [--auth-state FILE]
"""

import argparse
import contextlib
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import tinygs_station_profile as profile

EXIT_STOPPED = 1
EXIT_IN_BACKOFF = 4
MIN_SPACING_S = 60
MAX_PER_RUN_CAP = 25
STALE_LOCK_S = 2400  # same as tinygs_details_batch.py
BACKOFF_BASE = timedelta(hours=24)
BACKOFF_CAP = timedelta(days=7)
LON_BIN_DEG = 60


class Stop(Exception):
    """The run must end now; `retry_after_s` is the server's Retry-After, if any."""

    def __init__(self, reason: str, retry_after_s: int | None = None):
        super().__init__(reason)
        self.retry_after_s = retry_after_s


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# --- queue ------------------------------------------------------------------


def _station_reports(details_dir: str):
    """(key, chip, lon) for every usable station report, in file-name order."""
    if not os.path.isdir(details_dir):
        return
    for fn in sorted(os.listdir(details_dir)):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(details_dir, fn)) as f:
                doc = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        for body in doc.values():
            stations = body.get("stations") if isinstance(body, dict) else None
            for s in stations or []:
                if not isinstance(s, dict) or s.get("test") or s.get("crc_error"):
                    continue
                name, user_id = s.get("name"), s.get("userId")
                if not name or user_id is None:
                    continue
                loc = s.get("location")
                lon = loc[1] if isinstance(loc, list) and len(loc) == 2 else None
                yield profile.station_key(name, user_id), s.get("radioChip"), lon


def _lon_bin(lon) -> int | None:
    return (
        None if not isinstance(lon, (int, float)) else int((lon + 180) // LON_BIN_DEG)
    )


def build_queue(details_dirs: list[str]) -> list[str]:
    """Distinct station keys, round-robin over (radioChip, longitude bin) groups."""
    first_seen: dict[str, tuple] = {}
    for d in details_dirs:
        for key, chip, lon in _station_reports(d):
            first_seen.setdefault(key, (chip, _lon_bin(lon)))
    groups: dict[tuple, list[str]] = {}
    for key, (chip, lon_bin) in first_seen.items():
        groups.setdefault((str(chip), str(lon_bin)), []).append(key)
    for members in groups.values():
        members.sort(key=lambda k: hashlib.sha1(k.encode()).hexdigest())
    order = sorted(groups)
    queue = []
    while any(groups.values()):
        for g in order:
            if groups[g]:
                queue.append(groups[g].pop(0))
    return queue


def cache_name(key: str) -> str:
    return quote(key, safe="@") + ".json"


def is_cached(key: str, out_dir: str, seen_dirs: list[str]) -> bool:
    return any(
        os.path.exists(os.path.join(d, cache_name(key))) for d in [out_dir, *seen_dirs]
    )


# --- state ------------------------------------------------------------------

EMPTY_STATE = {
    "attempts": 0,
    "failures": 0,
    "fetched": 0,
    "last_fetch_at": None,
    "backoff_until": None,
    "consecutive_stops": 0,
    "last_stop": None,
}


def load_state(path: str) -> dict:
    state = dict(EMPTY_STATE)
    if os.path.exists(path):
        with open(path) as f:
            state.update(json.load(f))
    return state


def write_json_atomic(path: str, doc) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, path)


def record_stop(state: dict, stop: Stop, now: datetime) -> None:
    state["failures"] += 1
    state["consecutive_stops"] += 1
    wait = min(BACKOFF_BASE * 2 ** (state["consecutive_stops"] - 1), BACKOFF_CAP)
    if stop.retry_after_s is not None:
        wait = max(wait, timedelta(seconds=stop.retry_after_s))
    state["backoff_until"] = _iso(now + wait)
    state["last_stop"] = {"at": _iso(now), "reason": str(stop)}


# --- run --------------------------------------------------------------------


def has_usable_api(capture: dict) -> bool:
    return any(
        isinstance(a, dict)
        and "api.tinygs.com" in str(a.get("url", ""))
        and a.get("status") == 200
        and "json" in a
        for a in capture.get("api") or []
    )


def judge(capture: dict) -> None:
    """Raise Stop unless the capture is a usable profile (see module doc)."""
    ch = capture.get("challenge")
    if ch:
        raise Stop(f"challenge: {ch['reason']}", ch.get("retry_after_s"))
    if capture.get("error"):
        raise Stop(f"error: {capture['error']}")
    status = capture.get("document_status")
    if isinstance(status, int) and status >= 400:
        raise Stop(f"document status {status}")
    if not has_usable_api(capture):
        raise Stop("no api.tinygs.com response with status 200 and a JSON body")


def acquire_lock(lockfile: str) -> bool:
    os.makedirs(os.path.dirname(os.path.abspath(lockfile)) or ".", exist_ok=True)
    try:
        if time.time() - os.path.getmtime(lockfile) >= STALE_LOCK_S:
            os.remove(lockfile)
    except FileNotFoundError:
        pass
    try:
        fd = os.open(lockfile, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        f.write(str(os.getpid()))
    return True


def list_captured(out_dir: str, seen_dirs: list[str]) -> bool:
    return any(
        fn.startswith("list-") and fn.endswith(".json")
        for d in [out_dir, *seen_dirs]
        for sub in ("_list", "_pilot")
        if os.path.isdir(os.path.join(d, sub))
        for fn in os.listdir(os.path.join(d, sub))
    )


def validate(max_per_run: int, spacing_s: int) -> None:
    if spacing_s < MIN_SPACING_S:
        raise ValueError(f"--spacing-s must be >= {MIN_SPACING_S}, got {spacing_s}")
    if not 1 <= max_per_run <= MAX_PER_RUN_CAP:
        raise ValueError(
            f"--max-per-run must be 1-{MAX_PER_RUN_CAP}, got {max_per_run}"
        )


def run(
    details_dirs: list[str],
    out_dir: str,
    state_path: str,
    lockfile: str,
    max_per_run: int,
    spacing_s: int,
    fetch,
    url_template: str = profile.DEFAULT_URL_TEMPLATE,
    seen_dirs: list[str] = (),
    list_page: str | None = None,
    now=_now,
    sleep=time.sleep,
) -> int:
    """`fetch(url) -> capture dict`. Returns a process exit code."""
    validate(max_per_run, spacing_s)
    state = load_state(state_path)
    if state["backoff_until"] and _parse_iso(state["backoff_until"]) > now():
        print(f"stations: in back-off until {state['backoff_until']}, not starting")
        return EXIT_IN_BACKOFF
    if not acquire_lock(lockfile):
        print("stations: batch already running, skipping")
        return 0
    fetched = 0
    try:
        queue = [
            k for k in build_queue(details_dirs) if not is_cached(k, out_dir, seen_dirs)
        ]
        want_list = list_page and not list_captured(out_dir, seen_dirs)
        jobs = ([("list", list_page)] if want_list else []) + [
            ("station", k) for k in queue
        ]
        jobs = jobs[:max_per_run]
        print(f"stations: {len(queue)} uncached, running {len(jobs)}")
        pilot = not profile.TEMPLATE_VERIFIED
        last_start = None  # full precision; the stored ISO stamp drops fractions of a second
        for kind, target in jobs:
            wait = spacing_s
            if last_start is not None:
                wait = spacing_s - (now() - last_start).total_seconds()
            if wait > 0:
                sleep(wait)
            last_start = now()
            url = (
                target if kind == "list" else profile.station_url(url_template, target)
            )
            state["attempts"] += 1
            state["last_fetch_at"] = _iso(last_start)
            write_json_atomic(state_path, state)
            try:
                capture = fetch(url)
                judge(capture)
            except Stop as stop:
                record_stop(state, stop, now())
                write_json_atomic(state_path, state)
                print(
                    f"stations: STOPPED ({stop}); back-off until {state['backoff_until']}",
                    file=sys.stderr,
                )
                return EXIT_STOPPED
            sub = "_pilot" if pilot else ""
            if kind == "list":
                path = os.path.join(
                    out_dir, sub or "_list", f"list-{capture['fetched_at']}.json"
                )
            else:
                path = os.path.join(out_dir, sub, cache_name(target))
                capture["station_key"] = target
            write_json_atomic(path, capture)
            state["fetched"] += 1
            state["consecutive_stops"] = 0
            state["backoff_until"] = None
            write_json_atomic(state_path, state)
            fetched += 1
            with contextlib.suppress(FileNotFoundError):
                os.utime(lockfile, None)
            print(f"  {kind} {fetched}/{len(jobs)}: ok")
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(lockfile)
    print(f"stations: {fetched} fetched")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--details-dir",
        action="append",
        required=True,
        help="Electra packet details dir, repeatable",
    )
    ap.add_argument("--out-dir", default=os.path.join("data", "stations"))
    ap.add_argument(
        "--seen-dir",
        action="append",
        default=[],
        help="read-only cache dir (e.g. the archive clone), repeatable",
    )
    ap.add_argument(
        "--state",
        default=None,
        help="checkpoint file (default: OUT_DIR/../stations_state.json)",
    )
    ap.add_argument("--lockfile", default=os.path.join("data", ".details_batch.lock"))
    ap.add_argument("--max-per-run", type=int, default=5, help=f"1-{MAX_PER_RUN_CAP}")
    ap.add_argument(
        "--spacing-s", type=int, default=MIN_SPACING_S, help=f">= {MIN_SPACING_S}"
    )
    ap.add_argument(
        "--list-page",
        default=None,
        help="one list page to load first (counts toward the budget)",
    )
    ap.add_argument("--url-template", default=profile.DEFAULT_URL_TEMPLATE)
    ap.add_argument("--auth-state", default=None)
    args = ap.parse_args()
    try:
        validate(args.max_per_run, args.spacing_s)
    except ValueError as e:
        ap.error(str(e))
    state = args.state or os.path.join(
        os.path.dirname(os.path.abspath(args.out_dir)), "stations_state.json"
    )
    sys.exit(
        run(
            args.details_dir,
            args.out_dir,
            state,
            args.lockfile,
            args.max_per_run,
            args.spacing_s,
            lambda url: profile.fetch_page(url, args.auth_state),
            args.url_template,
            args.seen_dir,
            args.list_page,
        )
    )


if __name__ == "__main__":
    main()
