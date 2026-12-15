"""drive_sync.py - Pi Zero から Google ドライブへ直接データを送る（Pi 5 を経由しない）。

・通信できたときだけ送る。送れなかった分はローカルSQLiteに残り、次回まとめて送る。
・標準ライブラリのみ（urllib）。追加の pip インストール不要。
・権限は drive.file（このプログラムが作ったファイルしか見えない・触れない）。

ドライブ上の配置（フォルダ名は config.DUET_DRIVE_ROOT、既定 "cariot"）:
  cariot/latest.json              最新の状態（電力・GPS・最新画像のID）
  cariot/summary.json             ダッシュボード用の集計（1時間ごと、tools/duet_analyze.py と同じ形）
  cariot/batches/<YYYYMMDD-HHMMSS>.jsonl   当日分の送信バッチ（1行1レコード）
  cariot/days/<YYYY-MM-DD>.jsonl  前日分をまとめた日ファイル（翌日0:10に作り、当日バッチは消す）
  cariot/images/<YYYY-MM-DD>/<HHMM>.jpg    カメラ画像

送り方は2通り。どちらも秘密情報は secrets/ に置き、リポジトリには絶対に入れない（.gitignore 対象）。
  rclone（既定）: RCLONE_CONFIG の rclone.conf にあるリモート RCLONE_REMOTE（drive, scope=drive.file）を使う。
                  Pi 5 の番組表(tv-epg)と同じ方式。鍵は `rclone authorize` で作る（docs/duet-drive-sync.md）。
  OAuth直接     : rclone.conf が無く SECRETS_PATH の JSON（client_id/secret/refresh_token）がある場合だけ使う。
"""
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta

import config
import duet_store

logger = logging.getLogger(__name__)

SECRETS_PATH = getattr(config, "DUET_DRIVE_SECRETS", "/home/pi/cariot/secrets/drive_oauth.json")
ROOT_NAME = getattr(config, "DUET_DRIVE_ROOT", "cariot")
SYNC_INTERVAL_S = getattr(config, "DUET_SYNC_INTERVAL_S", 900)     # 15分ごと
IMAGE_INTERVAL_S = getattr(config, "DUET_IMAGE_INTERVAL_S", 1800)  # 画像は30分ごと（0で送らない）
IMAGE_KEEP_DAYS = getattr(config, "DUET_IMAGE_KEEP_DAYS", 30)
SUMMARY_INTERVAL_S = getattr(config, "DUET_SUMMARY_INTERVAL_S", 3600)  # summary.json の送信間隔（0で送らない）
SUMMARY_DAYS = getattr(config, "DUET_SUMMARY_DAYS", 60)
LOCAL_DAY_DIR = getattr(config, "DUET_LOCAL_DAY_DIR", "/mnt/storage/duet_days")
RCLONE_REMOTE = getattr(config, "DUET_RCLONE_REMOTE", "cariot")
RCLONE_CONFIG = getattr(config, "DUET_RCLONE_CONFIG", "/home/pi/cariot/secrets/rclone.conf")
# rclone 本体。cariot/bin/rclone があればそれを使う（sudo なしで置ける）。無ければ PATH の rclone
RCLONE_BIN = getattr(config, "DUET_RCLONE_BIN",
                     os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "rclone"))
MODE = {"value": None}   # "rclone" / "oauth"（start() で決める）

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"

_token = {"value": None, "exp": 0}
_status = {"last_ok": None, "last_error": None, "sent_records": 0}


def get_status():
    return dict(_status)


# ---------------------------------------------------------------- HTTP
def _http(method, url, body=None, headers=None, timeout=60):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    return json.loads(data) if data else {}


