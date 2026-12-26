# -*- coding: utf-8 -*-
"""数据层：全A清单（巨潮）+ 实时快照/日K（腾讯）。纯标准库，无第三方依赖。"""
import gzip
import json
import os
import time
import urllib.request

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
}


def http_get(url, timeout=15, retries=2, referer=None, encoding="utf-8"):
    headers = dict(UA)
    if referer:
        headers["Referer"] = referer
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode(encoding, "ignore")
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i < retries:
                time.sleep(1.5 * (i + 1))
    raise last


def _cache_path(cache_dir, key):
    os.makedirs(cache_dir, exist_ok=True)
    safe = key.replace("/", "_").replace(":", "_")
    return os.path.join(cache_dir, safe + ".json")


def _read_cache(path, ttl):
    if not os.path.exists(path):
        return None
    if ttl is not None and time.time() - os.path.getmtime(path) > ttl:
        return None
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:  # noqa: BLE001
        return None


def _write_cache(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(obj, fp, ensure_ascii=False)
    os.replace(tmp, path)


def load_universe(cache_dir, ttl=86400, include_bj=False, include_star=True,
                  include_chinext=True, exclude_st=True):
    """返回 [{'code','name','market','sym'}]，market 为 sh/sz/bj。

    include_star=False   排除科创板 688（需单独开通权限）
    include_chinext=False 排除创业板 300/301（需单独开通权限）
    include_bj=False     排除北交所
    exclude_st=True      排除 ST/*ST（5% 涨跌幅、退市风险，结构与流动性都不同类）
    """
    path = _cache_path(cache_dir, "universe")
    data = _read_cache(path, ttl)
    if not data:
        txt = http_get("http://www.cninfo.com.cn/new/data/szse_stock.json", timeout=25)
        data = json.loads(txt)
        _write_cache(path, data)

    out = []
    for item in data.get("stockList", []):
        code = str(item.get("code", "")).strip()
        name = str(item.get("zwjc", "")).strip()
        if len(code) != 6 or not code.isdigit():
            continue
        if code[0] == "6":
            market = "sh"
        elif code[0] in "03":
            market = "sz"
        elif code[0] in "48":
            market = "bj"
        else:
            continue
        if market == "bj" and not include_bj:
            continue
        if market == "sh" and code.startswith("688") and not include_star:
            continue
        if market == "sz" and code.startswith(("300", "301")) and not include_chinext:
            continue
        if not name or any(k in name for k in ("退",)):
            continue
        if exclude_st and "ST" in name.upper():
            continue
        out.append({"code": code, "name": name, "market": market, "sym": market + code})
    return out


QUOTE_FIELDS = {
    1: "name", 2: "code", 3: "price", 4: "prev", 5: "open", 6: "vol_hand",
    # 9=买一价 10=买一量（手）：涨停时买一就是封单，投机池用它估封单额
    9: "bid1", 10: "bid1_vol",
    30: "time", 31: "chg", 32: "pct", 33: "high", 34: "low",
    37: "amount_wan", 38: "turnover", 39: "pe", 43: "amplitude",
    44: "float_cap", 45: "total_cap",
    # 46=市净率（腾讯行情第 47 个字段）。实测 sh600089 返回 1.28，与 BPS 14.22 / 价 18.17 吻合。
    # 以前没取，估值只能用价格分位（上限 3 分），等于把"便宜"和"跌得多"混为一谈。
    46: "pb",
    # 49=量比：当天成交相对近 5 日同期的倍数，做 catalyst 的客观代理
    49: "vol_ratio",
}


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def fetch_quotes(symbols, batch=60, retries=2):
    """批量实时快照。symbols: ['sh600515', ...] -> {sym: dict}"""
    result = {}
    for i in range(0, len(symbols), batch):
        chunk = symbols[i:i + batch]
        url = "https://qt.gtimg.cn/q=" + ",".join(chunk)
        try:
            # 腾讯行情接口为 GBK 编码，解错会整片中文乱码
            txt = http_get(url, timeout=12, retries=retries, encoding="gbk")
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 行情批次失败({i}): {exc}")
            continue
        for line in txt.split(";"):
            line = line.strip()
            if "=" not in line or '"' not in line:
                continue
            body = line.split("=", 1)[1].strip().strip('"')
            fields = body.split("~")
            if len(fields) < 46:
                continue
            item = {}
            for idx, key in QUOTE_FIELDS.items():
                val = fields[idx] if idx < len(fields) else ""
                item[key] = val if key in ("name", "code", "time") else _to_float(val)
            # 行情返回的 fields[0] 是市场码：1=沪 / 51=深 / 62=北。未知码直接丢弃，
            # 不要用 else 兜底成 bj（曾把指数和异常行错标成北交所）
            mkt = {"1": "sh", "51": "sz", "62": "bj"}.get(str(fields[0]).strip())
            if not mkt:
                continue
            sym = mkt + item["code"]
            item["sym"] = sym
            item["amount"] = item["amount_wan"] * 1e4  # 元
            result[sym] = item
        time.sleep(0.12)
    return result


def session_ttl(period="day", now=None):
    """K 线缓存多久算过期。

    - 盘中（09:15–15:10）：日线 5 分钟（当根 K 还在长），30 分钟线 2 分钟；
    - 盘后到次日开盘前（15:10–次日 09:15）：6 小时——收盘扫描后到晚上复盘不该反复重拉；
    - 开盘前 4 小时（05:15–09:15）：24 小时——**盘前扫描本来就该用上一交易日的收盘 K 线**，
      以前这里统一 30 分钟，导致每天 9:00 那轮缓存全失效、3124 只全量重拉，首轮要 3–5 分钟。
    """
    import datetime
    now = now or datetime.datetime.now()
    if now.weekday() < 5:
        hm = now.hour * 60 + now.minute
        if 9 * 60 + 15 <= hm <= 15 * 60 + 10:
            if period == "m30":
                return 120
            if period == "day":
                return 300
        if 5 * 60 + 15 <= hm < 9 * 60 + 15:
            return 86400
    return 6 * 3600


def fetch_m30(sym, n=640, cache_dir=None, ttl=120):
    """30 分钟 K（5F 级别判定的基础数据）。

    接口：ifzq.gtimg.cn/appstock/app/kline/mkline?param=<sym>,m30,,<n>
    返回 [时间, 开, 收, 高, 低, 量]，时间为 'YYYYMMDDHHMM'。
    注意：①单只最多只回 640 根（约 80 个交易日 / 4 个月），请求更多也截到 320~640；
         ②这是不复权数据，跨除权日会跳空，判定前需用日线前复权序列核对。
    """
    path = _cache_path(cache_dir, f"m30_{sym}_{n}") if cache_dir else None
    if path:
        cached = _read_cache(path, ttl)
        if cached:
            return cached

    n = max(1, min(int(n), 640))
    urls = [
        f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={sym},m30,,{n}",
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param={sym},m30,,{n}",
    ]
    bars, last_err = [], None
    for attempt, url in enumerate(urls):
        try:
            txt = http_get(url, timeout=12, retries=1, referer="https://gu.qq.com/")
            payload = json.loads(txt)
            node = (payload.get("data") or {}).get(sym) or {}
            arr = node.get("m30") or []
            for row in arr:
                if len(row) < 6:
                    continue
                bars.append({
                    "d": str(row[0]),
                    "o": _to_float(row[1]),
                    "c": _to_float(row[2]),
                    "h": _to_float(row[3]),
                    "l": _to_float(row[4]),
                    "v": _to_float(row[5]),
                })
            if bars:
                break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.2 * (attempt + 1))
    time.sleep(0.06)
    if not bars and last_err:
        raise last_err
    if path and bars:
        _write_cache(path, bars)
    return bars


