#!/usr/bin/env python3
"""collect_qvix.py — 50ETF 期权波动率指数日频采集（2027-01-02 换源：官方 QVIX → 自建 qvix_rebuilt）

背景：官方 QVIX 上游（optbbs 期权论坛 k.csv）自 2026-11-19 起末行全空，全 18 个 QVIX 序列同日停发。
CIO 2027-01-02 定方向「重建、不退役」：
  · 用上交所官方逐合约 IV 合成 CBOE 方差互换口径的 30 天恒定到期波动率指数（scripts/collect_qvix_rebuilt.py）
  · 判据按 D-039 改为 **252 日滚动分位序列的 Spearman 秩相关 ≥0.9**（score 是分位不是水平）
  · 实测 2015-02-09~2026-12-31 共 2891 点、可算率 100%、重叠期 2016-02-24~2026-11-18 分位秩相关 r=0.9446 → 接管
  · **全序列换口径，不拼接**（分位窗口跨断点必然失真，G30 铁律）
  · 键名用 qvix_rebuilt，不占官方 qvix 名

数据源优先级：
  1. 官方 index_option_50etf_qvix（若上游复活且末点更新，优先官方，字段回落 qvix_*）
  2. 自建 data/qvix_rebuilt.json（官方停发时接管，字段 qvix_rebuilt_*）

输出 data/feargreed_pointer.json：
  history：全量日点 [{date, value, qvix_rebuilt, zone}]（官方源复活时为 qvix）
  顶层 as_of / score / qvix_rebuilt_close / qvix_rebuilt_pctile_252 / zone_confirmed
  口径：score = 100 − percentile_rank(close, rolling 252 trading days)，与历史口径完全一致。

幂等：全量重算，逐日点值确定；多次运行仅 as_of 随交易日推进。
缺数不造：两源都不可用则保留原文件，退出非零让流水线记录。
"""

import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'
FG_FILE = DATA_DIR / 'feargreed_pointer.json'
REBUILT_FILE = DATA_DIR / 'qvix_rebuilt.json'
TAKEOVER_FILE = DATA_DIR / 'qvix_takeover.json'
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


def _load_rebuilt():
    """自建序列（全序列换口径的唯一来源）。返回 (dates, values, meta) 或 None。"""
    try:
        doc = json.loads(REBUILT_FILE.read_text(encoding='utf-8'))
    except Exception as e:
        print(f"⚠️ 自建序列不可用：{type(e).__name__}: {e}")
        return None
    pts = [p for p in (doc.get('points') or [])
           if isinstance(p.get('iv_index'), (int, float))]
    if not pts:
        return None
    pts.sort(key=lambda p: p['date'])
    return ([p['date'] for p in pts], [float(p['iv_index']) for p in pts], doc)


def _takeover_meta():
    try:
        return json.loads(TAKEOVER_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}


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


def _official():
    """官方 QVIX（上游复活时优先）。返回 (dates, values) 或 None。"""
    try:
        import akshare as ak
        import ak_compat  # noqa: F401  AKShare 改名兼容层（2026-11-17，scripts/ak_compat.py）
        df = ak.index_option_50etf_qvix()
        date_col = 'date' if 'date' in df.columns else df.columns[0]
        close_col = 'close' if 'close' in df.columns else ('qvix' if 'qvix' in df.columns else df.columns[-1])
        df = df[[date_col, close_col]].dropna()
        df[date_col] = df[date_col].astype(str).str.slice(0, 10)
        df = df.sort_values(date_col).drop_duplicates(date_col, keep='last')
        dates = list(df[date_col])
        vals = list(df[close_col].astype(float))
        if dates:
            print(f"📡 官方 QVIX 可用: {len(dates)} 行，{dates[0]} → {dates[-1]}，close={vals[-1]}")
        return (dates, vals) if dates else None
    except Exception as e:
        print(f"⚠️ 官方 QVIX 不可用：{type(e).__name__}: {e}")
        return None


