# -*- coding: utf-8 -*-
"""本地数据归档：`data/YYYYMMDD/` 下按日期存放每日产物。

不引数据库，全部是本地 JSON / TXT：
  data/20261221/scan_0930_开盘扫描.json    每次扫描的三级名单 + 大盘
  data/20261221/push_0930_day.txt          实际推送出去的正文（便于事后核对）
  data/20261221/review_1800.json           当日复盘明细
  data/20261221/summary_1505.json          收盘汇总（涨跌家数、各档数量）

老的 `out/snapshots/` 会在启动时一次性搬进对应日期目录（`migrate_legacy`）。
保留天数由 config.json 的 `data_keep_days` 控制（默认 400）。
"""
import json
import os
import re
import shutil
import time

BASE = os.path.dirname(os.path.abspath(__file__))
ILLEGAL = re.compile(r'[\\/:*?"<>|\s]+')


def _read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:  # noqa: BLE001
        return default


def _cfg():
    return _read(os.path.join(BASE, "config.json"), {})


def root(cfg=None):
    cfg = cfg if isinstance(cfg, dict) else _cfg()
    d = (cfg.get("data_dir") or "data").strip() or "data"
    return d if os.path.isabs(d) else os.path.join(BASE, d)


def day_dir(date_str=None, cfg=None):
    ds = date_str or time.strftime("%Y%m%d")
    path = os.path.join(root(cfg), ds)
    os.makedirs(path, exist_ok=True)
    return path


def _safe(text):
    return ILLEGAL.sub("", str(text))[:24]


def _unique(path):
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    i = 2
    while os.path.exists(f"{stem}_{i}{ext}"):
        i += 1
    return f"{stem}_{i}{ext}"


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        fp.write(text)
    os.replace(tmp, path)


def _path(kind, ext, date_str=None, note="", hhmm=None, cfg=None):
    hhmm = hhmm or time.strftime("%H%M")
    name = f"{kind}_{hhmm}"
    if note:
        name += f"_{_safe(note)}"
    return _unique(os.path.join(day_dir(date_str, cfg), name + ext))


def save_json(kind, obj, date_str=None, note="", hhmm=None, cfg=None):
    path = _path(kind, ".json", date_str, note, hhmm, cfg)
    _atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2))
    prune(cfg)
    return path


def save_text(kind, text, date_str=None, note="", hhmm=None, cfg=None):
    path = _path(kind, ".txt", date_str, note, hhmm, cfg)
    _atomic_write(path, text)
    prune(cfg)
    return path


def list_day(date_str=None, cfg=None):
    d = os.path.join(root(cfg), date_str or time.strftime("%Y%m%d"))
    if not os.path.isdir(d):
        return []
    return sorted(os.listdir(d))


