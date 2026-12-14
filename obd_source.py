"""obd_source.py - OBD-II 連携の差し込み口（今は何もしない）。

OBDアダプター（ELM327 の USB/Bluetooth 版など）を付けたら、ここで値を読み
duet_store.add_obd(pid, value) に渡すだけで、Driveへの送信・ダッシュボードに乗る。
送信レコードは {"t":"obd","ts":..,"pid":"FUEL_LEVEL","v":62.5} の形。

読みたいPIDの候補（燃費・給油検知に効くもの）:
  SPEED（車速）, RPM, MAF（吸入空気量→瞬間燃費の推定）, FUEL_LEVEL（給油の自動検知）,
  COOLANT_TEMP, ENGINE_LOAD, DISTANCE_SINCE_DTC_CLEAR, GET_DTC（故障コード）
※ AYH30 で FUEL_LEVEL / MAF が取れるかは実車で確認が必要（未確認）。
"""
import logging
import threading

import duet_store

logger = logging.getLogger(__name__)

PIDS = ["SPEED", "RPM", "MAF", "FUEL_LEVEL", "COOLANT_TEMP", "ENGINE_LOAD"]
INTERVAL_S = 5


def read_pid(pid):
    """実装時: python-obd 等で読んだ値を返す。未接続なら None。"""
    return None


def start(shutdown: threading.Event, enabled: bool = False):
    if not enabled:
        return None

    def loop():
        while not shutdown.is_set():
            for pid in PIDS:
                v = read_pid(pid)
                if v is not None:
                    duet_store.add_obd(pid, float(v))
            shutdown.wait(INTERVAL_S)

    t = threading.Thread(target=loop, daemon=True, name="duet-obd")
    t.start()
    return t
