#!/usr/bin/env python3
"""TinyGS scraper side of the LA station <-> scraper repo-as-bus protocol.

Runs in a Claude Code cloud session. Scrapes TinyGS for PROVES Electra only,
predicts LA passes, watches `ops/uplinks/` on proves-electra-ops `main`, and
writes results into a proves-electra-ops checkout:

  ops/scraper/STATUS.md           heartbeat, latest Beacon, ALERT block
  ops/scraper/la-passes.json      LA passes for the next 48 h (horizon 0 deg)
  (raw snapshots and detail files go to the tinygs-archive branch via scripts/cloud.sh save)
  passes/<pass>/tinygs/           summary.json, receptions.csv, frames.csv, README.md

Subcommands:
  run        the loop: poll every 10 min, scrape on schedule, analyze, commit, push
  predict    refresh la-passes.json
  scrape     one TinyGS fetch now (+ a background detail batch)
  analyze    rebuild STATUS.md and pass results from the data on disk
  tick       one loop iteration
  publish    after a scripts/cloud.sh cycle run elsewhere: analyze, commit, push (no TinyGS loads)

Scrape schedule (conservative; every scrape is one TinyGS page load):
  - every BASE_CADENCE_MIN (45 min)
  - for every LA pass: at LOS+15 min and again one orbit later
  - during an armed uplink window (AOS-95 min .. latest until+2 h): every 20 min
  - 20 min after a scrape whose 50-packet window doesn't reach back to the
    previous scrape (frames may have been missed)
Per-station details (RSSI/SNR/station names): up to DETAILS_PER_RUN page loads
per scrape, 1/min, packets in pass/uplink windows first.
"""

import argparse
import csv
import datetime as dt
import glob
import gzip
import itertools
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

UTC = dt.timezone.utc
PDT = ZoneInfo("America/Los_Angeles")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.environ.get("TINYGS_CLOUD_ROOT", f"{REPO}/data/cloud/proves/tinygs")
SAT_DIR = f"{ROOT}/electra"
ARCHIVE_CLONE = os.path.expanduser(os.environ.get("TINYGS_ARCHIVE_CLONE", "~/.cache/tinygs-archive"))
OPS = os.environ.get("ELECTRA_OPS_REPO", os.path.join(os.path.dirname(REPO), "proves-electra-ops"))
OPS_BRANCH = os.environ.get("ELECTRA_OPS_BRANCH", "claude/sleepy-einstein-sm86vv")
UPLINK_BRANCH = os.environ.get("ELECTRA_UPLINK_BRANCH", "main")
STATE = f"{ROOT}/electra_ops_state.json"
AUTH = os.environ.get("TINYGS_AUTH_STATE", os.path.expanduser("~/.config/tinygs/auth.json"))
PY = f"{REPO}/.venv/bin/python"
FEED = "https://api.tinygs.com/v4/packets?satellite=PROVES_Electra"

NORAD = 69795
STATION = dict(lat=34.0047840, lon=-118.3376408, alt_m=200.0)
BASE_CADENCE_MIN = 45
UPLINK_CADENCE_MIN = 20
MARKER_CADENCE_MIN = 8  # inside fast-Beacon marker windows only
PASS_CADENCE_MIN = 2  # armed uplink pass, AOS-5..LOS+15: 8 s Beacons plus probe replies fill a 50-frame page in ~3 min
GAP_RETRY_MIN = 20
POLL_MIN = 10
ORBIT_MIN = 95
DETAILS_PER_RUN = 15
HEARTBEAT_H = 6

# Alert thresholds from the handoff
BOOT_BASE, MODE_OK, V_MIN = 38, 2, 9.5
# Electra was cold-reset into the h1 image (v2.0.1-david; v2.0.2 shares its dictionary) at 2026-12-21 16:07:27Z.
# Frames received after that decode with the h1 dictionary: its Beacon is a different layout (65 channel bytes,
# AngularVelocityMagnitude, tcSecurityDeframer seq), so the fixed offsets below only apply to older frames.
# That reset was boot 39, so the BootCount alert base moves with it.
H1_SWAP = dt.datetime(2026, 12, 21, 16, 7, 27, tzinfo=UTC)
BOOT_BASE_H1 = 39
# v2.0.2 (same dictionary as h1) went on trial with a boot at 2026-12-25 07:38:44Z by Electra's clock. Every cut below
# is TinyGS receipt time: the last pre-boot frame was received 07:38:46Z, the first post-boot one 07:39:44Z.
# Its boot counter write failed (BootCountUpdateFailure), so it reads BootCount 1, and v2.0.1 may have lost
# /boot_count.bin too: a reset can read 1 again. BootCount > 1 still alerts, but the signals that don't depend on the
# counter are the startup-only events (BOOT_EVENTS) and the spacecraft clock going backwards. ProjectVersion and
# SetNextBoot are left out: they also answer the VERSION and CONFIGURE_NEXT_BOOT commands.
V202_BOOT = dt.datetime(2026, 12, 25, 7, 39, 40, tzinfo=UTC)
BOOT_BASE_V202 = 1
BOOT_EVENTS = ("version.FrameworkVersion", "version.LibraryVersions", "startupManager.BootCountUpdateFailure")
KNOWN_BOOTS = [  # (first, last) receipt time of boot events already explained
    (dt.datetime(2026, 12, 25, 7, 39, 40, tzinfo=UTC), dt.datetime(2026, 12, 25, 7, 41, tzinfo=UTC)),
    (dt.datetime(2026, 12, 28, 13, 9, tzinfo=UTC), dt.datetime(2026, 12, 28, 13, 12, tzinfo=UTC)),  # v2.0.3 install
    (dt.datetime(2026, 12, 29, 13, 21, tzinfo=UTC), dt.datetime(2026, 12, 29, 13, 27, tzinfo=UTC)),  # watchdog power cycle
]
# Packet times of known boots' counter restarts (first post-boot Radio packets: 07:39:14Z, 12-28 13:09:06Z)
KNOWN_BOOTS_PKT = [
    (dt.datetime(2026, 12, 25, 7, 38, tzinfo=UTC), dt.datetime(2026, 12, 25, 7, 41, tzinfo=UTC)),
    (dt.datetime(2026, 12, 28, 13, 8, tzinfo=UTC), dt.datetime(2026, 12, 28, 13, 11, tzinfo=UTC)),  # v2.0.3, 13:09:06Z
    (dt.datetime(2026, 12, 29, 13, 20, tzinfo=UTC), dt.datetime(2026, 12, 29, 13, 23, tzinfo=UTC)),  # watchdog cycle, 13:21:51Z
]
PKT_LAG_MAX = dt.timedelta(days=2)  # queued packets have arrived up to 7.5 h late; far more is a clock reset
SC_BACKWARDS_S = 60  # a Beacon whose spacecraft time is this far behind the previous one's: the clock restarted
# Alerting Beacons already explained, by TinyGS id: listed as known instead of under ALERT.
KNOWN_ALERTS = {
    "01a2ac24-9405-76aa-8d97-bc1b18f74df1": "v2.0.2 trial boot 2026-12-25 07:38:44Z, channels not yet sampled",
}
V_BATT_MIN = 7.4  # 2S Li-ion, about 3.7 V per cell
V_BATT_BAND_MAX = 8.5  # battery-connected readings sit at 8.3-8.42 V
# The sys INA219 averages 16 conversions (badc 12, ~8.5 ms), so a reading that spans the battery switching
# in or out lands between the solar (>= 9.5 V, 0 W) and battery readings. 2 such samples in 16,805 Beacons
# (10-06..10-28), each alone between a solar and a battery Beacon. A real fault holds for longer than one
# Beacon, so a lone in-band sample is a switch-over only when both neighbours within SWITCH_WINDOW_S are
# received and sit on opposite sides; a missing neighbour or two in-band samples in a row still alert.
SWITCH_WINDOW_S = 40  # Beacons come every 8-32 s

FIELDS = {  # handoff short name -> our key
    "CurrentSequenceNumber": "CurrentSequenceNumber",
    "authenticatelora.CurrentSequenceNumber": "CurrentSequenceNumber",
    "BytesReceived": "BytesReceived",
    "lora.BytesReceived": "BytesReceived",
    "BootCount": "BootCount",
    "startupManager.BootCount": "BootCount",
    "CurrentMode": "CurrentMode",
    "modeManager.CurrentMode": "CurrentMode",
    "Voltage": "Voltage",
    "ina219SysManager.Voltage": "Voltage",
}
TRACKED = ["CurrentSequenceNumber", "BytesReceived", "BootCount"]


def now():
    return dt.datetime.now(UTC)


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def pdt(t):
    return t.astimezone(PDT).strftime("%Y-%m-%d %H:%M:%S %Z")