def fetch_kline(sym, n=320, cache_dir=None, ttl=1800, adjust="qfq", period="day"):
    """日/周/月/30 分钟 K：返回 [{'d','o','c','h','l','v'}] 升序。带备用入口与退避重试。"""
    if period == "m30":
        return fetch_m30(sym, n=n, cache_dir=cache_dir, ttl=ttl)
    path = _cache_path(cache_dir, f"k_{sym}_{period}_{n}_{adjust}") if cache_dir else None
    if path:
        cached = _read_cache(path, ttl)
        if cached:
            return cached

    urls = [
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={sym},{period},,,{n},{adjust}",
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},{period},,,{n},{adjust}",
        f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},{period},,,{n},{adjust}",
    ]
    bars = []
    last_err = None
    for attempt, url in enumerate(urls):
        try:
            txt = http_get(url, timeout=12, retries=1, referer="https://gu.qq.com/")
            payload = json.loads(txt)
            node = (payload.get("data") or {}).get(sym) or {}
            arr = (node.get(f"{adjust}{period}") or node.get(period) or [])
            for row in arr:
                if len(row) < 6:
                    continue
                bars.append({
                    "d": row[0],
                    "o": _to_float(row[1]),
                    "c": _to_float(row[2]),
                    "h": _to_float(row[3]),
                    "l": _to_float(row[4]),
                    "v": _to_float(row[5]),
                })
            if bars:
                break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.2 * (attempt + 1))
    time.sleep(0.06)
    if not bars and last_err:
        raise last_err
    if path and bars:
        _write_cache(path, bars)
    return bars


def index_snapshot():
    """三大指数快照，用于大盘环境判断。"""
    syms = ["sh000001", "sz399001", "sz399006"]
    q = fetch_quotes(syms, batch=10)
    out = []
    alias = {"sh000001": "上证指数", "sz399001": "深证成指", "sz399006": "创业板指"}
    for sym in syms:
        item = q.get(sym)
        if item:
            out.append({
                "name": alias[sym],
                "price": item["price"],
                "pct": item["pct"],
                "amount": item["amount"],
            })
    return out
