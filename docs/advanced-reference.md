# 高级参考

本文面向需要改参数、接定时任务、二次开发的使用者。面向普通用户的功能介绍见 [README](../README.md)。

## 命令行入口

| 命令 | 作用 |
|---|---|
| `python run.py --all` | 盘后跑短/中/长三级扫描，生成 `out/` 最新产物 |
| `python app.py` | 启动本地 Web 服务（默认 `0.0.0.0:8765`，本机 `127.0.0.1` 放行） |
| `python monitor.py --interval 60` | 终端盯盘，触及触发/止损/目标打印提示 |
| `python backtest.py` | 逐根回放回测，扣成本，输出胜率/盈亏比/回撤 |
| `python plan.py` | 把信号翻译成操作说明（怎么入、持多久、怎么出、预期收益） |
| `python notify.py "测试"` | 自测推送通道 |
| `python pool.py --check` | 校验池文件（有错返回码 1） |
| `python pool.py --list` | 列出池内生效票 |
| `python pool.py --seed 150` | 按主板 + 价格带 + 成交额生成初始候选池（未评分） |
| `python pool.py --sync` | 拿 `state.json` 的已购票把池内 `status` 标成 `holding` |
| `python pool.py --on / --off` | 切换选池层开关（滚动生效） |
| `python pool.py --coverage` | 收盘后跑全市场对照算池子覆盖率（3–6 分钟，勿盘中跑） |
| `python migrate.py [--apply] [--verify]` | JSON → DB 迁移（预演/真迁/比对），幂等 |
| `python db.py` | 表行数 / 文件大小 / 最近写入 |
| `python store.py --archive` | 手动按月压缩 3 个月前的 K 线归档 |
| `python -m unittest discover tests` | 运行单元测试 |

命令行覆盖项：`--limit`（深入计算只数）、`--min-score`、`--no-cache`（强制刷新日 K）。

## 配置参数（config.json）

复制 `config.example.json` 为 `config.json` 后按需修改。

