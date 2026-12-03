#!/usr/bin/env python3
"""collect_qvix.py — 50ETF 期权 QVIX 日频采集（Bayoutree 2026-09-26 批准恢复）。

数据源：AKShare index_option_50etf_qvix()（上交所 50ETF 期权隐含波动率指数）。
输出：
  data/feargreed_pointer.json
    - history：全量日点 [{date, value, qvix, zone}, ...]，value=100−分位（见下）
    - 顶层 as_of / score / qvix_close / qvix_pctile_252 / zone_confirmed
  与历史口径完全一致（score = 100 - percentile_rank(close, rolling 252 trading days)）。

幂等：全量重算，逐日点值确定；多次运行仅 as_of 随交易日推进。
缺数不造：拉取失败则保留原文件，退出非零让流水线记录。
"""

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'
FG_FILE = DATA_DIR / 'feargreed_pointer.json'
WINDOW = 252
CST = timezone(timedelta(hours=8))


def classify_zone(score, qvix):
    if score < 15:
        return '极度恐惧'
    if score < 35:
        return '恐惧'
    if score <= 65:
        return '中性'
    if score > 85 and qvix < 14:
        return '极度贪婪'
    return '贪婪'


def percentile_rank(window, value):
    """value 在滚动窗口中的百分位（含自身，与历史口径一致：<= 占比）。"""
    below = sum(1 for v in window if v <= value)
    return round(below / len(window) * 100, 2)


HEALTH_FILE = DATA_DIR / 'collector_health.json'


def _trading_days_after(last_date: str, today) -> int:
    """last_date 之后到 today（含）之间的工作日数（CN 节假日未剔除，保守估计）。"""
    try:
        d0 = datetime.strptime(str(last_date)[:10], '%Y-%m-%d').date()
    except Exception:
        return 0
    n, d = 0, d0
    while d < today:
        d = d + timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def _source_tail_hint() -> str:
    """探一次源站原始 k.csv 末行，区分「源站停更」与「我方解析问题」。"""
    try:
        import urllib.request
        url = 'http://1.optbbs.com/d/csv/d/k.csv'
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        raw = urllib.request.urlopen(req, timeout=20).read().decode('gbk', 'ignore')
        tail = [ln for ln in raw.strip().splitlines() if ln.strip()][-1]
        cells = tail.split(',')
        empty = sum(1 for c in cells[1:] if not c.strip())
        return f"；源站 k.csv 末行 {cells[0]}，{empty}/{len(cells)-1} 列数值为空"
    except Exception as e:
        return f"；源站末行探测失败（{type(e).__name__}）"


def _selfcalc_standby():
    """读自算 ATM IV 与接管判定，用于「断更时把可用替代值摊在台账里」而不是静默兜底"""
    import json as _j, os as _o
    root = _o.path.dirname(_o.path.dirname(_o.path.abspath(__file__)))
    try:
        sc = _j.load(open(_o.path.join(root, 'data', 'qvix_selfcalc.json'), encoding='utf-8'))
        pts = sc.get('points') or []
        last = pts[-1] if pts else {}
    except Exception:
        last = {}
    try:
        tk = _j.load(open(_o.path.join(root, 'data', 'qvix_takeover.json'), encoding='utf-8'))
    except Exception:
        tk = {}
    return {'selfcalc_date': last.get('date'), 'selfcalc_iv': last.get('iv_index') or last.get('atm_iv'),
            'takeover_approved': bool(tk.get('approved')), 'overlap_n': tk.get('n'),
            'overlap_r': tk.get('r'), 'takeover_reason': tk.get('reason')}