def parse_t(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def log(*a):
    print(f"{iso(now())} [electra_ops]", *a, flush=True)


def load_state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {"scrapes": [], "fired": []}


def save_state(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(s, open(tmp, "w"), indent=1)
    os.replace(tmp, STATE)


# --------------------------------------------------------------------------- decode


def crc16(d):
    crc = 0xFFFF
    for b in d:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def boot_base(t):
    if t and t >= V202_BOOT:
        return BOOT_BASE_V202
    return BOOT_BASE_H1 if t and t >= H1_SWAP else BOOT_BASE


def decode(raw, t=None):
    """CCSDS TM frame -> {fc, crc_ok, kinds, sc_time, beacon}. t is the TinyGS receipt time: frames from
    H1_SWAP on take their Beacon from the h1 dictionary. Older Beacon offsets follow proves_parse.py, except
    CurrentSequenceNumber, which is at channel bytes 65-69 (TinyGS's web decoder calls it `reserved`;
    log.csv's SeqNumLora is the wrong offset)."""
    import struct

    b = raw[4:] if raw[:4] == b"\0\0\0\0" else raw
    out = {"fc": b[3] if len(b) > 3 else None, "crc_ok": len(b) > 8 and crc16(b[:-2]) == int.from_bytes(b[-2:], "big"),
           "kinds": [], "sc_time": None, "beacon": None, "bytes_sent": None}
    sp, i = b[6:-2], 0
    while i + 6 <= len(sp):
        apid = int.from_bytes(sp[i:i + 2], "big") & 0x7FF
        n = int.from_bytes(sp[i + 4:i + 6], "big") + 1
        if apid not in (2, 4):
            break
        pay = sp[i + 6:i + 6 + n]
        if apid == 2:
            out["kinds"].append("event")
        else:
            pid = int.from_bytes(pay[2:4], "big")
            secs = int.from_bytes(pay[7:11], "big")
            ch = pay[15:]
            if pid == 1 and t and t >= H1_SWAP:
                out["kinds"].append("Beacon")
                out["sc_time"] = secs
                out["beacon"] = h1_beacon(pay)
            elif pid == 1 and len(ch) >= 81:
                out["kinds"].append("Beacon")
                out["sc_time"] = secs
                out["beacon"] = {
                    "BootCount": int.from_bytes(ch[0:8], "big"),
                    "CurrentMode": ch[8],
                    "AngularVelocity": [round(struct.unpack(">d", ch[9 + 8 * k:17 + 8 * k])[0], 5) for k in range(3)],
                    "Voltage": round(struct.unpack(">d", ch[33:41])[0], 3),
                    "SysPower": round(struct.unpack(">d", ch[41:49])[0], 4),
                    "SolPower": round(struct.unpack(">d", ch[49:57])[0], 4),
                    "CurrentSequenceNumber": int.from_bytes(ch[65:69], "big"),
                    "BytesReceived": int.from_bytes(ch[77:81], "big"),
                }
            else:
                out["kinds"].append(f"tlm{pid}")
                if pid == 8 and t and t >= H1_SWAP:
                    out["bytes_sent"] = h1_bytes_sent(pay)
        i += 6 + n
    return out


def h1_bytes_sent(pay):
    """(packet time, lora.BytesSent) from an h1 Radio packet, or None. BytesSent counts from 0 at every boot."""
    _, dic = fprime(H1_SWAP)
    if not dic:
        return None
    try:
        n = dic.telemetry(pay)[3]["ReferenceDeployment.lora.BytesSent"]
        return int.from_bytes(pay[7:11], "big"), int(n)
    except Exception as e:  # noqa: BLE001  (a different layout must not stop publish)
        log("WARN h1 Radio decode failed:", e)
        return None


def h1_beacon(pay):
    """h1 Beacon payload -> the same keys the old offsets give, or None without the h1 dictionary."""
    _, dic = fprime(H1_SWAP)
    if not dic:
        return None
    try:
        full = dic.telemetry(pay)[3]
        v = {k.split(".", 1)[1]: x for k, x in full.items() if k.startswith("ReferenceDeployment.")}
        mode = v["modeManager.CurrentMode"]
        rnd = lambda x, n: round(x, n) if isinstance(x, (int, float)) else None
        return {  # [] for the alert inputs, .get for the rest, so a renamed side channel can't drop the Beacon
            "BootCount": v["startupManager.BootCount"],
            "CurrentMode": {"SAFE_MODE": 1, "NORMAL": 2}.get(mode, mode),
            "AngularVelocityMagnitude": rnd(v.get("detumbleManager.AngularVelocityMagnitude"), 5),
            "Voltage": round(v["ina219SysManager.Voltage"], 3),
            "SysPower": round(v["ina219SysManager.Power"], 4),
            "SolPower": rnd(v.get("ina219SolManager.Power"), 4),
            # the LoRa instance, as with the old Beacon; the Beacon also carries the UART one
            "CurrentSequenceNumber": full["ComCcsdsLora.tcSecurityDeframer.CurrentSequenceNumber"],
            "BytesReceived": v.get("lora.BytesReceived"),
        }
    except Exception as e:  # noqa: BLE001  (a different h1 layout must not stop publish)
        log("WARN h1 Beacon decode failed:", e)
        return None


# --------------------------------------------------------------------------- data
# Electra's F Prime dictionaries live in proves-electra-ops: flight software 5f58e2a on `portable-gds`
# for frames before H1_SWAP, the h1 image's on main after it. The decoder is proves-electra-ops
# tools/tinygs_pass.py. All are optional: without them event frames are only tagged "event", and h1
# Beacons stay undecoded, which STATUS raises as an ALERT. The h1 dictionary is pinned to the commit that froze it
# with the flight image (v2.0.2 shares it); a ref is `origin/<branch>:<path>` or `<commit>:<path>`.
DICT_REF = os.environ.get("ELECTRA_DICT_REF", "origin/portable-gds:gds/dict/ReferenceDeploymentTopologyDictionary.json")
H1_DICT_REF = os.environ.get("ELECTRA_H1_DICT_REF",
                             "caa9275d3:ops/dictionaries/h1/ReferenceDeploymentTopologyDictionary.json")
_DEC = {}


def fprime(t=None):
    """(tinygs_pass module, Dictionary) for a frame received at t."""
    era = "h1" if t and t >= H1_SWAP else "old"
    if era not in _DEC:
        _DEC[era] = None
        ref = H1_DICT_REF if era == "h1" else DICT_REF
        try:
            import importlib.util

            path = f"{ROOT}/electra_dict.json" if era == "old" else f"{ROOT}/electra_dict_h1.json"
            # ROOT persists on the runner: the h1 dictionary is re-read each process so a changed ref lands
            if era == "h1" or not os.path.exists(path):
                rev = ref.split(":")[0]
                git("fetch", "-q", "origin", rev.split("/", 1)[1] if rev.startswith("origin/") else "main",
                    check=False)
                text = git("show", ref)
                if not text.strip():
                    raise RuntimeError(f"git show {ref} is empty")
                with open(path + ".tmp", "w") as f:
                    f.write(text)
                os.replace(path + ".tmp", path)
            if "mod" not in _DEC:
                if f"{OPS}/tools" not in sys.path:  # tinygs_pass imports its sibling flight_dict
                    sys.path.insert(0, f"{OPS}/tools")
                spec = importlib.util.spec_from_file_location("tinygs_pass", f"{OPS}/tools/tinygs_pass.py")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _DEC["mod"] = mod
            _DEC[era] = _DEC["mod"].Dictionary(path)
        except Exception as e:  # noqa: BLE001
            log(f"WARN no {era} F Prime dictionary ({ref}); its frames stay undecoded:", e)
    return _DEC.get("mod"), _DEC[era]


def telemetry(raw_b64, t=None):
    """[(packet name, {channel short name: value})] for every non-Beacon telemetry packet in a frame."""
    import base64

    mod, dic = fprime(t)
    if not dic:
        return []
    out = []
    try:
        raw = base64.b64decode(raw_b64)
        b = raw[4:] if raw[:4] == b"\0\0\0\0" else raw
        sp, i = b[6:-2], 0
        while i + 6 <= len(sp):
            apid = int.from_bytes(sp[i:i + 2], "big") & 0x7FF
            n = int.from_bytes(sp[i + 4:i + 6], "big") + 1
            if apid not in (2, 4):
                break
            if apid == 4:
                secs, pid, name, vals = dic.telemetry(sp[i + 6:i + 6 + n])
                if pid != 1:
                    # full component paths: one packet can carry the same channel from two instances
                    # (ComCcsdsLora.authenticatelora.* vs ComCcsdsUart.authenticate.*)
                    out.append((name.rsplit(".", 1)[-1], {k: mod.fmt(v) if isinstance(v, (dict, list)) else v
                                                          for k, v in vals.items()}, secs))
            i += 6 + n
    except Exception as e:  # noqa: BLE001
        out.append(("decode_error", {"error": str(e)}, None))
    return out


def contents(raw_b64, t=None):
    """'EVT fileUplink.FileReceived(...) | Beacon | ...' for one frame, or '' without a dictionary."""
    import base64

    mod, dic = fprime(t)
    if not dic:
        return ""
    try:
        items = mod.decode_frame(dic, base64.b64decode(raw_b64))["items"]
    except Exception as e:  # noqa: BLE001
        return f"decode error: {e}"
    # decode_frame keys TLM channels by short name, so a channel present in two component instances
    # collapses to the last one; re-render TLM items with full paths from telemetry()
    tlm = iter(telemetry(raw_b64, t))
    for j, it in enumerate(items):
        if it.startswith("TLM "):
            name, ch, _ = next(tlm, (None, None, None))
            if ch is not None:
                items[j] = f"TLM {name}(" + ", ".join(f"{k}={v}" for k, v in ch.items()) + ")"
    return " | ".join(items)




def snapshot_files():
    files = glob.glob(f"{SAT_DIR}/raw/*/*/*/*.json.gz")
    files += glob.glob(f"{ARCHIVE_CLONE}/electra/raw/*/*/*/*.json.gz")
    seen, out = set(), []
    for f in sorted(files, key=os.path.basename):
        if os.path.basename(f) not in seen:
            seen.add(os.path.basename(f))
            out.append(f)
    return out


def load_frames():
    """All Electra frames held, deduped by TinyGS id, plus per-snapshot coverage."""
    import base64

    frames, coverage = {}, []
    for f in snapshot_files():
        try:
            v = json.load(gzip.open(f)).get(FEED)
        except (OSError, ValueError, EOFError):
            continue
        pk = v.get("packets", []) if isinstance(v, dict) else (v or [])
        ts = [p["serverTime"] for p in pk if "serverTime" in p]
        stamp = os.path.basename(f).split("_")[-1].split(".")[0]
        coverage.append({"snapshot": stamp, "oldest": min(ts) if ts else None, "newest": max(ts) if ts else None,
                         "n": len(pk)})
        for p in pk:
            if p.get("id") in frames or "raw" not in p:
                continue
            t = dt.datetime.fromtimestamp(p["serverTime"] / 1000, UTC)
            d = decode(base64.b64decode(p["raw"]), t)
            d.update(id=p["id"], t=t, raw=p["raw"], n_stations=p.get("stationNumber"))
            frames[p["id"]] = d
    return sorted(frames.values(), key=lambda x: x["t"]), coverage


def load_details(fid):
    for d in (f"{SAT_DIR}/details", f"{ARCHIVE_CLONE}/electra/details"):
        p = f"{d}/{fid}.json"
        if os.path.exists(p):
            try:
                v = next(iter(json.load(open(p)).values()))
                return v.get("stations") or []
            except (OSError, ValueError, StopIteration, AttributeError):
                return None
    return None


def receptions(fr):
    """Per-station rows for one frame; None when details haven't been fetched."""
    st = load_details(fr["id"])
    if st is None:
        return None
    rows = []
    for s in st:
        rp = s.get("receptionParams") or {}
        t = dt.datetime.fromtimestamp(s["usec_time"] / 1e6, UTC) if s.get("usec_time") else fr["t"]
        loc = (s.get("location") or [None, None])[:2]
        rows.append({"t": t, "station": s.get("name"), "lat": loc[0], "lon": loc[1], "rssi": rp.get("rssi"),
                     "snr": rp.get("snr"), "freq_error": rp.get("frequency_error"), "crc_error": s.get("crc_error")})
    return rows


# --------------------------------------------------------------------------- passes


def fetch_tle():
    url = f"https://celestrak.org/NORAD/elements/gp.php?CATNR={NORAD}&FORMAT=TLE"
    last = None
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "tinygs-tle-creator/0.1"})
            txt = urllib.request.urlopen(req, timeout=30).read().decode()
            lines = [ln.strip() for ln in txt.strip().splitlines()]
            l1 = next(ln for ln in lines if ln.startswith(f"1 {NORAD}"))
            l2 = next(ln for ln in lines if ln.startswith(f"2 {NORAD}"))
            return l1, l2
        except Exception as e:  # noqa: BLE001 - CelesTrak through the proxy resets often
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"CelesTrak TLE fetch failed: {last}")


