#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立心跳回读（队列第 8 项配套）

与快照作业完全独立的第二个 job 调用：从**仓库外**（线上 raw / Pages）回读 heartbeat.json，
校验四件事，任一不满足即 exit 1：
  1) 文件可取到（取不到=快照作业没跑或没提交）
  2) date == 期望日期（默认今天，可 --allow-days 容忍 N 天）
  3) assertion_version == 期望版本（口径漂移/旧代码在跑）
  4) generated_at 距今 <= --max-age-hours（默认 6h，防"昨天的文件冒充今天"）

用法：
  python3 tools/healthcheck/heartbeat_check.py                     # 线上默认地址
  python3 tools/healthcheck/heartbeat_check.py --file <path>       # 本地校验（自测用）
  python3 tools/healthcheck/heartbeat_check.py --expect-version X  # 版本漂移检测
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_URL = ("https://raw.githubusercontent.com/bayoutree/macro-dashboard-/main/"
               "data/health_snapshot/heartbeat.json")
DEFAULT_VERSION = "DHS-2026.12.03.1"


def fetch(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "songzi-heartbeat/1.0",
                                               "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="独立心跳回读校验")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--file", default=None, help="本地文件模式（优先于 --url，自测用）")
    ap.add_argument("--expect-version", default=DEFAULT_VERSION)
    ap.add_argument("--expect-date", default=None, help="默认今天（UTC+8）")
    ap.add_argument("--allow-days", type=int, default=0)
    ap.add_argument("--max-age-hours", type=float, default=6.0)
    args = ap.parse_args()

    expect_date = args.expect_date or (dt.datetime.utcnow() + dt.timedelta(hours=8)).date().isoformat()
    problems: list[str] = []

    try:
        if args.file:
            hb = json.loads(Path(args.file).read_text(encoding="utf-8"))
            src = args.file
        else:
            hb = fetch(args.url)
            src = args.url
    except Exception as exc:
        print(f"[HEARTBEAT-FAIL] 心跳取不到：{type(exc).__name__}: {exc}（源：{args.file or args.url}）")
        return 1

    if not isinstance(hb, dict) or not hb.get("execution_id"):
        problems.append("心跳内容非法：缺 execution_id")
    ver = hb.get("assertion_version")
    if ver != args.expect_version:
        problems.append(f"断言版本漂移：心跳={ver} 期望={args.expect_version}")
    hb_date = str(hb.get("date") or "")
    try:
        d0 = dt.date.fromisoformat(hb_date)
        d1 = dt.date.fromisoformat(expect_date)
        delta = (d1 - d0).days
        if delta < -args.allow_days or delta > args.allow_days:
            problems.append(f"日期不符：心跳={hb_date} 期望={expect_date}（容差 {args.allow_days} 天）")
    except Exception:
        problems.append(f"日期无法解析：{hb_date!r}")
    try:
        gen = dt.datetime.strptime(str(hb.get("generated_at")), "%Y-%m-%d %H:%M:%S")
        age = (dt.datetime.now() - gen).total_seconds() / 3600.0
        if age > args.max_age_hours:
            problems.append(f"心跳过旧：{age:.1f}h > {args.max_age_hours}h")
    except Exception:
        problems.append(f"generated_at 无法解析：{hb.get('generated_at')!r}")

    verdict = hb.get("verdict")
    print(f"心跳源：{src}")
    print(f"execution_id={hb.get('execution_id')} version={ver} date={hb_date} "
          f"verdict={verdict} counts={hb.get('counts')}")
    if problems:
        for p in problems:
            print(f"[HEARTBEAT-FAIL] {p}")
        return 1
    print("[HEARTBEAT-OK] 心跳新鲜、版本一致、日期正确")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[heartbeat-check] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
