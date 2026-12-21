"""
Shared logic used by both the command-line tool and the web backend.

This is the same logic from live_departures.py and find_stop.py, just
pulled into reusable functions instead of being duplicated.
"""

import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from google.transit import gtfs_realtime_pb2

# Ireland's timezone - handles the IST (UTC+1, summer) / GMT (UTC+0, winter)
# switch automatically. We use this instead of the server's system clock,
# because cloud servers (like Render) run in UTC regardless of where the
# app's users actually are.
IE_TZ = ZoneInfo("Europe/Dublin")

TRIP_UPDATES_URL = "https://api.nationaltransport.ie/gtfsr/v2/TripUpdates"

# DATA_DIR is where the schedule database, punctuality log, and analytics
# database all live. On Render, set the DATA_DIR environment variable to
# "/data" (the mount path of a persistent disk) so this survives deploys
# and restarts - without that env var, it defaults to a local "data"
# folder next to the code, which is fine for local development but gets
# wiped on every deploy on Render's default ephemeral filesystem.
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data"
)
os.makedirs(DATA_DIR, exist_ok=True)

DB_PATH = os.path.join(DATA_DIR, "punctuality.sqlite3")

WEEKDAY_COLUMNS = ["monday", "tuesday", "wednesday", "thursday",
                   "friday", "saturday", "sunday"]

# --- Shared live-feed cache -----------------------------------------------
# NTA's fair usage policy caps each API token at 1 call per 60 seconds.
# Once this app has more than one visitor, each visitor loading a board
# must NOT trigger its own API call - they all have to share one. This
# simple in-memory cache does that: whoever asks first after 60 seconds
# have passed triggers the real call; everyone else in that window gets
# the same cached result.
_live_cache = {"data": {"stops": {}, "cancelled_trips": set()}, "fetched_at": 0, "tried_at": 0}
_CACHE_TTL_SECONDS = 60
# If the feed refuses or fails, keep using the last good data this long.
# Delays change slowly, so a few minutes old still beats no live data.
_STALE_LIMIT_SECONDS = 5 * 60
_live_cache_lock = threading.Lock()

# Set by app.py while the daily schedule database rebuild is running. The
# rebuild is the most memory-hungry thing this service does, and fetching +
# parsing the nationwide live feed is the second most. Doing both at once
# is what pushed the 512MB instance over its limit (OOM kills landing a few
# minutes after each 6-hourly refresh check), so live fetches are paused
# for the few minutes a rebuild takes.
schedule_refresh_in_progress = threading.Event()


def get_cached_live_delays(api_key: str):
    """Returns the live data dict, only calling the real API if the cached
    copy is older than the TTL. Shared across all requests/users."""
    if time.time() - _live_cache["fetched_at"] < _CACHE_TTL_SECONDS:
        return _live_cache["data"]

    # One caller at a time: several boards loading at the moment the cache
    # expires would otherwise each call the API and break the limit.
    with _live_cache_lock:
        return _refresh_live_cache(api_key)


def _refresh_live_cache(api_key: str):
    now = time.time()
    if now - _live_cache["fetched_at"] < _CACHE_TTL_SECONDS:
        return _live_cache["data"]  # another caller just refreshed it

    if schedule_refresh_in_progress.is_set():
        # Serve the last good (slightly stale) data if there is any;
        # otherwise report "live data unavailable" - callers already
        # handle RequestException by falling back to scheduled times only.
        if _live_cache["fetched_at"]:
            return _live_cache["data"]
        raise requests.exceptions.ConnectionError(
            "Schedule refresh in progress; live data paused")

    # Failed calls count towards the limit too, so wait before retrying
    error = requests.exceptions.ConnectionError("Live feed failed recently")
    if now - _live_cache["tried_at"] >= _CACHE_TTL_SECONDS:
        _live_cache["tried_at"] = now
        try:
            _live_cache["data"] = fetch_live_delays(api_key)
            _live_cache["fetched_at"] = now
            return _live_cache["data"]
        except requests.exceptions.RequestException as e:
            print(f"Live feed: request failed ({e}).", flush=True)
            error = e

    if now - _live_cache["fetched_at"] < _STALE_LIMIT_SECONDS:
        return _live_cache["data"]
    raise error


