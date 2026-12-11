#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
營火部落 — 營地天氣資料產生器

流程
  1. 從 campfiretw.com/camp-database/ 取出營地清單（名稱／縣市／鄉鎮／海拔／座標）
  2. 呼叫中央氣象署 F-D0047-091「臺灣未來1週天氣預報」
  3. 每個營地對應最近的鄉鎮預報點，用「營地海拔 − 預報點海拔」的高度差套遞減率修正氣溫
  4. 輸出 weather.json 給前端頁面讀取

用法
  export CWA_API_KEY=CWA-XXXXXXXX
  python3 build_weather.py                # 正式產生 weather.json
  python3 build_weather.py --demo         # 不連網，產生示範資料（給沒有金鑰時預覽版面）
  python3 build_weather.py --inspect      # 只印出 API 回傳結構，用來核對欄位名稱

備註
  預報點海拔取自 DEM（預設 opentopodata SRTM 30m），結果快取在 town_elev.json，
  只有第一次執行會連 DEM，之後都直接讀快取。
"""

import argparse
import base64
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

TPE = timezone(timedelta(hours=8))

DB_URL = "https://campfiretw.com/camp-database/"
CWA_BASE = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/"
# 各縣市「未來1週天氣預報」是鄉鎮層級；全臺彙整版 F-D0047-091 只有縣市層級，不能用
DATASETS = ["F-D0047-%03d" % n for n in range(3, 88, 4)]
DEM_URL = "https://api.opentopodata.org/v1/srtm30m"
RAIN_DATASET = "O-A0002-001"   # 雨量觀測站-雨量資料（觀測，不是預報）
# 地震報告：E-A0015-001 是顯著有感（規模較大、全臺性），E-A0016-001 是小區域有感。
# 兩支都抓，合併後去重，用來判斷「七天內這一帶有沒有搖過」。
EQ_DATASETS = ["E-A0015-001", "E-A0016-001"]
EQ_DAYS = 7          # 只看幾天內的地震
EQ_RADIUS_KM = 120   # 震央離營地多遠以內才納入
EQ_STATION_KM = 25   # 測站離營地多近才拿它的震度當作營地的震度
# 天氣特報：W-C0033-001 是各縣市目前的警特報總表（JSON），一次涵蓋豪大雨、陸上強風、
# 低溫、高溫。W-C0033-003 那幾支只有 CAP 格式，解析麻煩且內容是同一批，不用。
WARN_DATASET = "W-C0033-001"
# 氣象署不發布逐日雨量（毫米）預報，只有機率與天氣現象文字。要給「大概會下幾毫米」
# 只能用國際模式，這裡用 Open-Meteo（免金鑰）。全球模式對台灣山區地形雨會低估，
# 所以頁面上單獨標成「參考雨量」，不拿它決定風險等級。
QPF_URL = "https://api.open-meteo.com/v1/forecast"
QPF_BATCH = 80        # 一次帶幾個座標
# 氣象署只發一週，第八天之後只剩國際模式，所以抓 14 天，後面那幾天標成參考值
QPF_DAYS = 14
# 2026-11-14 達哥：國際模式被限流（429），改成「10 公里一格＋一天抓 4 次＋抓不到沿用上一次」
OM_EVERY_H = 5        # 上一次成功不到 5 小時就沿用（天氣每 3 小時更新 → 國際模式約一天抓 4 次）
OM_KEEP_H = 24        # 抓不到時沿用 24 小時內最後一次成功的資料
OM_RETRY_MIN = 60     # 被拒絕後 60 分鐘內不再去抓
OM_PER_MIN = 480      # 每分鐘最多送幾次（免費版上限 600，留一點餘裕）
# 2026-11-14 逐時雨量：逐時雨量留抓取時間前 3 小時到後 102 小時（抓不到沿用 24 小時時，頁面上還有未來 3 天可看）
HR_BEFORE, HR_AFTER = 3, 102

# 環境氣溫遞減率（°C / 100m）。營火部落資料庫既有說明用 0.6，這裡保持一致。
# 乾空氣約 1.0、飽和空氣約 0.5，台灣山區多濕，0.55~0.65 都算合理。
LAPSE = float(os.environ.get("LAPSE", "0.6"))

HERE = os.path.dirname(os.path.abspath(__file__))
ELEV_CACHE = os.path.join(HERE, "town_elev.json")

NEEDED_ELEMENTS = [
    "最高溫度",
    "最低溫度",
    "12小時降雨機率",
    "風速",
    "平均相對濕度",
    "天氣現象",
]


# ---------------------------------------------------------------- 連線

def _get(url, params=None, timeout=120, tries=3):
    """氣象署偶爾會連線逾時，重試三次再放棄。"""
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=timeout)
            if r.status_code == 429:
                # 2026-11-14：被限流時把對方給的原因記下來（每分鐘、每小時還是每天上限）
                raise RuntimeError("429 請求太多：%s" % r.text[:200].replace("\n", " "))
            r.raise_for_status()
            return r
        except Exception as e:                  # noqa: BLE001
            last = e
            print("第 %d 次連線失敗：%s" % (i + 1, str(e)[:200]))
            if str(e).startswith("429"):
                break                           # 限流時馬上重試只會更糟，交給上層沿用舊資料
            time.sleep(3 * (i + 1))
    raise last


# ---------------------------------------------------------------- 營地清單

def load_camps(url=DB_URL):
    """從資料庫頁面內嵌的 base64 腳本裡取出 DATA、GEO 與 PIN。

    座標以 GEO 為主；GEO 沒有的營地改用 PIN（Google 地點座標），
    兩者都沒有的才略過，並在紀錄裡列出名稱。
    """
    html = _get(url, None, 60).text
    m = re.search(r'var\s+S\s*=\s*"([A-Za-z0-9+/=]+)"', html)
    if not m:
        raise RuntimeError("找不到資料庫頁面的內嵌資料（var S）")
    code = base64.b64decode(m.group(1)).decode("utf-8")

    data = _js_literal(code, "DATA")
    geo = _js_literal(code, "GEO")
    try:
        pin = _js_literal(code, "PIN")
    except RuntimeError:
        pin = {}

    camps, from_pin, no_coord = [], 0, []
    closed = 0
    for r in data:
        # 2026-09-22 達哥決定：不管價格、停業與否全部都算天氣。停業的標 cl，頁面上標「停業」。
        if r.get("closed"):
            closed += 1
        g = geo.get(r["name"])
        if not g:
            g = pin.get(r["name"])
            if g and _in_taiwan(g):
                from_pin += 1
            else:
                no_coord.append(r["name"])
                continue
        camps.append({
            "id": r.get("fid"),
            "n": r["name"],
            "ct": r.get("county", ""),
            "d": r.get("dist", ""),
            "e": r.get("e"),
            "la": round(float(g[0]), 5),
            "lo": round(float(g[1]), 5),
            "cat": r.get("c", ""),
            "price": r.get("price", ""),
            "moto": 1 if r.get("moto") else 0,
            "hd": 1 if r.get("hd") else 0,
            "ov": 1 if r.get("over") else 0,
            "cl": 1 if r.get("closed") else 0,
            "pw": _power_flag(r.get("note", "")),
        })
    if len(camps) < 100:
        raise RuntimeError("營地筆數異常（%d），資料庫頁面格式可能改了" % len(camps))
    print("營地 %d 筆（其中超過千元 %d 筆、%d 筆座標取自 PIN）；其中停業 %d 筆；沒有座標而略過 %d 筆：%s"
          % (len(camps), sum(c["ov"] for c in camps), from_pin, closed, len(no_coord), "、".join(no_coord) or "無"))
    return camps


# 保護網（2026-09-22）：資料庫頁抓不到時，沿用上一次成功的營地清單繼續算天氣。
# 快取檔只放在 GitHub Actions 的快取裡（而且 workflow 會用密鑰加密），不會提交進公開的儲存庫。
# 用了快取就留下 .cache/FALLBACK，workflow 最後一步看到它會故意失敗，讓 GitHub 寄信通知。
CACHE_DIR = os.path.join(HERE, "..", ".cache")
CACHE_FILE = os.path.join(CACHE_DIR, "camps.json")
OM_CACHE = os.path.join(CACHE_DIR, "om.json")     # 2026-11-14：國際模式快取（加密存在 Actions 快取）


def partial(what, e):
    """2026-10-24 達哥：更新失敗要 30 分鐘後重跑直到成功。
    哪一項資料這次沒抓到就記進 .cache/PARTIAL，workflow 最後一步看到它會讓這次執行算失敗，
    weather-retry.yml 會在 30 分鐘後重跑。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(os.path.join(CACHE_DIR, "PARTIAL"), "a", encoding="utf-8") as f:
        f.write("%s：%s\n" % (what, str(e)[:200]))


