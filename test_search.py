"""Tests for finding train stations by search.

Run with: python -m unittest test_search
"""
import sqlite3
import unittest
from unittest import mock

import departures_lib as lib


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE stops (stop_id, stop_name, stop_lat, stop_lon, stop_code)")
        self.conn.executemany("INSERT INTO stops VALUES (?, ?, 0, 0, ?)", [
            ("8330B1", "Mullingar Bridge", "135"), ("8330IR1", "Mullingar", "999"),
            ("8220DB1", "Heuston Station", "4413"), ("8220GA1", "Heuston", "998"),
            ("8220IR1", "Dublin Heuston", "997"), ("8220DB2", "Station Road", "12"),
            ("8220DB3", "Stephens Green", "13")])
        for name, value in (("has_stop_code", True), ("get_stop_direction", None)):
            patch = mock.patch.object(lib, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def ids(self, term):
        return [r["stop_id"] for r in lib.search_stops(self.conn, term)]

    def test_train_station_comes_first(self):
        self.assertEqual(self.ids("mullingar"), ["8330IR1", "8330B1"])
        self.assertEqual(self.ids("heuston")[0], "8220IR1")

    def test_naming_the_kind_of_stop(self):
        for term in ("mullingar train", "mullingar station", "Mullingar train station", "mullingar rail"):
            with self.subTest(term):
                self.assertEqual(self.ids(term), ["8330IR1"])
        self.assertEqual(self.ids("heuston luas"), ["8220GA1"])
        self.assertEqual(self.ids("heuston station"), ["8220IR1", "8220DB1"])

    def test_ordinary_searches_still_work(self):
        self.assertEqual(self.ids("sta"), ["8220DB1", "8220DB2"])
        self.assertEqual(self.ids("station road"), ["8220DB2"])
        self.assertEqual(self.ids("4413"), ["8220DB1"])

    def test_schedule_data_without_stop_codes(self):
        with mock.patch.object(lib, "has_stop_code", return_value=False):
            self.assertEqual(self.ids("mullingar train"), ["8330IR1"])


if __name__ == "__main__":
    unittest.main()
