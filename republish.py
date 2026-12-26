# -*- coding: utf-8 -*-
"""三级重跑并发布（不推送）。

为什么单独写：run.run(..., publish=True) 在 rows 非空且配了 webhook 时会调
notify.send —— 补数据/改口径时不该惊动手机。这里自己调 _publish 合并 data.json。
"""
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import run  # noqa: E402


def main():
    cfg = run.load_cfg()
    path = os.path.join(run.OUT, "data.json")
    for lv in ("day", "week", "month"):
        p = run.run(cfg, None, None, level=lv, publish=False)
        run._publish(lv, run._level_block(lv, p), path,
                     gen=p.get("generated_at", ""), index=p.get("index") if lv == "day" else None)
        print(f"[publish] {lv}: 推荐 {p.get('rec_count')} / 观察 {p.get('watch_count')} / "
              f"等回抽 {len(p.get('pull_wait') or [])}")


if __name__ == "__main__":
    main()