def load_camps_safe():
    os.makedirs(CACHE_DIR, exist_ok=True)
    try:
        camps = load_camps()
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"time": datetime.now(TPE).isoformat(timespec="minutes"), "camps": camps},
                      f, ensure_ascii=False)
        open(os.path.join(CACHE_DIR, "FRESH"), "w").close()
        return camps, None
    except Exception as e:                      # noqa: BLE001
        print("::warning::資料庫頁抓取或解析失敗：%s" % str(e)[:300])
        if not os.path.exists(CACHE_FILE):
            raise
        with open(CACHE_FILE, encoding="utf-8") as f:
            cache = json.load(f)
        with open(os.path.join(CACHE_DIR, "FALLBACK"), "w", encoding="utf-8") as f:
            f.write("%s\n%s\n" % (cache.get("time", ""), str(e)[:300]))
        print("改用 %s 的營地快取（%d 筆）繼續產生天氣" % (cache.get("time"), len(cache["camps"])))
        return cache["camps"], "cache:" + cache.get("time", "")


def _in_taiwan(g):
    """座標是否落在台灣本島與離島的大致範圍內。"""
    try:
        la, lo = float(g[0]), float(g[1])
    except (TypeError, ValueError, IndexError):
        return False
    return 21.5 <= la <= 26.5 and 118.0 <= lo <= 122.5


def _js_literal(code, name):
    """把 `NAME = [...]` 或 `NAME = {...}` 這段 JS 物件字面值轉成 Python 物件。"""
    k = re.search(name + r"\s*=\s*[\[{]", code)
    if not k:
        raise RuntimeError("找不到 %s" % name)
    s0 = k.end() - 1
    opening = code[s0]
    closing = "]" if opening == "[" else "}"
    depth, end, in_str, quote = 0, -1, False, ""
    p = s0
    while p < len(code):
        c = code[p]
        if in_str:
            if c == "\\":
                p += 2
                continue
            if c == quote:
                in_str = False
        elif c in "\"'`":
            in_str, quote = True, c
        elif c == opening:
            depth += 1
        elif c == closing:
            depth -= 1
            if depth == 0:
                end = p
                break
        p += 1
    if end < 0:
        raise RuntimeError("%s 括號不完整" % name)
    raw = code[s0:end + 1]
    # 只替換 ASCII 的物件鍵名，中文字串內容不會被誤傷
    raw = re.sub(r'([{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', raw)
    raw = re.sub(r",\s*([}\]])", r"\1", raw)
    return json.loads(raw)


def _power_flag(note):
    if re.search(r"無電|不供電|沒有電", note):
        return -1
    if re.search(r"供電|有電|電源|插座|電力", note):
        return 1
    return 0


# ---------------------------------------------------------------- 氣象署

def fetch_cwa(key, dataset, elements=NEEDED_ELEMENTS):
    params = {"Authorization": key, "format": "JSON", "ElementName": list(elements)}
    js = _get(CWA_BASE + dataset, params, 180).json()
    if str(js.get("success")).lower() not in ("true", "1"):
        raise RuntimeError("氣象署回傳 success != true：%s" % str(js)[:200])
    return js


def fetch_rain(key):
    """抓全台雨量站的累積雨量。抓不到就回空的，不讓整批失敗。"""
    params = {
        "Authorization": key, "format": "JSON",
        "RainfallElement": ["Past1hr", "Past3hr", "Past24hr", "Past3days"],
        "GeoInfo": ["Coordinates", "StationAltitude", "CountyName", "TownName"],
    }
    try:
        js = _get(CWA_BASE + RAIN_DATASET, params, 120).json()
    except Exception as e:                      # noqa: BLE001
        print("雨量站抓取失敗，這次略過：%s" % e)
        partial("雨量站", e)
        return [], None

    rec = js.get("records", js)
    raw = rec.get("Station") or rec.get("station") or []
    out, newest = [], None
    for st in raw:
        geo = st.get("GeoInfo") or {}
        lat = lon = None
        for c in geo.get("Coordinates") or []:
            if "WGS84" in str(c.get("CoordinateName", "")):
                lat = _f(c.get("StationLatitude"))
                lon = _f(c.get("StationLongitude"))
        if lat is None or lon is None:
            continue
        el = st.get("RainfallElement") or {}

        def mm(name):
            v = (el.get(name) or {}).get("Precipitation")
            f = _num(v)
            return None if f is None or f < 0 else round(f, 1)

        t = st.get("ObsTime", {}).get("DateTime") if isinstance(st.get("ObsTime"), dict) else None
        if t and (newest is None or t > newest):
            newest = t
        out.append({
            "name": st.get("StationName") or st.get("stationName"),
            "lat": lat, "lon": lon,
            "alt": _num((geo.get("StationAltitude") or {}).get("StationAltitude")
                        if isinstance(geo.get("StationAltitude"), dict)
                        else geo.get("StationAltitude")),
            "r1": mm("Past1hr"), "r3": mm("Past3hr"),
            "r24": mm("Past24hr"), "r72": mm("Past3days"),
        })
    print("雨量站 %d 站，觀測時間 %s" % (len(out), newest))
    return out, newest


# 2026-10-21 達哥：山區陣風偏高，改取多個國際模式最大陣風的中間值（JMA、KMA 沒有陣風，不列）
GUST_MODELS = ["ecmwf_ifs", "icon_seamless", "gfs_seamless", "ukmo_seamless",
               "meteofrance_seamless", "cma_grapes_global"]
GUST_BATCH = 40


def _ens_vals(d, prefix, j):
    vals = []
    for m in GUST_MODELS:
        col = d.get(prefix + m) or []
        v = col[j] if j < len(col) else None
        if v is not None:
            vals.append(float(v))
    return vals


def _median(vals):
    vals = sorted(vals)
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


def _cell(c):
    """營地所在的 0.1 度格子（約 10 公里）。同一格的營地共用一份國際模式資料。"""
    return "%.1f,%.1f" % (round(c["la"], 1), round(c["lo"], 1))


def _om_cells(camps):
    cells = {}
    for c in camps:
        cells.setdefault(_cell(c), []).append(c)
    return cells


def _om_pace(weight):
    """2026-11-14：免費版每分鐘上限 600 次（一個座標算一次、多個模式各算一次），照份量慢慢送。"""
    time.sleep(max(0.6, weight * 60.0 / OM_PER_MIN))


def fetch_gust_ens(cells):
    """多模式最大陣風（m/s）的中位數，每個 0.1 度格子抓一次（格子中心）。
    抓不到就丟出錯誤，由 get_om() 決定要不要沿用上一次的資料。"""
    keys = sorted(cells)
    got = {}
    for i in range(0, len(keys), GUST_BATCH):
        chunk = keys[i:i + GUST_BATCH]
        params = {
            "latitude": ",".join(k.split(",")[0] for k in chunk),
            "longitude": ",".join(k.split(",")[1] for k in chunk),
            "daily": "wind_gusts_10m_max,wind_speed_10m_max",   # 2026-10-21：平均風也取中間值
            "models": ",".join(GUST_MODELS),
            "wind_speed_unit": "ms",
            "timezone": "Asia/Taipei",
            "forecast_days": QPF_DAYS,
        }
        js = _get(QPF_URL, params, 120).json()
        rows = js if isinstance(js, list) else [js]
        if len(rows) != len(chunk):
            print("多模式陣風筆數對不上（%d vs %d），這批略過" % (len(rows), len(chunk)))
            continue
        for k, r in zip(chunk, rows):
            d = r.get("daily") or {}
            rec = {}
            for j, day in enumerate(d.get("time") or []):
                vals = _ens_vals(d, "wind_gusts_10m_max_", j)
                if vals:
                    rec[day] = {"gu": round(_median(vals), 1), "gn": len(vals)}
                    # 2026-10-21 達哥：一般風力也要標，平均風同樣取 6 個模式的中間值（m/s）
                    wv = _ens_vals(d, "wind_speed_10m_max_", j)
                    if wv:
                        rec[day]["wm"] = round(_median(wv), 1)
            got[k] = rec
        if i + GUST_BATCH < len(keys):
            _om_pace(len(chunk) * len(GUST_MODELS))
    print("多模式陣風：%d/%d 個格子" % (sum(1 for v in got.values() if v), len(keys)))
    return got


