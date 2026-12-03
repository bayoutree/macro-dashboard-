#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""source_used 契约运行期助手（队列第 10 项）

契约（v1，2026-12-03）：
  1. 每个采集/自算脚本写入某个指标节点时，必须在**该节点**写 `source_used`，
     取值 = `data/source_registry.json` 中该指标声明过的 primary / backup / degrade 之一（或 `id:channel`）。
  2. 走了备源或降级：必须同时写 `source_fallback=true` 与 `source_primary_failed="<原因>"`；
     不许静默兜底——回退必须在数据里留痕。
  3. 禁止空串、`unknown`、`auto`、`None`。

用法（采集脚本内）：
    from source_used import stamp
    node = {"value": v, "date": d}
    stamp(node, "akshare:index_option_50etf_qvix")                    # 主源成功
    stamp(node, "selfcalc:atm_iv", primary="optbbs k.csv",
          reason="source stale: k.csv 末行空值")                      # 备源/降级
    node → {"value":…, "date":…, "source_used":…, "source_fallback":true,
            "source_primary_failed":"source stale: …", "source_stamped_at":"…"}
"""
from __future__ import annotations

import datetime as dt

BAD = {"", "unknown", "auto", "none", "null"}


def stamp(node: dict, provider: str, primary: str | None = None,
          reason: str | None = None, extra: dict | None = None) -> dict:
    if not isinstance(node, dict):
        raise TypeError("stamp() 只能作用于 dict 节点")
    provider = (provider or "").strip()
    if provider.lower() in BAD:
        raise ValueError(f"source_used 非法：{provider!r}（禁止空/unknown/auto）")
    node["source_used"] = provider
    if primary and primary != provider:
        node["source_fallback"] = True
        node["source_primary_failed"] = reason or "unspecified"
    else:
        node.pop("source_fallback", None)
        node.pop("source_primary_failed", None)
    node["source_stamped_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if extra:
        node.update(extra)
    return node


def is_valid(node: dict) -> tuple[bool, str]:
    v = (node or {}).get("source_used")
    if v is None:
        return False, "缺 source_used"
    if not isinstance(v, str) or v.strip().lower() in BAD:
        return False, f"source_used 非法：{v!r}"
    if node.get("source_fallback") and not node.get("source_primary_failed"):
        return False, "标了 source_fallback 但缺 source_primary_failed（静默兜底）"
    return True, ""