def predict(hours=48):
    from skyfield.api import EarthSatellite, load, wgs84

    l1, l2 = fetch_tle()
    ts = load.timescale()
    sat = EarthSatellite(l1, l2, "PROVES-ELECTRA", ts)
    gs = wgs84.latlon(STATION["lat"], STATION["lon"], elevation_m=STATION["alt_m"])
    t0 = now()
    times, events = sat.find_events(gs, ts.from_datetime(t0 - dt.timedelta(minutes=20)),
                                    ts.from_datetime(t0 + dt.timedelta(hours=hours)), altitude_degrees=0.0)
    passes, cur = [], {}
    for t, e in zip(times, events):
        alt, az, _ = (sat - gs).at(t).altaz()
        if e == 0:
            cur = {"aos": t.utc_datetime(), "aos_az": az.degrees}
        elif e == 1 and cur:
            if alt.degrees > cur.get("peak_el", -1):
                cur.update(peak=t.utc_datetime(), peak_el=alt.degrees, peak_az=az.degrees)
        elif e == 2 and "peak" in cur:
            cur.update(los=t.utc_datetime(), los_az=az.degrees)
            passes.append(cur)
            cur = {}
    out = []
    for p in passes:
        out.append({
            "id": p["aos"].astimezone(PDT).strftime("%Y-%m-%d_%H%M"),
            "aos_utc": iso(p["aos"]), "peak_utc": iso(p["peak"]), "los_utc": iso(p["los"]),
            "aos_pdt": pdt(p["aos"]), "peak_pdt": pdt(p["peak"]), "los_pdt": pdt(p["los"]),
            "peak_el_deg": round(p["peak_el"], 1), "peak_az_deg": round(p["peak_az"], 1),
            "aos_az_deg": round(p["aos_az"], 1), "los_az_deg": round(p["los_az"], 1),
            "duration_s": round((p["los"] - p["aos"]).total_seconds()),
        })
    doc = {
        "generated_utc": iso(t0),
        "window_utc": [iso(t0), iso(t0 + dt.timedelta(hours=hours))],
        "station": {**STATION, "horizon_deg": 0.0},
        "tle": {"source": "CelesTrak gp.php", "norad": NORAD, "line1": l1, "line2": l2},
        "method": "skyfield EarthSatellite.find_events (SGP4), WGS84 station, horizon 0 deg, refraction not applied",
        "id_rule": "id = AOS in America/Los_Angeles as YYYY-MM-DD_HHMM, matching passes/<id>/",
        "passes": [p for p in out if parse_t(p["los_utc"]) > t0],
    }
    return doc


def known_passes(state):
    """Every predicted pass still relevant (kept in state so past ones stay evaluable)."""
    return sorted(state.get("passes", {}).values(), key=lambda p: p["aos_utc"])


def merge_passes(state, doc):
    allp = state.setdefault("passes", {})
    for p in doc["passes"]:
        # replace a prior prediction of the same pass (AOS within 5 min)
        for k in [k for k, q in allp.items() if abs((parse_t(q["aos_utc"]) - parse_t(p["aos_utc"])).total_seconds()) < 300]:
            del allp[k]
        allp[p["aos_utc"]] = p
    cutoff = now() - dt.timedelta(days=3)
    for k in [k for k, q in allp.items() if parse_t(q["los_utc"]) < cutoff]:
        del allp[k]


# --------------------------------------------------------------------------- git


def git(*a, check=True, cwd=OPS):
    try:
        r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"git {' '.join(a)}: timed out") from e
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(a)}: {r.stderr.strip()}")
    return r.stdout


def git_retry(*a):
    for d in (0, 2, 4, 8, 16):
        time.sleep(d)
        try:
            return git(*a)
        except RuntimeError as e:
            err = e
    raise err


def sync_ops():
    """Fetch main and our branch; merge main in (station files never collide with ours)."""
    git_retry("fetch", "-q", "origin", UPLINK_BRANCH)
    git("fetch", "-q", "origin", OPS_BRANCH, check=False)  # absent until our first push
    if git("rev-parse", "--abbrev-ref", "HEAD").strip() != OPS_BRANCH:
        git("checkout", "-q", OPS_BRANCH)
    if git("ls-remote", "--heads", "origin", OPS_BRANCH).strip():
        git("merge", "-q", "--no-edit", f"origin/{OPS_BRANCH}", check=False)
    r = subprocess.run(["git", "-C", OPS, "merge", "-q", "--no-edit", f"origin/{UPLINK_BRANCH}"],
                       capture_output=True, text=True, timeout=120)
    if r.returncode:
        # main sometimes carries copies of our own outputs; conflicts there resolve to ours
        conf = git("diff", "--name-only", "--diff-filter=U", check=False).split()
        if conf and all(re.match(r"(passes/[^/]+/tinygs/|ops/scraper/)", c) for c in conf):
            git("checkout", "--ours", "--", *conf)
            git("add", "--", *conf)
            git("-c", "user.name=Claude", "-c", "user.email=noreply@anthropic.com", "commit", "-q", "--no-edit")
            log("merged", UPLINK_BRANCH, "keeping our versions of", len(conf), "scraper file(s)")
        else:
            git("merge", "--abort", check=False)
            log("WARN merge of", UPLINK_BRANCH, "failed:", r.stderr.strip() or r.stdout.strip(), conf)


def uplinks():
    """ops/uplinks/*.json as committed on origin/main (read-only)."""
    out = {}
    names = git("ls-tree", "--name-only", f"origin/{UPLINK_BRANCH}", "ops/uplinks/", check=False).split()
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            out[os.path.basename(n)[:-5]] = resolve_windows(json.loads(git("show", f"origin/{UPLINK_BRANCH}:{n}")))
        except (RuntimeError, ValueError, KeyError) as e:
            log("WARN bad uplink file", n, e)
    return out


def resolve_windows(u):
    """Turn symbolic expect[] windows into timestamps (originals kept in from_label/until_label):
    'first_command'/'aos' -> AOS, 'los' -> LOS, 'end_of_day' -> the latest timestamped until in the
    plan, else 06:59Z the day after AOS (end of the LA day)."""
    p = u.get("pass") or {}
    exp = u.get("expect") or []

    def ok(x):
        try:
            parse_t(x)
            return True
        except (TypeError, ValueError):
            return False
    untils = [parse_t(e["until"]) for e in exp if ok(e.get("until"))]
    aos = parse_t(p["aos"]) if ok(p.get("aos")) else None
    eod = max(untils) if untils else (
        (aos + dt.timedelta(days=1)).replace(hour=6, minute=59, second=0, microsecond=0) if aos else None)
    sym = {"first_command": aos, "aos": aos, "los": parse_t(p["los"]) if ok(p.get("los")) else None,
           "end_of_day": eod}
    for e in exp:
        for k in ("from", "until"):
            v = e.get(k)
            if v is not None and not ok(v):
                t = sym.get(str(v))
                if t is None:
                    raise ValueError(f"unknown {k} {v!r} in expect {e.get('id')!r}")
                e[k + "_label"], e[k] = v, iso(t)
    return u