def fetch_qpf(cells):
    """逐日預估雨量（毫米）等國際模式資料，每個 0.1 度格子抓一次。
    抓的位置用格子裡營地的平均座標（比格子中心更貼近營地，海邊的格子也不會落在海上）。
    回傳 {格子: {"e": 模式格點高度, "d": {日期: {...}}}}；抓不到就丟出錯誤。"""
    keys = sorted(cells)
    out = {}
    for i in range(0, len(keys), QPF_BATCH):
        chunk = keys[i:i + QPF_BATCH]
        pts = [(sum(c["la"] for c in cells[k]) / len(cells[k]),
                sum(c["lo"] for c in cells[k]) / len(cells[k])) for k in chunk]
        params = {
            "latitude": ",".join("%.4f" % p[0] for p in pts),
            "longitude": ",".join("%.4f" % p[1] for p in pts),
            "daily": ("precipitation_sum,precipitation_probability_max,"
                      "temperature_2m_max,temperature_2m_min,wind_speed_10m_max,"
                      "wind_gusts_10m_max"),   # 2026-10-21：達哥要風力以陣風為主
            # 2026-11-14 逐時雨量：同一個請求多要逐時雨量與降雨機率（6＋2＝8 個項目、14 天，Open-Meteo 還是算 1 次）
            "hourly": "precipitation,precipitation_probability,cloud_cover",   # 2026-12-11 五次自我進化 第 4 輪：多抓雲量（9 個項目，還是 1 次）
            "timezone": "Asia/Taipei",
            "forecast_days": QPF_DAYS,
        }
        js = _get(QPF_URL, params, 90).json()
        rows = js if isinstance(js, list) else [js]
        if len(rows) != len(chunk):
            print("預估雨量筆數對不上（%d vs %d），這批略過" % (len(rows), len(chunk)))
            continue
        for k, r in zip(chunk, rows):
            d = r.get("daily") or {}
            days = d.get("time") or []
            if not days:
                continue

            def col(name):
                v = d.get(name) or []
                return v + [None] * (len(days) - len(v))

            mm, pop = col("precipitation_sum"), col("precipitation_probability_max")
            tmx, tmn = col("temperature_2m_max"), col("temperature_2m_min")
            ws = col("wind_speed_10m_max")
            gu = col("wind_gusts_10m_max")
            rec = {}
            for j, day in enumerate(days):
                rec[day] = {
                    "mm": _r(mm[j], 1),
                    "pop": _i(pop[j]),
                    "hi": _r(tmx[j], 1),
                    "lo": _r(tmn[j], 1),
                    # Open-Meteo 的風速預設是 km/h，換成 m/s 才跟氣象署一致
                    "ws": None if ws[j] is None else round(float(ws[j]) / 3.6, 1),
                    # 最大陣風，一樣從 km/h 換成 m/s
                    "gu": None if gu[j] is None else round(float(gu[j]) / 3.6, 1),
                }
            out[k] = {"e": _i(r.get("elevation")), "d": rec}
            hr = _hourly(r.get("hourly") or {})   # 2026-11-14 逐時雨量
            if hr:
                out[k]["h"] = hr
        if i + QPF_BATCH < len(keys):
            _om_pace(len(chunk))
    print("預估雨量：%d/%d 個格子（%d 個營地）" % (len(out), len(keys),
                                          sum(len(cells[k]) for k in out)))
    return out


def _hourly(h):
    """2026-11-14 逐時雨量：Open-Meteo 的逐時資料 → {t0: 第一個小時（台灣時間）, p: [雨量×10 的整數], q: [降雨機率]}。
    每一格是「前一小時」的累積，t0+1 小時那格是 t0 到 t0+1 小時下的雨。只留抓取時間前後 HR_BEFORE～HR_AFTER 小時。"""
    ts = h.get("time") or []
    if not ts:
        return None
    now = datetime.now(TPE).replace(minute=0, second=0, microsecond=0)
    lo, hi = now - timedelta(hours=HR_BEFORE), now + timedelta(hours=HR_AFTER)
    pr, pq = h.get("precipitation") or [], h.get("precipitation_probability") or []
    pc = h.get("cloud_cover") or []   # 2026-12-11 五次自我進化 第 4 輪
    t0, p, q, cc = None, [], [], []
    for j, t in enumerate(ts):
        try:
            dt = datetime.fromisoformat(t).replace(tzinfo=TPE)
        except Exception:                       # noqa: BLE001
            continue
        if dt < lo or dt > hi:
            continue
        if t0 is None:
            t0 = dt
        v = pr[j] if j < len(pr) else None
        w = pq[j] if j < len(pq) else None
        p.append(None if v is None else int(round(float(v) * 10)))
        q.append(_i(w))
        u = pc[j] if j < len(pc) else None
        cc.append(None if u is None else int(round(float(u) / 10)))
    if t0 is None or not any(v is not None for v in p):
        return None
    out = {"t0": t0.isoformat(timespec="minutes"), "p": p, "q": q}
    if any(v is not None for v in cc):
        out["c"] = cc   # 雲量 ÷10（0–10）
    return out


def compose_rainhr(camps, info, generated):
    """2026-11-14 逐時雨量：天氣頁營地天氣「逐 3 小時預報」那排下面的逐時雨量。
    格式：{generated, qpfTime, src, k: [格子], c: [{t0, p, q}], m: {營地編號: 第幾個格子}}；沒有營地編號的用名稱。"""
    hc = info.get("hr") or {}
    keys = sorted(k for k, v in hc.items() if v)
    if not keys:
        return None
    idx = {k: i for i, k in enumerate(keys)}
    m = {}
    for c in camps:
        i = idx.get(_cell(c))
        if i is not None:
            m[str(c.get("id") if c.get("id") is not None else c["n"])] = i
    return {"generated": generated, "qpfTime": info.get("qpfTime"),
            "src": "Open-Meteo（ECMWF 等全球模式）逐時雨量，非中央氣象署預報",
            "k": keys, "c": [hc[k] for k in keys], "m": m}


def _gust_floor(days):
    """2026-11-27 陣風不小於平均風：陣風補到至少等於當天最大的平均風，補過的那天標 gl=1；回傳補了幾天。"""
    n = 0
    for d in days:
        g = d.get("gu")
        if g is None:
            continue
        m = max([v for v in (d.get("wsd"), d.get("wsn"), d.get("wm")) if v is not None] or [None], key=lambda x: -1 if x is None else x)
        if m is not None and g < m:
            d["gu"], d["gl"] = round(float(m), 1), 1
            n += 1
    return n


def _om_load():
    try:
        with open(OM_CACHE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:                           # noqa: BLE001
        return {}


def _om_save(cache):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(OM_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))


def _om_age_h(ts, now):
    if not ts:
        return None
    try:
        return (now - datetime.fromisoformat(ts)).total_seconds() / 3600.0
    except Exception:                           # noqa: BLE001
        return None


