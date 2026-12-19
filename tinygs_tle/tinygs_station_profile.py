#!/usr/bin/env python3
"""Load one public TinyGS station profile page and capture every api.tinygs.com response.

Same headless-browser route and login state as tinygs_packet_detail.py. The
result is one dict: the page's final URL, title and fetch time, the status of
the document, every api.tinygs.com response (url, status, JSON body or error),
and `challenge` when TinyGS looks like it is gating us (403/429/503, a
`cf-mitigated` header, a "Just a moment" title), with Retry-After in seconds
when the server sent it.

DEFAULT_URL_TEMPLATE is UNVERIFIED: nobody has loaded a station page with this
collector yet. The first pilot run confirms or corrects it; every capture says
`template_verified: false` until then.

Usage:
    tinygs_station_profile.py NAME@USERID [--url-template URL] [--out FILE]
                                          [--auth-state FILE]
"""

import argparse
import asyncio
import email.utils
import json
import re
import sys
from datetime import datetime, timezone
from urllib.parse import quote

DEFAULT_URL_TEMPLATE = "https://app.tinygs.com/station/{name}@{user_id}"
TEMPLATE_VERIFIED = False
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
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


async def _capture(url: str, auth_state: str | None) -> dict:
    from playwright.async_api import async_playwright

    api, headers, tasks = [], [], []
    doc = {"status": None}

    async def read(resp):
        entry = {"url": resp.url, "status": resp.status}
        try:
            entry["json"] = await resp.json()
        except Exception as e:
            entry["error"] = str(e)
        api.append(entry)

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
        "template_verified": TEMPLATE_VERIFIED,
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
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
            await asyncio.gather(*tasks)
            result["final_url"] = page.url
            result["title"] = await page.title()
        finally:
            await browser.close()
    result["document_status"] = doc["status"]
    result["api"] = api
    result["challenge"] = detect_challenge(
        doc["status"], [a["status"] for a in api], result["title"], headers
    )
    return result


def fetch_page(url: str, auth_state: str | None = None) -> dict:
    """Load `url` and return the capture. Never raises: failures land in `error`."""
    try:
        return asyncio.run(_capture(url, auth_state))
    except Exception as e:
        return {
            "url_requested": url,
            "template_verified": TEMPLATE_VERIFIED,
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
    capture = fetch_page(station_url(args.url_template, args.key), args.auth_state)
    text = json.dumps(capture, indent=1)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    else:
        print(text)
    sys.exit(1 if capture.get("challenge") or capture.get("error") else 0)


if __name__ == "__main__":
    main()