def commit_push(msg, paths):
    git("add", "--", *paths)
    if not git("diff", "--cached", "--name-only").strip():
        return False
    git("-c", "user.name=Claude", "-c", "user.email=noreply@anthropic.com", "commit", "-q", "-m", msg, "-m",
        os.environ.get("ELECTRA_OPS_TRAILER", "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n"
                       "Claude-Session: https://claude.ai/code/session_013Bc5t1hD67bMMCUn8z4Yxn"))
    for d in (2, 4, 8, 16, 0):
        try:
            if subprocess.run(["git", "-C", OPS, "push", "-q", "-u", "origin", OPS_BRANCH], timeout=120).returncode == 0:
                return True
        except subprocess.TimeoutExpired:
            pass
        git("pull", "-q", "--no-rebase", "--no-edit", "origin", OPS_BRANCH, check=False)
        time.sleep(d)
    log("WARN push failed; committed locally")
    return True


# --------------------------------------------------------------------------- scrape


def scrape(state):
    env = dict(os.environ, PATH=f"{REPO}/.venv/bin:" + os.environ.get("PATH", ""), VIRTUAL_ENV=f"{REPO}/.venv",
               TINYGS_AUTH_STATE=AUTH)
    for attempt in (1, 2):
        try:
            r = subprocess.run([f"{REPO}/scripts/cloud.sh", "cycle"], env=env, capture_output=True, text=True,
                               timeout=600)
        except subprocess.TimeoutExpired:
            r = subprocess.CompletedProcess([], 124, "", "cloud.sh cycle timed out\n")
        if r.returncode == 0 or attempt == 2:
            break
        # the logged-in page sometimes never issues /v4/packets; one reload a minute later usually works
        log("scrape attempt failed; retrying once in 60 s")
        time.sleep(60)
    sys.stderr.write(r.stdout[-1500:] + r.stderr[-1500:])
    t = now()
    snaps = sorted(glob.glob(f"{SAT_DIR}/raw/*/*/*/*.json.gz"))
    newest_snap = snaps[-1] if snaps else None
    ok = r.returncode == 0 and newest_snap and (t.timestamp() - os.path.getmtime(newest_snap)) < 600
    state["scrapes"] = (state.get("scrapes", []) + [{"t": iso(t), "ok": bool(ok), "rc": r.returncode}])[-200:]
    if ok:
        state["last_ok_scrape"] = iso(t)
        # gap check: did this 50-packet window reach back to the previous snapshot's newest frame?
        _, cov = load_frames()
        cov = [c for c in cov if c["oldest"]]
        if len(cov) >= 2 and cov[-1]["oldest"] > cov[-2]["newest"]:
            state["gap_retry_at"] = iso(t + dt.timedelta(minutes=GAP_RETRY_MIN))
            log("feed window does not overlap the previous scrape; retrying in", GAP_RETRY_MIN, "min")
        else:
            state.pop("gap_retry_at", None)
        start_details(state)
    log("scrape", "ok" if ok else f"FAILED rc={r.returncode}")
    return ok


def windows(state, ups):
    """(start, end, label) windows whose packets get details first."""
    w = []
    for p in known_passes(state):
        a, l_ = parse_t(p["aos_utc"]), parse_t(p["los_utc"])
        w.append((a - dt.timedelta(minutes=5), l_ + dt.timedelta(minutes=15 + ORBIT_MIN), p["id"]))
    for name, u in ups.items():
        try:
            a = parse_t(u["pass"]["aos"])
            end = max(parse_t(e["until"]) for e in u.get("expect", [])) + dt.timedelta(hours=2)
        except (KeyError, ValueError):
            continue
        w.append((a - dt.timedelta(minutes=ORBIT_MIN), end, name))
    return w


def start_details(state):
    if state.get("details_pid"):
        try:
            os.kill(state["details_pid"], 0)
            return  # still running
        except OSError:
            pass
    logcsv = f"{SAT_DIR}/log.csv"
    if not os.path.exists(logcsv):
        return
    rows = list(csv.DictReader(open(logcsv)))
    ups = state.get("uplinks_cache", {})
    ws = windows(state, ups)
    pri = [r for r in rows if r.get("serverTime") and any(a <= parse_t(r["serverTime"]) <= b for a, b, _ in ws)]
    os.makedirs(f"{SAT_DIR}/details", exist_ok=True)
    wcsv = f"{ROOT}/window_log.csv"
    with open(wcsv, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["id", "serverTime"])
        wr.writeheader()
        wr.writerows(pri)
    cmd = [PY, f"{REPO}/tinygs_tle/tinygs_details_batch.py",
           "--source", f"{wcsv}:{SAT_DIR}/details", "--source", f"{logcsv}:{SAT_DIR}/details",
           "--max-per-run", str(DETAILS_PER_RUN), "--spacing-s", "60", "--lockfile", f"{ROOT}/.details_batch.lock"]
    if os.path.exists(AUTH):
        cmd += ["--auth-state", AUTH]
    os.makedirs(f"{ROOT}/logs", exist_ok=True)
    lf = open(f"{ROOT}/logs/details-{now():%Y-%m}.log", "a")
    state["details_pid"] = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True).pid


# --------------------------------------------------------------------------- evaluate

OPS_FN = {">=": lambda a, b, tol: a >= b, ">": lambda a, b, tol: a > b, "<=": lambda a, b, tol: a <= b,
          "<": lambda a, b, tol: a < b, "==": lambda a, b, tol: abs(a - b) <= (tol or 0),
          "!=": lambda a, b, tol: abs(a - b) > (tol or 0)}


def station_gaps(frames, start, end):
    """Beacon-to-Beacon gaps heard by one station, using only stretches where every
    Beacon in between has its station details (otherwise a gap is ambiguous)."""
    bea = [f for f in frames if f["beacon"] and start - dt.timedelta(minutes=2) <= f["t"] <= end]
    gaps, last, have_all = [], {}, True
    for f in bea:
        rx = receptions(f)
        if rx is None:
            last, have_all = {}, False  # unknown which stations heard this one
            continue
        for r in rx:
            if r["crc_error"]:
                continue
            p = last.get(r["station"])
            if p and start <= r["t"] <= end:
                gaps.append({"station": r["station"], "from": iso(p[0]), "to": iso(r["t"]),
                             "gap_s": round((r["t"] - p[0]).total_seconds(), 1),
                             "sc_gap_s": (f["sc_time"] - p[1]) if f["sc_time"] and p[1] else None})
            last[r["station"]] = (r["t"], f["sc_time"])
    return gaps, have_all


def sc_gaps(frames, start, end):
    """Gaps between consecutive Beacons by Electra's own clock (station-independent)."""
    sc = sorted({f["sc_time"] for f in frames if f["beacon"] and f["sc_time"] and start <= f["t"] <= end})
    return [{"from_sc": a, "to_sc": b, "gap_s": b - a} for a, b in zip(sc, sc[1:])]


