#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TiviLite 自动清洗脚本（GitHub Actions 版）
从远程源拉取 M3U → 并发探测 → 过滤（仅1080P、排除4K/外语/少数民族语/非直播/购物）
→ 分类（央视/卫视/地方）→ 同台最多2个最快源 → 输出 playlist.m3u
"""

import urllib.request
import urllib.error
import time
import concurrent.futures
import re
import sys

SOURCE_URL = "http://www.cdnas.asia:40090/u/y26o10f2/m3u"
OUTPUT_FILE = "playlist.m3u"
TIMEOUT_SECONDS = 3.0
MAX_WORKERS = 16
MAX_PER_STATION = 2

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.yangshipin.cn/",
    "Accept": "*/*",
    "Connection": "close",
}

# ---------- 分类关键词 ----------
CCTV_KEYWORDS = ("cctv", "中央", "央视")
SATELLITE_PATTERN = re.compile(
    r"(卫视|湖南|浙江|江苏|东方|北京|安徽|山东|广东|深圳|天津|重庆|四川|湖北|"
    r"福建|江西|河南|河北|辽宁|吉林|黑龙江|山西|陕西|甘肃|青海|宁夏|新疆|"
    r"内蒙古|广西|云南|贵州|海南|西藏|厦门|延边|兵团|农林|东南|海峡|三沙|南方)"
)

# ---------- 屏蔽关键词 ----------
FOREIGN_KEYWORDS = (
    "english", "news", "cgtn", "外语", "英语", "日语", "韩语",
    "russia", "france", "germany", "spain", "arabic", "korean", "japanese",
    "nhk", "bbc", "cnn", "dw", "tv5", "arirang", "kbs", "sbs", "mbc",
    "voa", "rfi", "abc", "cbs", "nbc", "fox", "bloomberg", "euronews",
    "al jazeera", "半岛", "凤凰", "phoenix", "tvb", "atv",
    "discovery", "national geographic", "nat geo", "hbo", "cinemax",
)

MINORITY_KEYWORDS = (
    "维吾尔", "维语", "哈萨克", "哈语", "蒙古语", "蒙语", "藏语", "藏文",
    "朝鲜语", "朝语", "壮语", "苗语", "彝语", "傣语", "景颇", "傈僳",
    "拉祜", "佤语", "纳西", "布依", "侗语", "瑶语", "白语",
    "uyghur", "kazakh", "mongolian", "tibetan",
)

# 非直播内容（点播/剧集/短视频等）
NON_LIVE_KEYWORDS = (
    "点播", "电影", "剧集", "剧场", "电视剧", "网剧", "短剧",
    "短视频", "动画", "动漫", "综艺", "纪录片", "微电影",
    "预告", "花絮", "片段", "剪辑", "合集", "精选",
    "更新时间", "推荐", "热门", "排行", "榜单",
    "社交清算", "大唐妖探",
)

# 购物频道
SHOPPING_KEYWORDS = (
    "购物", "导购", "电视购物", "商城", "优选", "特卖", "折扣",
    "shopping", "shop", "home shopping", "qvc", "hsn",
    "快乐购", "央广购物", "环球购物", "风尚购物", "家有购物",
    "优购物", "好享购", "聚鲨", "七星购物", "家家购物",
)

# 分辨率
RES_4K_KEYWORDS = ("4k", "2160p", "2160", "uhd", "ultra hd", "超高清")
RES_1080_KEYWORDS = ("1080p", "1080i", "1080", "fhd", "full hd")


def fetch_m3u_text(url, timeout=10):
    req = urllib.request.Request(url, headers=HEADERS, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="ignore")


def parse_m3u_text(text):
    channels = []
    pending_name = None
    pending_group = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            m = re.search(r",(.+)$", line)
            pending_name = m.group(1).strip() if m else "Unknown"
            gm = re.search(r'group-title="([^"]*)"', line)
            pending_group = gm.group(1).strip() if gm else ""
        elif line.startswith("#"):
            continue
        else:
            if pending_name is not None:
                channels.append((pending_name, line, pending_group))
                pending_name = None
                pending_group = ""
    return channels


def detect_resolution_from_m3u8(text):
    matches = re.findall(r"RESOLUTION=(\d+)x(\d+)", text)
    if not matches:
        return None
    best = max(matches, key=lambda x: int(x[1]))
    return int(best[0]), int(best[1])


def classify_channel(name, group=""):
    text = (name + " " + group).lower()
    if any(k in text for k in CCTV_KEYWORDS):
        return "央视"
    if SATELLITE_PATTERN.search(text):
        return "卫视"
    return "地方"


def is_foreign(name, group=""):
    text = (name + " " + group).lower()
    return any(k in text for k in FOREIGN_KEYWORDS)


def is_minority(name, group=""):
    text = (name + " " + group).lower()
    return any(k in text for k in MINORITY_KEYWORDS)


def is_non_live(name, group=""):
    text = (name + " " + group).lower()
    return any(k in text for k in NON_LIVE_KEYWORDS)


def is_shopping(name, group=""):
    text = (name + " " + group).lower()
    return any(k in text for k in SHOPPING_KEYWORDS)


def normalize_station(name):
    s = re.sub(r"(高清|超清|标清|蓝光|HD|FHD|4K|UHD|\d+)$", "", name, flags=re.I)
    s = re.sub(r"[\s\-_]+", "", s)
    return s.strip().lower()


def test_stream(channel_name, url, group=""):
    start_time = time.time()
    try:
        req = urllib.request.Request(url, headers=HEADERS, method="GET")
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                return (channel_name, url, False, 0, f"HTTP {response.status}", None)
            chunk = response.read(1024)
            latency_ms = int((time.time() - start_time) * 1000)
            if not chunk:
                return (channel_name, url, False, latency_ms, "空响应体", None)
            ctype = (response.headers.get("Content-Type") or "").lower()
            head = chunk.lstrip()
            is_m3u8 = "mpegurl" in ctype or url.lower().split("?")[0].endswith(".m3u8")
            if is_m3u8:
                if not head.startswith(b"#EXTM3U"):
                    return (channel_name, url, False, latency_ms, "非法 m3u8", None)
                try:
                    full = chunk + response.read(8192)
                    res = detect_resolution_from_m3u8(full.decode("utf-8", errors="ignore"))
                except Exception:
                    res = None
                return (channel_name, url, True, latency_ms, "OK", res)
            if url.lower().split("?")[0].endswith(".mp4"):
                return (channel_name, url, False, latency_ms, "mp4 点播非直播", None)
            return (channel_name, url, True, latency_ms, "OK", None)
    except urllib.error.HTTPError as e:
        return (channel_name, url, False, 0, f"HTTPError {e.code}", None)
    except urllib.error.URLError as e:
        return (channel_name, url, False, 0, f"URLError {e.reason}", None)
    except Exception as e:
        return (channel_name, url, False, 0, f"Err {type(e).__name__}", None)


def passes_quality_filter(name, group, resolution):
    text = (name + " " + group).lower()

    # 0. 非直播内容
    if is_non_live(name, group):
        return False, "非直播内容"
    # 1. 购物频道
    if is_shopping(name, group):
        return False, "购物频道"
    # 2. 外语 / 少数民族语
    if is_foreign(name, group):
        return False, "外语"
    if is_minority(name, group):
        return False, "少数民族语"
    # 3. 4K / 低清
    if any(k in text for k in RES_4K_KEYWORDS):
        return False, "4K/超高清"
    if any(k in text for k in ("720", "576", "480", "360", "标清")):
        return False, "低于1080P"
    # 4. 实际分辨率
    if resolution:
        h = resolution[1]
        if h >= 2160:
            return False, f"4K({h}p)"
        if h < 1080:
            return False, f"低于1080P({h}p)"
        return True, f"1080P({h}p)"
    # 5. 名称标注
    if any(k in text for k in RES_1080_KEYWORDS):
        return True, "名称标注1080P"
    return True, "未标注分辨率(保留)"


def write_m3u(path, results):
    alive = [r for r in results if r[2]]
    by_station = {}
    for r in alive:
        name = r[0]
        key = normalize_station(name)
        by_station.setdefault(key, []).append(r)

    final = []
    for key, lst in by_station.items():
        lst.sort(key=lambda x: x[3])
        final.extend(lst[:MAX_PER_STATION])

    categories = {"央视": [], "卫视": [], "地方": []}
    for r in final:
        name, url, _, latency_ms, note, res, group = r
        categories[classify_channel(name, group)].append(r)

    with open(path, "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for cat in ("央视", "卫视", "地方"):
            items = sorted(categories[cat], key=lambda x: x[3])
            if not items:
                continue
            f.write(f"\n# ===== {cat} =====\n")
            for name, url, _, latency_ms, note, res, group in items:
                f.write(f'#EXTINF:-1 tvg-name="{name}" group-title="{cat}",{name}\n')
                f.write(f"{url}\n")

    total = sum(len(v) for v in categories.values())
    return total, {k: len(v) for k, v in categories.items()}


def main():
    print(f"[*] 从远程源读取: {SOURCE_URL}")
    try:
        text = fetch_m3u_text(SOURCE_URL)
    except Exception as e:
        print(f"[!] 拉取源失败: {e}")
        sys.exit(1)

    channels = parse_m3u_text(text)
    if not channels:
        print("[!] 未解析到任何频道")
        sys.exit(1)

    print(f"[*] 共解析 {len(channels)} 个频道，开始并发探测...")
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = [ex.submit(test_stream, name, url, group) for name, url, group in channels]
        for i, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            r = fut.result()
            name, url, alive, latency_ms, note, res = r
            group = next((g for n, u, g in channels if n == name and u == url), "")
            if not alive:
                print(f"[{i:3d}/{len(channels)}] ✘ {name} ({note})")
                continue
            ok, reason = passes_quality_filter(name, group, res)
            if not ok:
                print(f"[{i:3d}/{len(channels)}] ✘ {name} (过滤: {reason})")
                continue
            print(f"[{i:3d}/{len(channels)}] ✔ {name} ({reason}, {latency_ms}ms)")
            results.append((name, url, True, latency_ms, note, res, group))

    total, counts = write_m3u(OUTPUT_FILE, results)
    print(f"\n[*] 完成：通过过滤 {total} 个，已写入 {OUTPUT_FILE}")
    print(f"[*] 分类: 央视 {counts['央视']} / 卫视 {counts['卫视']} / 地方 {counts['地方']}")


if __name__ == "__main__":
    main()