def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    # WAL mode lets reads happen concurrently with a write instead of
    # locking each other out - important now that a background thread
    # (the punctuality poller) holds a connection open long-term while
    # web requests are also reading the same file. busy_timeout makes any
    # remaining brief contention wait a moment and retry instead of
    # immediately raising "database is locked".
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


_stops_columns_cache = None


def _get_stops_columns(conn):
    """Returns the set of column names actually present in the stops
    table. Cached per-process since the schema only changes when
    setup_static_data.py rebuilds the database (i.e. on deploy)."""
    global _stops_columns_cache
    if _stops_columns_cache is None:
        rows = conn.execute("PRAGMA table_info(stops)").fetchall()
        _stops_columns_cache = {row[1] for row in rows}  # row[1] = column name
    return _stops_columns_cache


def has_stop_code(conn) -> bool:
    """stop_code is an optional GTFS field - the short number printed on
    the physical sign at the stop (different from stop_id, which is an
    internal identifier). Not every agency populates it, so we check
    before relying on it."""
    return "stop_code" in _get_stops_columns(conn)


def get_nearby_stops(conn, lat: float, lon: float, limit: int = 8, radius_km: float = 3.0):
    """Returns the closest stops to a given point, sorted by straight-line
    distance. Uses a simple lat/lon bounding-box pre-filter (fast, works
    with a plain index-free query) before computing exact distance in
    Python - avoids scanning every stop in the country for each request.

    Straight-line distance is deliberately used here rather than a real
    walking route: this is just for finding nearby candidates to pick
    from, not the precise "leave now" timing (which already uses the
    accurate walking-route service once a stop is actually selected)."""
    import math

    # Roughly convert the radius in km to a lat/lon degree delta.
    # 1 degree latitude =~ 111 km everywhere; longitude shrinks with
    # latitude, so widen that box a bit to not miss valid stops.
    lat_delta = radius_km / 111.0
    lon_delta = radius_km / (111.0 * max(0.2, math.cos(math.radians(lat))))

    include_code = has_stop_code(conn)
    columns = "stop_id, stop_name, stop_lat, stop_lon" + (", stop_code" if include_code else "")

    rows = conn.execute(
        f"""
        SELECT {columns}
        FROM stops
        WHERE CAST(stop_lat AS REAL) BETWEEN ? AND ?
          AND CAST(stop_lon AS REAL) BETWEEN ? AND ?
        """,
        (lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta),
    ).fetchall()

    def haversine_km(lat1, lon1, lat2, lon2):
        R = 6371.0
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp = math.radians(lat2 - lat1)
        dl = math.radians(lon2 - lon1)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return R * 2 * math.asin(math.sqrt(a))

    candidates = []
    for row in rows:
        stop_id, stop_name, stop_lat, stop_lon = row[0], row[1], row[2], row[3]
        stop_code = row[4] if include_code and len(row) > 4 else None
        if stop_lat is None or stop_lon is None:
            continue
        distance_km = haversine_km(lat, lon, float(stop_lat), float(stop_lon))
        candidates.append({
            "stop_id": stop_id, "stop_name": stop_name,
            "lat": stop_lat, "lon": stop_lon, "stop_code": stop_code,
            "distance_km": round(distance_km, 2),
        })

    # Look up directions only for the stops we return. Doing it for every
    # stop in the box meant about 1,000 slow queries in central Dublin.
    candidates.sort(key=lambda s: s["distance_km"])
    nearest = candidates[:limit]
    for stop in nearest:
        stop["direction"] = get_stop_direction(conn, stop["stop_id"])
    return nearest


