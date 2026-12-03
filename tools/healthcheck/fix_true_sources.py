#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
修 4 条真源登记（免疫方案 v1.1 队列第 5 项）

问题：us_macro.json 是下游镜像，但有 4 条登记盯在镜像上（或压根没登记），
真源在 macro-econ-dashboard/data/indicators.json：
    ust_2y        -> us.policy.monetary.ust_2y
    DR007         -> china.policy.monetary.dr007        （原 manifest 完全没有）
    quadrant.gdp  -> us.economic_cycle.quadrant_indicators.gdp
    quadrant.cpi  -> us.economic_cycle.quadrant_indicators.cpi

做法：改登记文件与路径 → 清掉 role=mirror（它们现在盯真源）→ 校验路径在文件里真实存在、
history 存在、date 可解析。幂等：重复跑不产生重复条目。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MANIFEST = os.path.join(ROOT, "data", "freshness_manifest.json")
IND = os.path.join(ROOT, "macro-econ-dashboard", "data", "indicators.json")
REL = "macro-econ-dashboard/data/indicators.json"

NEW = [
    {   # 已有条目，改指真源
        "id": "treasury_2y",
        "file": REL,
        "date_path": "us.policy.monetary.ust_2y.date",
        "value_path": "us.policy.monetary.ust_2y.value",
        "history_path": "us.policy.monetary.ust_2y.history",
        "freq": "daily", "calendar": "US", "lag_days": 1,
        "fresh_max_trading_days": 2, "watch_max_trading_days": 5,
        "critical": True, "severity_on_gap": "block",
        "note": "2Y美债（真源 indicators.json us.policy.monetary.ust_2y；us_macro.rates.yield_2y 为镜像）",
    },
    {   # 新增：宽货币唯一依据，此前完全没登记
        "id": "dr007",
        "file": REL,
        "date_path": "china.policy.monetary.dr007.date",
        "value_path": "china.policy.monetary.dr007.value",
        "history_path": "china.policy.monetary.dr007.history",
        "freq": "daily", "calendar": "CN", "lag_days": 0,
        "fresh_max_trading_days": 3, "watch_max_trading_days": 8,
        "critical": True, "severity_on_gap": "block",
        "note": "DR007 银行间7天质押回购加权利率（宽货币唯一依据，2026-12-03 补登记）",
    },
    {
        "id": "quadrant_gdp",
        "file": REL,
        "date_path": "us.economic_cycle.quadrant_indicators.gdp.date",
        "value_path": "us.economic_cycle.quadrant_indicators.gdp.value",
        "history_path": "us.economic_cycle.quadrant_indicators.gdp.history",
        "freq": "quarterly", "calendar": "US", "lag_days": 28,
        "expected_publish_day": 28, "publish_tolerance_days": 5, "watch_publish_delay_days": 20,
        "stale_max_missing_periods": 2,
        "critical": True, "severity_on_gap": "block",
        "note": "美国象限 GDP 同比（真源；us_macro 的 gdp 条目为镜像）",
    },
    {
        "id": "quadrant_cpi",
        "file": REL,
        "date_path": "us.economic_cycle.quadrant_indicators.cpi.date",
        "value_path": "us.economic_cycle.quadrant_indicators.cpi.value",
        "history_path": "us.economic_cycle.quadrant_indicators.cpi.history",
        "freq": "monthly", "calendar": "US", "lag_days": 13,
        "expected_publish_day": 11, "publish_tolerance_days": 3, "watch_publish_delay_days": 15,
        "stale_max_missing_periods": 2,
        "critical": True, "severity_on_gap": "block",
        "note": "美国象限 CPI 同比（真源；us_macro 的 cpi 条目为镜像）",
    },
]


def get(doc, path):
    cur = doc
    for seg in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(seg)
    return cur


def main():
    man = json.load(open(MANIFEST, encoding="utf-8"))
    ind = json.load(open(IND, encoding="utf-8"))
    by_id = {i["id"]: i for i in man["items"]}

    errs, changes = [], []
    for spec in NEW:
        for key in ("date_path", "value_path", "history_path"):
            node = get(ind, spec[key])
            if node is None:
                errs.append(f"{spec['id']}.{key} 在 indicators.json 里不存在")
        d = get(ind, spec["date_path"])
        if isinstance(d, str):
            try:
                datetime.strptime(d[:10], "%Y-%m-%d")
            except ValueError:
                errs.append(f"{spec['id']} date 不可解析：{d}")
    if errs:
        print("❌ 校验失败，未写回：")
        for e in errs:
            print("  -", e)
        return 1

    for spec in NEW:
        cur = by_id.get(spec["id"])
        if cur is None:
            man["items"].append(dict(spec, status="active"))
            changes.append(f"+ 新增 {spec['id']}")
            continue
        diff = {k: (cur.get(k), v) for k, v in spec.items() if cur.get(k) != v}
        if diff:
            cur.update(spec)
            changes.append(f"~ 改 {spec['id']}：" + ", ".join(f"{k}" for k in diff))
        cur.pop("role", None)
        cur.pop("mirror_of", None)

    json.dump(man, open(MANIFEST, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"真源登记修正完成：{len(changes)} 处变更，active 共 {len([i for i in man['items'] if i.get('status') != 'deprecated'])} 条")
    for c in changes:
        print("  ", c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