def _access_token():
    if _token["value"] and time.time() < _token["exp"] - 60:
        return _token["value"]
    with open(SECRETS_PATH) as f:
        s = json.load(f)
    body = urllib.parse.urlencode({
        "client_id": s["client_id"], "client_secret": s["client_secret"],
        "refresh_token": s["refresh_token"], "grant_type": "refresh_token",
    }).encode()
    r = _http("POST", TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"})
    _token.update(value=r["access_token"], exp=time.time() + int(r.get("expires_in", 3600)))
    return _token["value"]


def _auth():
    return {"Authorization": "Bearer " + _access_token()}


def _create(name, parent, data: bytes = None, mime="application/json"):
    meta = {"name": name, "parents": [parent] if parent else []}
    if data is None:
        meta["mimeType"] = FOLDER
        return _http("POST", API + "?fields=id", json.dumps(meta).encode(),
                     {**_auth(), "Content-Type": "application/json"})["id"]
    b = uuid.uuid4().hex
    body = (f"--{b}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{b}\r\nContent-Type: {mime}\r\n\r\n").encode() + data + f"\r\n--{b}--".encode()
    return _http("POST", UPLOAD + "?uploadType=multipart&fields=id", body,
                 {**_auth(), "Content-Type": f"multipart/related; boundary={b}"}, timeout=300)["id"]


def _update(file_id, data: bytes, mime="application/json"):
    _http("PATCH", f"{UPLOAD}/{file_id}?uploadType=media", data,
          {**_auth(), "Content-Type": mime}, timeout=300)


def _delete(file_id):
    try:
        _http("DELETE", f"{API}/{file_id}", headers=_auth())
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise


def _folder(path: str) -> str:
    """'cariot/batches' のようなパスのフォルダIDを返す（無ければ作る）。IDはローカルに覚える。"""
    ids = duet_store.get_state("drive_ids", {})
    if path in ids:
        return ids[path]
    parent = _folder(path.rsplit("/", 1)[0]) if "/" in path else None
    fid = _create(path.rsplit("/", 1)[-1], parent)
    ids = duet_store.get_state("drive_ids", {})
    ids[path] = fid
    duet_store.set_state("drive_ids", ids)
    return fid


def _put_named(path: str, data: bytes, mime="application/json"):
    """同じ名前のファイルを上書き（初回だけ作る）。"""
    if _is_rclone():
        _rclone("rcat", _r(path), data=data)
        return
    ids = duet_store.get_state("drive_ids", {})
    if path in ids:
        try:
            _update(ids[path], data, mime)
            return
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    folder, name = path.rsplit("/", 1)
    fid = _create(name, _folder(folder), data, mime)
    ids = duet_store.get_state("drive_ids", {})
    ids[path] = fid
    duet_store.set_state("drive_ids", ids)


# ---------------------------------------------------------------- rclone 経由
# rclone の共用クライアントは、全利用者で1分あたりの上限を分け合っている。
# 呼び出しの間を少しあけ、上限に当たったら少し待って1回だけやり直す。
RCLONE_GAP_SEC = float(getattr(config, "DUET_RCLONE_GAP_SEC", 3.0))
RCLONE_QUOTA_WAIT_SEC = float(getattr(config, "DUET_RCLONE_QUOTA_WAIT_SEC", 30.0))
_QUOTA_WORDS = ("rateLimitExceeded", "userRateLimitExceeded", "Quota exceeded", "quotaExceeded")
_last_call = {"t": 0.0}


def _rclone(*args, data: bytes = None, timeout=300) -> bytes:
    cmd = [_rclone_bin(), "--config", RCLONE_CONFIG, "--retries", "1", "--low-level-retries", "3",
           "--contimeout", "30s", "--timeout", "120s", *args]
    for attempt in (1, 2):
        wait = _last_call["t"] + RCLONE_GAP_SEC - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            r = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
        finally:
            _last_call["t"] = time.monotonic()
        if r.returncode == 0:
            return r.stdout
        err = r.stderr.decode(errors="replace")
        if attempt == 1 and any(w in err for w in _QUOTA_WORDS):
            logger.warning("drive_sync: rclone %s が上限に当たったので %.0f 秒待ってやり直す",
                        args[0], RCLONE_QUOTA_WAIT_SEC)
            time.sleep(RCLONE_QUOTA_WAIT_SEC)
            continue
        raise RuntimeError(f"rclone {args[0]} failed: {err[-200:]}")


def _rclone_bin() -> str:
    if os.path.isfile(RCLONE_BIN) and os.access(RCLONE_BIN, os.X_OK):
        return RCLONE_BIN
    return shutil.which("rclone") or "rclone"


def _r(path: str) -> str:
    return f"{RCLONE_REMOTE}:{path}"


def _is_rclone() -> bool:
    return MODE["value"] == "rclone"


# ---------------------------------------------------------------- 送り方に依らない操作
def _put_new(path: str, data: bytes, mime: str) -> str:
    """新しいファイルを置き、あとで消すときの参照（rcloneはパス、OAuthはID）を返す。"""
    if _is_rclone():
        _rclone("rcat", _r(path), data=data)
        return path
    folder, name = path.rsplit("/", 1)
    return _create(name, _folder(folder), data, mime)


def _remove(ref: str):
    if _is_rclone():
        try:
            _rclone("deletefile", _r(ref))
        except RuntimeError as e:
            if "not found" not in str(e).lower():
                raise
        return
    _delete(ref)


def _prune_image_dirs(cutoff: str):
    if _is_rclone():
        try:
            names = _rclone("lsf", "--dirs-only", _r(f"{ROOT_NAME}/images")).decode().split()
        except RuntimeError as e:
            if "not found" in str(e).lower():
                return
            raise
        for n in names:
            if n.rstrip("/") < cutoff:
                _rclone("purge", _r(f"{ROOT_NAME}/images/{n.rstrip('/')}"))
        return
    ids = duet_store.get_state("drive_ids", {})
    for path in [p for p in ids if p.startswith(f"{ROOT_NAME}/images/")]:
        if path.rsplit("/", 1)[-1] < cutoff:
            _delete(ids.pop(path))
    duet_store.set_state("drive_ids", ids)


# ---------------------------------------------------------------- 1回分の送信
def sync_once(get_live_status=None, get_snapshot=None):
    root = ROOT_NAME
    cursors = duet_store.get_state("cursors", {"power": 0, "gps": 0, "event": 0, "obd": 0})
    rows = duet_store.rows_since(cursors)
    records = rows["power"] + rows["gps"] + rows["event"] + rows["obd"]
    records.sort(key=lambda r: r["ts"])

    if records:
        body = ("\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records)
                + "\n").encode()
        name = datetime.now().strftime("%Y%m%d-%H%M%S") + ".jsonl"
        fid = _put_new(f"{root}/batches/{name}", body, "text/plain")
        pending = duet_store.get_state("batch_ids", [])
        pending.append({"id": fid, "name": name})
        duet_store.set_state("batch_ids", pending)
        _append_local_day(records)
        # 送信が成功したらカーソルを進める
        for k, key in (("power", "ts"), ("gps", "ts"), ("event", "id"), ("obd", "ts")):
            if rows[k]:
                cursors[k] = rows[k][-1][key]
        duet_store.set_state("cursors", cursors)
        _status["sent_records"] += len(records)

    latest = {"updated": time.time()}
    if get_live_status:
        st = get_live_status() or {}
        latest["power"] = {k: st.get(k) for k in (
            "pv_power", "bat_power", "load_power", "bat_voltage", "bat_soc", "bat_temp",
            "charge_status", "charge_stopped")}
        latest["gps"] = st.get("gps")
        latest["bms"] = st.get("bms")

    # 画像
    img_state = duet_store.get_state("image", {"last": 0, "latest": None})
    if get_snapshot and IMAGE_INTERVAL_S > 0 and time.time() - img_state["last"] >= IMAGE_INTERVAL_S:
        jpeg, captured_at = get_snapshot()   # 呼ぶと撮影ループも起きる（次回分が撮れる）
        if jpeg and captured_at and captured_at > img_state["last"]:
            d = datetime.fromtimestamp(captured_at)
            fid = _put_new(f"{root}/images/{d:%Y-%m-%d}/{d:%H%M}.jpg", jpeg, "image/jpeg")
            img_state = {"last": captured_at, "latest": {"id": fid, "ts": captured_at}}
            duet_store.set_state("image", img_state)
    latest["image"] = img_state.get("latest")
    latest["events"] = duet_store.list_events(10)
    _put_named(f"{root}/latest.json", json.dumps(latest, ensure_ascii=False).encode())
    put_summary()


def build_summary(now_ts=None):
    """手元の日ファイル（直近 SUMMARY_DAYS 日）から、ダッシュボード用の集計を作る。"""
    import sys
    tools = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import duet_analyze
    if not os.path.isdir(LOCAL_DAY_DIR):
        return None
    cutoff = (datetime.now() - timedelta(days=SUMMARY_DAYS)).strftime("%Y-%m-%d")
    files = [os.path.join(LOCAL_DAY_DIR, f) for f in sorted(os.listdir(LOCAL_DAY_DIR))
             if f.endswith(".jsonl") and f[:-6] >= cutoff]
    if not files:
        return None
    return duet_analyze.summarize(duet_analyze.load_records(files), now_ts or time.time())


def put_summary(force=False):
    """summary.json を SUMMARY_INTERVAL_S ごとに送る。失敗しても同期は止めない。"""
    if SUMMARY_INTERVAL_S <= 0:
        return
    last = duet_store.get_state("summary_last", 0)
    if not force and time.time() - last < SUMMARY_INTERVAL_S:
        return
    try:
        s = build_summary()
        if s is None:
            return
        _put_named(f"{ROOT_NAME}/summary.json",
                   json.dumps(s, ensure_ascii=False, separators=(",", ":")).encode())
        duet_store.set_state("summary_last", time.time())
    except Exception as e:
        logger.warning("drive_sync: summary.json を作れなかった: %s", e)


def _append_local_day(records):
    os.makedirs(LOCAL_DAY_DIR, exist_ok=True)
    by_day = {}
    for r in records:
        by_day.setdefault(datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d"), []).append(r)
    for day, rs in by_day.items():
        with open(os.path.join(LOCAL_DAY_DIR, day + ".jsonl"), "a") as f:
            for r in rs:
                f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def compact_previous_days():
    """前日以前のバッチを日ファイル1つにまとめ、バッチを消す（読む側のファイル数を抑える）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    done = set(duet_store.get_state("days_done", []))
    for fn in sorted(os.listdir(LOCAL_DAY_DIR)) if os.path.isdir(LOCAL_DAY_DIR) else []:
        day = fn[:-6]
        if not fn.endswith(".jsonl") or day >= today or day in done:
            continue
        with open(os.path.join(LOCAL_DAY_DIR, fn), "rb") as f:
            _put_named(f"{ROOT_NAME}/days/{fn}", f.read(), "text/plain")
        done.add(day)
        duet_store.set_state("days_done", sorted(done)[-400:])
    # その日より前のバッチを消す
    keep = []
    for b in duet_store.get_state("batch_ids", []):
        bday = f"{b['name'][:4]}-{b['name'][4:6]}-{b['name'][6:8]}"
        if bday in done:
            _remove(b["id"])
        else:
            keep.append(b)
    duet_store.set_state("batch_ids", keep)
    # 古い画像フォルダを消す
    cutoff = (datetime.now() - timedelta(days=IMAGE_KEEP_DAYS)).strftime("%Y-%m-%d")
    _prune_image_dirs(cutoff)


def start(shutdown: threading.Event, get_live_status=None, get_snapshot=None):
    has_rclone = (os.path.isfile(RCLONE_BIN) and os.access(RCLONE_BIN, os.X_OK)) or shutil.which("rclone")
    if os.path.exists(RCLONE_CONFIG) and has_rclone:
        MODE["value"] = "rclone"
    elif os.path.exists(SECRETS_PATH):
        MODE["value"] = "oauth"
    else:
        logger.warning("drive_sync: %s（rclone）も %s も無いので送信しない（ローカル記録は続ける）",
                       RCLONE_CONFIG, SECRETS_PATH)
        return None
    logger.info("drive_sync: %s で Googleドライブへ送信する", MODE["value"])

    def loop():
        last_compact = ""
        while not shutdown.is_set():
            try:
                sync_once(get_live_status, get_snapshot)
                today = datetime.now().strftime("%Y-%m-%d")
                if last_compact != today:   # 日付が変わって最初の送信のときにまとめる
                    compact_previous_days()
                    last_compact = today
                _status.update(last_ok=time.time(), last_error=None)
            except Exception as e:   # 通信なし・タイムアウトなど。次回にまとめて送る
                _status["last_error"] = str(e)[:200]
                logger.info("drive_sync skipped: %s", e)
            shutdown.wait(SYNC_INTERVAL_S)

    t = threading.Thread(target=loop, daemon=True, name="duet-sync")
    t.start()
    return t
