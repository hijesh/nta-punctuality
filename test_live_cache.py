"""Tests that the live feed is asked at most once a minute.

Run with: python -m unittest test_live_cache
"""
import threading
import unittest
from unittest import mock

import requests

import departures_lib as lib

GOOD = {"stops": {("trip", "stop"): {"delay": 60, "cancelled": False}}, "cancelled_trips": set()}
REFUSED = requests.exceptions.HTTPError("429 Too Many Requests")


class LiveCacheTest(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000.0
        empty = {"data": {"stops": {}, "cancelled_trips": set()}, "fetched_at": 0, "tried_at": 0}
        for patch in (mock.patch.dict(lib._live_cache, empty),
                      mock.patch.object(lib.time, "time", lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(lib, "fetch_live_delays", return_value=GOOD)
        self.fetch = patch.start()
        self.addCleanup(patch.stop)

    def test_one_call_a_minute(self):
        lib.get_cached_live_delays("key")
        self.now += 59
        lib.get_cached_live_delays("key")
        self.assertEqual(self.fetch.call_count, 1)
        self.now += 2
        lib.get_cached_live_delays("key")
        self.assertEqual(self.fetch.call_count, 2)

    def test_refusal_keeps_last_good_data_and_waits(self):
        lib.get_cached_live_delays("key")
        self.fetch.side_effect = REFUSED
        self.now += 61
        self.assertIs(lib.get_cached_live_delays("key"), GOOD)
        self.now += 30
        self.assertIs(lib.get_cached_live_delays("key"), GOOD)
        self.assertEqual(self.fetch.call_count, 2)

    def test_old_data_is_not_shown_as_live(self):
        lib.get_cached_live_delays("key")
        self.fetch.side_effect = REFUSED
        self.now += 6 * 60
        with self.assertRaises(requests.exceptions.RequestException):
            lib.get_cached_live_delays("key")

    def test_refusal_with_no_data_waits_before_retrying(self):
        self.fetch.side_effect = REFUSED
        for _ in range(3):
            with self.assertRaises(requests.exceptions.RequestException):
                lib.get_cached_live_delays("key")
        self.assertEqual(self.fetch.call_count, 1)
        self.fetch.side_effect = None
        self.now += 61
        self.assertIs(lib.get_cached_live_delays("key"), GOOD)

    def test_simultaneous_visitors_share_one_call(self):
        started, release, results = threading.Event(), threading.Event(), []

        def slow(_key):
            started.set()
            release.wait(5)
            return GOOD
        self.fetch.side_effect = slow
        threads = [threading.Thread(target=lambda: results.append(lib.get_cached_live_delays("key"))) for _ in range(8)]
        for t in threads:
            t.start()
        started.wait(5)
        release.set()
        for t in threads:
            t.join(5)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(results, [GOOD] * 8)


if __name__ == "__main__":
    unittest.main()
