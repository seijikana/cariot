"""Pi側モジュールのテスト（Driveは偽物に差し替え、通信なし）。
使い方: python3 test_duet_sync.py
"""
import json
import os
import sqlite3
import sys
import tempfile
import time

repo = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, repo)
tmp = tempfile.mkdtemp()
import config  # noqa: E402
config.HISTORY_DB_PATH = os.path.join(tmp, "h.db")
config.DUET_LOCAL_DAY_DIR = os.path.join(tmp, "days")
config.DUET_DRIVE_SECRETS = os.path.join(tmp, "s.json")
import duet_store  # noqa: E402
import drive_sync  # noqa: E402

duet_store.init_db()
with sqlite3.connect(config.HISTORY_DB_PATH) as c:
    c.execute("CREATE TABLE minute (ts INTEGER PRIMARY KEY, pv_w REAL, chg_w REAL, load_tr_w REAL,"
              " load_bms_w REAL, bat_v REAL, bat_temp REAL)")
    now = int(time.time()) // 60 * 60
    for i in range(5):
        c.execute("INSERT INTO minute VALUES (?,?,?,?,?,?,?)", (now - 60 * i, 50, 40, 8, 0, 13.3, 20))

# GPS記録ルール
t0 = time.time()
assert duet_store.maybe_record_gps({"mode": 3, "lat": 34.2, "lon": 135.1, "speed_kmh": 40, "eph": 5}, t0)
assert not duet_store.maybe_record_gps({"mode": 3, "lat": 34.2003, "lon": 135.1, "speed_kmh": 40, "eph": 5}, t0 + 2)
assert duet_store.maybe_record_gps({"mode": 3, "lat": 34.2006, "lon": 135.1, "speed_kmh": 40, "eph": 5}, t0 + 6)
assert not duet_store.maybe_record_gps({"mode": 3, "lat": 34.3, "lon": 135.1, "speed_kmh": 40, "eph": 90}, t0 + 20)
assert not duet_store.maybe_record_gps({"mode": 1}, t0 + 30)
duet_store.add_event("refuel", {"liters": 40.5, "price_yen": 6800, "full": True})

# 偽Drive
files, calls = {}, []
def fake_http(method, url, body=None, headers=None, timeout=60):
    calls.append((method, url.split("?")[0]))
    if "oauth2" in url:
        return {"access_token": "x", "expires_in": 3600}
    if method == "POST":
        fid = "f%d" % len(files)
        files[fid] = body
        return {"id": fid}
    if method == "PATCH":
        files[url.split("/")[-1].split("?")[0]] = body
    return {}
drive_sync._http = fake_http
json.dump({"client_id": "a", "client_secret": "b", "refresh_token": "c"}, open(config.DUET_DRIVE_SECRETS, "w"))

live = {"pv_power": 50, "bat_voltage": 13.3, "gps": {"lat": 34.2}}
drive_sync.sync_once(lambda: live, lambda: (b"\xff\xd8jpeg", time.time()))
batch = [v for v in files.values() if b'"t":"power"' in v]
assert batch and batch[0].count(b"\n") >= 8, "power5 + gps2 + event1 が1バッチに入る"
n1 = len(calls)
drive_sync.sync_once(lambda: live, None)     # 2回目: 新しいデータ無し → latest.jsonの上書きだけ
assert [c for c in calls[n1:] if c[0] == "POST" and "upload" in c[1]] == [], "重複送信しない"
assert any(c[0] == "PATCH" for c in calls[n1:])

# 送信失敗時はカーソルが進まない
duet_store.add_event("oil_change", {"odo_km": 50000})
def boom(*a, **k):
    raise OSError("no network")
drive_sync._http = boom
drive_sync._token["value"] = None
try:
    drive_sync.sync_once()
except OSError:
    pass
assert duet_store.get_state("cursors")["event"] == 1
# rclone で送る場合（Pi 5 の番組表と同じ方式）
store = {}
rcalls = []
def fake_rclone(*args, data=None, timeout=300):
    rcalls.append(args)
    op = args[0]
    if op == "rcat":
        store[args[1]] = data
    elif op == "deletefile":
        if args[1] not in store:
            raise RuntimeError("rclone deletefile failed: object not found")
        del store[args[1]]
    elif op == "lsf":
        pre = args[-1].split(":", 1)[1] + "/"
        return "".join(sorted({k.split(":", 1)[1][len(pre):].split("/")[0] + "/\n"
                               for k in store if k.split(":", 1)[1].startswith(pre)})).encode()
    elif op == "purge":
        for k in [k for k in store if k.startswith(args[1] + "/")]:
            del store[k]
    return b""
drive_sync._rclone = fake_rclone
drive_sync.MODE["value"] = "rclone"
duet_store.add_event("refuel", {"odo_km": 50400, "liters": 40.0, "full": True})
store["cariot:cariot/images/2000-01-01/1200.jpg"] = b"old"
duet_store.set_state("image", {"last": 0, "latest": None})
drive_sync.sync_once(lambda: live, lambda: (b"\xff\xd8new", time.time() + 5))
assert duet_store.get_state("cursors")["event"] >= 2, "rcloneでもカーソルが進む"
assert "cariot:cariot/latest.json" in store
assert any(k.startswith("cariot:cariot/batches/") for k in store)
assert any(k.startswith("cariot:cariot/images/") and k.endswith(".jpg") and "2000" not in k for k in store)
drive_sync._remove("cariot/batches/nothing.jsonl")   # 無いファイルの削除はエラーにしない
drive_sync._prune_image_dirs("2001-01-01")
assert "cariot:cariot/images/2000-01-01/1200.jpg" not in store, "古い画像フォルダを消す"
assert any("/images/" in k for k in store), "新しい画像は残す"

print("pi sync tests OK")


# ---- rclone の間隔と上限時のやり直し（subprocess を差し替えて確認）
import importlib, types
ds = importlib.reload(drive_sync)
ds.RCLONE_GAP_SEC = 0.05
ds.RCLONE_QUOTA_WAIT_SEC = 0.01
calls = []
def fake_run(cmd, input=None, capture_output=True, timeout=None):
    calls.append(time.monotonic())
    if len(calls) == 1:
        return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"googleapi: Error 403: Quota exceeded for quota metric 'Queries'")
    return types.SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")
ds.subprocess.run = fake_run
assert ds._rclone("lsf", "cariot:cariot") == b"ok", "上限に当たったら1回やり直して成功"
assert len(calls) == 2
assert ds._rclone("lsf", "cariot:cariot") == b"ok"
assert calls[2] - calls[1] >= 0.045, "呼び出しの間隔があく"
def fail_run(cmd, input=None, capture_output=True, timeout=None):
    return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"directory not found")
ds.subprocess.run = fail_run
try:
    ds._rclone("lsf", "cariot:x"); raise AssertionError("上限以外の失敗はやり直さず例外")
except RuntimeError:
    pass
print("rclone pacing tests OK")