# --- Operator/mode identification ----------------------------------------
# Used to show a small colored badge (Luas, DART/Rail, Dublin Bus, Bus
# Éireann, Go-Ahead) next to each departure, so riders can tell at a
# glance which company/mode a route belongs to.

_routes_columns_cache = None
_agency_table_exists_cache = None
_agency_name_cache = {}


def _get_routes_columns(conn):
    global _routes_columns_cache
    if _routes_columns_cache is None:
        rows = conn.execute("PRAGMA table_info(routes)").fetchall()
        _routes_columns_cache = {row[1] for row in rows}
    return _routes_columns_cache


def has_agency_id(conn) -> bool:
    return "agency_id" in _get_routes_columns(conn)


def _agency_table_exists(conn) -> bool:
    global _agency_table_exists_cache
    if _agency_table_exists_cache is None:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='agency'"
        ).fetchone()
        _agency_table_exists_cache = row is not None
    return _agency_table_exists_cache


def get_agency_name(conn, agency_id):
    """Looks up an agency's display name, caching results since this is
    called once per departure row and there are only a handful of
    distinct agencies in the whole dataset."""
    if not agency_id or not _agency_table_exists(conn):
        return None
    if agency_id in _agency_name_cache:
        return _agency_name_cache[agency_id]

    row = conn.execute(
        "SELECT agency_name FROM agency WHERE agency_id = ?", (agency_id,)
    ).fetchone()
    name = row[0] if row else None
    _agency_name_cache[agency_id] = name
    return name


# GTFS route_type codes relevant here: 0 = Tram/Luas, 2 = Rail, 3 = Bus
def classify_operator(route_type, agency_name, route_short_name, route_long_name):
    """Returns a small badge {label, color} identifying the operator/mode
    for a route, based on GTFS route_type plus text matching on the
    agency/route names (since NTA's feed doesn't cleanly separate Luas
    Red vs Green as distinct route_types - both are route_type 0)."""
    blob = " ".join(
        str(x) for x in (agency_name, route_long_name, route_short_name) if x
    ).lower()

    if route_type == "0" or "luas" in blob:
        if "green" in blob:
            return {"label": "LUAS", "color": "#00a651"}
        return {"label": "LUAS", "color": "#e4002b"}  # Red Line is the default Luas color

    if route_type == "2" or "rail" in blob or "iarnr" in blob:
        return {"label": "RAIL", "color": "#0057a8"}

    if "bus éireann" in blob or "bus eireann" in blob:
        return {"label": "B.É.", "color": "#8a1538"}

    if "go-ahead" in blob or "goahead" in blob or "go ahead" in blob:
        return {"label": "GA", "color": "#00838f"}

    if "dublin bus" in blob:
        return {"label": "DB", "color": "#0057a8"}

    return {"label": "BUS", "color": "#6b7686"}


# --- Usage analytics --------------------------------------------------
# Kept in a SEPARATE database file from the schedule data, because
# setup_static_data.py wipes and rebuilds punctuality.sqlite3 on every
# deploy - we don't want that to erase your usage history too.
ANALYTICS_DB_PATH = os.path.join(DATA_DIR, "analytics.sqlite3")


