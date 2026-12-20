"""Tests for which departures get_live_board keeps on the board.

Run with: python -m unittest test_live_board
"""
import unittest
from datetime import datetime
from unittest import mock

import departures_lib as lib

NOW = datetime(2026, 12, 21, 17, 30, 0, tzinfo=lib.IE_TZ)
STOP = "stop-1"


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def board(scheduled, delay_min=None, cancelled=False, trip_cancelled=False):
    """The board for one trip, with an optional live update."""
    row = ("trip-1", scheduled, "route-1", "Northwood", "E1", "", "3", None)
    stops = {}
    if delay_min is not None or cancelled:
        delay = None if delay_min is None else delay_min * 60
        stops[("trip-1", STOP)] = {"delay": delay, "cancelled": cancelled}
    live = {"stops": stops, "cancelled_trips": {"trip-1"} if trip_cancelled else set()}
    with mock.patch.object(lib, "datetime", FrozenDatetime), \
         mock.patch.object(lib, "get_active_service_ids", return_value={"weekday"}), \
         mock.patch.object(lib, "get_scheduled_departures", return_value=[row]), \
         mock.patch.object(lib, "get_cached_live_delays", return_value=live), \
         mock.patch.object(lib, "get_agency_name", return_value="Dublin Bus"):
        return lib.get_live_board(None, STOP, "key")["upcoming"]


class LiveBoardTest(unittest.TestCase):
    def test_late_bus_stays_until_it_arrives(self):
        [dep] = board("17:25:00", delay_min=8)
        self.assertEqual(dep["due_in_minutes"], 3)
        self.assertEqual(dep["delay_minutes"], 8)
        self.assertEqual(dep["scheduled_time"], "17:25")

    def test_late_bus_goes_once_it_has_left(self):
        self.assertEqual(board("17:20:00", delay_min=8), [])

    def test_on_time_bus(self):
        self.assertEqual(board("17:35:00", delay_min=0)[0]["due_in_minutes"], 5)
        self.assertEqual(board("17:29:00", delay_min=0), [])

    def test_bus_due_this_second_is_kept(self):
        self.assertEqual(board("17:30:00", delay_min=0)[0]["due_in_minutes"], 0)

    def test_early_bus_that_has_left_is_dropped(self):
        self.assertEqual(board("17:32:00", delay_min=-3), [])

    def test_timetable_only_bus_goes_at_its_scheduled_time(self):
        self.assertEqual(len(board("17:31:00")), 1)
        self.assertEqual(board("17:29:00"), [])

    def test_implausibly_early_reading_is_ignored(self):
        [dep] = board("17:50:00", delay_min=-19)
        self.assertEqual(dep["due_in_minutes"], 20)
        self.assertFalse(dep["has_live_data"])

    def test_cancelled_bus_stays_until_its_scheduled_time(self):
        for kind in ("cancelled", "trip_cancelled"):
            with self.subTest(kind):
                self.assertTrue(board("17:35:00", **{kind: True})[0]["cancelled"])
                self.assertEqual(board("17:29:00", **{kind: True}), [])
                # A delay left over from before the cancellation changes nothing
                self.assertEqual(board("17:29:00", delay_min=8, **{kind: True}), [])
                self.assertEqual(len(board("17:32:00", delay_min=-3, **{kind: True})), 1)

    def test_90_minute_window_uses_expected_time(self):
        self.assertEqual(len(board("19:00:00")), 1)
        self.assertEqual(board("19:01:00"), [])
        self.assertEqual(board("18:55:00", delay_min=10), [])
        self.assertEqual(len(board("19:02:00", delay_min=-4)), 1)

    def test_response_shape(self):
        self.assertEqual(set(board("17:35:00")[0]), {
            "route", "headsign", "scheduled_time", "due_in_minutes", "delay_minutes",
            "has_live_data", "cancelled", "operator_label", "operator_color"})


class MidnightTest(unittest.TestCase):
    """The timetable counts 00:15 as 24:15 on the day the service started."""

    def times(self, now, timetable, live=None):
        """timetable: {service day: [times]}. Returns [(time shown, due in)]."""
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        def rows(_conn, _stop, services):
            return [(f"{day} {t}", t, "r", "Tallaght", "Red", "", "0", None)
                    for day in sorted(services) for t in timetable.get(day, [])]
        feed = {"stops": {(trip, STOP): {"delay": d * 60, "cancelled": False}
                          for trip, d in (live or {}).items()}, "cancelled_trips": set()}
        with mock.patch.object(lib, "datetime", Clock), \
             mock.patch.object(lib, "get_active_service_ids", side_effect=lambda _c, d: {d.day}), \
             mock.patch.object(lib, "get_scheduled_departures", side_effect=rows), \
             mock.patch.object(lib, "get_cached_live_delays", return_value=feed), \
             mock.patch.object(lib, "get_agency_name", return_value="LUAS"):
            upcoming = lib.get_live_board(None, STOP, "key")["upcoming"]
        return [(d["scheduled_time"], d["due_in_minutes"]) for d in upcoming]

    def at(self, day, hour, minute):
        return datetime(2026, 12, day, hour, minute, tzinfo=lib.IE_TZ)

    def test_last_services_of_the_night_stay_after_midnight(self):
        timetable = {18: ["24:15:00"], 19: ["24:15:00"]}
        self.assertEqual(self.times(self.at(18, 23, 40), timetable), [("00:15", 35)])
        self.assertEqual(self.times(self.at(19, 0, 5), timetable), [("00:15", 10)])

    def test_next_days_first_services_show_before_midnight(self):
        self.assertEqual(self.times(self.at(18, 23, 40), {19: ["00:10:00"]}), [("00:10", 30)])

    def test_late_bus_from_before_midnight(self):
        self.assertEqual(self.times(self.at(19, 0, 5), {18: ["23:55:00"]},
                                    {"18 23:55:00": 15}), [("23:55", 5)])

    def test_daytime_ignores_other_days(self):
        timetable = {17: ["12:30:00"], 18: ["12:40:00"], 19: ["12:50:00"]}
        self.assertEqual(self.times(self.at(18, 12, 0), timetable), [("12:40", 40)])


if __name__ == "__main__":
    unittest.main()