def _write_health(name: str, as_of: str, stale_days: int, status: str) -> None:
    """把采集健康状态写入 data/collector_health.json，供巡检/告警读取（不影响既有数据）。"""
    try:
        doc = json.load(open(HEALTH_FILE, encoding='utf-8')) if HEALTH_FILE.exists() else {}
    except Exception:
        doc = {}
    doc[name] = {
        'as_of': as_of,
        'stale_trading_days': stale_days,
        'status': status,
        'checked_at': datetime.now(CST).strftime('%Y-%m-%dT%H:%M:%S%z'),
    }
    try:
        json.dump(doc, open(HEALTH_FILE, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 采集健康状态写入失败：{e}")


def main():
    try:
        import akshare as ak
        import ak_compat  # noqa: F401  AKShare 改名兼容层（2026-11-17，scripts/ak_compat.py）
    except ImportError:
        print("❌ akshare 未安装")
        sys.exit(1)

    fg = json.load(open(FG_FILE, encoding='utf-8'))

    df = ak.index_option_50etf_qvix()
    # 兼容列名
    date_col = 'date' if 'date' in df.columns else df.columns[0]
    close_col = 'close' if 'close' in df.columns else ('qvix' if 'qvix' in df.columns else df.columns[-1])
    df = df[[date_col, close_col]].dropna()
    df[date_col] = df[date_col].astype(str).str.slice(0, 10)
    df = df.sort_values(date_col).drop_duplicates(date_col, keep='last')
    closes = list(df[close_col].astype(float))
    dates = list(df[date_col])
    print(f"📡 QVIX 拉取成功: {len(dates)} 行，{dates[0]} → {dates[-1]}，close={closes[-1]}")

    history = []
    for i in range(len(dates)):
        lo = max(0, i - WINDOW + 1)
        window = closes[lo:i + 1]
        # 与历史口径一致：必须满 252 个交易日窗口才出点（旧序列即从窗口满日 2016-02-24 起）
        if len(window) < WINDOW:
            continue
        pct = percentile_rank(window, closes[i])
        score = round(100 - pct, 2)
        zone = classify_zone(score, closes[i])
        history.append({'date': dates[i], 'value': score, 'qvix': round(closes[i], 2), 'zone': zone})

    if not history:
        print("❌ 无有效历史点")
        sys.exit(1)

    last = history[-1]

    # ---- as_of 前进守卫（2026-12-01 新增，对应 12 月巡检 HC-D-001 / 复发项）----
    # 背景：上游 optbbs（期权论坛）自 2026-11-19 起 k.csv 末行数值全空，源站停更；
    # 本脚本按全量重算逻辑会把 as_of 写回旧值 → git 无 diff、CI 全绿、无人告警，
    # 静默断更 9 个交易日才被月度巡检抓到（第 2 次复发）。
    # 规则：末点不前进时按"落后交易日数"分级——1 日=容忍（当日源站延迟），
    #       ≥2 日=阻断（exit 3，流水线红，不写文件、不覆盖既有数据）。
    old_as_of = str(fg.get('as_of') or '')
    new_as_of = last['date']
    stale_days = _trading_days_after(new_as_of, datetime.now(CST).date())

    if old_as_of and new_as_of <= old_as_of:
        src_tail = _source_tail_hint()
        print(f"⚠️ as_of 未前进：新末点 {new_as_of} ≤ 旧 as_of {old_as_of}；"
              f"落后 {stale_days} 个交易日{src_tail}")
        if stale_days >= 2:
            _write_health('feargreed_qvix', new_as_of, stale_days, 'STALE_BLOCKED')
            _sb = _selfcalc_standby()
            if _sb.get('selfcalc_iv') is not None:
                print(f"ℹ️ 自算 ATM IV 备用值 {_sb['selfcalc_iv']}（{_sb['selfcalc_date']}），"
                      f"接管判定 approved={_sb['takeover_approved']} r={_sb['overlap_r']} n={_sb['overlap_n']}"
                      f"——{_sb['takeover_reason']}")
            print(f"❌ 上游停更 ≥2 个交易日，按制度阻断（不覆盖既有数据）："
                  f"最后有效点 {new_as_of}，已落后 {stale_days} 个交易日")
            sys.exit(3)
        _write_health('feargreed_qvix', new_as_of, stale_days, 'STALE_TOLERATED')
        print(f"⏳ 落后 {stale_days} 个交易日，当日容忍（连续 2 日将阻断）")
    else:
        _write_health('feargreed_qvix', new_as_of, 0, 'OK')

    fg['history'] = history
    fg['as_of'] = last['date']
    fg['score'] = last['value']
    fg['qvix_close'] = last['qvix']
    fg['qvix_pctile_252'] = round(100 - last['value'], 2)
    fg['zone_confirmed'] = last['zone']

    json.dump(fg, open(FG_FILE, 'w', encoding='utf-8'), ensure_ascii=False, indent=4)
    print(f"✅ 写入 {FG_FILE}: {len(history)} 点，as_of={last['date']} "
          f"score={last['value']} qvix={last['qvix']} zone={last['zone']}")


if __name__ == '__main__':
    main()
