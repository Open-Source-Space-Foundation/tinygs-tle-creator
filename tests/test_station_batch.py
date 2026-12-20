"""tinygs_station_batch: queue, ordering, cache, limits, back-off, resume. No network."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

import helpers  # noqa: F401  (sets sys.path)
import tinygs_station_batch as tsb
import tinygs_station_profile as tsp

T0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
GOOD_API = [
    {"url": "https://api.tinygs.com/v1/station/x", "status": 200, "json": {"ok": 1}}
]


class Clock:
    """Fake clock; sleeping advances it."""

    def __init__(self, t=T0):
        self.t = t
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += timedelta(seconds=s)


class FakeFetcher:
    def __init__(self, clock, script=None):
        self.clock, self.script, self.urls, self.times = clock, script or {}, [], []

    def __call__(self, url):
        self.urls.append(url)
        self.times.append(self.clock.now())
        override = self.script.get(len(self.urls))
        if override:
            return override
        return {
            "fetched_at": "2026-12-20T12:00:00Z",
            "document_status": 200,
            "api": GOOD_API,
            "challenge": None,
        }


def station(name, uid, chip=1, lon=0.0, **kw):
    return {
        "name": name,
        "userId": uid,
        "radioChip": chip,
        "location": [10.0, lon],
        "test": False,
        "crc_error": False,
        **kw,
    }


class Base(unittest.TestCase):
    def setUp(self):
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        err = contextlib.redirect_stderr(io.StringIO())
        err.__enter__()
        self.addCleanup(err.__exit__, None, None, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        d = self.d = self._tmp.name
        self.details, self.out = f"{d}/details", f"{d}/stations"
        self.state, self.lock = f"{d}/state.json", f"{d}/.details_batch.lock"
        os.makedirs(self.details)
        self.clock = Clock()
        patch = mock.patch.object(tsp, "TEMPLATE_VERIFIED", True)
        patch.start()
        self.addCleanup(patch.stop)

    def write_details(self, name, stations):
        with open(f"{self.details}/{name}.json", "w") as f:
            json.dump(
                {f"https://api.tinygs.com/v3/packet/{name}": {"stations": stations}}, f
            )

    def go(self, fetcher, max_per_run=5, spacing_s=60, **kw):
        return tsb.run(
            [self.details],
            self.out,
            self.state,
            self.lock,
            max_per_run,
            spacing_s,
            fetcher,
            now=self.clock.now,
            sleep=self.clock.sleep,
            **kw,
        )

    def cached(self):
        return (
            sorted(f for f in os.listdir(self.out) if f.endswith(".json"))
            if os.path.isdir(self.out)
            else []
        )


class Queue(Base):
    def test_distinct_and_skips_test_and_crc_error(self):
        self.write_details(
            "p1",
            [
                station("a", 1),
                station("a", 1),
                station("t", 2, test=True),
                station("c", 3, crc_error=True),
            ],
        )
        self.write_details("p2", [station("a", 1), station("b", 4), station("c", 3)])
        self.assertEqual(sorted(tsb.build_queue([self.details])), ["a@1", "b@4", "c@3"])

    def test_tolerates_junk_files_and_entries(self):
        self.write_details("p1", [station("a", 1), {"name": None, "userId": 5}, "junk"])
        with open(f"{self.details}/bad.json", "w") as f:
            f.write("{")
        self.assertEqual(tsb.build_queue([self.details]), ["a@1"])

    def test_first_entries_are_varied_and_deterministic(self):
        sts = [station(f"s{i}", i, chip=1, lon=-120.0) for i in range(20)]
        sts += [
            station("other-chip", 100, chip=6, lon=-120.0),
            station("other-lon", 101, chip=1, lon=100.0),
        ]
        self.write_details("p1", sts)
        q = tsb.build_queue([self.details])
        self.assertEqual(q, tsb.build_queue([self.details]))
        self.assertEqual(len(q), 22)
        self.assertEqual(
            {"other-chip@100", "other-lon@101"} & set(q[:3]),
            {"other-chip@100", "other-lon@101"},
        )

    def test_missing_chip_and_location_still_queued(self):
        self.write_details("p1", [{"name": "x", "userId": 9}])
        self.assertEqual(tsb.build_queue([self.details]), ["x@9"])


class Validation(Base):
    def test_rejects_fast_spacing_and_big_budget(self):
        for kw in ({"spacing_s": 59}, {"max_per_run": 26}, {"max_per_run": 0}):
            with self.assertRaises(ValueError):
                self.go(FakeFetcher(self.clock), **kw)

    def test_accepts_the_limits(self):
        self.write_details("p1", [station("a", 1)])
        self.assertEqual(
            self.go(FakeFetcher(self.clock), max_per_run=25, spacing_s=60), 0
        )


class Fetching(Base):
    def test_cache_skip_and_budget(self):
        self.write_details("p1", [station(f"s{i}", i) for i in range(6)])
        f = FakeFetcher(self.clock)
        self.assertEqual(self.go(f, max_per_run=2), 0)
        self.assertEqual(len(f.urls), 2)
        self.assertEqual(len(self.cached()), 2)
        f2 = FakeFetcher(self.clock)
        self.go(f2, max_per_run=10)
        self.assertEqual(len(f2.urls), 4)  # the 2 cached are never refetched
        self.assertFalse(set(f.urls) & set(f2.urls))

    def test_seen_dir_counts_as_cached(self):
        self.write_details("p1", [station("a", 1), station("b", 2)])
        seen = f"{self.d}/seen"
        os.makedirs(seen)
        open(f"{seen}/{tsb.cache_name('a@1')}", "w").close()
        f = FakeFetcher(self.clock)
        self.go(f, seen_dirs=[seen])
        self.assertEqual(len(f.urls), 1)
        self.assertTrue(f.urls[0].endswith("/b@2"))

    def test_spacing_between_fetches(self):
        self.write_details("p1", [station(f"s{i}", i) for i in range(3)])
        f = FakeFetcher(self.clock)
        self.go(f)
        gaps = [(b - a).total_seconds() for a, b in zip(f.times, f.times[1:])]
        self.assertTrue(all(g >= 60 for g in gaps), gaps)

    def test_spacing_holds_from_a_fractional_second(self):
        self.clock.t = T0 + timedelta(seconds=0.9)
        self.write_details("p1", [station(f"s{i}", i) for i in range(3)])
        f = FakeFetcher(self.clock)
        fetch = f.__call__

        def slow(url):
            out = fetch(url)
            self.clock.t += timedelta(seconds=5.3)
            return out

        self.go(slow)
        gaps = [(b - a).total_seconds() for a, b in zip(f.times, f.times[1:])]
        self.assertEqual(len(gaps), 2)
        self.assertTrue(all(g >= 60 for g in gaps), gaps)

    def test_first_fetch_of_a_run_waits_the_full_spacing(self):
        self.write_details("p1", [station("a", 1)])
        self.go(FakeFetcher(self.clock))
        self.assertEqual(self.clock.slept, [60])

    def test_no_wait_when_nothing_to_fetch(self):
        self.write_details("p1", [station("a", 1)])
        self.go(FakeFetcher(self.clock))
        self.clock.slept.clear()
        self.go(FakeFetcher(self.clock))
        self.assertEqual(self.clock.slept, [])

    def test_list_page_skipped_once_captured(self):
        self.write_details("p1", [station(f"s{i}", i) for i in range(3)])
        f = FakeFetcher(self.clock)
        self.go(f, max_per_run=1, list_page="https://example.test/list")
        self.go(f, max_per_run=2, list_page="https://example.test/list")
        self.assertEqual(f.urls.count("https://example.test/list"), 1)
        self.assertEqual(len(f.urls), 3)

    def test_list_page_in_seen_dir_is_skipped(self):
        self.write_details("p1", [station("a", 1)])
        seen = f"{self.d}/seen"
        os.makedirs(f"{seen}/_list")
        open(f"{seen}/_list/list-2026-12-19T00:00:00Z.json", "w").close()
        f = FakeFetcher(self.clock)
        self.go(f, seen_dirs=[seen], list_page="https://example.test/list")
        self.assertEqual(len(f.urls), 1)

    def test_pilot_captures_do_not_count_as_cached(self):
        self.write_details("p1", [station("a", 1), station("b", 2)])
        with mock.patch.object(tsp, "TEMPLATE_VERIFIED", False):
            f = FakeFetcher(self.clock)
            self.assertEqual(self.go(f), 0)
            self.assertEqual(self.cached(), [])
            self.assertEqual(
                sorted(os.listdir(f"{self.out}/_pilot")),
                [tsb.cache_name("a@1"), tsb.cache_name("b@2")],
            )
            self.go(f)  # still uncached, so fetched again
            self.assertEqual(len(f.urls), 4)

    def test_lock_removal_tolerates_a_missing_lockfile(self):
        self.write_details("p1", [station("a", 1)])
        self.assertEqual(
            self.go(lambda u: (os.remove(self.lock), FakeFetcher(self.clock)(u))[1]), 0
        )

    def test_spacing_holds_across_runs(self):
        self.write_details("p1", [station(f"s{i}", i) for i in range(3)])
        f = FakeFetcher(self.clock)
        self.go(f, max_per_run=1)
        self.go(f, max_per_run=1)  # immediately after: must wait out the spacing
        self.assertGreaterEqual((f.times[1] - f.times[0]).total_seconds(), 60)

    def test_url_template_and_key_with_odd_characters(self):
        self.write_details("p1", [station("a b/c", 7)])
        f = FakeFetcher(self.clock)
        self.go(f, url_template="https://example.test/s/{name}@{user_id}")
        self.assertEqual(f.urls, ["https://example.test/s/a%20b%2Fc@7"])
        self.assertEqual(len(self.cached()), 1)

    def test_list_page_counts_toward_budget_and_goes_first(self):
        self.write_details("p1", [station(f"s{i}", i) for i in range(5)])
        f = FakeFetcher(self.clock)
        self.go(f, max_per_run=3, list_page="https://example.test/list")
        self.assertEqual(len(f.urls), 3)
        self.assertEqual(f.urls[0], "https://example.test/list")
        self.assertEqual(len(os.listdir(f"{self.out}/_list")), 1)

    def test_lock_held_means_no_fetch(self):
        self.write_details("p1", [station("a", 1)])
        open(self.lock, "w").close()
        f = FakeFetcher(self.clock)
        self.assertEqual(self.go(f), 0)
        self.assertEqual(f.urls, [])
        self.assertTrue(os.path.exists(self.lock))  # not ours to remove

    def test_lock_released_after_run(self):
        self.write_details("p1", [station("a", 1)])
        self.go(FakeFetcher(self.clock))
        self.assertFalse(os.path.exists(self.lock))


class Stops(Base):
    def setUp(self):
        super().setUp()
        self.write_details("p1", [station(f"s{i}", i) for i in range(5)])

    def stopped(self, capture, n=2):
        f = FakeFetcher(self.clock, {n: capture})
        rc = self.go(f)
        return rc, f

    def test_challenge_stops_at_once_with_24h_backoff(self):
        rc, f = self.stopped(
            {"challenge": {"reason": "http 403", "retry_after_s": None}, "api": []}
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(f.urls), 2)
        self.assertEqual(len(self.cached()), 1)  # the stopped page is not cached
        st = tsb.load_state(self.state)
        self.assertEqual(
            st["backoff_until"], tsb._iso(self.clock.now() + timedelta(hours=24))
        )
        self.assertEqual((st["attempts"], st["failures"], st["fetched"]), (2, 1, 1))

    def test_long_retry_after_wins_over_default(self):
        self.stopped({"challenge": {"reason": "http 429", "retry_after_s": 3 * 86400}})
        st = tsb.load_state(self.state)
        self.assertEqual(
            st["backoff_until"], tsb._iso(self.clock.now() + timedelta(days=3))
        )

    def test_short_retry_after_never_shortens_backoff(self):
        self.stopped({"challenge": {"reason": "http 429", "retry_after_s": 7200}})
        st = tsb.load_state(self.state)
        self.assertEqual(
            st["backoff_until"], tsb._iso(self.clock.now() + timedelta(hours=24))
        )

    def test_unusable_pages_stop_uncached(self):
        spa_200 = {"document_status": 200, "challenge": None}
        for api in (
            [],
            [{"url": "https://api.tinygs.com/v1/s", "status": 404, "json": {}}],
            [{"url": "https://api.tinygs.com/v1/s", "status": 500, "error": "x"}],
            [
                {
                    "url": "https://api.tinygs.com/v1/s",
                    "status": 200,
                    "error": "not json",
                }
            ],
            [{"url": "https://cdn.example/x", "status": 200, "json": {}}],
        ):
            self.setUp()
            self.write_details("p1", [station(f"s{i}", i) for i in range(5)])
            rc, f = self.stopped({**spa_200, "api": api}, n=1)
            self.assertEqual((rc, len(f.urls), self.cached()), (1, 1, []), api)
            self.assertTrue(os.path.exists(self.state))
            self.assertIsNotNone(tsb.load_state(self.state)["backoff_until"])

    def test_one_good_api_among_bad_is_usable(self):
        bad = {"url": "https://api.tinygs.com/v1/s", "status": 404, "json": {}}
        f = FakeFetcher(
            self.clock, {1: {"document_status": 200, "api": [bad, *GOOD_API]}}
        )
        self.assertEqual(self.go(f, max_per_run=1), 0)
        self.assertEqual(len(self.cached()), 1)

    def test_state_saved_before_the_cache_write(self):
        def boom(url):
            raise RuntimeError("killed mid-fetch")

        with self.assertRaises(RuntimeError):
            self.go(boom)
        st = tsb.load_state(self.state)
        self.assertEqual(st["attempts"], 1)
        self.assertIsNotNone(st["last_fetch_at"])

    def test_error_and_http_404_stop(self):
        for cap in (
            {"error": "TimeoutError: x", "api": []},
            {"document_status": 404, "api": []},
        ):
            self.setUp()
            self.write_details("p1", [station(f"s{i}", i) for i in range(5)])
            rc, f = self.stopped(cap, n=1)
            self.assertEqual((rc, len(f.urls)), (1, 1))

    def test_fetcher_exception_is_not_swallowed(self):
        def boom(url):
            raise RuntimeError("bug")

        with self.assertRaises(RuntimeError):
            self.go(boom)
        self.assertFalse(os.path.exists(self.lock))

    def test_refuses_to_start_inside_backoff_then_resumes_after(self):
        self.stopped(
            {"challenge": {"reason": "http 403", "retry_after_s": None}, "api": []}, n=1
        )
        f = FakeFetcher(self.clock)
        self.clock.t += timedelta(hours=23)
        self.assertEqual(self.go(f), tsb.EXIT_IN_BACKOFF)
        self.assertEqual(f.urls, [])
        self.clock.t += timedelta(hours=2)
        self.assertEqual(self.go(f), 0)
        self.assertEqual(len(f.urls), 5)
        self.assertIsNone(tsb.load_state(self.state)["backoff_until"])

    def test_backoff_doubles_on_consecutive_stops_and_resets_on_success(self):
        bad = {"challenge": {"reason": "http 403", "retry_after_s": None}, "api": []}
        self.stopped(bad, n=1)
        self.clock.t += timedelta(hours=25)
        self.stopped(bad, n=1)
        st = tsb.load_state(self.state)
        self.assertEqual(st["consecutive_stops"], 2)
        self.assertEqual(
            st["backoff_until"], tsb._iso(self.clock.now() + timedelta(hours=48))
        )
        self.clock.t += timedelta(hours=49)
        self.go(FakeFetcher(self.clock), max_per_run=1)
        self.assertEqual(tsb.load_state(self.state)["consecutive_stops"], 0)

    def test_resume_across_runs_never_refetches(self):
        f = FakeFetcher(self.clock)
        self.go(f, max_per_run=2)
        self.clock.t += timedelta(days=1)
        self.go(f, max_per_run=2)
        self.go(f, max_per_run=2)
        self.assertEqual(len(f.urls), 5)
        self.assertEqual(len(set(f.urls)), 5)
        st = tsb.load_state(self.state)
        self.assertEqual((st["attempts"], st["fetched"]), (5, 5))


class Detection(unittest.TestCase):
    def test_statuses_headers_title(self):
        d = tsp.detect_challenge
        self.assertIsNone(d(200, [200, 200], "Station", [{}]))
        self.assertIn("403", d(403, [], "x", [])["reason"])
        self.assertIn("429", d(200, [200, 429], "x", [])["reason"])
        self.assertIn("503", d(200, [503], "x", [])["reason"])
        self.assertIn(
            "cf-mitigated", d(200, [], "x", [{"cf-mitigated": "challenge"}])["reason"]
        )
        self.assertIn("title", d(200, [], "Just a moment...", [])["reason"])
        self.assertIsNone(
            d(404, [], "Not found", [])
        )  # a plain 404 is an error, not a challenge

    def test_retry_after_seconds_and_date(self):
        self.assertEqual(
            tsp.detect_challenge(429, [], "", [{"retry-after": "120"}])[
                "retry_after_s"
            ],
            120,
        )
        now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            tsp.parse_retry_after("Sun, 20 Dec 2026 12:05:00 GMT", now), 300
        )
        self.assertIsNone(tsp.parse_retry_after("soon"))

    def test_key_round_trip(self):
        self.assertEqual(tsp.split_key("a@b@12"), ("a@b", "12"))
        with self.assertRaises(ValueError):
            tsp.split_key("nouser")


if __name__ == "__main__":
    unittest.main()
