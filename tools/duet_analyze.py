#!/usr/bin/env python3
"""analyze.py - Driveに送られたレコード(jsonl)から、ダッシュボード用の集計を作る。

使い方: python3 analyze.py <jsonlファイル or フォルダ>... -o summary.json
（Duetからは Google ドライブの cariot/days, cariot/batches を読んで同じ処理をする）

出すもの
- power_daily: 日ごとの 発電Wh / 充電Wh / 消費Wh / 収支
- power_hourly: 直近48時間の1時間ごとの平均W
- refuel_intervals: 満タン給油〜次の満タン給油ごとの 走行距離・給油量・燃費・ルート
- oil_intervals: オイル交換〜次のオイル交換（最後は「交換後いま」）の距離・日数・ルート
燃費は満タン法: (前回満タン〜今回満タンの距離) ÷ (その間に入れた量の合計、今回分を含む)
距離は GPS 軌跡から計算。両端にオドメーターが入っていればそちらを優先し、GPS距離も並べて出す。
"""
import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime

GAP_JOIN_S = 600        # GPSが途切れてもこの秒数以内なら直線でつなぐ（トンネル等）
TRIP_SPLIT_S = 600      # これ以上止まっていたら別の走行に分ける
MAX_SPEED_KMH = 200     # これを超える飛びは誤差として捨てる
ROUTE_STEP_M = 150      # ダッシュボード用に間引く間隔