def get_om(camps, now=None):
    """2026-11-14 達哥：國際模式（Open-Meteo）改成「10 公里一格＋一天抓 4 次＋抓不到沿用上一次」。
      - 同一個 0.1 度格子的營地共用一份資料（2,042 個營地 → 約 283 格）
      - 上一次成功不到 OM_EVERY_H 小時就直接沿用（天氣每 3 小時更新一次 → 國際模式約一天抓 4 次）
      - 被拒絕後 OM_RETRY_MIN 分鐘內不再去抓，避免失敗重跑一直打過去
      - 抓不到時沿用 OM_KEEP_H 小時內最後一次成功的資料；連這個都沒有才算這次失敗（PARTIAL）
    快取 .cache/om.json 跟營地快取一樣只放在 Actions 快取裡（加密），不進公開的儲存庫。
    回傳 (每個營地的 qpf, 說明)。"""
    now = now or datetime.now(TPE)
    cells = _om_cells(camps)
    cache = _om_load()
    stamp = now.isoformat(timespec="minutes")

    def need(kind):
        age = _om_age_h(cache.get(kind + "t"), now)
        return age is None or age >= OM_EVERY_H

    want_q, want_e = need("q"), need("e")
    if not want_q and cache.get("q") and not any((v or {}).get("h") for v in cache["q"].values()):   # 2026-11-14 逐時雨量
        print("國際模式：上一次的預估雨量沒有逐時資料，這次提早重抓一次")
        want_q = True
    fail_age = _om_age_h(cache.get("ft"), now)
    if (want_q or want_e) and fail_age is not None and fail_age * 60 < OM_RETRY_MIN:
        print("國際模式 %d 分鐘前才被拒絕過（%s），這次先不抓，沿用上一次的資料"
              % (int(fail_age * 60), cache.get("fr", "")))
        want_q = want_e = False
    if not (want_q or want_e):
        print("國際模式：預估雨量是 %s 抓的、多模式陣風是 %s 抓的，這次沿用"
              % (cache.get("qt"), cache.get("et")))

    if want_q:
        try:
            q = fetch_qpf(cells)
            if len(q) < len(cells) * 0.9:
                raise RuntimeError("只抓到 %d/%d 個格子" % (len(q), len(cells)))
            cache["q"], cache["qt"] = q, stamp
            cache.pop("ft", None)
            cache.pop("fr", None)
        except Exception as e:                  # noqa: BLE001
            print("預估雨量抓取失敗：%s" % str(e)[:300])
            cache["ft"], cache["fr"] = stamp, str(e)[:200]
            want_e = False                      # 已經被拒絕了，陣風這次也先不抓
    if want_e:
        try:
            g = fetch_gust_ens(cells)
            if sum(1 for v in g.values() if v) < len(cells) * 0.9:
                raise RuntimeError("只抓到 %d/%d 個格子" % (sum(1 for v in g.values() if v), len(cells)))
            cache["e"], cache["et"] = g, stamp
        except Exception as e:                  # noqa: BLE001
            print("多模式陣風抓取失敗：%s" % str(e)[:300])
            cache["ft"], cache["fr"] = stamp, str(e)[:200]
    _om_save(cache)

    info = {"qpfTime": None, "gustTime": None, "hr": {}}
    qc, ec = {}, {}
    qa, ea = _om_age_h(cache.get("qt"), now), _om_age_h(cache.get("et"), now)
    if qa is not None and qa <= OM_KEEP_H:
        qc, info["qpfTime"] = cache.get("q") or {}, cache.get("qt")
        info["hr"] = {k: v.get("h") for k, v in qc.items() if v.get("h")}   # 2026-11-14 逐時雨量
    else:
        partial("預估雨量（國際模式）", "%d 小時內都沒有成功抓到：%s"
                % (OM_KEEP_H, cache.get("fr", "")))
    if ea is not None and ea <= OM_KEEP_H:
        ec, info["gustTime"] = cache.get("e") or {}, cache.get("et")
    else:
        partial("多模式陣風", "%d 小時內都沒有成功抓到：%s" % (OM_KEEP_H, cache.get("fr", "")))

    qpf = {}
    for k, cs in cells.items():
        rec = qc.get(k)
        if not rec:
            continue
        ens = ec.get(k) or {}
        d = {}
        for dt, v in (rec.get("d") or {}).items():
            v = dict(v)
            g = ens.get(dt)
            if g:
                v["gu"], v["gn"] = g["gu"], g["gn"]
                if g.get("wm") is not None:
                    v["wm"] = g["wm"]
            d[dt] = v
        for c in cs:
            qpf[c["n"]] = {"e": rec.get("e"), "d": d}
    print("國際模式：%d 個格子、%d 個營地有預估雨量（%s）；多模式陣風 %s"
          % (len(qc), len(qpf), info["qpfTime"], info["gustTime"]))
    return qpf, info


def _norm_county(s):
    """臺→台、去掉縣市後綴，讓營地資料庫的「苗栗」對得上氣象署的「苗栗縣」。"""
    if not s:
        return ""
    s = str(s).strip().replace("臺", "台")
    if s.endswith("縣") or s.endswith("市"):
        s = s[:-1]
    return s


def _norm_town(s):
    if not s:
        return ""
    s = str(s).strip().replace("臺", "台")
    for suf in ("鄉", "鎮", "市", "區"):
        if s.endswith(suf):
            return s[:-1]
    return s


def fetch_warnings(key):
    """各縣市目前生效中的警特報。抓不到就回空的，不讓整批失敗。"""
    try:
        js = _get(CWA_BASE + WARN_DATASET, {"Authorization": key, "format": "JSON"}, 120).json()
    except Exception as e:                      # noqa: BLE001
        print("天氣特報抓取失敗，這次略過：%s" % e)
        partial("天氣特報", e)
        return {}
    rec = js.get("records", js)
    locs = rec.get("location") or rec.get("Location") or []
    out = {}
    for L in locs:
        # 2026-10-09：保留「縣／市」，嘉義縣與嘉義市、新竹縣與新竹市才不會互相蓋掉
        county = str(L.get("locationName") or L.get("LocationName") or "").strip().replace("臺", "台")
        hz = L.get("hazardConditions") or L.get("HazardConditions") or {}
        hazards = hz.get("hazards") or hz.get("Hazards") or []
        if isinstance(hazards, dict):
            hazards = hazards.get("hazard") or hazards.get("Hazard") or []
        items = []
        for h in hazards or []:
            info = h.get("info") or h.get("Info") or {}
            ph = info.get("phenomena") or info.get("Phenomena")
            if not ph:
                continue
            vt = h.get("validTime") or h.get("ValidTime") or {}
            aa = info.get("affectedAreas") or info.get("AffectedAreas") or {}
            areas = []
            for a in (aa.get("location") or aa.get("Location") or []):
                n = a.get("locationName") or a.get("LocationName")
                if n:
                    areas.append(_norm_town(n))
            items.append({
                "p": ph,
                "s": info.get("significance") or info.get("Significance"),
                "st": vt.get("startTime") or vt.get("StartTime"),
                "et": vt.get("endTime") or vt.get("EndTime"),
                "areas": areas,
            })
        if items:
            out[county] = items
    if out:
        print("天氣特報：%s" % json.dumps(
            {k: [i["p"] for i in v] for k, v in out.items()}, ensure_ascii=False))
    else:
        print("天氣特報：目前沒有生效中的特報（%d 個縣市回傳）" % len(locs))
        if locs:
            print("第一筆結構供核對：%s"
                  % json.dumps(locs[0], ensure_ascii=False)[:900])
    return out


# 只有這幾種對露營有意義，其他（濃霧等）不進風險模型
# 2026-10-20：加入颱風（陸上颱風警報），原本被濾掉，颱風來時頁面完全看不到警報
WARN_KEEP = ("雨", "強風", "低溫", "高溫", "颱風")


# 新竹、嘉義的縣與市要靠鄉鎮分（資料庫的縣市欄只寫「新竹」「嘉義」）
CITY_DIST = {"新竹": {"東區", "北區", "香山區", "東", "北", "香山"},
             "嘉義": {"東區", "西區", "東", "西"}}


def _warn_keys(c):
    ct = _norm_county(c.get("ct"))
    d = str(c.get("d") or "").strip().replace("臺", "台")
    if ct in CITY_DIST:
        return [ct + ("市" if d in CITY_DIST[ct] else "縣")]
    return [ct + "市", ct + "縣", ct]


def camp_warnings(c, warns):
    items = None
    for k in _warn_keys(c):
        if k in warns:
            items = warns[k]
            break
    if not items:
        return None
    town = _norm_town(c.get("d"))
    out = []
    for it in items:
        if not any(k in it["p"] for k in WARN_KEEP):
            continue
        if it["areas"] and town and town not in it["areas"]:
            continue
        out.append({"p": it["p"], "s": it["s"], "et": it["et"]})
    return out or None


INTENSITY_MAP = {
    "0級": 0, "1級": 1, "2級": 2, "3級": 3, "4級": 4,
    "5弱": 5.0, "5強": 5.5, "6弱": 6.0, "6強": 6.5, "7級": 7.0,
    # 舊制寫法，保險起見一併吃進來
    "5級": 5.0, "6級": 6.0,
}


def _intensity(s):
    if not s:
        return None
    s = str(s).strip()
    if s in INTENSITY_MAP:
        return INTENSITY_MAP[s]
    m = re.match(r"^(\d)", s)
    if not m:
        return None
    base = float(m.group(1))
    if "弱" in s:
        return base
    if "強" in s:
        return base + 0.5
    return base