def get_analytics_connection():
    conn = sqlite3.connect(ANALYTICS_DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            stop_id TEXT,
            stop_name TEXT,
            visitor_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_type ON app_events(event_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_stop ON app_events(stop_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message TEXT NOT NULL,
            stop_id TEXT,
            stop_name TEXT,
            visitor_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def save_feedback(message, visitor_id, stop_id=None, stop_name=None):
    conn = get_analytics_connection()
    try:
        conn.execute(
            """
            INSERT INTO feedback (message, stop_id, stop_name, visitor_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (message, stop_id, stop_name, visitor_id,
             datetime.now(IE_TZ).isoformat(timespec="seconds")),
        )
        conn.commit()
    finally:
        conn.close()


def get_recent_feedback(limit=50):
    conn = get_analytics_connection()
    try:
        rows = conn.execute(
            """
            SELECT message, stop_name, created_at
            FROM feedback
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    return [{"message": r[0], "stop_name": r[1], "created_at": r[2]} for r in rows]


def log_event(event_type, stop_id=None, stop_name=None, visitor_id=None):
    conn = get_analytics_connection()
    try:
        conn.execute(
            """
            INSERT INTO app_events (event_type, stop_id, stop_name, visitor_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_type, stop_id, stop_name, visitor_id,
             datetime.now(IE_TZ).isoformat(timespec="seconds")),
        )
        conn.commit()
    finally:
        conn.close()


# --- Punctuality history logging ------------------------------------------
# Shared by run_poller.py (standalone script, for local testing) and the
# background thread started inside app.py (for actually running continuously
# on Render). Keeping this logic in one place means both call identical,
# tested code rather than two copies that could quietly drift apart.
#
# IMPORTANT: this log lives in its OWN database file (like analytics.sqlite3),
# separate from the schedule database (DB_PATH). setup_static_data.py wipes
# and rebuilds the schedule database on every deploy - if punctuality_log
# lived there too, every deploy would silently erase all accumulated
# punctuality history. Route/stop lookups below still read from the
# (refreshable) schedule database, since we always want current names -
# only the actual historical log rows live in this separate, never-wiped file.

PUNCTUALITY_LOG_DB_PATH = os.path.join(DATA_DIR, "punctuality_log.sqlite3")


def get_punctuality_log_connection():
    conn = sqlite3.connect(PUNCTUALITY_LOG_DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")

    # If a table already exists from before the unique constraint was
    # added, "CREATE TABLE IF NOT EXISTS" below is a no-op and leaves the
    # old schema in place - which then makes every INSERT...ON CONFLICT
    # fail, since SQLite requires that exact constraint to actually exist.
    # This data isn't used by any live feature yet, so rebuilding it fresh
    # is simpler and safer than a data-preserving migration.
    existing = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='punctuality_log'"
    ).fetchone()
    if existing and "UNIQUE(trip_id, stop_id, service_date)" not in existing[0]:
        print("Migrating punctuality_log to the new schema "
              "(old data cleared - not yet used by any live feature).")
        conn.execute("DROP TABLE punctuality_log")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS punctuality_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            polled_at TEXT NOT NULL,
            service_date TEXT NOT NULL,
            trip_id TEXT NOT NULL,
            route_id TEXT,
            route_name TEXT,
            stop_id TEXT,
            stop_name TEXT,
            scheduled_time TEXT,
            delay_seconds INTEGER,
            UNIQUE(trip_id, stop_id, service_date)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_log_route_date "
        "ON punctuality_log(route_id, service_date)"
    )
    conn.commit()
    return conn


def _lookup_route_name_for_log(conn, route_id):
    row = conn.execute(
        "SELECT route_short_name, route_long_name FROM routes WHERE route_id = ?",
        (route_id,),
    ).fetchone()
    if not row:
        return route_id
    short_name, long_name = row
    return short_name or long_name or route_id


def _lookup_stop_name_for_log(conn, stop_id):
    row = conn.execute(
        "SELECT stop_name FROM stops WHERE stop_id = ?", (stop_id,)
    ).fetchone()
    return row[0] if row else stop_id


def _lookup_scheduled_time_for_log(conn, trip_id, stop_id):
    row = conn.execute(
        "SELECT arrival_time FROM stop_times WHERE trip_id = ? AND stop_id = ?",
        (trip_id, stop_id),
    ).fetchone()
    return row[0] if row else None


def poll_and_log_punctuality(schedule_conn, api_key):
    """Does one fetch-decode-join-store cycle against the live feed,
    logging every stop/delay observation to punctuality_log. Route/stop
    names are looked up from schedule_conn (the regular, refreshable
    schedule database), but the actual log rows are written to the
    separate, never-wiped punctuality log database.

    Each (trip, stop, day) combination is stored as ONE row that gets
    updated in place on every subsequent poll (an upsert), not a new row
    per poll - a bus tracked every 65 seconds for 20 minutes before it
    departs was previously logged ~18 times over, even though only the
    final observed delay actually matters for punctuality history. That
    alone was responsible for ~270MB of growth in under a day.

    Returns how many rows were logged. Raises
    requests.exceptions.RequestException on network failure - callers
    should catch this and keep going."""
    response = requests.get(TRIP_UPDATES_URL, headers={"x-api-key": api_key}, timeout=15)
    response.raise_for_status()

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(response.content)

    polled_at = datetime.now(IE_TZ).isoformat(timespec="seconds")
    service_date = datetime.now(IE_TZ).date().isoformat()

    rows_logged = 0
    log_conn = get_punctuality_log_connection()
    try:
        cur = log_conn.cursor()

        for entity in feed.entity:
            trip_update = entity.trip_update
            trip_id = trip_update.trip.trip_id
            route_id = trip_update.trip.route_id
            route_name = _lookup_route_name_for_log(schedule_conn, route_id)

            for stop_time_update in trip_update.stop_time_update:
                stop_id = stop_time_update.stop_id
                stop_name = _lookup_stop_name_for_log(schedule_conn, stop_id)
                scheduled_time = _lookup_scheduled_time_for_log(schedule_conn, trip_id, stop_id)

                if stop_time_update.HasField("arrival"):
                    delay_seconds = stop_time_update.arrival.delay
                elif stop_time_update.HasField("departure"):
                    delay_seconds = stop_time_update.departure.delay
                else:
                    delay_seconds = None

                cur.execute(
                    """
                    INSERT INTO punctuality_log
                        (polled_at, service_date, trip_id, route_id, route_name,
                         stop_id, stop_name, scheduled_time, delay_seconds)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(trip_id, stop_id, service_date) DO UPDATE SET
                        polled_at = excluded.polled_at,
                        route_id = excluded.route_id,
                        route_name = excluded.route_name,
                        stop_name = excluded.stop_name,
                        scheduled_time = excluded.scheduled_time,
                        delay_seconds = excluded.delay_seconds
                    """,
                    (
                        polled_at, service_date, trip_id, route_id, route_name,
                        stop_id, stop_name, scheduled_time, delay_seconds,
                    ),
                )
                rows_logged += 1

        log_conn.commit()
    finally:
        log_conn.close()

    return rows_logged


def prune_old_punctuality_log(retention_days=90):
    """Deletes punctuality log rows older than retention_days, as a safety
    net against unbounded growth regardless of the upsert de-duplication
    above. Returns how many rows were removed."""
    cutoff = (datetime.now(IE_TZ).date() - timedelta(days=retention_days)).isoformat()
    conn = get_punctuality_log_connection()
    try:
        cur = conn.execute("DELETE FROM punctuality_log WHERE service_date < ?", (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def get_stats_summary():
    """Returns a dict of headline usage numbers, the most-viewed stops,
    and a list of stop locations (for mapping) with their view counts."""
    conn = get_analytics_connection()
    try:
        total_page_views = conn.execute(
            "SELECT COUNT(*) FROM app_events WHERE event_type = 'page_view'"
        ).fetchone()[0]

        unique_visitors = conn.execute(
            "SELECT COUNT(DISTINCT visitor_id) FROM app_events"
        ).fetchone()[0]

        total_stop_views = conn.execute(
            "SELECT COUNT(*) FROM app_events WHERE event_type = 'stop_view'"
        ).fetchone()[0]

        top_stops = conn.execute(
            """
            SELECT stop_name, stop_id, COUNT(*) AS views, COUNT(DISTINCT visitor_id) AS visitors
            FROM app_events
            WHERE event_type = 'stop_view'
            GROUP BY stop_id
            ORDER BY views DESC
            LIMIT 15
            """
        ).fetchall()

        # Every distinct stop ever viewed, for the map (capped generously)
        all_stop_counts = conn.execute(
            """
            SELECT stop_id, stop_name, COUNT(*) AS views
            FROM app_events
            WHERE event_type = 'stop_view'
            GROUP BY stop_id
            ORDER BY views DESC
            LIMIT 300
            """
        ).fetchall()

        last_7_days_views = conn.execute(
            """
            SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS views
            FROM app_events
            WHERE event_type = 'page_view'
              AND created_at >= datetime('now', '-7 days')
            GROUP BY day
            ORDER BY day
            """
        ).fetchall()

    finally:
        conn.close()

    # Cross-reference with the schedule database to get each stop's
    # coordinates for plotting on the map - this reuses data already
    # collected for the app's core feature (stop lookup), nothing new.
    stop_locations = []
    if all_stop_counts:
        schedule_conn = get_connection()
        try:
            for stop_id, stop_name, views in all_stop_counts:
                row = schedule_conn.execute(
                    "SELECT stop_lat, stop_lon FROM stops WHERE stop_id = ?", (stop_id,)
                ).fetchone()
                if row and row[0] is not None:
                    stop_locations.append({
                        "stop_id": stop_id, "stop_name": stop_name,
                        "lat": float(row[0]), "lon": float(row[1]), "views": views,
                    })
        finally:
            schedule_conn.close()

    return {
        "total_page_views": total_page_views,
        "unique_visitors": unique_visitors,
        "total_stop_views": total_stop_views,
        "top_stops": [
            {"stop_name": r[0], "stop_id": r[1], "views": r[2], "visitors": r[3]}
            for r in top_stops
        ],
        "stop_locations": stop_locations,
        "last_7_days_views": [{"day": r[0], "views": r[1]} for r in last_7_days_views],
    }



# NTA stop IDs say what stops there: IR is Irish Rail, GA is Luas. The stop
# names don't ("Mullingar" is the train station), so searches like
# "mullingar train" need these words added to find it.
_STOP_KIND_SQL = """CASE substr(stop_id, 5, 2)
    WHEN 'IR' THEN ' train rail station' WHEN 'GA' THEN ' luas stop' ELSE '' END"""


def search_stops(conn, search_term: str, limit: int = 20):
    # Some schedule data doesn't include stop_code at all
    code = "stop_code" if has_stop_code(conn) else "NULL"

    # Every word must match. The first must be in the name itself, so that
    # typing "sta" doesn't bring up every train station.
    first, *rest = search_term.split() or [""]
    matches = " AND ".join(
        ["stop_name LIKE ?"] + [f"stop_name || {_STOP_KIND_SQL} LIKE ?"] * len(rest))
    rows = conn.execute(
        f"""
        SELECT stop_id, stop_name, stop_lat, stop_lon, {code}
        FROM stops
        WHERE ({matches}) OR {code} LIKE ?
        ORDER BY substr(stop_id, 5, 2) = 'IR' DESC, stop_name -- train stations first
        LIMIT ?
        """,
        [f"%{word}%" for word in (first, *rest, search_term)] + [limit],
    ).fetchall()
    return [
        {
            "stop_id": r[0], "stop_name": r[1], "lat": r[2], "lon": r[3],
            "stop_code": r[4],
            "direction": get_stop_direction(conn, r[0]),
        }
        for r in rows
    ]


def get_stop_direction(conn, stop_id: str):
    """Returns the most common destination (trip_headsign) served by this
    stop_id - e.g. 'Sligo'. Two stop_ids at the same physical location
    (opposite sides of the road) usually serve opposite directions, so
    this is what actually distinguishes them for a rider, not the ID."""
    row = conn.execute(
        """
        SELECT t.trip_headsign, COUNT(*) AS n
        FROM stop_times st
        JOIN trips t ON t.trip_id = st.trip_id
        WHERE st.stop_id = ? AND t.trip_headsign IS NOT NULL AND t.trip_headsign != ''
        GROUP BY t.trip_headsign
        ORDER BY n DESC
        LIMIT 1
        """,
        (stop_id,),
    ).fetchone()
    return row[0] if row else None


def gtfs_time_to_seconds(time_str: str) -> int:
    h, m, s = (int(part) for part in time_str.split(":"))
    return h * 3600 + m * 60 + s


def get_active_service_ids(conn, target_date: date) -> set:
    date_str = target_date.strftime("%Y%m%d")
    weekday_col = WEEKDAY_COLUMNS[target_date.weekday()]

    rows = conn.execute(
        f"""
        SELECT service_id FROM calendar
        WHERE {weekday_col} = '1'
          AND start_date <= ?
          AND end_date >= ?
        """,
        (date_str, date_str),
    ).fetchall()
    service_ids = {row[0] for row in rows}

    exception_rows = conn.execute(
        "SELECT service_id, exception_type FROM calendar_dates WHERE date = ?",
        (date_str,),
    ).fetchall()

    for service_id, exception_type in exception_rows:
        if exception_type == "1":
            service_ids.add(service_id)
        elif exception_type == "2":
            service_ids.discard(service_id)

    return service_ids


def get_scheduled_departures(conn, stop_id: str, service_ids: set):
    if not service_ids:
        return []

    agency_col = ", r.agency_id" if has_agency_id(conn) else ", NULL as agency_id"

    placeholders = ",".join("?" for _ in service_ids)
    query = f"""
        SELECT
            st.trip_id,
            st.arrival_time,
            t.route_id,
            t.trip_headsign,
            r.route_short_name,
            r.route_long_name,
            r.route_type
            {agency_col}
        FROM stop_times st
        JOIN trips t ON t.trip_id = st.trip_id
        JOIN routes r ON r.route_id = t.route_id
        WHERE st.stop_id = ?
          AND t.service_id IN ({placeholders})
    """
    return conn.execute(query, (stop_id, *service_ids)).fetchall()


def fetch_live_delays(api_key: str):
    """Returns a dict keyed by (trip_id, stop_id) with delay/cancellation
    info for every stop update in the current live feed, plus a set of
    trip_ids that are entirely cancelled (which may report no individual
    stop updates at all, so they need tracking separately)."""
    response = requests.get(TRIP_UPDATES_URL, headers={"x-api-key": api_key}, timeout=15)
    response.raise_for_status()

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(response.content)

    CANCELED = gtfs_realtime_pb2.TripDescriptor.CANCELED
    SKIPPED = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.SKIPPED

    stop_info = {}
    cancelled_trip_ids = set()

    for entity in feed.entity:
        trip_id = entity.trip_update.trip.trip_id
        trip_cancelled = entity.trip_update.trip.schedule_relationship == CANCELED

        if trip_cancelled:
            cancelled_trip_ids.add(trip_id)

        for stu in entity.trip_update.stop_time_update:
            stop_skipped = stu.schedule_relationship == SKIPPED

            if stu.HasField("arrival"):
                delay = stu.arrival.delay
            elif stu.HasField("departure"):
                delay = stu.departure.delay
            else:
                delay = None

            stop_info[(trip_id, stu.stop_id)] = {
                "delay": delay,
                "cancelled": trip_cancelled or stop_skipped,
            }

    return {"stops": stop_info, "cancelled_trips": cancelled_trip_ids}


_DAY_SECONDS = 24 * 60 * 60


def get_live_board(conn, stop_id: str, api_key: str, lookahead_minutes: int = 90):
    """Returns a ready-to-serialize list of upcoming departures for a stop,
    combining today's schedule with live delay and cancellation data."""
    today = datetime.now(IE_TZ).date()
    now = datetime.now(IE_TZ)
    now_seconds = now.hour * 3600 + now.minute * 60 + now.second

    lookahead_seconds = lookahead_minutes * 60

    # The timetable counts past midnight on the day a service started (00:15
    # is 24:15 the day before), so around midnight a neighbouring day's
    # services are due too. Each is (trip row, seconds since today's midnight).
    days = [0]
    if now.hour < 12:
        days.append(-1)
    if now_seconds + lookahead_seconds >= _DAY_SECONDS:
        days.append(1)
    scheduled = []
    for day in days:
        service_ids = get_active_service_ids(conn, today + timedelta(days=day))
        for row in get_scheduled_departures(conn, stop_id, service_ids):
            scheduled.append((row, gtfs_time_to_seconds(row[1]) + day * _DAY_SECONDS))

    try:
        live_data = get_cached_live_delays(api_key)
        live_data_available = True
    except requests.exceptions.RequestException:
        live_data = {"stops": {}, "cancelled_trips": set()}
        live_data_available = False

    stop_info = live_data["stops"]
    cancelled_trip_ids = live_data["cancelled_trips"]

    upcoming = []

    for row, scheduled_seconds in scheduled:
        trip_id, _, route_id, headsign, short_name, long_name, route_type, agency_id = row

        info = stop_info.get((trip_id, stop_id))
        delay_seconds = info["delay"] if info else None
        is_cancelled = (trip_id in cancelled_trip_ids) or (info["cancelled"] if info else False)

        # Real vehicles essentially never run dramatically ahead of their
        # own schedule - a few minutes early is normal, but a live delay
        # implying 10+ minutes EARLY almost always means the live feed's
        # trip_id matched the wrong scheduled instance of a very frequent,
        # near-identical repeating service (seen on Luas, where multiple
        # departures on the same line can be hard to tell apart by ID
        # alone) rather than a real early running. Discarding it here
        # falls back to showing the scheduled time only, rather than a
        # confidently wrong countdown like "due in 1 min" for a bus
        # actually scheduled half an hour later. Being late has no such
        # ceiling - severe genuine delays are common and should still show.
        IMPLAUSIBLE_EARLY_THRESHOLD_SECONDS = -10 * 60
        if delay_seconds is not None and delay_seconds < IMPLAUSIBLE_EARLY_THRESHOLD_SECONDS:
            delay_seconds = None

        # Filter on when the bus is really expected, not its scheduled time -
        # otherwise a late bus vanishes while people are still waiting for it.
        # A cancelled service has no expected time, so it keeps its slot.
        expected_seconds = scheduled_seconds
        if delay_seconds is not None and not is_cancelled:
            expected_seconds += delay_seconds

        if not now_seconds <= expected_seconds <= now_seconds + lookahead_seconds:
            continue

        route_display = short_name or long_name or route_id

        sched_h, sched_m = divmod(scheduled_seconds % _DAY_SECONDS // 60, 60)

        agency_name = get_agency_name(conn, agency_id)
        operator_badge = classify_operator(route_type, agency_name, short_name, long_name)

        upcoming.append({
            "route": route_display,
            "headsign": headsign or "",
            "scheduled_time": f"{sched_h:02d}:{sched_m:02d}",
            "due_in_minutes": round((expected_seconds - now_seconds) / 60),
            "delay_minutes": round(delay_seconds / 60) if delay_seconds is not None else None,
            "has_live_data": delay_seconds is not None or is_cancelled,
            "cancelled": is_cancelled,
            "operator_label": operator_badge["label"],
            "operator_color": operator_badge["color"],
        })

    # Cancelled services float to the top under their scheduled slot rather
    # than by "due in" time, since that number is meaningless for them
    upcoming.sort(key=lambda d: d["due_in_minutes"])

    return {
        "upcoming": upcoming,
        "live_data_available": live_data_available,
    }