def evaluate(e, frames, t_now, final):
    start, end = parse_t(e["from"]), parse_t(e["until"])
    op = OPS_FN.get(e.get("op"))
    val, tol = e.get("value"), e.get("tolerance")
    out = {"id": e.get("id"), "field": e.get("field"), "op": e.get("op"), "value": val, "tolerance": tol,
           "from": e.get("from"), "until": e.get("until")}
    closed = t_now > end and final
    if e.get("event") and not e.get("field"):
        # {"event": "fileManager.CalculateCrcSucceeded", "value": "0x41894B1D"}: met when that event is heard
        # in [from, until] with an argument equal to value (ints compared numerically, hex allowed)
        import re

        want = str(e["event"]).split(".", 1)[-1] if str(e["event"]).count(".") > 1 else str(e["event"])
        want = want.rsplit(".", 2)[-2] + "." + want.rsplit(".", 1)[-1] if "." in want else want

        def num(x):
            try:
                return int(str(x), 0)
            except ValueError:
                return None
        target = e.get("value")
        seen, match = [], []
        for f in frames:
            if not (start <= f["t"] <= end and "event" in f["kinds"]):
                continue
            for item in contents(f["raw"], f["t"]).split(" | "):
                m = re.match(r"EVT ([\w.]+)\((.*)\)$", item)
                if not m or not m.group(1).endswith(want):
                    continue
                args = dict(a.split("=", 1) for a in re.split(r", (?=\w+=)", m.group(2)) if "=" in a)
                rec = {"t": iso(f["t"]), "stations": _stations(f), "tinygs_id": f["id"], "event": m.group(1),
                       "args": args}
                seen.append(rec)
                if target is None or any(v == str(target) or (num(v) is not None and num(v) == num(target))
                                         for v in args.values()):
                    match.append(rec)
        out.update(event=e["event"], expected=target, seen=seen,
                   expected_int=num(target) if target is not None else None)
        if match:
            v = "met"
        elif seen:
            v = "not_met" if closed else "pending"
        else:
            v = "no_data" if closed else "pending"
        return {**out, "verdict": v}
    if e.get("packet") and not e.get("field"):
        want = str(e["packet"]).rsplit(".", 1)[-1]
        hits = [{"t": iso(f["t"]), "stations": _stations(f), "tinygs_id": f["id"], "channels": ch,
                 "sc_time": iso(dt.datetime.fromtimestamp(secs, UTC)) if secs else None}
                for f in frames if start <= f["t"] <= end and any(k.startswith("tlm") for k in f["kinds"])
                for name, ch, secs in telemetry(f["raw"], f["t"]) if name == want]
        out.update(packet=want, count=len(hits), samples=hits)
        return {**out, "verdict": "met" if hits else ("no_data" if closed else "pending")}
    if op is None:
        return {**out, "verdict": "no_data", "note": f"unsupported op {e.get('op')!r}"}
    if e.get("field") == "beacon_spacing_s":
        gaps, complete = station_gaps(frames, start, end)
        hits = [g for g in gaps if op(g["gap_s"], val, tol)]
        scg = sc_gaps(frames, start, end)
        sc_hits = [g for g in scg if op(g["gap_s"], val, tol)]
        out.update(single_station_gaps=len(gaps), supporting=hits[:50],
                   sc_clock_gaps_matching=len(sc_hits), sc_clock_gap_hist=_hist([g["gap_s"] for g in scg]),
                   details_complete=complete,
                   basis="gaps between consecutive Beacons heard by one station (TinyGS usec_time); "
                         "sc_clock_* is the same from Electra's own Beacon clock, as a cross-check")
        if hits:
            v = "met"
        elif sc_hits and not gaps:
            # no single-station pairs (details missing), but Electra's own clock is unambiguous
            v = "met"
            out["basis_used"] = "sc_clock"
        elif gaps or scg:
            v = "not_met" if closed else "pending"
            if not gaps:
                out["basis_used"] = "sc_clock"
        else:
            v = "no_data" if closed else "pending"
        if v != "met" and sc_hits and "basis_used" not in out:
            out["note"] = "no single-station gap matched, but Electra's clock shows matching Beacon spacing"
        return {**out, "verdict": v}
    fld = str(e.get("field"))
    key = FIELDS.get(fld, FIELDS.get(fld.rsplit(".", 1)[-1]))
    if "ComCcsdsUart" in fld or ".authenticate." in "." + fld:
        key = None  # Beacon fields are the LoRa instance (ComCcsdsLora.authenticatelora.*), never UART
    if key is None:
        return {**out, "verdict": "no_data", "note": f"unknown field {e.get('field')!r}"}
    quant = e.get("quantifier") or ("any" if e.get("op") in (">=", ">") else "all")
    pts = [f for f in frames if f["beacon"] and start <= f["t"] <= end]
    sup = [{"t": iso(f["t"]), "value": f["beacon"][key], "stations": _stations(f), "tinygs_id": f["id"]}
           for f in pts if op(f["beacon"][key], val, tol)]
    bad = [{"t": iso(f["t"]), "value": f["beacon"][key], "stations": _stations(f), "tinygs_id": f["id"]}
           for f in pts if not op(f["beacon"][key], val, tol)]
    out.update(quantifier=quant, beacons_in_window=len(pts),
               highest=max((f["beacon"][key] for f in pts), default=None),
               supporting=sup[:5] + (sup[-5:] if len(sup) > 10 else sup[5:]), contradicting=bad[-10:])
    if key == "CurrentSequenceNumber" and pts:
        top = max(pts, key=lambda f: (f["beacon"][key], f["t"]))
        out["highest_seen"] = {"value": top["beacon"][key], "t": iso(top["t"]), "stations": _stations(top),
                               "last_accepted_seq": top["beacon"][key] - 1}
    if not pts:
        v = "no_data" if closed else "pending"
    elif quant == "any":
        v = "met" if sup else ("not_met" if closed else "pending")
    else:
        v = "not_met" if bad else ("met" if closed else "pending")
    return {**out, "verdict": v}


def _hist(xs):
    h = {}
    for x in xs:
        h[str(x)] = h.get(str(x), 0) + 1
    return dict(sorted(h.items(), key=lambda kv: float(kv[0]))[:30])


def _stations(f):
    rx = receptions(f)
    if rx is None:
        return f"{f['n_stations']} station(s), details not fetched yet"
    return sorted({r["station"] for r in rx if r["station"]})


def field_history(frames, start, end, key):
    before = [f for f in frames if f["beacon"] and f["t"] < start]
    inwin = [f for f in frames if f["beacon"] and start <= f["t"] <= end]
    after = [f for f in frames if f["beacon"] and f["t"] > end]
    prev = before[-1]["beacon"][key] if before else None
    changes, cur = [], prev
    for f in inwin:
        v = f["beacon"][key]
        if cur is None:
            cur = v
        elif v != cur:
            changes.append({"t": iso(f["t"]), "from": cur, "to": v, "stations": _stations(f), "tinygs_id": f["id"]})
            cur = v
    return {"before": {"value": prev, "t": iso(before[-1]["t"])} if before else None,
            "changes": changes,
            "end_of_window": {"value": cur, "t": iso(inwin[-1]["t"])} if inwin else None,
            "after": {"value": after[0]["beacon"][key], "t": iso(after[0]["t"])} if after else None,
            "max_in_window": max((f["beacon"][key] for f in inwin), default=None)}


