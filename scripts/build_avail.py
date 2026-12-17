#!/usr/bin/env python3
"""週末還訂得到的營地（2026-10-23 達哥要求，每天自動更新）

1. 從 campfiretw.com/camp-database/ 頁面內嵌的 DATA 取出每家營地的訂位平台店家（plat 欄位）
   plat = {ic 愛露營, ec 露營樂, ac 亞洲露營, ct 玩露TRIP}；同平台兩家店時值是陣列
2. 查未來三個週末的週五、週六晚還剩幾帳（--days N：改查從今晚起連續 N 晚，每一晚都存）
   2026-11-02 達哥：正式設定從 61 晚延長到 120 晚
   - 露營樂：POST /ajax_store/daily_stocks_query，回每天剩餘帳數（Sum_Stocks，含所有營位型態）
   - 亞洲露營：2026-12-17 起用合作 API（ASIACAMP_KEY），一次拿全部營區；沒有金鑰或失敗才用舊的 enable-rooms＋rooms-period-price-availability
   - 玩露TRIP：營區頁拿 CSRF 再 POST checkAvailability，回可訂營位；房間、露營車、狩獵帳不算
   - 愛露營：月曆資料走 Firestore 即時連線，用 Playwright 開營區頁讀月曆（剩幾帳／滿／公休）
3. 輸出 docs/avail.json：
   {"generated": "...", "nights": ["2026-10-24", ...],
    "c": {"fid": {"ic": [3, 0, null, ...], "ec": [...]}}}
   陣列跟 nights 對齊：數字＝剩幾帳（0＝滿），-1＝公休，null＝查不到

這些是平台網頁自己用的查詢，不是公開 API：一天一次、每家間隔，平台改版就要跟著修。
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from build_weather import DB_URL, _js_literal  # noqa: E402

TPE = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
GAP = 1.2          # 每家之間隔幾秒，壓低頻率
IC_BUDGET = 40 * 60   # 愛露營最多跑 40 分鐘，超過就停（workflow 上限 75 分鐘）
T0 = time.time()
LOG = {"ic": [0, 0], "ec": [0, 0], "ac": [0, 0], "ct": [0, 0]}   # [成功, 失敗]


def ids(v):
    return v if isinstance(v, list) else [v]


def nights_daily(today, days):
    """從今晚起連續 days 晚（指定日期查空位用，2026-10-24 達哥同意改成兩個月每一晚）。"""
    return [today + timedelta(days=i) for i in range(days)]


def nights_ahead(today, weekends=3):
    """未來三個週末的週五、週六晚（今天是週六就從今天算）。"""
    sat = today + timedelta(days=(5 - today.weekday()) % 7)
    out = []
    for w in range(weekends):
        s = sat + timedelta(days=7 * w)
        if s - timedelta(days=1) >= today:
            out.append(s - timedelta(days=1))
        out.append(s)
    return out


# 網站有時對 GitHub 的連線回 429（太頻繁），讀不到就用上一次成功的清單（存在 Actions 快取，只有 fid 與 plat）
CACHE = os.path.join(HERE, "..", ".cache", "avail_camps.json")


def load_camps():
    import base64
    m = None
    for i, wait in enumerate((0, 30, 90, 180)):
        time.sleep(wait)
        try:
            r = requests.get(DB_URL, headers={"User-Agent": UA}, timeout=90)
            html = r.text
            m = re.search(r'var\s+S\s*=\s*"([A-Za-z0-9+/=]+)"', html)
            if m:
                break
            print("第 %d 次讀資料庫頁沒有內嵌資料：HTTP %s，%d 字" % (i + 1, r.status_code, len(html)))
        except Exception as e:              # noqa: BLE001
            print("第 %d 次讀資料庫頁失敗：%s" % (i + 1, str(e)[:120]))
    if not m:
        if os.path.exists(CACHE):
            with open(CACHE, encoding="utf-8") as f:
                c = json.load(f)
            print("::warning::資料庫頁讀不到，改用 %s 的營地清單（%d 家）" % (c["time"], len(c["camps"])))
            return c["camps"]
        raise RuntimeError("找不到資料庫頁面的內嵌資料（var S），也沒有快取")
    code = base64.b64decode(m.group(1)).decode("utf-8")
    data = _js_literal(code, "DATA")
    camps = [{"fid": r["fid"], "plat": r["plat"]} for r in data
             if r.get("plat") and not r.get("closed") and not r.get("bo") and not r.get("cp")]
    print("有訂位平台的營地 %d 家" % len(camps))
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump({"time": datetime.now(TPE).isoformat(timespec="minutes"), "camps": camps}, f, ensure_ascii=False)
    return camps


# ---------------------------------------------------------------- 露營樂

def q_easycamp(sess, sid, nights):
    url = "https://www.easycamp.com.tw/Store_%s.html" % sid
    sess.get(url, timeout=40)
    # 一次查太長（61 晚）平台會回空的，切成 30 天一段查（2026-10-24 試跑發現）
    d = {}
    s = nights[0]
    while s <= nights[-1]:
        e = min(s + timedelta(days=30), nights[-1] + timedelta(days=1))
        r = sess.post("https://www.easycamp.com.tw/ajax_store/daily_stocks_query",
                      data={"start_date": s.isoformat(), "end_date": e.isoformat(), "store_id": sid},
                      headers={"X-Requested-With": "XMLHttpRequest", "Referer": url}, timeout=40)
        try:
            d.update(r.json().get("data") or {})
        except ValueError:
            if s == nights[0]:
                raise          # 第一段就讀不到才算這家失敗；後段沒開放就當查不到
        s = e
        if s <= nights[-1]:
            time.sleep(0.6)
    out = []
    for n in nights:
        v = d.get(n.isoformat())
        out.append(int(v["Sum_Stocks"]) if v and str(v.get("Sum_Stocks", "")).lstrip("-").isdigit() else None)
    return out


# ---------------------------------------------------------------- 亞洲露營

AC = "https://asiacamp.bvtrip.tw/api/v1/asiacamp/camp-page/"


def q_asiacamp(sess, cid, nights):
    rooms = sess.get(AC + "enable-rooms", params={"camp_id": cid}, timeout=40).json().get("data") or []
    self_ids = set()
    for rm in rooms:
        beds = " ".join(b.get("type", "") for b in (rm.get("beds") or []))
        if "自備帳篷" in beds or re.search(r"自搭|車宿|營位", rm.get("name", "")):
            self_ids.add(rm.get("id"))
    # 2026-11-02 改成 120 晚：一次查太長怕平台回空的，跟露營樂一樣切成 30 天一段查
    per = {}
    s = nights[0]
    while s <= nights[-1]:
        e = min(s + timedelta(days=30), nights[-1] + timedelta(days=1))
        js = sess.get(AC + "rooms-period-price-availability",
                      params={"camp_id": cid, "start": s.isoformat(),
                              "end": e.isoformat(), "person_count": 2},
                      timeout=40).json()
        for x in js.get("data") or []:
            cd = x.get("customData") or {}
            if self_ids and cd.get("room_id") not in self_ids:
                continue
            per.setdefault(x.get("dates"), 0)
            if cd.get("available"):
                per[x["dates"]] += int(cd.get("remain") or 0)
        s = e
        if s <= nights[-1]:
            time.sleep(0.6)
    return [per.get(n.isoformat()) for n in nights]


# ---------------------------------------------------------------- 亞洲露營（合作 API）
# 2026-12-17 達哥：改用 Asiacamp 給營火部落的合作 API（金鑰放 GitHub Secrets 的 ASIACAMP_KEY，不放網頁）
# 一次請求拿全部可訂營區、最多 120 晚；限流每分鐘 2 次、每 24 小時 20 次，所以一天只呼叫一次
# 只算自搭帳：bed_types 有「自備帳篷」才算
# （12/17 實測：自搭帳的 bed_types 是 ["自備帳篷"]；用名稱「營位」判斷會把「美式露營車-獨立營位」「不搭帳營位【四人房】」誤算進來，所以只看床型）
ACP = "https://asiacamp.bvtrip.tw/api/partner/v1/availability"
AC_INFO = {}    # 給 log 與 avail.json 用：營區名稱、縣市、訂位網址、有沒有自搭帳


def q_asiacamp_partner(nights):
    key = os.environ.get("ASIACAMP_KEY", "").strip()
    if not key:
        raise RuntimeError("沒有 ASIACAMP_KEY")
    params = {"start": nights[0].isoformat(), "end": nights[-1].isoformat()}
    hdr = {"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "campfiretw-avail/1.0"}
    r = None
    for i in range(2):
        r = requests.get(ACP, params=params, headers=hdr, timeout=180)
        if r.status_code == 429 and i == 0:
            wait = min(int(r.headers.get("Retry-After") or 60), 120)
            print("亞洲露營合作 API 429，等 %d 秒再試" % wait, flush=True)
            time.sleep(wait)
            continue
        break
    if r.status_code != 200:
        try:
            code = r.json().get("code")
        except Exception:      # noqa: BLE001
            code = ""
        raise RuntimeError("合作 API 回 %d %s" % (r.status_code, code))
    js = r.json()
    out = {}
    idx = {n.isoformat(): i for i, n in enumerate(nights)}
    for c in js.get("camps") or []:
        cid = str(c.get("camp_id"))
        rooms = [rm for rm in (c.get("rooms") or [])
                 if "自備帳篷" in (rm.get("bed_types") or [])]
        tags = [t.get("id") for t in (c.get("tags") or [])]
        AC_INFO[cid] = {"name": c.get("name"), "county": c.get("county"), "url": c.get("booking_url"),
                        "self": bool(rooms), "tag_self": 3 in tags}
        if not rooms:
            continue
        avail = [0] * len(nights)
        seen = [None] * len(nights)    # None＝沒資料／未開放，"a" 有可訂，"f" 滿，"c" 停售
        for rm in rooms:
            for nt in rm.get("nights") or []:
                i = idx.get(nt.get("date"))
                if i is None:
                    continue
                st = nt.get("status")
                if st == "available":
                    avail[i] += max(int(nt.get("remain") or 0), 0)
                    seen[i] = "a"
                elif st == "full" and seen[i] != "a":
                    seen[i] = "f"
                elif st == "closed" and seen[i] is None:
                    seen[i] = "c"
        out[cid] = [avail[i] if s == "a" else 0 if s == "f" else -1 if s == "c" else None
                    for i, s in enumerate(seen)]
    print("亞洲露營合作 API：%d 家可訂營區，%d 家有自搭帳營位（產生時間 %s）"
          % (len(AC_INFO), len(out), js.get("generated_at")), flush=True)
    return out


# ---------------------------------------------------------------- 玩露TRIP

CT_NOT_SELF = re.compile(r"房|民宿|小木屋|木屋|艙|露營車|狩獵|豪華|懶人|免搭|貨櫃|套房|通鋪|帳篷屋|蒙古包")


def q_camptrip(sess, slug, nights):
    url = "https://booking.camptrip.com.tw/hotel/" + urllib.parse.quote(slug, safe="")
    html = sess.get(url, timeout=40).text
    tok = re.search(r'name="csrf-token"\s+content="([^"]+)"', html)
    hid = re.search(r'bravo_booking_data\s*=\s*\{"id":(\d+)', html)
    if not tok or not hid:
        raise RuntimeError("沒有 CSRF 或 hotel id")
    out = []
    for n in nights:
        r = sess.post("https://booking.camptrip.com.tw/hotel/checkAvailability",
                      data={"hotel_id": hid.group(1), "start_date": n.isoformat(),
                            "end_date": (n + timedelta(days=1)).isoformat(),
                            "adults": 1, "children": 0, "_token": tok.group(1)},
                      headers={"X-CSRF-TOKEN": tok.group(1), "X-Requested-With": "XMLHttpRequest",
                               "Referer": url}, timeout=40)
        js = r.json()
        rooms = js.get("rooms") or []
        cnt = 0
        for rm in rooms:
            if CT_NOT_SELF.search(rm.get("title", "")):
                continue
            try:
                cnt += max(int(rm.get("number") or 1), 0)
            except (TypeError, ValueError):
                cnt += 1
        out.append(cnt)
        time.sleep(0.6)
    return out


# ---------------------------------------------------------------- 愛露營（Playwright）

def parse_ic_calendar(text, year, month):
    """月曆文字 → {date: 值}。月曆開頭可能帶上個月最後幾天、結尾帶下個月頭幾天，日期歸零就換月。"""
    m = re.search(r"(?:[日一二三四五六]\s+){6}[日一二三四五六]\s+(.*?)\s+\d{4}-\d{2}-\d{2}\s*空位狀況", text, re.S)   # 週日或週六開頭都可以
    if not m:
        return {}
    tok = m.group(1).split()
    vals, i = [], 0
    while i + 1 < len(tok):
        if tok[i].isdigit() and 1 <= int(tok[i]) <= 31:
            vals.append((int(tok[i]), tok[i + 1]))
            i += 2
        else:
            i += 1
    out = {}
    if not vals:
        return out
    # 第一格不是 1 號就是上個月
    y, mo = (year, month) if vals[0][0] == 1 else ((year, month - 1) if month > 1 else (year - 1, 12))
    prev = 0
    for day, v in vals:
        if day < prev:            # 換月
            mo += 1
            if mo == 13:
                y, mo = y + 1, 1
        prev = day
        try:
            dt = datetime(y, mo, day).date()
        except ValueError:
            continue
        if v.isdigit():
            out[dt] = int(v)
        elif v == "滿":
            out[dt] = 0
        elif "公休" in v:
            out[dt] = -1
    return out


async def ic_one(page, sid, nights):
    await page.goto("https://m.icamping.app/store/" + sid, wait_until="domcontentloaded", timeout=60000)
    # 月曆標題「10月 2026 空位狀況」一開始就有，要等到月曆數字與「YYYY-MM-DD 空位狀況」表格出來才算載完
    ready = r"/\d{4}-\d{2}-\d{2}\s*空位狀況/.test(document.body.innerText) && /(?:[日一二三四五六]\s+){6}[日一二三四五六]\s+\d+\s+\S+\s+\d+/.test(document.body.innerText)"
    try:
        await page.wait_for_function(ready, timeout=30000)
    except Exception:                       # noqa: BLE001
        if not DEBUG_SHOWN[0]:
            DEBUG_SHOWN[0] = True
            t0 = await page.inner_text("body")
            i = t0.find("空位狀況")
            print("愛露營月曆等不到資料，頁面文字：" + json.dumps(t0[max(0, i - 200):i + 400], ensure_ascii=False))
        raise
    await page.wait_for_timeout(600)
    got = {}
    text = ""
    for _ in range(8):     # 查兩個月以上要翻好幾頁月曆（2026-11-02 改 120 晚，最多跨 5 個月）
        text = await page.inner_text("body")
        hm = re.search(r"(\d{1,2})月\s*(\d{4})\s*空位狀況", text)
        if not hm:
            break
        got.update(parse_ic_calendar(text, int(hm.group(2)), int(hm.group(1))))
        if all(n in got for n in nights):
            break
        btn = page.locator("text=下個月")
        if await btn.count() == 0:
            break
        head = hm.group(0)
        await btn.first.click()
        try:
            await page.wait_for_function(
                "h => !document.body.innerText.includes(h)", arg=head, timeout=8000)
        except Exception:                   # noqa: BLE001
            break
        await page.wait_for_timeout(1200)
    if not got:
        if not DEBUG_SHOWN[0]:
            DEBUG_SHOWN[0] = True
            i = text.find("空位狀況")
            print("愛露營月曆讀不出來，頁面文字：" + json.dumps(text[max(0, i - 40):i + 300], ensure_ascii=False))
        raise RuntimeError("月曆讀不出來")
    return [got.get(n) for n in nights]


DEBUG_SHOWN = [False]


async def run_icamping(jobs, nights, conc=3):
    from playwright.async_api import async_playwright
    res = {}
    q = asyncio.Queue()
    for j in jobs:
        q.put_nowait(j)
    async with async_playwright() as p:
        br = await p.chromium.launch()
        ctx = await br.new_context(user_agent=UA, locale="zh-TW", timezone_id="Asia/Taipei", viewport={"width": 420, "height": 900})

        # 圖片、影片、字型不用載，省時間也減輕平台負擔
        async def _block(route):
            if route.request.resource_type in ("image", "media", "font"):
                await route.abort()
            else:
                await route.continue_()
        await ctx.route("**/*", _block)

        t_ic = time.time()

        async def worker():
            page = await ctx.new_page()
            while not q.empty():
                # 前 12 家全部失敗＝平台擋掉或改版，不要硬跑；超過時間預算也停
                if LOG["ic"][0] == 0 and LOG["ic"][1] >= 12:
                    print("::warning::愛露營前 12 家都失敗，停止查詢")
                    break
                if time.time() - t_ic > IC_BUDGET:
                    print("::warning::愛露營超過時間預算，剩 %d 家沒查" % q.qsize())
                    break
                sid = q.get_nowait()
                done = LOG["ic"][0] + LOG["ic"][1]
                if done and done % 25 == 0:
                    print("愛露營 已查 %d 家（成功 %d）" % (done, LOG["ic"][0]), flush=True)
                try:
                    res[sid] = await ic_one(page, sid, nights)
                    LOG["ic"][0] += 1
                except Exception as e:      # noqa: BLE001
                    LOG["ic"][1] += 1
                    print("愛露營 %s 失敗：%s" % (sid, str(e)[:120]))
                    res[sid] = [None] * len(nights)
                    try:
                        await page.close()
                    except Exception:       # noqa: BLE001
                        pass
                    page = await ctx.new_page()
                await asyncio.sleep(GAP)
            await page.close()

        await asyncio.gather(*[worker() for _ in range(conc)])
        await br.close()
    return res


# ---------------------------------------------------------------- 主程式

def add(a, b):
    """同平台兩家店的剩餘帳數相加（任一家查不到就當另一家的值）。"""
    if a is None:
        return b
    if b is None:
        return a
    if a < 0 and b < 0:
        return -1
    return max(a, 0) + max(b, 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "..", "docs", "avail.json"))
    ap.add_argument("--limit", type=int, default=0, help="測試用：每個平台只查前幾家")
    ap.add_argument("--only", default="", help="測試用：只查這個平台（ic／ec／ac／ct）")
    ap.add_argument("--weekends", type=int, default=3, help="查未來幾個週末（預設 3）")
    ap.add_argument("--days", type=int, default=0, help="大於 0 就改查從今晚起連續幾晚（每一晚都存）")
    ap.add_argument("--ic-budget", type=int, default=40, help="愛露營最多跑幾分鐘")
    args = ap.parse_args()

    now = datetime.now(TPE)
    global IC_BUDGET
    IC_BUDGET = args.ic_budget * 60
    if args.days > 0:
        nights = nights_daily(now.date(), args.days)
        print("查連續 %d 晚：%s 到 %s" % (len(nights), nights[0], nights[-1]))
    else:
        nights = nights_ahead(now.date(), args.weekends)
        print("查 %d 個週末、%d 晚：%s 到 %s" % (args.weekends, len(nights), nights[0], nights[-1]))
    camps = load_camps()

    jobs = {"ic": set(), "ec": set(), "ac": set(), "ct": set()}
    for c in camps:
        for k, v in c["plat"].items():
            if k in jobs:
                jobs[k].update(str(x) for x in ids(v))
    if args.only:
        jobs = {k: (v if k == args.only else set()) for k, v in jobs.items()}
    if args.limit:
        jobs = {k: set(sorted(v)[:args.limit]) for k, v in jobs.items()}
    print("要查：" + "、".join("%s %d" % (k, len(v)) for k, v in jobs.items()))

    res = {k: {} for k in jobs}

    # 2026-12-17：亞洲露營改用合作 API（一次拿全部），失敗才退回舊的一家一家查
    ac_done = False
    if jobs["ac"] and os.environ.get("ASIACAMP_KEY", "").strip():
        try:
            allac = q_asiacamp_partner(nights)
            for sid in jobs["ac"]:
                if sid in allac:
                    res["ac"][sid] = allac[sid]
                    LOG["ac"][0] += 1
                else:
                    LOG["ac"][1] += 1
            ac_done = True
            miss = sorted(set(jobs["ac"]) - set(allac), key=lambda x: int(x) if x.isdigit() else 0)
            if miss:
                print("資料庫有、合作 API 沒回（下架、停止合作或沒有自搭帳）：" + "、".join(
                    "%s %s" % (m, (AC_INFO.get(m) or {}).get("name") or "") for m in miss))
            new_ = [(k, v) for k, v in AC_INFO.items() if k not in jobs["ac"] and v["self"]]
            print("合作 API 有自搭帳、資料庫還沒收的營區 %d 家：" % len(new_))
            for k, v in sorted(new_, key=lambda x: int(x[0]) if x[0].isdigit() else 0):
                print("  NEWAC\t%s\t%s\t%s\t%s" % (k, v["name"], v["county"] or "", v["url"] or ""))
            urls = [v["url"] for v in AC_INFO.values() if v.get("url")]
            print("訂位網址範例：%s（帶 utm_source=campfiretw 的 %d／%d）" % (urls[0] if urls else "", sum(1 for u in urls if "utm_source=campfiretw" in u), len(urls)))
        except Exception as e:      # noqa: BLE001
            print("::warning::亞洲露營合作 API 失敗，改用舊的查法：%s" % str(e)[:160])

    def run_plain(keys):
        sess = requests.Session()
        sess.headers.update({"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9"})
        for k in keys:
            if k == "ac" and ac_done:
                continue
            fn = {"ec": q_easycamp, "ac": q_asiacamp, "ct": q_camptrip}[k]
            t_k = time.time()
            for n_, sid in enumerate(sorted(jobs[k])):
                if n_ and n_ % 25 == 0:
                    print("%s 已查 %d 家（成功 %d）" % (k, n_, LOG[k][0]), flush=True)
                if n_ >= 8 and LOG[k][0] == 0:
                    print("::warning::%s 前 8 家都失敗，停止查詢" % k)
                    break
                try:
                    res[k][sid] = fn(sess, sid, nights)
                    LOG[k][0] += 1
                except Exception as e:      # noqa: BLE001
                    LOG[k][1] += 1
                    print("%s %s 失敗：%s" % (k, sid, str(e)[:120]))
                time.sleep(GAP)
            print("%s 完成，花 %.1f 分鐘" % (k, (time.time() - t_k) / 60), flush=True)

    # 四個平台是不同網站，分三條同時跑（每個平台自己仍是一家一家慢慢查）：
    # 露營樂→亞洲露營 一條、玩露TRIP（每晚一次查詢，最久）一條、愛露營（瀏覽器）在主程式
    import threading
    th = [threading.Thread(target=run_plain, args=(ks,)) for ks in (("ec", "ac"), ("ct",))]
    for x in th:
        x.start()
    if jobs["ic"]:
        t_ic0 = time.time()
        res["ic"] = asyncio.run(run_icamping(sorted(jobs["ic"]), nights))
        print("ic 完成，花 %.1f 分鐘" % ((time.time() - t_ic0) / 60), flush=True)
    for x in th:
        x.join()

    out = {}
    for c in camps:
        row = {}
        for k, v in c["plat"].items():
            if k not in res:
                continue
            arr = None
            for sid in ids(v):
                r = res[k].get(str(sid))
                if r is None:
                    continue
                arr = r if arr is None else [add(a, b) for a, b in zip(arr, r)]
            if arr is not None and any(x is not None for x in arr):
                row[k] = arr
        if row:
            out[str(c["fid"])] = row

    doc = {"generated": now.isoformat(timespec="minutes"),
           "nights": [n.isoformat() for n in nights],
           "log": LOG,
           "acu": {k: v["url"] for k, v in AC_INFO.items() if k in jobs["ac"] and v.get("url")},
           "c": out}
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    print("avail.json 大小 %.0f KB，總共花 %.1f 分鐘" % (os.path.getsize(args.out) / 1024, (time.time() - T0) / 60))
    # 每一晚：各平台 有空位／滿／公休／未開放 幾家（判斷查遠的日期還有沒有意義）
    print("日期        平台 有空 滿 公休 未開放")
    for i, n in enumerate(nights):
        for k in ("ic", "ec", "ac", "ct"):
            vals = [r[k][i] for r in out.values() if k in r]
            if not vals:
                continue
            print("%s %s %4d %3d %3d %4d" % (n.isoformat(), k, sum(1 for v in vals if v and v > 0),
                  sum(1 for v in vals if v == 0), sum(1 for v in vals if v == -1), sum(1 for v in vals if v is None)))
    print("完成：%d 家有空位資料；各平台 成功/失敗：%s" % (len(out), json.dumps(LOG)))
    # 某個平台全部失敗（多半是平台改版或擋了 GitHub 的連線）就讓這次執行失敗，GitHub 會寄信通知
    dead = [k for k, (ok, ng) in LOG.items() if ng and not ok]
    if dead:
        print("::error::這些平台全部查詢失敗：%s" % "、".join(dead))
        sys.exit(1)


if __name__ == "__main__":
    main()