| 键 | 说明 | 默认 |
|---|---|---|
| `price_min` / `price_max` | 价格区间（左开右闭） | 1.0 / 30.0 |
| `min_amount` | 最小成交额（元） | 1.2 亿 |
| `min_turnover` / `max_turnover` | 换手率区间 | 0.8% / 25% |
| `max_price_rise_7d` | 近 7 日最大涨幅，超过不追 | 35% |
| `max_k_fetch` | 深度计算上限，0 = 全量 | 0 |
| `workers` | 并发取 K 线线程数 | 8 |
| `min_score` | 入选分数线，0 = 不按总分筛（实测评分与收益无正相关） | 0 |
| `min_rr` | 最低盈亏比（按回抽价算），低于不推荐 | 1.0 |
| `max_signal_bar_pct` | 信号那根 K 线自身涨幅上限（%），超过判追高 | 5.0（周线 9.5、月线 15） |
| `exit_mode` | 出场方式：`pct`=固定止损/目标；`struct`=新中枢+顶背驰（回测未过门槛，暂不启用） | `pct` |
| `div_higher_tf` | 背驰是否要高一级周期确认 | false |
| `m30_gap_cap` | 30 分钟数据跳空超过该百分比就打该标的 | 7.0 |
| `m30_join_day` | 30F 级别联立日线方向 | true |
| `top_n` | 报告最多列几只 | 20 |
| `include_star` | 含科创板 688（需 50 万权限） | false |
| `include_chinext` | 含创业板 300/301（需开通权限） | false |
| `include_bj` | 含北交所 | false |
| `exclude_types` | 排除的买点类型 | `["一买"]` |
| `exclude_st` | 清单层排除 ST/*ST | true |
| `pool_enabled` | 选池层开关；false = 回到全市场（一键回滚） | true |
| `pool_file` | 池文件 | `universe.json` |
| `min_amount_pool_core` | 池内 `core` 票成交额门槛（只放宽这一条） | 3000 万 |
| `min_amount_pool_candidate` | 池内 `candidate` 票成交额门槛 | 5000 万 |
| `storage` | `dual`=JSON+DB 双写；`json`=只写文件（回滚开关） | `dual` |
| `db_file` | SQLite 位置 | `out/scan.db` |
| `data_dir` | 每日归档目录，可写绝对路径 | `data` |
| `data_keep_days` | 归档保留天数，超期自动删目录 | 400 |
| `monitor_interval` | 后台盯盘线程检查间隔（秒） | 90 |

### 投机池参数（`hot` 段，与主池隔离）

| 键 | 说明 | 默认 |
|---|---|---|
| `hot.price_max` | 候选股价上限（一手成本 + 止损绝对值） | 30 |
| `hot.float_cap_min` / `hot.float_cap_max` | 流通市值区间（亿） | 30 / 150 |
| `hot.turnover_min` / `hot.turnover_max` | 首板换手区间（%） | 5 / 15 |
| `hot.amount_min` | 成交额下限（元） | 1 亿 |
| `hot.amp60_max` | 启动前 60 日振幅上限（%） | 35 |
| `hot.cand_max` | 页面最多列几只候选 | 12 |
| `hot.hold_days` | 低吸最多持几个交易日 | 3 |
| `hot.push` | 裁决变化时推一条：1=开，0=关 | 1 |

> 默认只算沪深主板：沪市 600/601/603/605 + 深市 000/001/002/003。价格区间按左开右闭 `(最低, 最高]` 计算。`max_k_fetch: 0` 时不走配额取样，硬筛通过多少算多少。

## 存储结构

- `data/YYYYMMDD/`：按交易日存原始产物（不可覆盖的历史），含扫描快照、汇总、当日 K 线、复盘明细、实际推送正文；3 个月前的 K 线按月打进 `data/_archive/kline_YYYYMM.zip`。
- `out/scan.db`（SQLite）：七张表 `instrument` / `pool` / `thesis` / `signal` / `attribution` / `position` / `kv`。只追加不改历史；写库失败只记 `out/db_error.log`，扫描/打分照常。
- `state.json`：已购/观望记录（tag、buy_date、buy_price、order、plan）；每次改写前留 `state.json.bak`。
- `universe.json`：本地池文件（评分、论据、闸结果、操作留痕）。
- `.cache/`：行情与 K 线缓存，分时段过期（盘前 24h、盘后 6h、盘中日线 5 分钟）。

## 主要 HTTP 接口

本机放行；局域网访问读持仓/成本类接口需 `X-Token` 请求头（页面输入口令后自动带上，不走 URL query）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 今日推荐页 |
| GET | `/pool` | 系统评分榜 + 打分页 |
| GET | `/board` | 决策总表 |
| GET | `/hot` | 投机池页 |
| GET | `/api/v2/db` | 表行数、待回填 T5/T20、最近归因、recoverable |
| GET | `/api/v2/pool` | 全池 + 分数 + 判定 + 闸 + 统计 |
| GET | `/api/v2/pool/queue?n=25` | 打分队列（按成交额 + 价格带分散） |
| GET | `/api/v2/pool/{code}/evidence` | 证据卡（现价/PE/3 年价格区间/估值档，不含分数） |
| POST | `/api/v2/pool/{code}/preview` | 只算不存，边打边看 |
| POST | `/api/v2/pool/{code}/score` | 保存打分（手机端 403） |
| POST | `/api/v2/pool/{code}/demote`·`/remove`·`/kill_thesis` | 三个白名单动作，必填原因 |
| GET | `/api/v2/attribution/pending` | 归因盲评待评（先不给涨跌） |
| POST | `/api/v2/attribution/layer` | 写主因，返回后才揭示实现涨跌与超额 |
| GET | `/api/advice` | 持仓逐票建议（服务端缓存 60s，`?refresh=1` 强刷） |
| POST | `/api/v2/order` | 回填成交价（写接口，需口令） |
| POST | `/api/v2/plan` | 登记建仓计划（止损/目标至少填一个） |

## 定时任务（Windows 任务计划）

```powershell
# 每个交易日 15:10 盘后扫描
schtasks /create /tn "structure_scan" /tr "pythonw C:\path\to\structure-scan\run.py" /sc weekly /d MON,TUE,WED,THU,FRI /st 15:10
```

服务启动后内置调度线程会在交易时段按 `monitor_interval` 盯盘；开机/重启后若当天该跑还没跑（休眠错过 9:00），自动补一次扫描并推送。

## 数据源

- 全 A 清单：巨潮 cninfo
- 实时快照：腾讯 `qt.gtimg.cn`（GBK）
- 日/周/月 K：腾讯 `proxy.finance.qq.com` 优先，备用 `web.ifzq.gtimg.cn`、`ifzq.gtimg.cn`、新浪日 K
- 东财接口部分网络被拦截，未使用

## 目录说明

| 路径 | 说明 |
|---|---|
| `run.py` | 扫描主入口，组织三级计算与产物落盘 |
| `app.py` | 本地 Web 服务与后台盯盘/调度线程 |
| `levels.py` | 级别口径单一来源（扫描/单票/复盘/回测共用） |
| `structure.py` | 包含处理、分型、笔、中枢、MACD |
| `signals.py` | 买卖点判定 + 硬筛 + 100 分评分 |
| `scorecard.py` | 打分卡：权重、两道乘数、五道闸、置信度、12 条否决 |
| `valuation.py` | 估值三档阶梯（历史分位 > 同业 > 价格分位，含会计口径护栏） |
| `pool.py` | 选池层：池文件读写、校验、生成、覆盖率验收、DB 双写 |
| `hot.py` | 投机池：情绪温度、涨停/连板、首板回踩、龙虎榜、前向跟踪 |
| `board.py` | 决策总表：评分入选与结构信号合并判定 |
| `holding.py` | 持仓建议判定（纯函数，可单测） |
| `review.py` | 当日复盘、偏差比对、规则沉淀 |
| `attribution.py` | T+5/T+20 归因与盲评 |
| `data.py` / `db.py` / `store.py` | 数据层、SQLite 存储、JSON 归档 |
| `notify.py` | 多通道推送 |
| `monitor.py` | 终端盯盘 |
| `report.py` | 自包含 HTML 报告 |
| `backtest.py` | 回测 |
| `web/` | 前端页面与 PWA 资源 |
| `tests/` | 单元测试 |
| `audit/` | 方法论审计脚本（复现内部审计数字） |

## 已知限制

- 日 K 为前复权数据，长周期中枢位置会随除权变动微调。
- 笔与中枢的边界情形（中枢扩展、九段升级）给的是机械解，不标准时以人工判断为准。
- 免费行情接口有频率限制；缓存策略见上。
- 短线（日线）档位回测为负期望，页面与推送均标注"仅观察"，不建议据此开新仓；中线（周线）是唯一正期望档位。
- 30 分钟路线暂缓：三套口径全部负期望，且 m30 为不复权数据、跳空比例高；拿到复权 30 分钟数据前不再投入。
- 结构出场（新中枢 + 顶背驰）回测未过门槛，当前只作减仓提示，未启用为默认出场方式。
- 归因目前按信号当根日线收盘算前向收益；以成交价为起点的口径改造列为后续工作。
