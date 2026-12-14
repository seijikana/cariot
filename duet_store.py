"""duet_store.py - GPS軌跡・給油/オイル交換イベント・OBD値をローカルSQLiteに貯める。

cariot の history.db に別テーブルとして同居させる（電力の minute テーブルはそのまま）。
オフラインでも全部ここに残り、drive_sync.py が通信できたときに未送信分だけ送る。
"""
import json
import logging
import math
import sqlite3
import threading
import time

import config

logger = logging.getLogger(__name__)

DB_PATH = getattr(config, "HISTORY_DB_PATH", "/home/pi/cariot/history.db")
_lock = threading.Lock()

# GPS記録ルール（config.py で上書き可）
GPS_MOVING_INTERVAL_S = getattr(config, "DUET_GPS_MOVING_INTERVAL_S", 5)    # 走行中の記録間隔
GPS_PARKED_INTERVAL_S = getattr(config, "DUET_GPS_PARKED_INTERVAL_S", 600)  # 停車中の記録間隔
GPS_MIN_MOVE_M = getattr(config, "DUET_GPS_MIN_MOVE_M", 15)                 # これ未満の移動は記録しない
GPS_MAX_EPH_M = getattr(config, "DUET_GPS_MAX_EPH_M", 50)                   # 誤差がこれより大きい点は捨てる

EVENT_TYPES = ("refuel", "oil_change", "note")


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init_db():
    with _lock, _conn() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS gps_track (
                ts REAL PRIMARY KEY, lat REAL, lon REAL, alt REAL,
                speed_kmh REAL, track REAL, eph REAL
            );
            CREATE TABLE IF NOT EXISTS car_event (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL, type TEXT, data TEXT
            );
            CREATE TABLE IF NOT EXISTS obd_sample (
                ts REAL, pid TEXT, value REAL, PRIMARY KEY (ts, pid)
            );
            CREATE TABLE IF NOT EXISTS sync_state (
                name TEXT PRIMARY KEY, value TEXT
            );
        """)


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------------------------------------------------------------- GPS
_last_pt = None   # (ts, lat, lon)


def maybe_record_gps(g: dict, now: float = None) -> bool:
    """gps_monitor.get_status() の値を受け取り、ルールに合えば1点記録する。"""
    global _last_pt
    now = now or time.time()
    if not g or g.get("mode", 0) < 2 or g.get("lat") is None or g.get("lon") is None:
        return False
    eph = g.get("eph")
    if eph is not None and eph > GPS_MAX_EPH_M:
        return False
    moving = (g.get("speed_kmh") or 0) >= 3.0
    if _last_pt:
        dt = now - _last_pt[0]
        dist = haversine_m(_last_pt[1], _last_pt[2], g["lat"], g["lon"])
        if moving and (dt < GPS_MOVING_INTERVAL_S or dist < GPS_MIN_MOVE_M):
            return False
        if not moving and dt < GPS_PARKED_INTERVAL_S:
            return False
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO gps_track VALUES (?,?,?,?,?,?,?)",
                  (round(now, 1), round(g["lat"], 6), round(g["lon"], 6), g.get("alt"),
                   g.get("speed_kmh"), g.get("track"), eph))
    _last_pt = (now, g["lat"], g["lon"])
    return True


def start_gps_logger(shutdown: threading.Event, get_gps) -> threading.Thread:
    def loop():
        while not shutdown.is_set():
            try:
                maybe_record_gps(get_gps())
            except Exception as e:
                logger.warning("gps log error: %s", e)
            shutdown.wait(1.0)
    t = threading.Thread(target=loop, daemon=True, name="duet-gps")
    t.start()
    return t


# ---------------------------------------------------------------- events
def add_event(ev_type: str, data: dict, ts: float = None) -> int:
    """給油: data={liters, price_yen, full(bool), odo_km?}  オイル交換: {odo_km?, note?}"""
    if ev_type not in EVENT_TYPES:
        raise ValueError("unknown event type")
    with _lock, _conn() as c:
        cur = c.execute("INSERT INTO car_event (ts,type,data) VALUES (?,?,?)",
                        (ts or time.time(), ev_type, json.dumps(data, ensure_ascii=False)))
        return cur.lastrowid


def list_events(limit: int = 50):
    with _lock, _conn() as c:
        rows = c.execute("SELECT id,ts,type,data FROM car_event ORDER BY ts DESC LIMIT ?",
                         (limit,)).fetchall()
    return [{"id": r[0], "ts": r[1], "type": r[2], **json.loads(r[3])} for r in rows]


# ---------------------------------------------------------------- OBD（将来）
def add_obd(pid: str, value: float, ts: float = None):
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO obd_sample VALUES (?,?,?)",
                  (round(ts or time.time(), 1), pid, value))


# ---------------------------------------------------------------- 送信用
def get_state(name, default=None):
    with _lock, _conn() as c:
        r = c.execute("SELECT value FROM sync_state WHERE name=?", (name,)).fetchone()
    return json.loads(r[0]) if r else default


def set_state(name, value):
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO sync_state VALUES (?,?)", (name, json.dumps(value)))


def rows_since(cursors: dict, limit: int = 5000) -> dict:
    """未送信分をレコード形式で返す。cursors = {"power": ts, "gps": ts, "event": id, "obd": ts}"""
    out = {}
    with _lock, _conn() as c:
        out["power"] = [
            {"t": "power", "ts": r[0], "pv_w": r[1], "chg_w": r[2], "load_tr_w": r[3],
             "load_bms_w": r[4], "bat_v": r[5], "bat_temp": r[6]}
            for r in c.execute("SELECT * FROM minute WHERE ts>? ORDER BY ts LIMIT ?",
                               (cursors.get("power", 0), limit))]
        out["gps"] = [
            {"t": "gps", "ts": r[0], "lat": r[1], "lon": r[2], "alt": r[3],
             "spd": r[4], "trk": r[5], "eph": r[6]}
            for r in c.execute("SELECT * FROM gps_track WHERE ts>? ORDER BY ts LIMIT ?",
                               (cursors.get("gps", 0), limit))]
        out["event"] = [
            {"t": "event", "id": r[0], "ts": r[1], "type": r[2], **json.loads(r[3])}
            for r in c.execute("SELECT id,ts,type,data FROM car_event WHERE id>? ORDER BY id",
                               (cursors.get("event", 0),))]
        out["obd"] = [
            {"t": "obd", "ts": r[0], "pid": r[1], "v": r[2]}
            for r in c.execute("SELECT * FROM obd_sample WHERE ts>? ORDER BY ts LIMIT ?",
                               (cursors.get("obd", 0), limit))]
    return out