def _eq_time(s):
    """氣象署回傳的是台灣時間字串，格式偶爾帶 T，兩種都吃。"""
    if not s:
        return None
    s = str(s).strip().replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=TPE)
        except ValueError:
            continue
    return None


def fetch_quakes(key, now=None):
    """抓最近幾天的有感地震。抓不到就回空的，不讓整批失敗。"""
    now = now or datetime.now(TPE)
    since = now - timedelta(days=EQ_DAYS)
    out, seen = [], set()
    for ds in EQ_DATASETS:
        params = {
            "Authorization": key, "format": "JSON", "limit": 100,
            "timeFrom": since.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        try:
            js = _get(CWA_BASE + ds, params, 120).json()
        except Exception as e:                  # noqa: BLE001
            print("地震 %s 抓取失敗，略過：%s" % (ds, e))
            partial("地震 " + ds, e)
            continue
        rec = js.get("records", js)
        raw = rec.get("Earthquake") or rec.get("earthquake") or []
        for q in raw:
            info = q.get("EarthquakeInfo") or q.get("earthquakeInfo") or {}
            t = _eq_time(info.get("OriginTime"))
            if t is None or t < since or t > now + timedelta(hours=1):
                continue
            epi = info.get("Epicenter") or {}
            lat = _f(epi.get("EpicenterLatitude"))
            lon = _f(epi.get("EpicenterLongitude"))
            mag = _num((info.get("EarthquakeMagnitude") or {}).get("MagnitudeValue"))
            if lat is None or lon is None:
                continue
            no = q.get("EarthquakeNo") or (info.get("OriginTime"), lat, lon)
            if no in seen:
                continue
            seen.add(no)
            stations = []
            areas = ((q.get("Intensity") or {}).get("ShakingArea")) or []
            for a in areas:
                for st in a.get("EqStation") or []:
                    slat = _f(st.get("StationLatitude"))
                    slon = _f(st.get("StationLongitude"))
                    iv = _intensity(st.get("SeismicIntensity"))
                    if slat is None or slon is None or iv is None:
                        continue
                    stations.append((slat, slon, iv))
            out.append({
                "t": t, "lat": lat, "lon": lon,
                "mag": None if mag is None else round(mag, 1),
                "dep": _num(info.get("FocalDepth")),
                "loc": epi.get("Location"),
                "stations": stations,
            })
        time.sleep(0.4)
    out.sort(key=lambda q: q["t"], reverse=True)
    print("七天內有感地震 %d 筆%s" %
          (len(out), ("，最大規模 %.1f" % max(q["mag"] or 0 for q in out)) if out else ""))
    return out


def camp_quake(c, quakes, now):
    """挑出對這個營地最有意義的一筆：先看營地實際震度，沒有測站就看規模與距離。"""
    best = None
    for q in quakes:
        km = haversine(c["la"], c["lo"], q["lat"], q["lon"])
        if km > EQ_RADIUS_KM:
            continue
        local = None
        for slat, slon, iv in q["stations"]:
            if haversine(c["la"], c["lo"], slat, slon) <= EQ_STATION_KM:
                local = iv if local is None else max(local, iv)
        # 排序鍵：先比營地震度，再比規模，最後比距離近的
        rank = (local if local is not None else -1, q["mag"] or 0, -km)
        if best is None or rank > best[0]:
            best = (rank, q, km, local)
    if best is None:
        return None
    _, q, km, local = best
    hours = (now - q["t"]).total_seconds() / 3600.0
    return {
        "mag": q["mag"],
        "km": round(km, 1),
        "dep": None if q["dep"] is None else round(q["dep"], 1),
        "int": local,
        "hr": int(round(hours)),
        "t": q["t"].strftime("%Y-%m-%d %H:%M"),
        "loc": q["loc"],
    }


def all_locations(key):
    """把 22 個縣市的鄉鎮預報全部抓下來合併。"""
    out = []
    for ds in DATASETS:
        out.extend(locations_of(fetch_cwa(key, ds)))
        time.sleep(0.4)
    if len(out) < 300:
        raise RuntimeError("鄉鎮數只有 %d，預期 300 以上" % len(out))
    return out


def locations_of(js):
    """回傳 [{name, lat, lon, elements:{名稱:[Time...]}}]，容忍大小寫與層級差異。"""
    rec = js.get("records", js)
    locs_wrap = rec.get("Locations") or rec.get("locations") or []
    if isinstance(locs_wrap, dict):
        locs_wrap = [locs_wrap]
    out = []
    for wrap in locs_wrap:
        ct = _norm_county(wrap.get("LocationsName") or wrap.get("locationsName") or "")
        for loc in wrap.get("Location") or wrap.get("location") or []:
            name = loc.get("LocationName") or loc.get("locationName")
            lat = _f(loc.get("Latitude") or loc.get("lat"))
            lon = _f(loc.get("Longitude") or loc.get("lon"))
            els = {}
            for el in loc.get("WeatherElement") or loc.get("weatherElement") or []:
                en = el.get("ElementName") or el.get("elementName")
                els[en] = el.get("Time") or el.get("time") or []
            out.append({"name": name, "lat": lat, "lon": lon, "ct": ct, "el": els})
    if not out:
        raise RuntimeError("解析不到 Location，請用 --inspect 看實際結構")
    return out


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _value(t, prefer):
    """從一個 Time 區段取出要素值；prefer 是優先的鍵名清單。"""
    evs = t.get("ElementValue") or t.get("elementValue") or []
    if isinstance(evs, dict):
        evs = [evs]
    for ev in evs:
        for k in prefer:
            if k in ev:
                return ev[k]
    for ev in evs:
        for v in ev.values():
            return v
    return None


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    # 氣象署缺值常見以 -99 表示
    return None if f <= -90 else f


def _num_gte(v):
    """風速偶爾寫成「≥ 11」「>= 11」（2026-10-09）：回傳 (數字, 是不是下限)。之前直接 float() 失敗變成空值。"""
    if v is None:
        return None, False
    m = re.match(r"^\s*(?:≥|≧|>=|＞＝|>)\s*(-?\d+(?:\.\d+)?)", str(v))
    if m:
        return float(m.group(1)), True
    m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*(?:以上|\+)\s*$", str(v))
    if m:
        return float(m.group(1)), True
    return _num(v), False


def _start(t):
    s = t.get("StartTime") or t.get("startTime") or t.get("DataTime")
    return datetime.fromisoformat(s) if s else None


# ---------------------------------------------------------------- 預報點海拔

def town_elevations(locs, refresh=False):
    # 2026-10-09：快取原本只用鄉鎮名當鍵，台北與基隆的中正區、四個東區…共用同一個海拔。
    # 同名的改用「縣市|鄉鎮」當鍵（l["ek"]），其他維持原樣，快取不用整份重抓。
    cnt = {}
    for l in locs:
        cnt[l["name"]] = cnt.get(l["name"], 0) + 1
    for l in locs:
        l["ek"] = (l.get("ct", "") + "|" + l["name"]) if cnt[l["name"]] > 1 else l["name"]
    cache = {}
    if os.path.exists(ELEV_CACHE) and not refresh:
        cache = json.load(open(ELEV_CACHE, encoding="utf-8"))
    missing = [l for l in locs if l["ek"] not in cache and l["lat"] and l["lon"]]
    try:
        _dem_fill(cache, missing)
    except Exception as e:                      # noqa: BLE001
        # DEM 抓不到時，同名鄉鎮先沿用舊的共用值（不寫進快取），下次再補，不讓整批失敗
        print("預報點海拔（DEM）抓取失敗，先沿用舊值：%s" % str(e)[:200])
    json.dump(cache, open(ELEV_CACHE, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    out = dict(cache)
    for l in locs:
        if l["ek"] not in out and l["name"] in cache:
            out[l["ek"]] = cache[l["name"]]
    return out


def _dem_fill(cache, missing):
    for i in range(0, len(missing), 90):
        batch = missing[i:i + 90]
        q = "|".join("%.5f,%.5f" % (l["lat"], l["lon"]) for l in batch)
        r = requests.post(DEM_URL, data={"locations": q}, timeout=120)
        r.raise_for_status()
        res = r.json().get("results", [])
        for l, item in zip(batch, res):
            e = item.get("elevation")
            cache[l["ek"]] = round(e) if e is not None else 0
        time.sleep(1.2)


# ---------------------------------------------------------------- 換算

def wind_chill(t, ws_ms):
    """加拿大／美國風寒公式；僅在 10°C 以下、風速 1.3 m/s 以上適用。"""
    if t is None or ws_ms is None or t > 10 or ws_ms < 1.3:
        return t
    v = (ws_ms * 3.6) ** 0.16
    return 13.12 + 0.6215 * t - 11.37 * v + 0.3965 * t * v


def adjust(t, dh):
    if t is None or dh is None:
        return None
    return t - dh / 100.0 * LAPSE


def haversine(a, b, c, d):
    R = 6371.0
    p1, p2 = math.radians(a), math.radians(c)
    dp, dl = math.radians(c - a), math.radians(d - b)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def build_days(loc):
    """把 12 小時區段整理成以日期為單位的白天／夜間。"""
    days = {}

    def slot(t):
        st = _start(t)
        if not st:
            return None, None
        # 2026-10-20：中午以後發布的第一段是 12:00–18:00（白天的後半），原本 5–12 點才算白天，
        # 這段被當成晚上、又被 18:00 那段蓋掉，今天白天的降雨機率與天氣描述整個不見。
        # 改成 05–18 點開始的都算白天；00–05 點開始的是前一晚的尾巴，不算進任何一天。
        h = st.hour
        if 5 <= h < 18:
            return st.date().isoformat(), "day"
        if h >= 18:
            return st.date().isoformat(), "night"
        return None, None

    def put(el_name, prefer, field, numeric=True, gte=False):
        for t in loc["el"].get(el_name, []):
            key, part = slot(t)
            if not key:
                continue
            v = _value(t, prefer)
            if gte:
                v, g = _num_gte(v)
                days.setdefault(key, {})[part + "_" + field + "g"] = 1 if (g and v is not None) else None
            else:
                v = _num(v) if numeric else v
            days.setdefault(key, {})[part + "_" + field] = v

    put("最高溫度", ["溫度", "MaxTemperature"], "hi")
    put("最低溫度", ["溫度", "MinTemperature"], "lo")
    put("12小時降雨機率", ["降雨機率", "ProbabilityOfPrecipitation"], "pop")
    put("風速", ["風速", "WindSpeed"], "ws", gte=True)
    put("平均相對濕度", ["相對濕度", "RelativeHumidity"], "rh")
    put("天氣現象", ["天氣現象", "Weather"], "wx", numeric=False)

    out = []
    for date in sorted(days):
        d = days[date]
        out.append({
            "date": date,
            "hi": d.get("day_hi", d.get("night_hi")),
            "lo": d.get("night_lo", d.get("day_lo")),
            "popd": d.get("day_pop"),
            "popn": d.get("night_pop"),
            "wsd": d.get("day_ws"),
            "wsn": d.get("night_ws"),
            "wsdg": d.get("day_wsg"),
            "wsng": d.get("night_wsg"),
            "rh": d.get("night_rh", d.get("day_rh")),
            "wxd": d.get("day_wx"),
            "wxn": d.get("night_wx"),
        })
    return out


def compose(camps, locs, elev, generated, rain=None, rain_time=None, quakes=None, warns=None,
            qpf=None):
    pts = [l for l in locs if l["lat"] and l["lon"]]
    rain = rain or []
    quakes = quakes or []
    warns = warns or {}
    qpf = qpf or {}
    now = datetime.now(TPE)
    out_camps = []
    for c in camps:
        near = min(pts, key=lambda l: haversine(c["la"], c["lo"], l["lat"], l["lon"]))
        base = elev.get(near.get("ek", near["name"]), 0)
        dh = (c["e"] or 0) - base
        q = qpf.get(c["n"]) or {}
        qdays = q.get("d") or {}
        days = []
        for d in build_days(near):
            lo = d["lo"]
            hi = d["hi"]
            clo = adjust(lo, dh)
            chi = adjust(hi, dh)
            wsn = d["wsn"] if d["wsn"] is not None else d["wsd"]
            wsng = d["wsng"] if d["wsn"] is not None else d["wsdg"]
            feel = wind_chill(clo, wsn)
            days.append({
                "dt": d["date"],
                "hi": _r(hi), "lo": _r(lo),
                "chi": _r(chi), "clo": _r(clo), "feel": _r(feel),
                "popd": _i(d["popd"]), "popn": _i(d["popn"]),
                "wsd": _r(d["wsd"], 1), "wsn": _r(wsn, 1),
                "rh": _i(d["rh"]),
                "wxd": d["wxd"], "wxn": d["wxn"],
                "mm": (qdays.get(d["date"]) or {}).get("mm"),
                # 2026-10-21：氣象署沒有陣風，每天的最大陣風用國際模式的
                "gu": (qdays.get(d["date"]) or {}).get("gu"),
                "gn": (qdays.get(d["date"]) or {}).get("gn"),   # 幾個模式取中間值
                # 2026-10-21：國際模式平均風（多模式中間值，m/s），跟氣象署平均風並列
                "wm": (qdays.get(d["date"]) or {}).get("wm"),
            })
            if d["wsdg"]:
                days[-1]["wsdg"] = 1
            if wsng:
                days[-1]["wsng"] = 1
        # 只輸出頁面真的會用到的欄位。座標、價格、分類、機車友善這些留在資料庫頁，
        # 不要在公開的 weather.json 裡再複製一份，避免整包被輕鬆抓走。
        out_camps.append({
            "n": c["n"], "ct": c["ct"], "d": c["d"], "e": c["e"], "pw": c["pw"],
            "id": c.get("id"),
            "tw": near["name"], "te": base, "dh": dh,
            "km": round(haversine(c["la"], c["lo"], near["lat"], near["lon"]), 1),
            "days": days,
        })
        if c.get("cl"):
            out_camps[-1]["cl"] = 1
        if near.get("ct") and near["ct"] != _norm_county(c.get("ct")):
            out_camps[-1]["tc"] = near["ct"]
        if q.get("e") is not None:
            out_camps[-1]["qe"] = q["e"]
        # 氣象署預報之後的日子，用國際模式補上去，標記 src=om，頁面上會標成參考值。
        # 模式格點有自己的高度，所以遞減率是從格點高度修到營地高度，不是用鄉鎮預報點。
        if qdays:
            have = set(d["dt"] for d in days)
            first = min(have) if have else None   # 2026-12-11 五次自我進化 第 2 輪：比氣象署第一天還早的模式日子（快取裡的昨天）不補
            dh2 = (c["e"] or 0) - (q.get("e") if q.get("e") is not None else (c["e"] or 0))
            for dt in sorted(qdays):
                if dt in have or (first and dt < first):
                    continue
                v = qdays[dt]
                hi, lo = v.get("hi"), v.get("lo")
                chi = adjust(hi, dh2) if hi is not None else None
                clo = adjust(lo, dh2) if lo is not None else None
                ws = v.get("ws")
                days.append({
                    "dt": dt, "src": "om",
                    "hi": None, "lo": None,
                    "chi": _r(chi), "clo": _r(clo),
                    "feel": _r(wind_chill(clo, ws)) if clo is not None else None,
                    "popd": v.get("pop"), "popn": None,
                    "wsd": ws, "wsn": ws,
                    "rh": None, "wxd": None, "wxn": None,
                    "mm": v.get("mm"),
                    "gu": v.get("gu"),
                    "gn": v.get("gn"),
                    "wm": v.get("wm"),
                })
            days.sort(key=lambda d: d["dt"])   # 2026-12-11 五次自我進化 第 2 輪
        if rain:
            st = min(rain, key=lambda s: haversine(c["la"], c["lo"], s["lat"], s["lon"]))
            out_camps[-1]["rain"] = {
                "st": st["name"],
                "km": round(haversine(c["la"], c["lo"], st["lat"], st["lon"]), 1),
                "alt": None if st["alt"] is None else int(st["alt"]),
                "r1": st["r1"], "r3": st["r3"], "r24": st["r24"], "r72": st["r72"],
            }
        if quakes:
            eq = camp_quake(c, quakes, now)
            if eq:
                out_camps[-1]["eq"] = eq
        if warns:
            w = camp_warnings(c, warns)
            if w:
                out_camps[-1]["warn"] = w
    gfix = sum(_gust_floor(c["days"]) for c in out_camps)   # 2026-11-27 陣風不小於平均風
    if gfix:
        print("陣風比平均風小、補到跟平均風一樣：%d 個營地天" % gfix)
    check(out_camps)
    return {
        "generated": generated,
        "source": "中央氣象署開放資料 鄉鎮天氣預報（各縣市未來1週，F-D0047 系列）",
        "lapse": LAPSE,
        "rainObsTime": rain_time,
        "eqDays": EQ_DAYS,
        "eqCount": len(quakes),
        "warnCount": sum(1 for c in out_camps if c.get("warn")),
        "qpfSource": "Open-Meteo（ECMWF/GFS 等全球模式），非中央氣象署預報",
        "qpfCount": sum(1 for c in out_camps if any(d.get("mm") is not None for d in c["days"])),
        "cwaDays": max((sum(1 for d in c["days"] if d.get("src") != "om") for c in out_camps),
                       default=0),
        "count": len(out_camps),
        "camps": out_camps,
    }


def compose_towns(locs, elev, generated, rain=None, rain_time=None,
                  quakes=None, warns=None):
    """全台鄉鎮預報點另存一份，給「搜尋的地方沒有營地」時當備援。

    欄位刻意跟營地同一個形狀，頁面可以直接沿用同一套渲染；差別是 dh=0
    （預報點就是它自己，不做海拔修正）、沒有 Open-Meteo 的毫米數，
    並且多一個 town=1 讓頁面知道這不是營地。
    """
    rain = rain or []
    quakes = quakes or []
    warns = warns or {}
    now = datetime.now(TPE)
    out = []
    for l in locs:
        if not (l.get("lat") and l.get("lon")):
            continue
        base = elev.get(l.get("ek", l["name"]), 0)
        days = []
        for d in build_days(l):
            wsn = d["wsn"] if d["wsn"] is not None else d["wsd"]
            wsng = d["wsng"] if d["wsn"] is not None else d["wsdg"]
            days.append({
                "dt": d["date"],
                "hi": _r(d["hi"]), "lo": _r(d["lo"]),
                "chi": _r(d["hi"]), "clo": _r(d["lo"]),
                "feel": _r(wind_chill(d["lo"], wsn)),
                "popd": _i(d["popd"]), "popn": _i(d["popn"]),
                "wsd": _r(d["wsd"], 1), "wsn": _r(wsn, 1),
                "rh": _i(d["rh"]),
                "wxd": d["wxd"], "wxn": d["wxn"],
            })
            if d["wsdg"]:
                days[-1]["wsdg"] = 1
            if wsng:
                days[-1]["wsng"] = 1
        rec = {"n": l["name"], "ct": l.get("ct") or "", "d": l["name"],
               "e": base, "tw": l["name"], "te": base, "dh": 0, "km": 0,
               # 給外部深連結用：帶座標的連結可以自動找最近的預報點
               "lat": round(l["lat"], 4), "lng": round(l["lon"], 4),
               "town": 1, "days": days}
        if rain:
            st = min(rain, key=lambda s: haversine(l["lat"], l["lon"], s["lat"], s["lon"]))
            rec["rain"] = {
                "st": st["name"],
                "km": round(haversine(l["lat"], l["lon"], st["lat"], st["lon"]), 1),
                "alt": None if st["alt"] is None else int(st["alt"]),
                "r1": st["r1"], "r3": st["r3"], "r24": st["r24"], "r72": st["r72"],
            }
        if quakes:
            eq = camp_quake({"la": l["lat"], "lo": l["lon"]}, quakes, now)
            if eq:
                rec["eq"] = eq
        if warns:
            w = camp_warnings({"ct": rec["ct"], "d": l["name"]}, warns)
            if w:
                rec["warn"] = w
        out.append(rec)
    if len(out) < 300:
        raise RuntimeError("鄉鎮預報點只有 %d 筆，預期 300 以上" % len(out))
    return {
        "generated": generated,
        "source": "中央氣象署開放資料 鄉鎮天氣預報（各縣市未來1週，F-D0047 系列）",
        "rainObsTime": rain_time,
        "note": "鄉鎮預報點本身的預報值，沒有做海拔修正，也沒有國際模式的預估雨量。",
        "count": len(out),
        "towns": out,
    }



# 2026-10-24 達哥：林道地圖也要「未來雨量圖」「過去三天累積雨量圖」（照露營天氣地圖的色塊面）。
# 林道頁不讀 6 MB 的 weather.json，改讀這份小檔 raingrid.json：
#   - 預估：每個營地國際模式逐日預估雨量，20 公里內距離加權內插（沒有就取 40 公里內最近的營地），算到 0.05 度格點
#   - 過去三天：氣象署雨量站過去 72 小時累積雨量，15 公里內距離加權（沒有就取 25 公里內最近的雨量站）
#   - 只輸出格點的值、不輸出營地座標（座標留在資料庫頁，跟 weather.json 同一個原則）
#   - 只留陸地附近的格點（scripts/tw_land.json，Natural Earth 10m 簡化；沒有這個檔就留營地 25 公里內的格點）
RG_STEP = 0.05
RG_W, RG_S, RG_E, RG_N = 119.25, 21.85, 122.10, 25.35
RG_LAND = os.path.join(HERE, "tw_land.json")
RG_KX = math.cos(23.7 * math.pi / 180) * 111.0


def _rg_in_ring(lo, la, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > la) != (yj > la) and lo < (xj - xi) * (la - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _rg_bucket(pts):
    """pts: [(la, lo, 值...)]，用 0.1 度格子分桶，找附近的點比較快。"""
    b = {}
    for p in pts:
        b.setdefault((int(math.floor(p[0] * 10)), int(math.floor(p[1] * 10))), []).append(p)
    return b


def _rg_near(b, la, lo, rkm):
    """回傳 rkm 公里內的 [(距離平方 km², 點)]。"""
    by, bx = int(math.floor(la * 10)), int(math.floor(lo * 10))
    n = int(math.ceil(rkm / 11.0)) + 1
    out = []
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            for p in b.get((by + i, bx + j), ()):
                dx = (p[1] - lo) * RG_KX
                dy = (p[0] - la) * 111.0
                d2 = dx * dx + dy * dy
                if d2 <= rkm * rkm:
                    out.append((d2, p))
    return out


def _rg_idw(near, k, r_in):
    """near 裡第 k 個值的距離加權平均：r_in 公里內加權 1/(d²+4)；都沒有就取最近一個有值的點。"""
    sw = sv = 0.0
    best = None
    for d2, p in near:
        v = p[k]
        if v is None:
            continue
        if best is None or d2 < best[0]:
            best = (d2, v)
        if d2 < r_in * r_in:
            wt = 1.0 / (d2 + 4.0)
            sw += wt
            sv += wt * v
    if sw > 0:
        return sv / sw
    return best[1] if best else None


def _rg_round(v):
    if v is None:
        return None
    return round(v, 1) if v < 10 else int(round(v))


def compose_raingrid(camps, qpf, rain, rain_time, generated):
    qpf = qpf or {}
    dates = sorted({dt for q in qpf.values() for dt in (q.get("d") or {})})[:QPF_DAYS]
    fc = []
    for c in camps:
        d = (qpf.get(c["n"]) or {}).get("d") or {}
        if not d:
            continue
        fc.append((c["la"], c["lo"]) + tuple((d.get(dt) or {}).get("mm") for dt in dates))
    ob = [(s["lat"], s["lon"], s["r72"]) for s in (rain or []) if s.get("r72") is not None]
    if len(fc) < 50 and len(ob) < 50:
        raise RuntimeError("預估雨量 %d 個營地、雨量站 %d 站，資料不夠畫雨量圖" % (len(fc), len(ob)))
    bf, bo = _rg_bucket(fc), _rg_bucket(ob)
    land = None
    if os.path.exists(RG_LAND):
        with open(RG_LAND, encoding="utf-8") as f:
            land = json.load(f)
        boxes = [(min(p[0] for p in r), max(p[0] for p in r), min(p[1] for p in r), max(p[1] for p in r))
                 for r in land]
    nx = int(round((RG_E - RG_W) / RG_STEP))
    ny = int(round((RG_N - RG_S) / RG_STEP))
    h = RG_STEP / 2
    cells = []
    for iy in range(ny):
        la = RG_S + (iy + 0.5) * RG_STEP
        for ix in range(nx):
            lo = RG_W + (ix + 0.5) * RG_STEP
            if land is not None:
                ok = False
                for (x, y) in ((lo, la), (lo - h, la - h), (lo + h, la - h), (lo - h, la + h), (lo + h, la + h)):
                    for r, bb in zip(land, boxes):
                        if bb[0] <= x <= bb[1] and bb[2] <= y <= bb[3] and _rg_in_ring(x, y, r):
                            ok = True
                            break
                    if ok:
                        break
                if not ok:
                    continue
            nf = _rg_near(bf, la, lo, 40) if fc else []
            if land is None and not any(d2 < 625 for d2, _ in nf):
                continue
            r72 = _rg_idw(_rg_near(bo, la, lo, 25), 2, 15) if ob else None
            mm = [_rg_idw(nf, 2 + k, 20) for k in range(len(dates))]
            if r72 is None and all(v is None for v in mm):
                continue
            cells.append([ix, iy, _rg_round(r72)] + [_rg_round(v) for v in mm])
    return {
        "v": 1,
        "generated": generated,
        "rainObsTime": rain_time,
        "qpfSource": "Open-Meteo（ECMWF/GFS 等全球模式），非中央氣象署預報",
        "obsSource": "中央氣象署雨量站（過去 72 小時累積）",
        "w0": RG_W, "s0": RG_S, "d": RG_STEP, "nx": nx, "ny": ny,
        "dates": dates,
        "qpfCamps": len(fc), "obsStations": len(ob),
        "cols": "ix,iy,r72,mm[dates]",
        "c": cells,
    }


def check(camps):
    """寧可整批失敗，也不要安靜產出一包空值蓋掉好的資料。"""
    if len(camps) < 300:
        raise RuntimeError("營地筆數只有 %d，低於預期" % len(camps))
    with_days = [c for c in camps if len(c["days"]) >= 5]
    if len(with_days) < len(camps) * 0.9:
        raise RuntimeError("只有 %d/%d 筆有 5 天以上的預報，回傳結構可能變了"
                           % (len(with_days), len(camps)))
    filled = sum(1 for c in camps for d in c["days"] if d["clo"] is not None)
    total = sum(len(c["days"]) for c in camps)
    if total == 0 or filled < total * 0.8:
        raise RuntimeError("溫度欄位缺值太多（%d/%d），請用 --inspect 檢查要素名稱"
                           % (filled, total))
    rain = sum(1 for c in camps for d in c["days"]
               if d["popd"] is not None or d["popn"] is not None)
    # 2026-12-11 五次自我進化 第 2 輪：日期要由小到大、不重複
    disorder = [c["n"] for c in camps if [d["dt"] for d in c["days"]] != sorted(set(d["dt"] for d in c["days"]))]
    if disorder:
        raise RuntimeError("%d 個營地的日期順序亂掉或重複，例如 %s" % (len(disorder), disorder[0]))
    if rain < total * 0.25:
        raise RuntimeError("降雨機率缺值太多（%d/%d）" % (rain, total))


def _r(v, nd=1):
    return None if v is None else round(float(v), nd)


def _i(v):
    return None if v is None else int(round(float(v)))


# ---------------------------------------------------------------- 主程式

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "..", "weather.json"))
    ap.add_argument("--demo", action="store_true", help="不連網，產生示範資料")
    ap.add_argument("--inspect", action="store_true", help="只印出 API 結構")
    ap.add_argument("--inspect-eq", action="store_true", help="只印出地震 API 結構")
    ap.add_argument("--refresh-elev", action="store_true", help="重新計算預報點海拔")
    args = ap.parse_args()

    towns = None
    raingrid = None
    rainhr = None   # 2026-11-14 逐時雨量
    if args.demo:
        from demo_data import make_demo
        payload = make_demo(LAPSE, adjust, wind_chill)
    else:
        key = os.environ.get("CWA_API_KEY")
        if not key:
            sys.exit("請先設定環境變數 CWA_API_KEY")
        if args.inspect_eq:
            since = (datetime.now(TPE) - timedelta(days=EQ_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
            for ds in EQ_DATASETS:
                r = _get(CWA_BASE + ds, {"Authorization": key, "format": "JSON",
                                         "limit": 3, "timeFrom": since}, 120).json()
                rec = r.get("records", r)
                arr = rec.get("Earthquake") or rec.get("earthquake") or []
                print("=== %s success=%s recordKeys=%s 筆數=%d"
                      % (ds, r.get("success"), list(rec.keys()), len(arr)))
                if arr:
                    q = arr[0]
                    info = q.get("EarthquakeInfo") or {}
                    areas = ((q.get("Intensity") or {}).get("ShakingArea")) or []
                    st = (areas[0].get("EqStation") or [{}])[0] if areas else {}
                    print(json.dumps({"topKeys": list(q.keys()), "info": info,
                                      "areaKeys": list(areas[0].keys()) if areas else None,
                                      "stationSample": st},
                                     ensure_ascii=False, indent=2)[:2500])
            print("解析結果：%s" % json.dumps(
                [{k: v for k, v in q.items() if k != "stations"} | {"stn": len(q["stations"])}
                 for q in fetch_quakes(key)][:5], ensure_ascii=False, default=str))
            return
        js = fetch_cwa(key, DATASETS[0])
        if args.inspect:
            rec = js.get("records", {})
            wrap = (rec.get("Locations") or [{}])[0]
            loc = (wrap.get("Location") or [{}])[0]
            slim = dict(loc)
            we = slim.pop("WeatherElement", [])[:2]
            print(json.dumps({"wrapKeys": list(wrap.keys()), "location": slim,
                              "elementSample": we[:1]},
                             ensure_ascii=False, indent=2)[:4000])
            return
        locs = all_locations(key)
        elev = town_elevations(locs, refresh=args.refresh_elev)
        camps, camp_src = load_camps_safe()
        rain, rain_time = fetch_rain(key)
        quakes = fetch_quakes(key)
        warns = fetch_warnings(key)
        qpf, ominfo = get_om(camps)
        stamp = datetime.now(TPE).isoformat(timespec="minutes")
        payload = compose(camps, locs, elev, stamp,
                          rain, rain_time, quakes, warns, qpf)
        towns = compose_towns(locs, elev, stamp, rain, rain_time, quakes, warns)
        # 2026-10-24：林道地圖的雨量色塊面；出錯不影響 weather.json
        try:
            raingrid = compose_raingrid(camps, qpf, rain, rain_time, stamp)
        except Exception as e:                  # noqa: BLE001
            print("::warning::雨量格點（raingrid.json）這次沒產生：%s" % str(e)[:300])
        if camp_src:
            payload["campSource"] = camp_src
        # 2026-11-14：國際模式是什麼時候抓的（沿用上一次時會比 generated 早）
        payload["qpfTime"] = ominfo["qpfTime"]
        payload["gustTime"] = ominfo["gustTime"]
        if raingrid:
            raingrid["qpfTime"] = ominfo["qpfTime"]
        try:   # 2026-11-14 逐時雨量：出錯不影響 weather.json
            rainhr = compose_rainhr(camps, ominfo, stamp)
        except Exception as e:                  # noqa: BLE001
            print("::warning::逐時雨量（rainhr.json）這次沒產生：%s" % str(e)[:300])

    out = os.path.abspath(args.out)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print("已寫入 %s（%d 筆營地，%.1f KB）" %
          (out, payload["count"], os.path.getsize(out) / 1024))
    if towns:
        tout = os.path.join(os.path.dirname(out), "towns.json")
        with open(tout, "w", encoding="utf-8") as f:
            json.dump(towns, f, ensure_ascii=False, separators=(",", ":"))
        print("已寫入 %s（%d 個鄉鎮預報點，%.1f KB）" %
              (tout, towns["count"], os.path.getsize(tout) / 1024))
    if raingrid:
        gout = os.path.join(os.path.dirname(out), "raingrid.json")
        with open(gout, "w", encoding="utf-8") as f:
            json.dump(raingrid, f, ensure_ascii=False, separators=(",", ":"))
        print("已寫入 %s（%d 個格點、%d 天，%.1f KB）" %
              (gout, len(raingrid["c"]), len(raingrid["dates"]), os.path.getsize(gout) / 1024))
    if rainhr:   # 2026-11-14 逐時雨量
        hout = os.path.join(os.path.dirname(out), "rainhr.json")
        with open(hout, "w", encoding="utf-8") as f:
            json.dump(rainhr, f, ensure_ascii=False, separators=(",", ":"))
        print("已寫入 %s（%d 個格子、%d 個營地，%.1f KB）" %
              (hout, len(rainhr["k"]), len(rainhr["m"]), os.path.getsize(hout) / 1024))


if __name__ == "__main__":
    main()
