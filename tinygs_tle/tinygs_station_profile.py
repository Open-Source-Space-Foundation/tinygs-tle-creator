#!/usr/bin/env python3
"""Load one public TinyGS station profile page and capture every api.tinygs.com response.

Same headless-browser route as tinygs_packet_detail.py, but anonymous unless
--auth-state is passed (the 12-20 pilot showed a station page needs no login). The result is one dict: the page's final URL, title and fetch time, the status of
the document, every api.tinygs.com response (url, status, JSON body or error),
and `challenge` when TinyGS looks like it is gating us (403/429/503, a
`cf-mitigated` header, a "Just a moment" title), with Retry-After in seconds
when the server sent it.

DEFAULT_URL_TEMPLATE was verified by the 12-20 pilot (5 of 5 pages loaded
anonymously, each with a 200 JSON /v3/station/NAME@USERID response).

Privacy: for a station page, sanitize_capture() keeps only the
/v<n>/station/NAME@USERID response and, from its body, only PROFILE_FIELDS
(pictures become a count). Location, local IP, Wi-Fi RSSI and every other field
are dropped. For the list page it keeps station-scoped responses, drops
user/auth endpoints, redacts credential-like keys and rounds coordinates.
fetch_page() returns the raw capture; every caller that stores one runs it
through sanitize_capture() first.

Usage:
    tinygs_station_profile.py NAME@USERID [--url-template URL] [--out FILE]
                                          [--auth-state FILE]
"""

import argparse
import asyncio
import email.utils
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

DEFAULT_URL_TEMPLATE = "https://app.tinygs.com/station/{name}@{user_id}"
# Station setup fields the 12-20 pilot found on /v3/station/{key}; nothing else is stored.
PROFILE_FIELDS = (
    "antenna", "antennaBand", "description", "version", "status", "test", "tx",
    "creationDate", "lastSeen", "confirmedPackets", "telemetryPackets",
)  # fmt: skip
STATION_PATH = re.compile(r"/v\d+/station/([^/]+)")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
# Path segments that mark user-scoped or credential endpoints; such responses are dropped.
PRIVATE_SEGMENTS = {
    "user", "users", "me", "auth", "login", "logout", "session", "sessions",
    "token", "tokens", "account", "accounts", "credentials", "oauth",
}  # fmt: skip
SECRET_KEY = re.compile(
    r"token|password|pass|email|mqtt|secret|session|auth|key", re.IGNORECASE
)
COORD_KEY = re.compile(r"lat|lon|lng|location|position|coord", re.IGNORECASE)
REDACTED = "[redacted]"
COORD_DECIMALS = 2
CHALLENGE_STATUSES = (403, 429, 503)
CHALLENGE_TITLE = re.compile(
    r"just a moment|attention required|verify you are human", re.I
)


def station_key(name: str, user_id) -> str:
    return f"{name}@{user_id}"


def split_key(key: str) -> tuple[str, str]:
    name, sep, user_id = key.rpartition("@")
    if not sep or not name or not user_id:
        raise ValueError(f"bad station key {key!r}; expected NAME@USERID")
    return name, user_id


def station_url(template: str, key: str) -> str:
    name, user_id = split_key(key)
    return template.format(name=quote(name, safe=""), user_id=quote(user_id, safe=""))


def _segments(url: str) -> list[str]:
    return [s.lower() for s in urlsplit(url).path.split("/") if s]


def station_scoped(url: str, key: str | None) -> bool:
    """Keep a response only if it is about the station(s) asked for.

    For a station job (`key` given) only the station endpoint /v<n>/station/KEY
    counts. For the list job (`key` None) a `station` or `stations` path segment
    is enough, and a user/auth/session path never is.
    """
    if "api.tinygs.com" not in url:
        return False
    if key is not None:
        m = STATION_PATH.fullmatch(urlsplit(url).path)
        return bool(m) and unquote(m.group(1)) == key
    segs = set(_segments(url))
    return not PRIVATE_SEGMENTS & segs and bool({"station", "stations"} & segs)


def profile_fields(body):
    """PROFILE_FIELDS of a station body, with `pictures` reduced to `pictures_count`."""
    if not isinstance(body, dict):
        return {}
    out = {k: body[k] for k in PROFILE_FIELDS if k in body}
    if isinstance(body.get("pictures"), list):
        out["pictures_count"] = len(body["pictures"])
    return out


def redact(value, rounding: bool = False):
    """Copy of a JSON value with secret-looking keys blanked and coordinates rounded."""
    if isinstance(value, dict):
        return {
            k: REDACTED
            if SECRET_KEY.search(str(k))
            else redact(v, rounding or bool(COORD_KEY.search(str(k))))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v, rounding) for v in value]
    if rounding and isinstance(value, float):
        return round(value, COORD_DECIMALS)
    return value


def bare_url(url: str) -> str:
    """`url` without query, fragment or ;params."""
    parts = urlsplit(url)
    return parts._replace(path=parts.path.split(";")[0], query="", fragment="").geturl()