def main():
    fg = json.load(open(FG_FILE, encoding='utf-8'))

    off = _official()
    reb = _load_rebuilt()
    tk = _takeover_meta()

    # 源选择：官方末点不早于自建末点 → 用官方；否则若接管已批准 → 用自建（全序列换口径）
    use_rebuilt = False
    if reb and tk.get('approved'):
        if not off or (off[0][-1] < reb[0][-1]):
            use_rebuilt = True
    if use_rebuilt:
        dates, closes = reb[0], reb[1]
        series_key, value_key = 'qvix_rebuilt', 'qvix_rebuilt'
        src_used = 'qvix_rebuilt'
        caliber = reb[2].get('caliber') or '自建方差互换口径'
        print(f"🔁 使用自建序列 qvix_rebuilt（接管已批准 r_rank={tk.get('r_rank')}）："
              f"{len(dates)} 行，{dates[0]} → {dates[-1]}，末值 {closes[-1]}")
    elif off:
        dates, closes = off
        series_key, value_key = 'qvix', 'qvix'
        src_used = 'qvix_official'
        caliber = '官方 QVIX（50ETF 期权隐含波动率指数）'
        print(f"📡 使用官方 QVIX：{len(dates)} 行，{dates[0]} → {dates[-1]}")
    else:
        print("❌ 官方与自建序列均不可用，保留既有文件（缺数不造）")
        _write_health('feargreed_qvix', str(fg.get('as_of') or ''), 999, 'NO_SOURCE')
        sys.exit(3)

    history = []
    for i in range(len(dates)):
        lo = max(0, i - WINDOW + 1)
        window = closes[lo:i + 1]
        # 必须满 252 个交易日窗口才出点（旧序列即从窗口满日 2016-02-24 起）
        if len(window) < WINDOW:
            continue
        pct = percentile_rank(window, closes[i])
        score = round(100 - pct, 2)
        history.append({'date': dates[i], 'value': score,
                        value_key: round(closes[i], 2),
                        'zone': classify_zone(score, closes[i])})

    if not history:
        print("❌ 无有效历史点")
        sys.exit(1)

    last = history[-1]

    # ---- as_of 前进守卫（2026-12-01 新增，对应 12 月巡检 HC-D-001 / 复发项）----
    # 背景：上游 optbbs 自 2026-11-19 起 k.csv 末行数值全空，源站停更；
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
            print(f"❌ 序列停更 ≥2 个交易日，按制度阻断（不覆盖既有数据）："
                  f"最后有效点 {new_as_of}，已落后 {stale_days} 个交易日")
            sys.exit(3)
        _write_health('feargreed_qvix', new_as_of, stale_days, 'STALE_TOLERATED')
        print(f"⏳ 落后 {stale_days} 个交易日，当日容忍（连续 2 日将阻断）")
    else:
        _write_health('feargreed_qvix', new_as_of, 0, 'OK')

    # ---- 全序列换口径（不拼接）：history 整体由当前源重算 ----
    for k in ('qvix_close', 'qvix_pctile_252'):
        fg.pop(k, None)
    fg['history'] = history
    fg['series_key'] = series_key
    fg['source_used'] = src_used
    # [G3 2027-01-02] 来源来源标记：这批数据是哪次换源生成的。原值 backfill-2026-12-03 是
    # source_used_audit 补字段时写的，换源后不更新 = 审计看不出这 2640 点是新口径重算的。
    fg['source_used_origin'] = 'rebuild-2027-01-02' if use_rebuilt else f'official-live'
    # [G2 2027-01-02] 上游官方源末个发布日期，与 as_of 分开记。
    # 换源后 as_of 是「当前口径的末点」，会逐日前移；上游 optbbs 停在 2026-11-18 这件事
    # 若只靠 as_of 表达就会彻底消失 —— 页面灰灯只能监测「自建源停更」，监测不到「上游死了」。
    # （判据判错对象的第九种形态：判据本身没坏，对象换人了。）
    fg['upstream_last_date'] = (off[0][-1] if off else None)
    fg['source'] = ('上交所官方逐合约隐含波动率 → 自建 CBOE 方差互换口径 30 天恒定到期波动率指数'
                    if use_rebuilt else '50ETF期权QVIX隐含波动率, AKShare index_option_50etf_qvix')
    fg['caliber'] = caliber
    if use_rebuilt:
        fg['caliber_version'] = reb[2].get('caliber_version')
        fg['overlap_check'] = {'from': tk.get('overlap_from'), 'to': tk.get('overlap_to'),
                               'n': tk.get('n'), 'r_rank': tk.get('r_rank'),
                               'rule': tk.get('rule')}
        fg['method'] = 'score = 100 - percentile_rank(qvix_rebuilt, rolling 252 trading days)'
        fg['status'] = 'active'
        fg['display'] = None
        fg['degrade_reason'] = (
            '官方 QVIX（optbbs k.csv）自 2026-11-19 起停发，2027-01-02 起全序列改用自建方差互换口径'
            f"（qvix_rebuilt，方法论对齐 CBOE）；与官方重叠期 {tk.get('overlap_from')}~{tk.get('overlap_to')} "
            f"的 252 日滚动分位 Spearman 秩相关 r={tk.get('r_rank')}（n={tk.get('n')}），阈值 0.9")
    fg['as_of'] = last['date']
    fg['score'] = last['value']
    fg[f'{value_key}_close'] = last[value_key]
    fg[f'{value_key}_pctile_252'] = round(100 - last['value'], 2)
    fg['zone_confirmed'] = last['zone']

    json.dump(fg, open(FG_FILE, 'w', encoding='utf-8'), ensure_ascii=False, indent=4)
    print(f"✅ 写入 {FG_FILE}: {len(history)} 点，as_of={last['date']} "
          f"score={last['value']} {value_key}={last[value_key]} zone={last['zone']} 源={src_used}")


if __name__ == '__main__':
    main()