def coverage_gaps(coverage, start, end):
    """Stretches inside [start, end] no snapshot's 50-packet window covered."""
    iv = sorted((c["oldest"], c["newest"]) for c in coverage if c["oldest"])
    s, e = start.timestamp() * 1000, end.timestamp() * 1000
    gaps, cur = [], s
    for a, b in iv:
        if b < cur:
            continue
        if a > cur and a < e:
            gaps.append([iso(dt.datetime.fromtimestamp(cur / 1000, UTC)),
                         iso(dt.datetime.fromtimestamp(min(a, e) / 1000, UTC))])
        cur = max(cur, b)
        if cur >= e:
            break
    # trailing stretch only up to the latest scrape (not "now"), so outputs don't change between scrapes
    snaps = [dt.datetime.strptime(c["snapshot"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
             for c in coverage if c.get("snapshot", "").endswith("Z")]
    last = min(end, max(snaps)) if snaps else end
    if cur < last.timestamp() * 1000:
        gaps.append([iso(dt.datetime.fromtimestamp(cur / 1000, UTC)), iso(last)])
    return gaps


# --------------------------------------------------------------------------- pass results


def pass_folder(pid):
    """Reuse the station's own folder when its AOS minute differs from ours by <= 3 min."""
    base = dt.datetime.strptime(pid, "%Y-%m-%d_%H%M")
    for d in range(4):
        for s in (d, -d):
            c = (base + dt.timedelta(minutes=s)).strftime("%Y-%m-%d_%H%M")
            if os.path.isdir(f"{OPS}/passes/{c}"):
                return c
    return pid


def write_pass(folder, frames, coverage, start, end, expect, final, meta, la_pass=None):
    t_now = now()
    win = [f for f in frames if start <= f["t"] <= end]
    d = f"{OPS}/passes/{folder}/tinygs"
    os.makedirs(d, exist_ok=True)
    per_station, rx_rows = {}, []
    missing = 0
    for f in win:
        rx = receptions(f)
        b = f["beacon"] or {}
        dec = [b.get(k, "") for k in ("BootCount", "CurrentMode", "Voltage", "CurrentSequenceNumber", "BytesReceived")]
        dec.append(" ".join(str(x) for x in b["AngularVelocity"]) if b.get("AngularVelocity")
                   else b.get("AngularVelocityMagnitude", ""))
        kind = "+".join(f["kinds"]) or "?"
        if rx is None:
            missing += 1
            rx_rows.append([iso(f["t"]), "", "", "", "", "", "", f["fc"], kind, f["sc_time"] or "", *dec, f["id"],
                            f"{f['n_stations']} station(s), details pending"])
            continue
        for r in rx:
            s = per_station.setdefault(r["station"], {"receptions": 0, "rssi": [], "snr": [], "first": None,
                                                      "last": None, "location": [r["lat"], r["lon"]]})
            s["receptions"] += 1
            for k in ("rssi", "snr"):
                if r[k] is not None:
                    s[k].append(r[k])
            s["first"] = s["first"] or iso(r["t"])
            s["last"] = iso(r["t"])
            rx_rows.append([iso(r["t"]), r["station"], r["lat"], r["lon"], r["rssi"], r["snr"], r["freq_error"],
                            f["fc"], kind, f["sc_time"] or "", *dec, f["id"], "crc_error" if r["crc_error"] else ""])
    stations = {k: {"receptions": v["receptions"], "first": v["first"], "last": v["last"], "location": v["location"],
                    "rssi_dbm": _stats(v["rssi"]), "snr_db": _stats(v["snr"])}
                for k, v in sorted(per_station.items(), key=lambda kv: -kv[1]["receptions"])}
    verdicts = [evaluate(e, frames, t_now, final) for e in expect]
    gaps, _ = station_gaps(frames, start, end)
    summary = {
        "final": final,
        "data_through_utc": iso(max((f["t"] for f in frames), default=None)),
        "window_utc": [iso(start), iso(end)],
        **meta,
        "frames_in_window": len(win),
        "beacons_in_window": sum(1 for f in win if f["beacon"]),
        "first_reception": {"t": iso(win[0]["t"]), "stations": _stations(win[0])} if win else None,
        "last_reception": {"t": iso(win[-1]["t"]), "stations": _stations(win[-1])} if win else None,
        "station_details_missing_for_frames": missing,
        "receptions_per_station": stations,
        "beacons": beacon_list(win),
        "fields": {k: field_history(frames, start, end, k) for k in TRACKED},
        "beacon_spacing": {
            "single_station_gaps": gaps,
            "sc_clock_gap_hist_s": _hist([g["gap_s"] for g in sc_gaps(frames, start, end)]),
        },
        "events": [{"t": iso(f["t"]), "stations": _stations(f), "tinygs_id": f["id"],
                    "items": [x[4:] for x in contents(f["raw"], f["t"]).split(" | ") if x.startswith("EVT ")]}
                   for f in win if "event" in f["kinds"]],
        "telemetry": [{"t": iso(f["t"]), "stations": _stations(f), "tinygs_id": f["id"], "packet": name,
                       "sc_time": iso(dt.datetime.fromtimestamp(secs, UTC)) if secs else None, "channels": ch}
                      for f in win if any(k.startswith("tlm") for k in f["kinds"])
                      for name, ch, secs in telemetry(f["raw"], f["t"])],
        "feed_coverage_gaps_utc": coverage_gaps(coverage, start, min(end, t_now)),
        "verdicts": verdicts,
        "notes": [
            "TinyGS serves the newest 50 Electra frames per page load; feed_coverage_gaps_utc lists stretches "
            "no scrape covered (frames there may exist but were not seen).",
            "CurrentSequenceNumber is Electra's next expected uplink seq (last accepted + 1).",
            "Voltage is ina219SysManager.Voltage (Beacon channel bytes 33-41).",
        ],
    }
    if la_pass:
        summary["la_pass"] = la_pass
    json.dump(summary, open(f"{d}/summary.json", "w"), indent=1, default=str)
    with open(f"{d}/receptions.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["utc", "station", "lat", "lon", "rssi_dbm", "snr_db", "freq_error_hz", "frame_counter", "kind",
                    "sc_time", "BootCount", "CurrentMode", "Voltage", "CurrentSequenceNumber", "BytesReceived",
                    "imuManager.AngularVelocity_xyz",
                    "tinygs_id", "note"])
        w.writerows(rx_rows)
    with open(f"{d}/frames.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["server_utc", "tinygs_id", "stations", "crc_ok", "kind", "contents", "raw_b64"])
        for fr in win:
            w.writerow([iso(fr["t"]), fr["id"], fr["n_stations"], fr["crc_ok"], "+".join(fr["kinds"]),
                        contents(fr["raw"], fr["t"]), fr["raw"]])
    vs = verdict_summary(verdicts)
    seq = summary["fields"]["CurrentSequenceNumber"]
    lines = [
        f"# TinyGS: {folder}" + ("" if final else " (interim)"),
        f"- **Verdicts:** {vs or 'no expectations (not an uplink pass)'}",
        f"- Window {iso(start)} to {iso(end)}: {len(win)} frames, {summary['beacons_in_window']} Beacons, "
        f"{len(stations)} station(s) with details" + (f", details pending for {missing}" if missing else ""),
        f"- CurrentSequenceNumber: before {(seq['before'] or {}).get('value')}, max in window {seq['max_in_window']}, "
        f"{len(seq['changes'])} change(s); {sum(len(x['items']) for x in summary['events'])} event(s) decoded "
        f"in {len(summary['events'])} frame(s) (summary.json `events`, frames.csv `contents`)",
        f"- Feed coverage gaps: {len(summary['feed_coverage_gaps_utc'])}. Data through "
        f"{summary['data_through_utc']}; details in summary.json",
    ]
    open(f"{d}/README.md", "w").write("\n".join(lines) + "\n")
    return f"passes/{folder}/tinygs", vs


def beacon_list(win):
    """Every Beacon in the window: times, Electra clock gap to the previous one, CurrentSequenceNumber,
    imuManager.AngularVelocity, and each receiving station with RSSI/SNR (when details are fetched)."""
    out, prev_sc = [], None
    for f in win:
        b = f["beacon"]
        if not b:
            continue
        rx = receptions(f)
        out.append({
            "t": iso(f["t"]),
            "sc_time": iso(dt.datetime.fromtimestamp(f["sc_time"], UTC)) if f["sc_time"] else None,
            "sc_gap_s": (f["sc_time"] - prev_sc) if f["sc_time"] and prev_sc else None,
            "ComCcsdsLora.authenticatelora.CurrentSequenceNumber": b["CurrentSequenceNumber"],
            "ReferenceDeployment.lora.BytesReceived": b["BytesReceived"],
            **({"ReferenceDeployment.imuManager.AngularVelocity": dict(zip("xyz", b["AngularVelocity"]))}
               if b.get("AngularVelocity") else
               {"ReferenceDeployment.detumbleManager.AngularVelocityMagnitude": b.get("AngularVelocityMagnitude")}),
            "ReferenceDeployment.ina219SysManager.Voltage": b["Voltage"],
            "stations": ([{"station": r["station"], "t": iso(r["t"]), "rssi_dbm": r["rssi"], "snr_db": r["snr"],
                           "freq_error_hz": r["freq_error"]} for r in rx] if rx is not None
                         else f"{f['n_stations']} station(s), details pending"),
            "tinygs_id": f["id"],
        })
        if f["sc_time"]:
            prev_sc = f["sc_time"]
    return out


def verdict_summary(vs):
    parts = []
    for v in vs:
        s = f"{v['id']} {v['verdict']}"
        if v.get("highest_seen"):
            s += f" ({v['highest_seen']['value']})"
        parts.append(s)
    return ", ".join(parts)


def _stats(xs):
    if not xs:
        return None
    return {"n": len(xs), "best": max(xs), "median": sorted(xs)[len(xs) // 2], "worst": min(xs)}


# --------------------------------------------------------------------------- status


def _v_state(b):
    if b["SysPower"] == 0 and b["Voltage"] >= V_MIN:
        return "solar"
    if b["SysPower"] > 0 and V_BATT_MIN <= b["Voltage"] <= V_BATT_BAND_MAX:
        return "battery"
    return None


def _switchover(f, by_sc):
    """True when f is the lone in-band Beacon between a solar and a battery Beacon (either order).

    by_sc is keyed and sorted on (BootCount, sc_time); neighbours must share f's boot and lie within
    SWITCH_WINDOW_S of f by both spacecraft and receipt time, so a clock reset can't pair Beacons across boots."""
    k = (f["beacon"]["BootCount"], f["sc_time"])
    i = next((n for n, g in enumerate(by_sc) if (g["beacon"]["BootCount"], g["sc_time"]) == k), None)
    if not f["crc_ok"] or not f["sc_time"] or i is None or i == 0 or i == len(by_sc) - 1:
        return False
    a, b = by_sc[i - 1], by_sc[i + 1]
    for g in (a, b):
        if (g["beacon"]["BootCount"] != k[0] or abs(g["sc_time"] - f["sc_time"]) > SWITCH_WINDOW_S
                or abs((g["t"] - f["t"]).total_seconds()) > SWITCH_WINDOW_S):
            return False
    return {_v_state(a["beacon"]), _v_state(b["beacon"])} == {"solar", "battery"}


def write_status(state, frames):
    t_now = now()
    bea = [f for f in frames if f["beacon"]]
    by_sc = [f for _, f in sorted({(f["beacon"]["BootCount"], f["sc_time"]): f
                                   for f in bea if f["crc_ok"] and f["sc_time"]}.items())]
    alerts, vnotes, switches = [], [], []
    for f in bea:
        if f["t"] < t_now - dt.timedelta(days=2):
            continue
        b = f["beacon"]
        why = []
        if b["BootCount"] > boot_base(f["t"]):
            why.append(f"BootCount {b['BootCount']} > {boot_base(f['t'])}")
        if b["CurrentMode"] != MODE_OK:
            why.append(f"mode {b['CurrentMode']} != {MODE_OK}")
        if b["Voltage"] < V_MIN:
            # ~8.4 V with SysPower > 0 is the battery-connected reading (ops README); only
            # a low reading with the battery disconnected, or below V_BATT_MIN, alerts.
            # SysPower 0 at 8.x V is the switch-over Beacon as the battery reconnects (seen 2026-10-06 17:55:25,
            # next Beacon 8.376 V / 0.378 W), so the battery band is judged by voltage alone.
            if b["Voltage"] >= V_BATT_MIN and (b["SysPower"] > 0 or b["Voltage"] <= V_BATT_BAND_MAX):
                if f["crc_ok"]:
                    vnotes.append(f)
            elif V_BATT_MIN <= b["Voltage"] and _switchover(f, by_sc):
                switches.append(f)
            else:
                why.append(f"Voltage {b['Voltage']} V < {V_MIN} V (SysPower {b['SysPower']} W)")
        if why and f["crc_ok"]:
            alerts.append((f, why))
    recent = [f for f in frames if f["t"] >= t_now - dt.timedelta(days=2) and f["crc_ok"]]
    for f in recent:
        if "Beacon" in f["kinds"] and not f["beacon"]:
            ref = H1_DICT_REF if f["t"] >= H1_SWAP else DICT_REF
            alerts.append((f, [f"Beacon did not decode (dictionary missing or changed: {ref})"]))
        if "tlm8" in f["kinds"] and f["t"] >= H1_SWAP and not f.get("bytes_sent"):
            alerts.append((f, [f"Radio packet did not decode (dictionary missing or changed: {H1_DICT_REF})"]))
    # A reset sets the clock back for good; a late TinyGS copy of an older Beacon sits behind its neighbours on
    # both sides, so it is skipped and the clock is judged against the Beacon after it.
    timed, prev = [f for f in recent if f["beacon"] and f["sc_time"]], None
    for i, f in enumerate(timed):
        nxt = timed[i + 1] if i + 1 < len(timed) else None
        if prev and f["sc_time"] < prev["sc_time"] - SC_BACKWARDS_S:
            if nxt and nxt["sc_time"] >= prev["sc_time"] - SC_BACKWARDS_S:
                continue  # late copy
            alerts.append((f, [(f"spacecraft time {f['sc_time'] - prev['sc_time']} s behind the Beacon received "
                                f"{iso(prev['t'])}: possible reset")]))
        prev = f
    # The radio's BytesSent restarts at 0 on every boot and rides in the Radio packet, which TinyGS lists even
    # while it drops Beacon-first h1 frames. Electra's clock survives a reboot, so in packet-time order the
    # counter only falls at a reset; receipt order would trip on late, queued packets.
    # A packet stamped far from its receipt time means the clock itself restarted; it is left out of the order.
    radio = []
    for f in recent:
        if not f.get("bytes_sent"):
            continue
        pkt = dt.datetime.fromtimestamp(f["bytes_sent"][0], UTC)
        if not f["t"] - PKT_LAG_MAX <= pkt <= f["t"] + dt.timedelta(minutes=5):
            alerts.append((f, [f"Radio packet stamped {iso(pkt)}, far from its receipt: clock reset?"]))
            continue
        radio.append((pkt, f["bytes_sent"][1], f))
    radio.sort(key=lambda r: r[:2])
    for (_, a, _), (pkt, b, f) in itertools.pairwise(radio):
        if b < a and not any(lo <= pkt <= hi for lo, hi in KNOWN_BOOTS_PKT):
            alerts.append((f, [f"radio BytesSent fell from {a} to {b} (packet {iso(pkt)}): possible reset"]))
    for f in frames:
        if f["t"] < max(t_now - dt.timedelta(days=2), V202_BOOT) or "event" not in f["kinds"]:
            continue
        text = contents(f["raw"], f["t"])
        if not text or text.startswith("decode error"):
            alerts.append((f, ["event frame did not decode, so boot events can't be checked: fix the dictionary"]))
            continue
        hits = sorted({m.group(1) for item in text.split(" | ")
                       if (m := re.match(r"EVT ([\w.]+)\(", item)) and m.group(1).endswith(BOOT_EVENTS)})
        if hits and not any(a <= f["t"] <= b for a, b in KNOWN_BOOTS):
            alerts.append((f, [f"startup event(s) {', '.join(hits)}: possible reset"]))
    alerts.sort(key=lambda fw: fw[0]["t"])
    last = bea[-1] if bea else None
    # Known by frame id, but never a decode failure: that is about the scraper, not the frame
    is_known = lambda f, w: f["id"] in KNOWN_ALERTS and not any("did not decode" in x for x in w)
    known = [(f, w) for f, w in alerts if is_known(f, w)]
    alerts = [(f, w) for f, w in alerts if not is_known(f, w)]
    lines = []
    if alerts:
        lines += ["# ALERT", ""]
        lines += [f"- {iso(f['t'])} ({_fmt_st(f)}): {'; '.join(w)} (TinyGS {f['id']})" for f, w in alerts[-15:]]
        lines += [f"- {len(alerts)} alert(s) in the last 48 h", ""]
    else:
        lines += [(f"ALERT: none in the last 48 h (BootCount > {BOOT_BASE_V202} since the v2.0.2 boot, "
                   f"{BOOT_BASE_H1} since the h1 swap, {BOOT_BASE} before; mode != {MODE_OK}; "
                   f"an abnormal Voltage < {V_MIN} V; a Beacon that won't decode; spacecraft time going backwards; "
                   "radio BytesSent falling; or "
                   "startup events after the v2.0.2 boot)"), ""]
    if known:
        lines += ["Known, expected (not an alert):", ""]
        lines += [f"- {iso(f['t'])}: {'; '.join(w)} — {KNOWN_ALERTS[f['id']]} (TinyGS {f['id']})" for f, w in known]
        lines += [""]
    if vnotes:
        lines += [f"Voltage note (not an alert): {len(vnotes)} Beacon(s) in the last 48 h read "
                  f"{min(f['beacon']['Voltage'] for f in vnotes)}..{max(f['beacon']['Voltage'] for f in vnotes)} V "
                  f"with SysPower > 0, latest {iso(vnotes[-1]['t'])}. That is the battery-connected reading "
                  "(ops README: real battery about 8.4 V; 10-11 V with Power 0 is the solar reading with the "
                  f"protection circuit open), so it is not treated as < {V_MIN} V. Readings below {V_BATT_MIN} V, "
                  f"or between {V_BATT_BAND_MAX} and {V_MIN} V with SysPower 0, do alert.", ""]
    if switches:
        lines += [f"Switch-over note (not an alert): {len(switches)} lone Beacon(s) in the last 48 h read between "
                  "a solar and a battery Beacon, as the battery switched in or out mid-reading: "
                  + ", ".join(f"{iso(f['t'])} {f['beacon']['Voltage']} V" for f in switches[-5:])
                  + f". Two in a row, or one without both neighbours within {SWITCH_WINDOW_S} s, still alert.", ""]
    # Beacons are a minority of h1 frames, so liveness comes from the newest frame of any kind
    newest = max(frames, key=lambda f: f["t"], default=None)
    heard = (f"{iso(newest['t'])} ({'+'.join(newest['kinds']) or '?'}, {newest['n_stations'] or '?'} station(s))"
             if newest else "none held")
    lines += [
        "# TinyGS scraper status (PROVES Electra, NORAD 69795)",
        "",
        f"- **Last successful scrape:** {state.get('last_ok_scrape')}",
        f"- **Newest Electra frame of any kind:** {heard}",
        f"- **Cadence:** baseline every {BASE_CADENCE_MIN} min; extra scrapes at LOS+15 min and one orbit later for "
        f"every LA pass; every {UPLINK_CADENCE_MIN} min inside armed uplink windows; `ops/uplinks/` on "
        f"`{UPLINK_BRANCH}` polled every {POLL_MIN} min. Up to {DETAILS_PER_RUN} per-station detail fetches per "
        "scrape, 1/min, pass/uplink windows first.",
        f"- **Results branch:** `{OPS_BRANCH}` (the operator chose not to have this session push to `main`; "
        "read this file, `la-passes.json` and `passes/*/tinygs/` from that branch).",
        "- **Source:** TinyGS `/v4/packets?satellite=PROVES_Electra`, all stations worldwide, newest 50 frames per load.",
        "",
        "## Latest Electra Beacon held",
        "",
    ]
    if last:
        b = last["beacon"]
        lines += [
            "| Field | Value |", "|---|---|",
            f"| Time (TinyGS server) | {iso(last['t'])} ({pdt(last['t'])}) |",
            f"| Electra clock | {iso(dt.datetime.fromtimestamp(last['sc_time'], UTC)) if last['sc_time'] else ''} |",
            f"| Receiving station(s) | {_fmt_st(last)} |",
            f"| CurrentSequenceNumber | {b['CurrentSequenceNumber']} |",
            f"| lora.BytesReceived | {b['BytesReceived']} |",
            f"| BootCount | {b['BootCount']} |",
            f"| CurrentMode | {b['CurrentMode']} |",
            f"| ina219SysManager.Voltage | {b['Voltage']} V |",
            f"| TinyGS id | {last['id']} |",
            "",
        ]
        day = [f for f in bea if f["t"] > t_now - dt.timedelta(hours=24)]
        if day:
            seqs = [f["beacon"]["CurrentSequenceNumber"] for f in day]
            rxb = [f["beacon"]["BytesReceived"] for f in day if f["beacon"]["BytesReceived"] is not None] or ["?"]
            vs = [f["beacon"]["Voltage"] for f in day]
            lines += [f"Last 24 h: {len(day)} Beacons; CurrentSequenceNumber {min(seqs)}..{max(seqs)}; "
                      f"BytesReceived {min(rxb)}..{max(rxb)}; Voltage {min(vs)}..{max(vs)} V.", ""]
    else:
        lines += ["No Beacon held yet.", ""]
    ups = state.get("uplinks_cache", {})
    lines += ["## Uplink files seen", ""]
    lines += [f"- `{k}`: {state.get('uplink_verdicts', {}).get(k, 'pending')}" for k in sorted(ups)] or ["- none yet"]
    nxt = [p for p in known_passes(state) if parse_t(p["los_utc"]) > t_now][:3]
    lines += ["", "## Next LA passes", ""]
    lines += [f"- {p['id']}: peak {p['peak_el_deg']} deg at {p['peak_utc']} ({p['peak_pdt']})" for p in nxt]
    lines += ["", "## Verdict rules", "",
              "- Telemetry fields: ops `>=`/`>` are met by **any** Beacon in [from, until]; other ops need **all** "
              "Beacons to satisfy them. Add `\"quantifier\": \"any\"|\"all\"` to an expect entry to override.",
              "- `beacon_spacing_s`: gaps between consecutive Beacons heard by one station, counted only where "
              "every Beacon in between has station details; Electra's own clock is reported as a cross-check.",
              "- Verdicts stay `pending` until `until` has passed and a scrape after `until + 2 h` has run.", ""]
    os.makedirs(f"{OPS}/ops/scraper", exist_ok=True)
    open(f"{OPS}/ops/scraper/STATUS.md", "w").write("\n".join(lines))
    return bool(alerts)


def _fmt_st(f):
    s = _stations(f)
    return ", ".join(s) if isinstance(s, list) else s


# --------------------------------------------------------------------------- analyze


def analyze(state):
    frames, coverage = load_frames()
    t_now = now()
    out_paths, msgs = [], []
    ups = state.get("uplinks_cache", {})
    last_ok = parse_t(state["last_ok_scrape"]) if state.get("last_ok_scrape") else None
    handled = set()
    for name, u in sorted(ups.items()):
        try:
            aos = parse_t(u["pass"]["aos"])
            exp = u.get("expect", [])
            until = max((parse_t(e["until"]) for e in exp), default=parse_t(u["pass"]["los"]))
        except (KeyError, ValueError) as e:
            log("WARN uplink", name, "unreadable:", e)
            continue
        start, end = aos - dt.timedelta(minutes=ORBIT_MIN), until + dt.timedelta(hours=2)
        if t_now < start:
            continue
        final = bool(last_ok and last_ok > end)
        meta = {"uplink_file": f"ops/uplinks/{name}.json", "seq_sent": u.get("seq_sent"), "mode": u.get("mode")}
        path, vs = write_pass(name, frames, coverage, start, end, exp, final, meta)
        handled.add(name)
        state.setdefault("uplink_verdicts", {})[name] = vs + (" (final)" if final else " (interim)")
        out_paths.append(path)
        msgs.append((name, vs, final))
    for p in known_passes(state):
        aos, los = parse_t(p["aos_utc"]), parse_t(p["los_utc"])
        folder = pass_folder(p["id"])
        if folder in handled or t_now < los + dt.timedelta(minutes=15):
            continue
        start, end = aos - dt.timedelta(minutes=5), los + dt.timedelta(minutes=15 + ORBIT_MIN)
        final = bool(last_ok and last_ok > end)
        path, vs = write_pass(folder, frames, coverage, start, end, [], final,
                              {"pass_window_utc": [iso(start), iso(los + dt.timedelta(minutes=15))],
                               "after_window_utc": [iso(los + dt.timedelta(minutes=15)), iso(end)]}, la_pass=p)
        out_paths.append(path)
        n = sum(1 for f in frames if start <= f["t"] <= los + dt.timedelta(minutes=15))
        msgs.append((folder, f"{n} frame(s) AOS-5..LOS+15", final))
    alert = write_status(state, frames)
    return out_paths, msgs, alert


def commit_all(state, out_paths, msgs, alert):
    paths = ["ops/scraper"] + out_paths
    changed = [m for m in msgs if git("status", "--porcelain", "--", f"passes/{m[0]}/tinygs").strip()]
    if changed:
        head = "; ".join(f"{n} {v}" + ("" if fin else " (interim)") for n, v, fin in changed[:3])
        msg = f"tinygs: {head}"
    else:
        msg = f"tinygs: status {state.get('last_ok_scrape')}" + (" ALERT" if alert else "")
    if commit_push(msg[:200], paths):
        log("committed:", msg)


# --------------------------------------------------------------------------- loop


def due_scrape(state, t_now):
    last = parse_t(state["last_ok_scrape"]) if state.get("last_ok_scrape") else None
    last_try = parse_t(state["scrapes"][-1]["t"]) if state.get("scrapes") else None
    core = in_pass_core(state, t_now)
    if last_try and t_now - last_try < dt.timedelta(minutes=PASS_CADENCE_MIN if core else 8):
        return None  # never more often than this, even after a failure
    if core and (last is None or t_now - last >= dt.timedelta(minutes=PASS_CADENCE_MIN)):
        return f"uplink pass core {core}"
    if last is None or t_now - last >= dt.timedelta(minutes=BASE_CADENCE_MIN):
        return "baseline"
    if state.get("gap_retry_at") and t_now >= parse_t(state["gap_retry_at"]):
        return "gap-retry"
    fired = set(state.get("fired", []))
    for p in known_passes(state):
        los = parse_t(p["los_utc"])
        for tag, at in (("los15", los + dt.timedelta(minutes=15)),
                        ("orbit", los + dt.timedelta(minutes=15 + ORBIT_MIN))):
            key = f"{p['aos_utc']}:{tag}"
            if key not in fired and at <= t_now < at + dt.timedelta(hours=3):
                state.setdefault("fired", []).append(key)
                return f"pass {p['id']} {tag}"
    for name, u in state.get("uplinks_cache", {}).items():
        try:
            a = parse_t(u["pass"]["aos"]) - dt.timedelta(minutes=5)
            end = max(parse_t(e["until"]) for e in u["expect"]) + dt.timedelta(hours=2, minutes=10)
        except (KeyError, ValueError):
            continue
        if a <= t_now <= end and t_now - last >= dt.timedelta(minutes=UPLINK_CADENCE_MIN):
            return f"uplink {name}"
        # fast-Beacon marker windows: one 50-frame page covers only ~8 min of 10 s Beacons
        for e in u.get("expect", []):
            try:
                if e.get("field") != "beacon_spacing_s" or float(e["value"]) > 15:
                    continue
                f0 = parse_t(e["from"]) - dt.timedelta(minutes=2)
                f1 = parse_t(e["until"]) + dt.timedelta(minutes=10)
            except (KeyError, ValueError, TypeError):
                continue
            if f0 <= t_now <= f1 and t_now - last >= dt.timedelta(minutes=MARKER_CADENCE_MIN):
                return f"uplink {name} marker {e.get('id')}"
    return None


def in_pass_core(state, t_now):
    """Name of the armed uplink whose pass is between AOS-5 min and LOS+15 min, else None."""
    for name, u in state.get("uplinks_cache", {}).items():
        try:
            if parse_t(u["pass"]["aos"]) - dt.timedelta(minutes=5) <= t_now <= \
                    parse_t(u["pass"]["los"]) + dt.timedelta(minutes=15):
                return name
        except (KeyError, ValueError, TypeError):
            continue
    return None


def next_sleep_s(state, t_now):
    """1 min inside an armed pass core, 4 min in marker windows, else POLL_MIN, but never past the
    start (AOS-5 min) of an armed pass's core window."""
    if in_pass_core(state, t_now):
        return 60
    s = 60 * (4 if in_marker_window(state, t_now) else POLL_MIN)
    for u in state.get("uplinks_cache", {}).values():
        try:
            dt_s = (parse_t(u["pass"]["aos"]) - dt.timedelta(minutes=5) - t_now).total_seconds()
        except (KeyError, ValueError, TypeError):
            continue
        if 0 < dt_s < s:
            s = dt_s + 1
    return max(s, 5)


def in_marker_window(state, t_now):
    if in_pass_core(state, t_now):
        return True
    for u in state.get("uplinks_cache", {}).values():
        for e in u.get("expect", []):
            try:
                if e.get("field") == "beacon_spacing_s" and float(e["value"]) <= 15 and \
                        parse_t(e["from"]) - dt.timedelta(minutes=6) <= t_now <= parse_t(e["until"]) + dt.timedelta(minutes=10):
                    return True
            except (KeyError, ValueError, TypeError):
                continue
    return False


def refresh_uplinks(state):
    try:
        sync_ops()
        ups = uplinks()
        new = sorted(set(ups) - set(state.get("uplinks_cache", {})))
        if new:
            log("new uplink file(s):", new)
        state["uplinks_cache"] = ups
    except RuntimeError as e:
        log("WARN repo sync failed:", e)


def refresh_predictions(state, t_now):
    lp = state.get("last_predict")
    if not lp or t_now - parse_t(lp) > dt.timedelta(hours=24) or not os.path.exists(f"{OPS}/ops/scraper/la-passes.json"):
        try:
            doc = predict()
            merge_passes(state, doc)
            os.makedirs(f"{OPS}/ops/scraper", exist_ok=True)
            json.dump(doc, open(f"{OPS}/ops/scraper/la-passes.json", "w"), indent=1)
            state["last_predict"] = iso(t_now)
            log("predicted", len(doc["passes"]), "passes")
        except Exception as e:  # noqa: BLE001
            log("WARN prediction failed:", e)


def publish(state):
    """One scheduled run after `scripts/cloud.sh cycle` and `save` (GitHub Actions on the station runner):
    no TinyGS page loads. Refresh uplinks and pass predictions, record the newest snapshot as the last good
    scrape, rebuild STATUS.md and the pass files, commit and push to OPS_BRANCH."""
    t_now = now()
    refresh_uplinks(state)
    refresh_predictions(state, t_now)
    for f in reversed(snapshot_files()):  # cycle.sh also keeps snapshots the tracker rejected; skip those
        m = re.search(r"_(\d{8}T\d{6}Z)", os.path.basename(f))
        try:
            v = json.load(gzip.open(f)).get(FEED)
        except (OSError, ValueError, EOFError, AttributeError):
            continue
        if m and (v.get("packets") if isinstance(v, dict) else v):
            state["last_ok_scrape"] = iso(dt.datetime.strptime(m[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC))
            break
    out_paths, msgs, alert = analyze(state)
    save_state(state)
    commit_all(state, out_paths, msgs, alert)


def tick(state):
    t_now = now()
    refresh_uplinks(state)
    refresh_predictions(state, t_now)
    why = due_scrape(state, t_now)
    if why:
        log("scrape:", why)
        scrape(state)
    save_state(state)
    # commit on a scrape, on details arriving (pass files change), or as a 6 h heartbeat
    out_paths, msgs, alert = analyze(state)
    save_state(state)
    commit_all(state, out_paths, msgs, alert)
    archive_save()


def archive_save():
    """Push new raw snapshots and detail files to the tinygs-archive branch (scripts/cloud.sh save;
    write-once files, a no-op when nothing is new)."""
    try:
        r = subprocess.run([f"{REPO}/scripts/cloud.sh", "save"], capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        log("WARN archive save timed out")
        return
    msg = (r.stderr or r.stdout).strip().splitlines()
    if r.returncode:
        log("WARN archive save failed:", " | ".join(msg[-3:]))
    elif msg and "saved" in msg[-1]:
        log(msg[-1])


def run():
    log("loop start; pid", os.getpid())
    open(f"{ROOT}/electra_ops.pid", "w").write(str(os.getpid()))
    while True:
        state = load_state()
        try:
            tick(state)
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            log("ERROR tick:", repr(e))
        save_state(state)
        time.sleep(next_sleep_s(state, now()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "tick", "predict", "scrape", "analyze", "publish"])
    a = ap.parse_args()
    os.makedirs(ROOT, exist_ok=True)
    state = load_state()
    if a.cmd == "run":
        run()
    elif a.cmd == "tick":
        tick(state)
    elif a.cmd == "predict":
        doc = predict()
        merge_passes(state, doc)
        print(json.dumps(doc["passes"], indent=1))
    elif a.cmd == "scrape":
        scrape(state)
    elif a.cmd == "publish":
        publish(state)
    elif a.cmd == "analyze":
        out_paths, msgs, alert = analyze(state)
        print(out_paths, msgs, alert)
    save_state(state)


if __name__ == "__main__":
    main()