def prune_reports(cfg=None, keep_days=30, recent_days=7, out_dir=None):
    """清 `out/scan_*.json|html` 报告堆积（2026-12-22 加）。

    背景：每次扫描（含手点刷新）都会在 out/ 生成一对 `scan_<级别>_YYYYMMDD_HHMM.json/html`，
    盘中一天能出 30–60 对；此前**没有任何清理策略**（`data_keep_days` 只管 `data/` 归档）。
    实测 2026-12-22 一天就堆到 131 对 / 2.8 MB，一年上万文件，"最近报告"越来越难找。

    保留规则（按"信息密度"而不是只按天数）：
    - 最近 `recent_days` 天：**同一小时内只留最后一对**（15 分钟一次的报告里，
      同小时的差异通常只是报价跳动；一小时内留一份就够回看演变）
    - `recent_days`–`keep_days` 天：每天只留最后一对
    - 超过 `keep_days` 天：删

    返回 {kept, removed, mb, days_total}。
    """
    cfg = cfg if isinstance(cfg, dict) else _cfg()
    d = out_dir or os.path.join(BASE, "out")
    if not os.path.isdir(d):
        return {"kept": 0, "removed": 0, "mb": 0.0, "days_total": 0}
    keep_days = int(keep_days if keep_days is not None else cfg.get("report_keep_days", 30))
    recent_days = max(0, min(int(recent_days), keep_days))   # 近日窗口不能超过总保留窗口
    files = [f for f in os.listdir(d) if re.match(r"scan_[a-z0-9]+_\d{8}_\d{4}\.(json|html)$", f)]
    by_day = {}
    for f in files:
        day = re.search(r"_(\d{8})_\d{4}\.", f).group(1)
        by_day.setdefault(day, []).append(f)

    days = sorted(by_day)
    removed, freed, kept = 0, 0, 0
    for idx, day in enumerate(days):
        age = len(days) - 1 - idx                      # 0=最新一天
        group = sorted(by_day[day])
        if age < recent_days:
            budget = None                              # 按小时留一对
        elif age < keep_days:
            budget = 1                                 # 每天留一对
        else:
            budget = 0                                 # 全删
        if budget == 0:
            keep_set = set()
        elif budget == 1:
            keep_set = set([f for f in group if f.endswith(".json")][-1:]
                           + [f for f in group if f.endswith(".html")][-1:])
        else:
            by_hour = {}
            for f in group:
                hour = re.search(r"_(\d{8})_(\d{2})\d{2}\.", f).group(2)
                by_hour.setdefault(hour, []).append(f)
            keep_set = set()
            for hs in by_hour.values():
                hs.sort()
                keep_set |= set([f for f in hs if f.endswith(".json")][-1:]
                                + [f for f in hs if f.endswith(".html")][-1:])
        for f in group:
            if f in keep_set:
                kept += 1
                continue
            try:
                p = os.path.join(d, f)
                sz = os.path.getsize(p)
                os.remove(p)
                removed += 1
                freed += sz
            except OSError:
                pass
    return {"kept": kept, "removed": removed, "mb": round(freed / 1048576, 2),
            "days_kept": keep_days, "days_total": len(days)}


def prune(cfg=None, keep_days=None):
    """按目录名（YYYYMMDD）删掉过期日期目录。"""
    cfg = cfg if isinstance(cfg, dict) else _cfg()
    keep = int(keep_days or cfg.get("data_keep_days", 400))
    r = root(cfg)
    if not os.path.isdir(r):
        return []
    days = [n for n in os.listdir(r) if re.fullmatch(r"\d{8}", n)]
    days.sort()
    removed = []
    for name in days[:-keep] if len(days) > keep else []:
        try:
            shutil.rmtree(os.path.join(r, name))
            removed.append(name)
        except OSError:
            pass
    return removed


def migrate_legacy(cfg=None):
    """把 out/snapshots/YYYYMMDD_HHMM_标签.json 搬进 data/YYYYMMDD/scan_HHMM_标签.json。"""
    cfg = cfg if isinstance(cfg, dict) else _cfg()
    src = os.path.join(BASE, "out", "snapshots")
    if not os.path.isdir(src):
        return 0
    moved = 0
    for name in sorted(os.listdir(src)):
        m = re.fullmatch(r"(\d{8})_(\d{4})_(.+)\.json", name)
        if not m:
            continue
        date_str, hhmm, label = m.groups()
        dst_dir = os.path.join(root(cfg), date_str)
        os.makedirs(dst_dir, exist_ok=True)
        dst = os.path.join(dst_dir, f"scan_{hhmm}_{_safe(label)}.json")
        if os.path.exists(dst):
            os.remove(os.path.join(src, name))
            continue
        try:
            shutil.move(os.path.join(src, name), dst)
            moved += 1
        except OSError:
            pass
    return moved


def stats(cfg=None):
    r = root(cfg)
    days, files, size = 0, 0, 0
    if os.path.isdir(r):
        for name in os.listdir(r):
            d = os.path.join(r, name)
            if not (os.path.isdir(d) and re.fullmatch(r"\d{8}", name)):
                continue
            days += 1
            for f in os.listdir(d):
                fp = os.path.join(d, f)
                if os.path.isfile(fp):
                    files += 1
                    size += os.path.getsize(fp)
    return {"root": r, "days": days, "files": files, "mb": round(size / 1048576, 1)}


