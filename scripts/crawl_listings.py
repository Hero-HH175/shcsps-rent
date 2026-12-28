#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Full-Web Rental Crawler & Off-Market Detector for SHCSPS Rental System
Scans CentaNet (HK Island + Kowloon Olympic) & 28Hse:
  1. Checks off-market status & rent changes of all existing listings in index.html + live_listings.json
  2. Discovers brand-new high-CP listings matching the 5 scheme rules (marking isNew=True)
  3. Writes live_listings.json (never deleting historical starred/tracked entries)
"""

import concurrent.futures
import datetime
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML_PATH = os.path.join(ROOT_DIR, "index.html")
LIVE_JSON_PATH = os.path.join(ROOT_DIR, "live_listings.json")


def get_star_key(url: str, item_id: str = "") -> str:
    if url and not url.endswith("/list/rent"):
        return url.split("?")[0].strip().lower()
    return re.sub(r"^(centa|28hse|hlp|hd|oly|new)-", "", item_id or "")


def extract_base_listings_from_html(html_path: str):
    if not os.path.exists(html_path):
        return []
    html = open(html_path, "r", encoding="utf-8").read()
    items = []
    for m in re.finditer(r'\{\s*id:\s*"([^"]+)"[^}]*?rent:\s*(\d+)[^}]*?url:\s*"([^"]+)"', html, re.S):
        iid, rent_s, url = m.group(1), m.group(2), m.group(3)
        sk = get_star_key(url, iid)
        items.append({"id": iid, "rent": int(rent_s), "url": url, "starKey": sk})
    # Deduplicate by starKey
    uniq = {}
    for it in items:
        uniq[it["starKey"]] = it
    return list(uniq.values())


def fetch_centa_page(args):
    type_code, offset = args
    for _ in range(3):
        try:
            req = urllib.request.Request(
                "https://hk.centanet.com/findproperty/api/post/Search",
                data=json.dumps({
                    "postType": "Rent",
                    "size": 100,
                    "offset": offset,
                    "typeCodes": [type_code],
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                    "Lang": "hk",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore")).get("data", [])
        except Exception:
            time.sleep(0.35)
    return []


def verify_centa_ref_alive(ref_no: str) -> bool:
    """Double-check single CentaNet refNo via Detail API or page HTTP status before marking off-market."""
    try:
        req = urllib.request.Request(
            f"https://hk.centanet.com/findproperty/api/post/Detail?refNo={urllib.parse.quote(ref_no)}",
            headers={"User-Agent": "Mozilla/5.0", "Lang": "hk"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
                # If refNo or id exists in response, still active
                if data and (data.get("refNo") or data.get("id") or (data.get("data") or {}).get("id")):
                    return True
    except urllib.error.HTTPError as he:
        if he.code == 404:
            return False
        # On 429 rate-limit, assume alive to avoid false off-market
        if he.code == 429:
            return True
    except Exception:
        return True
    return False


def check_28hse_alive(url: str) -> bool:
    """Checks if a 28Hse or Squarefoot property detail URL is still active."""
    m = re.search(r"property-(\d+)", url)
    if not m:
        return True
    prop_id = m.group(1)
    host = "www.squarefoot.com.hk" if "squarefoot.com" in url else "www.28hse.com"
    check_url = f"https://{host}/rent/apartment/property-{prop_id}"
    try:
        out = subprocess.check_output(
            ["curl", "-sSL", "-m", "10", "-w", "\n__HTTP_CODE__:%{http_code}", "-A", "Mozilla/5.0", check_url],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", "ignore")
        if "__HTTP_CODE__:404" in out or "__HTTP_CODE__:410" in out:
            return False
        dead_markers = ["此樓盤已過期", "此楼盘已过期", "樓盤已被刪除", "楼盘已被删除", "已租出", "找不到相關樓盤", "找不到相关楼盘"]
        if any(dm in out for dm in dead_markers):
            return False
        if len(out) < 5000:
            return True
        return True
    except Exception:
        return True


def t2s_basic(txt: str) -> str:
    """Lightweight Traditional-to-Simplified conversion for clean UI display."""
    mapping = str.maketrans(
        "維灣號層樓實呎廳廚儲間園閣軒臺台峯峰匯滙凱帆濱鐵奧運環輔堅尼地城鰂魚涌筲箕灣藍灣半島置富華貴鴨脷洲黃竹坑晉揚瓏璽藝裡坊瑧璈雋琚曉譽翹駿麗寶翠學林恆龍澤羅棟座區東中西灣邊街場專線車費鐘棟鎖匙獨",
        "维湾号层楼实呎厅厨储间园阁轩台台峯峰汇汇凯帆滨铁奥运环辅坚尼地城鰂鱼涌筲箕湾蓝湾半岛置富华贵鸭脷洲黄竹坑晋扬珑玺艺里坊瑧璈隽琚晓誉翘骏丽宝翠学林恒龙泽罗栋座区东中西湾边街场专线车费钟栋钥匙独",
    )
    return (txt or "").translate(mapping)


def route_info_for_hk_island(hma: str, db: str, est: str):
    """Maps HK Island HMA/estate to SHCSPS official school bus route, canonical zone, fee, and commute minutes."""
    s_hma = t2s_basic(hma)
    s_est = t2s_basic(est)
    # Exclude non-bus remote areas
    if any(x in s_hma for x in ["赤柱", "石澳", "浅水湾", "大潭", "山顶", "愉景湾"]):
        return None
    if any(x in s_hma for x in ["西半山", "中半山"]) or any(x in s_est for x in ["坚道", "罗便臣道", "西摩道", "干德道", "般咸道", "柏道"]):
        rid = "R09_BON" if any(x in s_est for x in ["般咸", "柏道", "嘉丽苑", "豫苑", "宝威阁"]) else "R10_ML"
        return (rid, "西半山/中上环", 1120, 8, 21)
    if any(x in s_hma for x in ["上环", "中环"]):
        return ("R06_CH", "西半山/中上环", 1120, 10, 17)
    if any(x in s_hma for x in ["坚尼地城"]) or any(x in s_est for x in ["泓都", "高逸华轩", "加多近", "卑路乍"]):
        return ("R08_KT", "坚尼地城海旁", 1135, 16, 18)
    if any(x in s_hma for x in ["西营盘", "石塘咀", "西环"]):
        rid = "R07_SYP" if any(x in s_est for x in ["均益", "朝光", "兆安", "艺里坊", "尚逸", "瑧璈", "普顿"]) else "R08_KT"
        return (rid, "西营盘/石塘咀/港大", 1120 if rid == "R07_SYP" else 1135, 13, 17)
    if any(x in s_hma for x in ["湾仔", "铜锣湾", "大坑", "跑马地", "天后", "炮台山", "北角半山"]):
        fee = 1495 if any(x in s_hma for x in ["大坑", "炮台山", "北角半山"]) else 1225
        return ("R05_WC", "湾仔", fee, 17, 24)
    if any(x in s_hma for x in ["北角"]):
        return ("R04_NP", "北角/太古/西湾河", 1375, 21, 30)
    if any(x in s_hma for x in ["太古城", "筲箕湾"]) and any(x in s_est for x in ["太古城", "耀东", "兴东", "天悦"]):
        return ("R03_TKS", "北角/太古/西湾河", 1445, 24, 34)
    if any(x in s_hma for x in ["柴湾", "小西湾", "杏花"]):
        return ("R01_SSW", "北角/太古/西湾河", 1605, 27, 38)
    if any(x in s_hma for x in ["鰂鱼涌", "太古城", "康怡", "西湾河", "筲箕湾"]):
        return ("R02_SWH", "北角/太古/西湾河", 1445, 24, 34)
    if "港岛南岸" in s_est or "黄竹坑" in s_hma or any(x in s_hma for x in ["海怡", "鸭脷洲"]):
        fee = 1605 if ("港岛南岸" in s_est or "黄竹坑" in s_hma) else 1540
        return ("R11_ALC", "南区海怡", fee, 25, 28)
    if db == "南區" or any(x in s_hma for x in ["香港仔", "薄扶林", "置富", "田湾", "华富", "华贵"]):
        return ("R12_POK", "南区海怡", 1495, 24, 32)
    return None
    if any(x in s_hma for x in ["西半山", "中半山"]) or any(x in s_est for x in ["坚道", "罗便臣道", "西摩道", "干德道", "般咸道"]):
        return ("WEST", "西半山/般咸道", 1120, 8, 21)
    if any(x in s_hma for x in ["上环", "中环"]):
        return ("CW", "上环/荷李活道", 1120, 10, 17)
    if any(x in s_hma for x in ["西营盘", "石塘咀", "坚尼地城", "西环"]):
        return ("CW", "西营盘/石塘咀", 1120, 13, 17)
    if any(x in s_hma for x in ["湾仔", "铜锣湾", "大坑", "跑马地", "天后"]):
        return ("WC", "湾仔/大坑/天后", 1235, 17, 26)
    if any(x in s_hma for x in ["北角", "炮台山", "北角半山"]):
        return ("NP", "北角/太古/西湾河", 1375, 21, 34)
    if any(x in s_hma for x in ["鰂鱼涌", "太古城", "康怡", "西湾河", "筲箕湾", "杏花", "柴湾", "小西湾"]):
        return ("EAST", "北角/太古/西湾河", 1445, 25, 38)
    if "港岛南岸" in s_est or "黄竹坑" in s_hma:
        return ("SOUTH", "黄竹坑上盖", 1605, 24, 27)
    if db == "南區" or any(x in s_hma for x in ["海怡", "鸭脷洲", "香港仔", "薄扶林", "置富", "田湾"]):
        return ("SOUTH", "黄竹坑/南区", 1495, 26, 34)
    return None


def main():
    now_iso = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    print(f"[{now_iso}] Starting full-web rental scan...")

    prev_data = {}
    if os.path.exists(LIVE_JSON_PATH):
        try:
            prev_data = json.load(open(LIVE_JSON_PATH, "r", encoding="utf-8"))
        except Exception:
            prev_data = {}

    prev_new_map = {it["starKey"]: it for it in prev_data.get("newListings", []) if "starKey" in it}
    base_items = extract_base_listings_from_html(INDEX_HTML_PATH)
    base_star_keys = {it["starKey"] for it in base_items}
    print(f"Loaded {len(base_items)} unique base listings from index.html")

    # 1. Fetch ALL CentaNet HK Island (4-HK) + Kowloon (4-KL)
    tasks = [("4-HK", off) for off in range(0, 1700, 100)] + [("4-KL", off) for off in range(0, 2300, 100)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        pages = list(ex.map(fetch_centa_page, tasks))

    hk_posts = [it for pg in pages[:17] for it in pg]
    kl_posts = [it for pg in pages[17:] for it in pg]
    all_centa = hk_posts + kl_posts
    print(f"Fetched CentaNet live posts: HK={len(hk_posts)}, KL={len(kl_posts)}")

    live_by_ref = {}
    live_by_sk = {}
    for p in all_centa:
        ref = (p.get("refNo") or "").strip()
        durl = (p.get("detailUrl") or "").strip()
        rent = int((p.get("priceInfo") or {}).get("rent") or 0)
        if ref:
            live_by_ref[ref.upper()] = p
        if durl:
            live_by_sk[get_star_key(durl)] = p

    # 2. Check off-market & price updates on base_items + prev_new_map
    off_market_keys = []
    price_updates = {}

    # Safety guard: only mark CentaNet off-market if feed actually returned healthy data (>500 posts)
    centa_feed_healthy = len(hk_posts) > 500 and len(kl_posts) > 500

    centa_missing_candidates = []
    hse_candidates = []

    all_tracked = list(base_items) + [
        {"id": it.get("id", ""), "rent": it.get("rent", 0), "url": it.get("url", ""), "starKey": sk}
        for sk, it in prev_new_map.items()
        if sk not in base_star_keys
    ]

    for item in all_tracked:
        sk = item["starKey"]
        url = item["url"]
        if "centanet.com" in url and not url.endswith("/list/rent"):
            m_ref = re.search(r"_([A-Za-z0-9]+)(?:\?|$)", url)
            ref = m_ref.group(1).upper() if m_ref else ""
            hit = live_by_sk.get(sk) or (live_by_ref.get(ref) if ref else None)
            if hit:
                new_r = int((hit.get("priceInfo") or {}).get("rent") or 0)
                if new_r and new_r != item["rent"]:
                    price_updates[sk] = new_r
            elif centa_feed_healthy and ref:
                centa_missing_candidates.append((sk, ref))
        elif "28hse.com" in url or "squarefoot.com" in url:
            hse_candidates.append((sk, url))

    # Double-verify CentaNet missing candidates
    for sk, ref in centa_missing_candidates:
        if not verify_centa_ref_alive(ref):
            off_market_keys.append(sk)
        time.sleep(0.15)

    # Check 28Hse candidates in parallel
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        alive_flags = list(ex.map(lambda x: check_28hse_alive(x[1]), hse_candidates))
    for (sk, _), alive in zip(hse_candidates, alive_flags):
        if not alive:
            off_market_keys.append(sk)

    print(f"Verified off-market count: {len(off_market_keys)}, rent updates: {len(price_updates)}")

    # 3. Discover brand-new high-value listings on Olympic Station & HK Island!
    discovered = {}

    # 3A. Olympic Station new listings (with helper room / 3BR / >=500sqft 2BR near MTR)
    oly_estates = ("維港灣", "柏景灣", "帝柏海灣", "君匯港", "浪澄灣", "凱帆軒", "港灣豪庭", "海桃灣", "帝峰", "帝峯", "奧柏", "一號銀海", "利奧坊")
    for p in kl_posts:
        durl = (p.get("detailUrl") or "").strip()
        if not durl:
            continue
        sk = get_star_key(durl)
        if sk in base_star_keys:
            continue
        sc = p.get("scope") or {}
        hma = sc.get("hma") or ""
        raw_name = ("%s %s %s" % (p.get("bigEstateName") or "", p.get("estateName") or "", p.get("buildingName") or "")).strip()
        if hma not in ("奧運站", "大角咀"):
            continue
        if not any(k in raw_name for k in oly_estates):
            continue
        rent = int((p.get("priceInfo") or {}).get("rent") or 0)
        size = int((p.get("areaInfo") or {}).get("nSize") or 0)
        beds = int(p.get("bedroomCount") or 0)
        age = int(p.get("buildingAge") if p.get("buildingAge") is not None else 25)
        if not (21000 <= rent <= 35500):
            continue
        if not (beds >= 3 or (beds == 2 and size >= 500)):
            continue
        dl = p.get("displayLabel") or {}
        mtrs = (dl.get("nearbyFacilities") or {}).get("mtrLabels") or []
        oly_walk = 7
        for m in mtrs:
            if "奧運" in (m.get("name") or ""):
                oly_walk = int(m.get("walkMinutes") or 7)
                break
        if oly_walk > 10:
            continue
        gm = p.get("gMap") or {}
        if not gm.get("lat") or not gm.get("lng"):
            continue
        ref = p.get("refNo") or ""
        l2 = t2s_basic((p.get("displayText") or {}).get("addr", {}).get("line2", ""))
        sname = t2s_basic(raw_name)
        saddr = t2s_basic(p.get("address") or "奥运站片区")
        tier = "N" if rent > 33000 else ("B3" if beds >= 3 else "C")
        oly_modes = ["olympic"]
        if beds >= 3 and rent <= 33000:
            oly_modes.append("helper")
        discovered[sk] = {
            "id": f"new-oly-{ref}",
            "starKey": sk,
            "modes": oly_modes,
            "name": f"{sname}（{l2 or str(beds)+'房'}）",
            "zone": "九龙奥运站",
            "addr": f"奥运 {saddr}（距奥运站步行约{oly_walk}分钟）",
            "lng": float(gm["lng"]),
            "lat": float(gm["lat"]),
            "routeId": "R06_CH",
            "stopName": "奥运站→香港站接⑥车$1,120校车",
            "mtrWalk": oly_walk,
            "rooms": f"正{beds}房" if beds >= 3 else f"大{beds}房",
            "helperType": "独立有窗第3房住菲佣" if beds >= 3 else f"{size}呎阔绰两房梗厨",
            "size": size,
            "age": age,
            "rent": rent,
            "busFee": 1120,
            "schoolMins": 15 + oly_walk,
            "olyRank": 12,
            "olyTier": tier,
            "olyBadge": "正3房新上架" if beds >= 3 else f"{size}呎大2房新盘",
            "schoolDesc": f"<strong>步行{oly_walk}分进奥运站→东涌线2站5分香港站→接$1,120官方校车</strong>",
            "wkMins": 8 + oly_walk,
            "wkDesc": f"<span class='commute-fast'>{8 + oly_walk}分到西九龙站</span>：奥运站东涌线1站2分直达九龙站",
            "portal": "中原地产",
            "agency": f"中原实时新盘 {ref}",
            "url": durl,
            "isNew": True,
            "firstSeenAt": prev_new_map.get(sk, {}).get("firstSeenAt", now_iso),
        }

    # 3B. HK Island new high-CP listings (Helper 3BR <=$33k & Dual/SchoolOnly 2BR <=$29.5k <=18yr)
    for p in hk_posts:
        durl = (p.get("detailUrl") or "").strip()
        if not durl:
            continue
        sk = get_star_key(durl)
        if sk in base_star_keys:
            continue
        sc = p.get("scope") or {}
        hma = sc.get("hma") or ""
        db = sc.get("db") or ""
        raw_name = ("%s %s %s" % (p.get("bigEstateName") or "", p.get("estateName") or "", p.get("buildingName") or "")).strip()
        rinfo = route_info_for_hk_island(hma, db, raw_name)
        if not rinfo:
            continue
        route_id, zone_name, bus_fee, sch_mins, wk_mins = rinfo
        rent = int((p.get("priceInfo") or {}).get("rent") or 0)
        size = int((p.get("areaInfo") or {}).get("nSize") or 0)
        beds = int(p.get("bedroomCount") or 0)
        age = int(p.get("buildingAge") if p.get("buildingAge") is not None else 30)
        gm = p.get("gMap") or {}
        if not gm.get("lat") or not gm.get("lng"):
            continue

        modes = []
        # Respect <= 45yr building age rule across HK Island
        if age > 45:
            continue
        # Helper-friendly 3BR on HK Island <= $32,500
        if beds >= 3 and size >= 480 and 21000 <= rent <= 32500:
            modes.append("helper")
            if wk_mins <= 27:
                modes.append("helperDual")
        # Semi-new 2BR <= $29,000 and age <= 16yr
        if beds == 2 and size >= 380 and age <= 16 and 22000 <= rent <= 29000:
            modes.append("schoolOnly")
            if wk_mins <= 27:
                modes.append("dual")

        if not modes:
            continue

        ref = p.get("refNo") or ""
        l2 = t2s_basic((p.get("displayText") or {}).get("addr", {}).get("line2", ""))
        sname = t2s_basic(raw_name)
        saddr = t2s_basic(p.get("address") or hma)
        hd_zone = (
            "西半山/中上环" if zone_name in ("西半山/般咸道", "上环/荷李活道")
            else ("西营盘/石塘咀" if zone_name == "西营盘/石塘咀" else ("黄竹坑上盖" if zone_name == "黄竹坑上盖" else "湾仔"))
        )

        discovered[sk] = {
            "id": f"new-hk-{ref}",
            "starKey": sk,
            "modes": modes,
            "name": f"{sname}（{l2 or str(beds)+'房'}）",
            "zone": zone_name,
            "hdZone": hd_zone,
            "addr": f"{t2s_basic(hma)} {saddr}",
            "lng": float(gm["lng"]),
            "lat": float(gm["lat"]),
            "routeId": route_id,
            "stopName": f"{t2s_basic(hma)}校车站",
            "rooms": f"正{beds}房" if beds >= 3 else f"{beds}房",
            "helperType": "独立有窗第3房住菲佣" if beds >= 3 else f"{size}呎两房",
            "size": size,
            "age": age,
            "rent": rent,
            "busFee": bus_fee,
            "schoolMins": sch_mins,
            "inDual": "dual" in modes,
            "hdRank": 10, "helperRank": 12, "schoolRank": 15, "dualRank": 12,
            "hdTier": "B3" if beds >= 3 else "C",
            "helperTier": "B3" if beds >= 3 else "C",
            "schoolTier": "A" if age <= 12 else "B",
            "dualTier": "A" if wk_mins <= 20 else "M",
            "hdBadge": "全网新抓3房",
            "helperBadge": "全网新抓3房",
            "schoolBadge": f"{age}年新盘上架",
            "dualBadge": f"{age}年新盘上架",
            "schoolDesc": f"<strong>对应片区校车接送（${bus_fee:,}/月 · 约{sch_mins}分钟到圣心）</strong>",
            "wkMins": wk_mins,
            "wkDesc": f"约{wk_mins}分钟到香港西九龙高铁站",
            "portal": "中原地产",
            "agency": f"中原实时新盘 {ref}",
            "url": durl,
            "isNew": True,
            "firstSeenAt": prev_new_map.get(sk, {}).get("firstSeenAt", now_iso),
        }

    # Preserve any previously discovered new listings so starred ones are NEVER lost even if off-market!
    for sk, old_it in prev_new_map.items():
        if sk not in discovered and sk not in base_star_keys and old_it.get("age", 30) <= 45:
            discovered[sk] = old_it

    # Balanced quota: up to 8 Olympic new listings + up to 16 HK Island new listings (plus all previously tracked <=45yr)
    oly_cands = sorted(
        [x for x in discovered.values() if "olympic" in x.get("modes", [])],
        key=lambda x: (x.get("rent", 99999) + x.get("busFee", 0), x.get("mtrWalk", 99)),
    )
    hk_cands = sorted(
        [x for x in discovered.values() if "olympic" not in x.get("modes", [])],
        key=lambda x: (x.get("rent", 99999) + x.get("busFee", 0), x.get("age", 99)),
    )
    kept_map = {}
    for it in oly_cands[:8] + hk_cands[:16]:
        kept_map[it["starKey"]] = it
    for sk, old_it in prev_new_map.items():
        if old_it.get("age", 30) <= 45 and sk not in base_star_keys:
            kept_map[sk] = discovered.get(sk, old_it)
    kept_new = list(kept_map.values())

    out_payload = {
        "updatedAt": now_iso,
        "scannedTotal": len(all_centa) + len(hse_candidates),
        "offMarketKeys": sorted(set(off_market_keys)),
        "priceUpdates": price_updates,
        "newListings": kept_new,
    }

    with open(LIVE_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(out_payload, f, ensure_ascii=False, indent=2)

    print(f"Saved {LIVE_JSON_PATH}: newListings={len(kept_new)}, offMarket={len(off_market_keys)}, priceUpdates={len(price_updates)}")


if __name__ == "__main__":
    main()
