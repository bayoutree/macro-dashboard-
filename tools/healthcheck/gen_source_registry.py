#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 data/source_registry.json（source_used 契约的登记真源，队列第 10 项）

数据来源：gen_immunity_plan.TRIPLE（52 条，方案 v1.1 已定稿的三元组）+ 第 5 项新增 3 条
（dr007 / quadrant_gdp / quadrant_cpi）。registry 是契约校验的唯一真源，改源必须先改这里。
"""
import datetime as dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
from gen_immunity_plan import TRIPLE  # noqa: E402

EXTRA = {
    # [2027-01-02] 原默认值「FRED DFF 近似 / 待接」与实现不符（实现是 Shibor 1W 代理）。
    # 现与 fetch_china._dr007_series 一致：CFETS 银银间回购定盘利率 FDR007。
    "dr007": ("CFETS 中国货币网 银银间回购定盘利率 FDR007（chinamoney.com.cn FrrHis）",
              "akshare interest_rate_repo_query_cm(symbol='银银间回购定盘利率') 同一 CSV 口径",
              "FWD：冻结上一有效值并标 stale（不回退 Shibor 1W 代理口径）"),
    "quadrant_gdp": ("FRED GDP（BEA 季调）", "国家统计局 GDP 同比（备源）",
                     "DERIVE：用工业增加值+社零加权估算并标 N/M"),
    "quadrant_cpi": ("FRED CPIAUCSL", "国家统计局 CPI 同比（备源）",
                     "DERIVE：用 PPI+食品分项推算并标 N/M"),
}

def provider_type(primary: str) -> str:
    p = primary or ""
    if "自算" in p or p.upper().startswith("DERIVE"):
        return "自算"
    if any(k in p for k in ("FRED", "Treasury", "FiscalData", "官网", "统计局", "交易所", "中证", "BLS", "BEA")):
        return "官方"
    if "akshare" in p:
        return "akshare封装"
    if any(k in p for k in ("东财", "同花顺", "乐咕", "legulegu", "optbbs", "新浪", "腾讯")):
        return "第三方"
    return "其他"

def main() -> int:
    man = json.loads((ROOT / "data" / "freshness_manifest.json").read_text(encoding="utf-8"))
    active = [i["id"] for i in man["items"]
              if i.get("status", "active") == "active" and i.get("role") != "mirror"]
    table = {**TRIPLE, **EXTRA}
    missing = [i for i in active if i not in table]
    mirror_ids = {i["id"] for i in man["items"] if i.get("role") == "mirror"}
    extra = [i for i in table if i not in active and i not in mirror_ids]
    if missing or extra:
        print(f"❌ registry 与 manifest 不一致：缺 {missing}；多 {extra}")
        return 2
    out = {"schema": "source_registry/v1",
           "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "note": "primary/backup/degrade 三元组；source_used 契约校验的唯一真源",
           "items": {}}
    for mid in active:
        p, b, d = table[mid]
        out["items"][mid] = {"primary": p, "backup": b, "degrade": d,
                             "provider_type": provider_type(p)}
    (ROOT / "data" / "source_registry.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    from collections import Counter
    c = Counter(v["provider_type"] for v in out["items"].values())
    print(f"[OK] source_registry.json 写入 {len(out['items'])} 条；源类型分布 {dict(c)}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