# ---------- K 线快照 ----------
# 每日收盘后把"当天用到的 K 线"落一份，供事后复盘（只看当时手里的数据，不被后来的复权重写）。
# 只存入选标的 + 已购/观望，不存全市场：全市场 3380 只 × 3 周期 ≈ 47MB/天，一年 12GB。
ARCHIVE_DIR = "_archive"


def save_kline(snap, date_str=None, hhmm=None, note="", cfg=None):
    """snap = {sym: {period: [bars]}}，落成 data/YYYYMMDD/kline_HHMM.json。"""
    if not snap:
        return None
    hhmm = hhmm or time.strftime("%H%M")
    name = f"kline_{hhmm}" + (f"_{_safe(note)}" if note else "") + ".json"
    path = _unique(os.path.join(day_dir(date_str, cfg), name))
    _atomic_write(path, json.dumps(snap, ensure_ascii=False, separators=(",", ":")))
    return path


def _days_before(months):
    """三个月前的今天（简单按月回退，取 1 号以便整月归档）。"""
    t = time.localtime()
    y, m = t.tm_year, t.tm_mon - months
    while m <= 0:
        m += 12
        y -= 1
    return f"{y:04d}{m:02d}01"


def archive_old_kline(months=3, cfg=None):
    """把 N 个月前的 kline_*.json 打进 data/_archive/kline_YYYYMM.zip，压完删原文件。

    返回 {'zips': [...], 'files': n, 'removed': n}
    """
    import zipfile

    cfg = cfg if isinstance(cfg, dict) else _cfg()
    cutoff = _days_before(months)
    r = root(cfg)
    if not os.path.isdir(r):
        return {"zips": [], "files": 0, "removed": 0}
    adir = os.path.join(r, ARCHIVE_DIR)
    os.makedirs(adir, exist_ok=True)

    buckets = {}
    for name in sorted(os.listdir(r)):
        if not (re.fullmatch(r"\d{8}", name) and name < cutoff):
            continue
        d = os.path.join(r, name)
        files = [f for f in os.listdir(d) if f.startswith("kline_") and f.endswith(".json")]
        if files:
            buckets[name] = files

    zips, total, removed = [], 0, 0
    by_month = {}
    for day, files in buckets.items():
        by_month.setdefault(day[:6], []).append((day, files))
    for ym, groups in sorted(by_month.items()):
        zpath = os.path.join(adir, f"kline_{ym}.zip")
        with zipfile.ZipFile(zpath, "a", zipfile.ZIP_DEFLATED) as zf:
            have = set(zf.namelist())
            for day, files in groups:
                for f in files:
                    arc = f"{day}/{f}"
                    if arc in have:
                        continue
                    zf.write(os.path.join(r, day, f), arc)
                    total += 1
        try:
            with zipfile.ZipFile(zpath) as zf:
                bad = zf.testzip()
        except Exception:  # noqa: BLE001
            bad = "open-failed"
        if bad:
            continue  # 压缩包有问题就不删原文件
        for day, files in groups:
            for f in files:
                try:
                    os.remove(os.path.join(r, day, f))
                    removed += 1
                except OSError:
                    pass
        zips.append(zpath)
    return {"zips": zips, "files": total, "removed": removed}


def kline_stats(cfg=None):
    """kline 快照占了多少空间、有多少个压缩包。"""
    r = root(cfg)
    files = size = 0
    if os.path.isdir(r):
        for name in os.listdir(r):
            d = os.path.join(r, name)
            if not (os.path.isdir(d) and re.fullmatch(r"\d{8}", name)):
                continue
            for f in os.listdir(d):
                if f.startswith("kline_") and f.endswith(".json"):
                    fp = os.path.join(d, f)
                    files += 1
                    size += os.path.getsize(fp)
    adir = os.path.join(r, ARCHIVE_DIR)
    zips = []
    if os.path.isdir(adir):
        for f in sorted(os.listdir(adir)):
            if f.endswith(".zip"):
                fp = os.path.join(adir, f)
                zips.append({"name": f, "mb": round(os.path.getsize(fp) / 1048576, 2)})
    return {"files": files, "mb": round(size / 1048576, 1), "zips": zips}


if __name__ == "__main__":
    import sys

    if "--archive" in sys.argv:
        print(archive_old_kline())
    print(kline_stats())
    print(stats())