def haversine_m(a, b):
    r = 6371000.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def load_records(paths):
    recs, seen = [], set()
    files = []
    for p in paths:
        if os.path.isdir(p):
            files += [os.path.join(dp, f) for dp, _, fs in os.walk(p) for f in fs if f.endswith(".jsonl")]
        else:
            files.append(p)
    for fn in sorted(files):
        with open(fn, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                key = (r.get("t"), r.get("ts"), r.get("id"), r.get("pid"))
                if key in seen:      # バッチと日ファイルの重複を除く
                    continue
                seen.add(key)
                recs.append(r)
    recs.sort(key=lambda r: r["ts"])
    return recs


def track_stats(points):
    """points: ts順の gps レコード → 距離km, 走行回数, 走行時間h, 間引いたルート"""
    dist = 0.0
    trips, drive_s = 0, 0.0
    route, last_kept = [], None
    prev = None
    for p in points:
        cur = (p["lat"], p["lon"])
        if prev:
            dt = p["ts"] - prev["ts"]
            d = haversine_m((prev["lat"], prev["lon"]), cur)
            if dt > 0 and d / dt * 3.6 > MAX_SPEED_KMH:
                continue
            if dt <= GAP_JOIN_S and d >= 5:
                dist += d
                if (p.get("spd") or 0) >= 3 or d / max(dt, 1) * 3.6 >= 3:
                    drive_s += dt
            if dt > TRIP_SPLIT_S:
                trips += 1
                route.append(None)            # ルートの切れ目
                last_kept = None
        else:
            trips = 1
        if last_kept is None or haversine_m(last_kept, cur) >= ROUTE_STEP_M:
            route.append([round(cur[0], 5), round(cur[1], 5)])
            last_kept = cur
        prev = p
    # 停車中の点だけの「走行」は数えない
    return {"km": round(dist / 1000, 1), "trips": trips if dist > 500 else 0,
            "drive_h": round(drive_s / 3600, 1), "route": route}


def _between(points, t0, t1):
    return [p for p in points if t0 < p["ts"] <= t1]


def refuel_intervals(events, gps):
    fills = [e for e in events if e["type"] == "refuel"]
    out = []
    prev_full = None
    added = 0.0
    yen = 0
    for e in fills:
        added += float(e.get("liters") or 0)
        yen += int(e.get("price_yen") or 0)
        if not e.get("full", True):
            continue
        if prev_full is not None:
            st = track_stats(_between(gps, prev_full["ts"], e["ts"]))
            odo = None
            if prev_full.get("odo_km") and e.get("odo_km"):
                odo = round(e["odo_km"] - prev_full["odo_km"], 1)
            km = odo if odo else st["km"]
            out.append({
                "start": prev_full["ts"], "end": e["ts"], "liters": round(added, 2), "yen": yen,
                "km_gps": st["km"], "km_odo": odo, "km": km,
                "km_per_l": round(km / added, 2) if added > 0 and km else None,
                "yen_per_km": round(yen / km, 1) if yen and km else None,
                "trips": st["trips"], "drive_h": st["drive_h"], "route": st["route"]})
        prev_full = e
        added, yen = 0.0, 0
    return out


def oil_intervals(events, gps, now_ts):
    oils = [e for e in events if e["type"] == "oil_change"]
    out = []
    for i, e in enumerate(oils):
        end = oils[i + 1]["ts"] if i + 1 < len(oils) else now_ts
        st = track_stats(_between(gps, e["ts"], end))
        odo_now = None
        if i + 1 < len(oils) and e.get("odo_km") and oils[i + 1].get("odo_km"):
            odo_now = round(oils[i + 1]["odo_km"] - e["odo_km"], 1)
        out.append({"start": e["ts"], "end": end, "open": i + 1 == len(oils),
                    "km_gps": st["km"], "km_odo": odo_now, "days": round((end - e["ts"]) / 86400, 1),
                    "trips": st["trips"], "drive_h": st["drive_h"], "route": st["route"]})
    return out


def power_summary(power, now_ts):
    days = defaultdict(lambda: {"pv_wh": 0.0, "chg_wh": 0.0, "load_wh": 0.0, "n": 0})
    hours = defaultdict(lambda: {"pv": [], "load": [], "bat_v": []})
    for r in power:
        d = days[datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d")]
        load = (r.get("load_tr_w") or 0) + (r.get("load_bms_w") or 0)
        d["pv_wh"] += (r.get("pv_w") or 0) / 60
        d["chg_wh"] += (r.get("chg_w") or 0) / 60
        d["load_wh"] += load / 60
        d["n"] += 1
        if r["ts"] >= now_ts - 48 * 3600:
            h = hours[int(r["ts"] // 3600 * 3600)]
            h["pv"].append(r.get("pv_w") or 0)
            h["load"].append(load)
            if r.get("bat_v"):
                h["bat_v"].append(r["bat_v"])
    avg = lambda a: round(sum(a) / len(a), 1) if a else None
    daily = [{"day": k, "pv_wh": round(v["pv_wh"]), "chg_wh": round(v["chg_wh"]),
              "load_wh": round(v["load_wh"]), "balance_wh": round(v["chg_wh"] - v["load_wh"]),
              "coverage": round(v["n"] / 1440, 2)} for k, v in sorted(days.items())]
    hourly = [{"ts": k, "pv_w": avg(v["pv"]), "load_w": avg(v["load"]), "bat_v": avg(v["bat_v"])}
              for k, v in sorted(hours.items())]
    return daily, hourly


def summarize(recs, now_ts=None):
    by = defaultdict(list)
    for r in recs:
        by[r["t"]].append(r)
    now_ts = now_ts or (recs[-1]["ts"] if recs else 0)
    events = by["event"]
    daily, hourly = power_summary(by["power"], now_ts)
    obd_pids = sorted({r["pid"] for r in by["obd"]})
    return {
        "generated": now_ts,
        "power_daily": daily, "power_hourly": hourly,
        "refuel_intervals": refuel_intervals(events, by["gps"]),
        "oil_intervals": oil_intervals(events, by["gps"], now_ts),
        "events": events[-30:],
        "last_gps": by["gps"][-1] if by["gps"] else None,
        "obd": {"pids": obd_pids, "samples": len(by["obd"])},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("-o", "--out", default="-")
    a = ap.parse_args()
    s = summarize(load_records(a.inputs))
    js = json.dumps(s, ensure_ascii=False, separators=(",", ":"))
    if a.out == "-":
        sys.stdout.write(js)
    else:
        open(a.out, "w", encoding="utf-8").write(js)


if __name__ == "__main__":
    main()
