"""Tests for finding stops near a location.

Run with: python -m unittest test_nearby
"""
import sqlite3
import unittest
from unittest import mock

import departures_lib as lib


class NearbyTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE stops (stop_id, stop_name, stop_lat, stop_lon, stop_code)")
        # 200 stops in a line going north from the user, 10 m apart, inserted
        # in reverse so the nearest is last in the table
        self.conn.executemany("INSERT INTO stops VALUES (?, ?, ?, ?, ?)", [
            (f"S{i}", f"Stop {i}", str(53.0 + i * 0.00009), "-6.0", str(i)) for i in reversed(range(200))])
        self.conn.execute("INSERT INTO stops VALUES ('FAR', 'Far away', '54.0', '-6.0', '999')")
        patch = mock.patch.object(lib, "has_stop_code", return_value=True)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(lib, "get_stop_direction", side_effect=lambda conn, stop_id: f"towards {stop_id}")
        self.direction = patch.start()
        self.addCleanup(patch.stop)

    def test_returns_the_nearest_stops_in_order(self):
        stops = lib.get_nearby_stops(self.conn, 53.0, -6.0)
        self.assertEqual([s["stop_id"] for s in stops], [f"S{i}" for i in range(8)])
        self.assertEqual(stops, sorted(stops, key=lambda s: s["distance_km"]))
        self.assertEqual(stops[0]["direction"], "towards S0")

    def test_directions_only_looked_up_for_stops_returned(self):
        lib.get_nearby_stops(self.conn, 53.0, -6.0, limit=8)
        self.assertEqual(self.direction.call_count, 8)

    def test_nothing_nearby(self):
        self.assertEqual(lib.get_nearby_stops(self.conn, 51.5, -0.12), [])
        self.assertEqual(self.direction.call_count, 0)


if __name__ == "__main__":
    unittest.main()