def sanitize_capture(capture: dict, key: str | None) -> dict:
    """The capture reduced to what may be stored (see module doc). `key` None = list page."""
    kept = []
    for a in capture.get("api") or []:
        if not isinstance(a, dict) or not station_scoped(str(a.get("url", "")), key):
            continue
        entry = {
            **a,
            "url": bare_url(a["url"]),
        }
        if "json" in entry:
            entry["json"] = (
                redact(entry["json"]) if key is None else profile_fields(entry["json"])
            )
        kept.append(entry)
    out = {
        **capture,
        "api": kept,
        "api_dropped": len(capture.get("api") or []) - len(kept),
    }
    if "final_url" in out:
        out["final_url"] = bare_url(out["final_url"])
    return out


def parse_retry_after(value: str | None, now: datetime | None = None) -> int | None:
    """Retry-After as whole seconds from either of its two HTTP forms."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return int(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0, int((when - now).total_seconds()))


def detect_challenge(
    document_status: int | None,
    api_statuses: list[int],
    title: str,
    headers: list[dict],
) -> dict | None:
    """{reason, retry_after_s} when the document or any api call looks gated.

    `headers` holds the response headers (lower-case keys) of the document and
    of every api call, in the order they arrived.
    """
    reason = None
    for status in [document_status, *api_statuses]:
        if status in CHALLENGE_STATUSES:
            reason = f"http {status}"
            break
    if reason is None and any("cf-mitigated" in h for h in headers):
        reason = "cf-mitigated header"
    if reason is None and CHALLENGE_TITLE.search(title or ""):
        reason = f"challenge page title {title!r}"
    if reason is None:
        return None
    retry = next(
        (
            r
            for r in (parse_retry_after(h.get("retry-after")) for h in headers)
            if r is not None
        ),
        None,
    )
    return {"reason": reason, "retry_after_s": retry}


BODY_TIMEOUT_S = 15
# goto 60 s + network idle 30 s + 2 s + bodies 15 s + close 15 s, with margin
CAPTURE_TIMEOUT_S = 150


async def _capture(url: str, auth_state: str | None) -> dict:
    from playwright.async_api import async_playwright

    api, headers, tasks = [], [], []
    doc = {"status": None}

    async def read(resp):
        entry = {"url": resp.url, "status": resp.status}
        api.append(entry)
        try:
            entry["json"] = await resp.json()
        except asyncio.CancelledError:
            entry["error"] = f"body not complete after {BODY_TIMEOUT_S} s"
            raise
        except Exception as e:
            entry["error"] = str(e)

    def on_response(resp):
        if (
            resp.request.resource_type == "document"
            and resp.request.frame.parent_frame is None
        ):
            doc["status"] = resp.status
            headers.append(resp.headers)
        if "api.tinygs.com" in resp.url:
            headers.append(resp.headers)
            tasks.append(asyncio.ensure_future(read(resp)))

    result = {
        "url_requested": url,
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    async with async_playwright() as p:
        # TINYGS_CHROMIUM_PATH: a Chromium build when Playwright's own download is absent (tests).
        exe = os.environ.get("TINYGS_CHROMIUM_PATH") or None
        browser = await p.chromium.launch(headless=True, executable_path=exe)
        try:
            ctx = await browser.new_context(
                storage_state=auth_state, user_agent=USER_AGENT
            )
            page = await ctx.new_page()
            page.on("response", on_response)
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                pass  # a page that never goes idle still yields what loaded
            await page.wait_for_timeout(2000)
            # A streaming or long-poll api response never finishes its body; one hung the
            # 12-20 pilot until the step timed out. Keep what finished and cancel the rest.
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=BODY_TIMEOUT_S)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            result["final_url"] = page.url
            result["title"] = await page.title()
        finally:
            try:
                await asyncio.wait_for(browser.close(), timeout=15)
            except Exception:
                pass
    result["document_status"] = doc["status"]
    result["api"] = api
    result["challenge"] = detect_challenge(
        doc["status"], [a["status"] for a in api], result["title"], headers
    )
    return result


def fetch_page(url: str, auth_state: str | None = None) -> dict:
    """Load `url` and return the capture. Never raises: failures land in `error`."""
    try:
        return asyncio.run(
            asyncio.wait_for(_capture(url, auth_state), CAPTURE_TIMEOUT_S)
        )
    except Exception as e:
        return {
            "url_requested": url,
            "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "api": [],
            "challenge": None,
            "error": f"{type(e).__name__}: {e}",
        }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("key", help="station key NAME@USERID")
    ap.add_argument("--url-template", default=DEFAULT_URL_TEMPLATE)
    ap.add_argument("--out", default=None, help="output JSON (default: stdout)")
    ap.add_argument("--auth-state", default=None, help="Playwright storage_state JSON")
    args = ap.parse_args()
    capture = sanitize_capture(
        fetch_page(station_url(args.url_template, args.key), args.auth_state), args.key
    )
    text = json.dumps(capture, indent=1)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    else:
        print(text)
    sys.exit(1 if capture.get("challenge") or capture.get("error") else 0)


if __name__ == "__main__":
    main()
