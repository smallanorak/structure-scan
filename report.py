# -*- coding: utf-8 -*-
"""输出层：自包含 HTML 报告（无外部依赖，双击即看）。"""
import datetime

CSS = """
:root{--bg:#0f1216;--card:#171c22;--line:#242c36;--txt:#e6edf3;--dim:#8b98a5;
--up:#e5484d;--down:#2f9e44;--gold:#d4a017;--blue:#3b82f6}
*{box-sizing:border-box}
body{margin:0;padding:28px 20px 60px;background:var(--bg);color:var(--txt);
font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.6}
.wrap{max-width:1180px;margin:0 auto}
h1{font-size:20px;margin:0 0 4px;font-weight:600}
.sub{color:var(--dim);font-size:12px;margin-bottom:22px}
.idx{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:24px}
.idx div{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:10px 16px;min-width:150px}
.idx b{display:block;font-size:15px}
.idx span{color:var(--dim);font-size:12px}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:12px;
overflow:hidden;border:1px solid var(--line)}
th,td{padding:9px 10px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
th{background:#1c232b;color:var(--dim);font-weight:500;font-size:12px;text-align:right}
th:first-child,td:first-child{text-align:left}
th:nth-child(2),td:nth-child(2){text-align:left}
tr:last-child td{border-bottom:none}
tbody tr:hover{background:#1b222a}
.p{color:var(--up)}.n{color:var(--down)}
.tag{display:inline-block;padding:1px 7px;border-radius:5px;font-size:12px;
background:#22304a;color:#8fb3ff}
.tag.b3{background:#2a1f12;color:var(--gold)}
.tag.b1{background:#1b2a1f;color:#7ad19a}
.sc{font-weight:600}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:14px 16px;margin-top:14px}
.card h3{margin:0 0 6px;font-size:15px}
.card .row{color:var(--dim);font-size:12px;margin-bottom:6px}
.kv{display:flex;gap:18px;flex-wrap:wrap;font-size:13px;margin:8px 0}
.kv i{color:var(--dim);font-style:normal}
.note{color:var(--dim);font-size:12px;margin-top:26px;border-top:1px solid var(--line);
padding-top:14px}
.empty{padding:30px;text-align:center;color:var(--dim)}
"""


def _cls(v):
    return "p" if v > 0 else ("n" if v < 0 else "")


def _tag(t):
    m = {"三买": "tag b3", "一买": "tag b1", "二买": "tag b3"}
    return f'<span class="{m.get(t, "tag")}">{t}</span>'


def _badge(r):
    """观察区/仅观察必须有明显标记：报告是会被打印出来照做的。"""
    out = []
    if r.get("pending"):
        out.append('<span class="tag" style="border:1px solid #5a451a;color:#d9a441">未确认</span>')
    if r.get("watch_only"):
        out.append('<span class="tag" style="border:1px solid #5a2a2a;color:#e08a8a">仅观察</span>')
    return "".join(out)


def render(payload, path):
    idx = payload.get("index") or []
    rows = payload.get("rows") or []
    when = payload.get("generated_at", "")
    env = payload.get("env_note", "")
    level = payload.get("level") or "短线 · 日线"
    idx_html = "".join(
        f'<div><span>{i["name"]}</span><b class="{_cls(i["pct"])}">{i["price"]:.2f} '
        f'{i["pct"]:+.2f}%</b><span>成交 {i["amount"]/1e8:.0f} 亿</span></div>'
        for i in idx
    )

    if rows:
        body = []
        for i, r in enumerate(rows, 1):
            body.append(
                f'<tr><td>{i}</td><td>{r["name"]}<br><span style="color:#8b98a5;font-size:12px">'
                f'{r["code"]}</span></td>'
                f'<td>{r["price"]:.2f}</td>'
                f'<td class="{_cls(r["pct"])}">{r["pct"]:+.2f}%</td>'
                f'<td>{_tag(r["type"])} {_badge(r)}</td>'
                f'<td>{r["buy_low"]:.2f}</td><td>{r["buy_high"]:.2f}</td>'
                f'<td>{r["stop"]:.2f}</td><td>{r["target"]:.2f}</td>'
                f'<td>{r["vr"]:.2f}</td><td>{r["turnover"]:.1f}%</td>'
                f'<td>{r["amount"]/1e8:.1f}亿</td>'
                f'<td class="sc">{r["score"]}</td></tr>'
            )
        table = (
            '<table><thead><tr><th>#</th><th>名称/代码</th><th>现价</th><th>涨幅</th>'
            '<th>买点</th><th>回抽买</th><th>突破买</th><th>止损</th><th>目标</th>'
            '<th>量比</th><th>换手</th><th>成交额</th><th>评分</th></tr></thead><tbody>'
            + "".join(body) + "</tbody></table>"
        )
        cards = []
        for r in rows[:8]:
            zs_txt = "—" if r["zd"] is None else f'{r["zd"]:.2f}–{r["zg"]:.2f}'
            d = r["detail"]
            cards.append(
                f'<div class="card"><h3>{r["name"]} '
                f'<span style="color:#8b98a5;font-size:13px">{r["code"]}</span> '
                f'{_tag(r["type"])} <span style="color:#d4a017">{r["score"]} 分</span></h3>'
                f'<div class="row">{r["reason"]}</div>'
                f'<div class="kv"><span><i>中枢：</i>{zs_txt}</span>'
                f'<span><i>笔数：</i>{r["bi_count"]}</span>'
                f'<span><i>60日高/低：</i>{r["hi60"]}/{r["lo60"]}</span>'
                f'<span><i>分项：</i>结构 {d["结构"]} · 买点 {d["买点"]} · '
                f'力度 {d["力度"]} · 比价 {d["比价"]}</span></div></div>'
            )
        cards_html = "".join(cards)
    else:
        table = '<div class="empty">今日无符合条件标的，空仓等待。</div>'
        cards_html = ""

    rec_rows = [r for r in rows if not r.get("pending")]
    watch_rows = [r for r in rows if r.get("pending")]
    rec_n = payload.get("rec_count", len(rec_rows))
    watch_n = payload.get("watch_count", len(watch_rows))
    only_watch = bool(payload.get("watch_only"))
    head = (f'{level} · 生成时间 {when} · 数据源 腾讯行情 · '
            f'推荐 <b>{rec_n}</b> 只' + (f' ＋ 观察区 <b>{watch_n}</b> 只（结构未确认，不进推荐）' if watch_n else ""))
    if only_watch:
        head += ' ｜ <span style="color:#e08a8a">本档位未通过回测验证（负期望），仅作观察</span>'
    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>结构选股扫描 {when}</title><style>{CSS}</style></head><body><div class="wrap">
<h1>结构选股扫描</h1>
<div class="sub">{head}{("　｜　" + env) if env else ""}</div>
<div class="idx">{idx_html}</div>
{table}
{cards_html}
<div class="note">评分口径：结构 40 + 买点 30 + 力度 20 + 比价 10（仅展示，不参与筛选）。三类买卖点按笔中枢判定，
背驰为 MACD 面积粗判，需人工复核。标「未确认」的是观察区：结构未确认，不进推荐名单；标「仅观察」的是未通过回测的档位。
价位为前复权口径，除权日请按当日实际价折算后再挂单。盘中扫描时「成交额」按当日进度折算成全天口径再比门槛
（早盘 10 点只走了 13% 的成交时间，直接比全天门槛会整片误杀）。本报告仅为技术结构分析工具输出，不构成投资建议。</div>
</div></body></html>"""
    with open(path, "w", encoding="utf-8") as fp:
        fp.write(html)
    return path
