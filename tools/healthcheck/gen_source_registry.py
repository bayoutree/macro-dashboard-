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
    # [2027-01-02 恐贪换源] 官方 QVIX 停发，改自建方差互换口径；三元组 + 口径 + 版本戳
    "feargreed_qvix": ("上交所 option_risk_indicator_sse 逐合约隐含波动率 → 自建 CBOE 方差互换口径（data/qvix_rebuilt.json）",
                       "官方 QVIX 若复活（akshare index_option_50etf_qvix）且末点更新，优先官方（字段回落 qvix_*）",
                       "FWD：冻结上一有效值并标 stale（不回退 optbbs 已停发的空值）",
                       "30 天恒定到期波动率指数（近月 510050 合约，0.02<T≤0.25），方法论对齐 CBOE，非官方 QVIX；单位百分数",
                       "sse_iv_cboe_v1"),
    "qvix_rebuilt": ("上交所 option_risk_indicator_sse 逐合约隐含波动率（CBOE 方差互换公式合成）",
                     "无（官方 QVIX 已停发；本序列即为备份路径）",
                     "FWD：冻结上一有效值并标 stale",
                     "自建 30 天恒定到期波动率指数（近月 510050 合约），方法论对齐 CBOE，非官方 QVIX；单位百分数",
                     "sse_iv_cboe_v1"),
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
    # [2027-01-02] 保留既有 registry 里的 caliber / caliber_version / note：
    # 这三个字段是本生成器表达不了的，旧版一重跑就把 dr007 的口径版本戳抹掉，
    # 等于「登记内容与实现一致」这条防线被生成器自己拆掉（CIO F4 的下半句）。
    try:
        old_items = json.loads((ROOT / "data" / "source_registry.json")
                               .read_text(encoding="utf-8")).get("items") or {}
    except Exception:
        old_items = {}
    for mid in active:
        entry = table[mid]
        p, b, d = entry[0], entry[1], entry[2]
        rec = {"primary": p, "backup": b, "degrade": d,
               "provider_type": provider_type(p)}
        cal = entry[3] if len(entry) > 3 else None
        ver = entry[4] if len(entry) > 4 else None
        prev = old_items.get(mid) or {}
        cal = cal or prev.get("caliber")
        ver = ver or prev.get("caliber_version")
        if cal:
            rec["caliber"] = cal
        if ver:
            rec["caliber_version"] = ver
        if prev.get("note"):
            rec["note"] = prev["note"]
        out["items"][mid] = rec
    (ROOT / "data" / "source_registry.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    from collections import Counter
    c = Counter(v["provider_type"] for v in out["items"].values())
    print(f"[OK] source_registry.json 写入 {len(out['items'])} 条；源类型分布 {dict(c)}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
