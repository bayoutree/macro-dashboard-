#!/usr/bin/env python3
"""update_json.py - 将FRED原始数据更新到cycle_position_v3.json"""

import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # 保证 run_all 以任意 cwd 调用时都能 import
from freshness_score import compute_freshness, is_assessment_overdue  # P0-1: 新鲜度单一真值算法

DATA_DIR = Path(__file__).parent.parent / 'data'
RAW_FILE = DATA_DIR / 'fred_raw.json'
V3_FILE = DATA_DIR / 'cycle_position_v3.json'

def load_json(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)

def save_json(path, data):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

_REJECTED_CACHE = None


def _rejected_dates():
    """从 data/rejected_points.json 取「已裁决删除」的 (序列别名 -> 日期集合)。

    [D-052 附五·插单 2026-12-03] 为什么采集端要读台账：
    30Y 2026-01-01=2.25 删掉之后，下一轮 update_json 又按 T30YIEM 月频观测把它写回来了
    （CI run 47163008447 的 G27 门禁当场抓到「台账标 applied 但点还在」）。
    台账只在 build 里重放不够——采集端才是「灌回来」的源头。CIO 原话：
    「不查清，下次采集又灌回来」。这里就是那个「下次」。
    """
    global _REJECTED_CACHE
    if _REJECTED_CACHE is not None:
        return _REJECTED_CACHE
    out = {}
    try:
        led = load_json(DATA_DIR / 'rejected_points.json')
    except Exception:
        _REJECTED_CACHE = out
        return out
    for ent in led.get('entries', []):
        if ent.get('status') != 'applied' or ent.get('action') != 'drop':
            continue
        for alias in (ent.get('keys') or []) + [ent.get('series')]:
            if alias:
                out.setdefault(alias, set()).add(ent['date'])
    _REJECTED_CACHE = out
    return out


def update_indicator_history(indicator, history_data, alias=None):
    """用新数据更新指标的history"""
    if not history_data:
        return
    # 转换为dict方便查找
    existing = {h['date']: h['value'] for h in indicator.get('history', [])}
    # 台账已裁决删除的点不许再写回（见 _rejected_dates 注释）
    rej = _rejected_dates()
    skip = set()
    for a in (alias, indicator.get('name'), indicator.get('key'), indicator.get('id')):
        if a:
            skip |= rej.get(a, set())
    for item in history_data:
        date = item['date']
        if date in skip:
            continue
        # 只保留年度或月度数据点（去重）
        if date not in existing:
            existing[date] = item['value']
    # 排序并更新
    indicator['history'] = sorted(
        [{'date': k, 'value': v} for k, v in existing.items()],
        key=lambda x: x['date']
    )
    # 更新current为最新值
    if indicator['history']:
        indicator['current'] = indicator['history'][-1]['value']
    indicator['last_updated'] = datetime.now().strftime('%Y-%m-%d')

def update_v3_json(fred_raw):
    """更新v3 JSON文件"""
    v3 = load_json(V3_FILE)
    series = fred_raw.get('series', {})
    
    # 映射FRED数据到JSON字段
    mappings = {
        # [V22-5 2026-11-07] 对齐 v3 实际结构：forward_looking/market_based 均带
        # indicators 层，旧键名（breakeven_5y5y/breakeven_30y/acm_term_premium/
        # hy_spread/core_pce）在 v3 不存在→静默落空，breakeven_inflation 停更
        # 2026-09-02 两月余（CIO 11-07 实测配套发现）。删除无目标键映射。
        (('cycle_layers', 'layer_3_rate_regime', 'forward_looking', 'indicators', 'breakeven_inflation'), 't30yiem'),
        (('cycle_layers', 'layer_3_rate_regime', 'forward_looking', 'indicators', 'real_rate_forward'), 'dfii10'),
        (('cycle_layers', 'layer_3_rate_regime', 'forward_looking', 'indicators', 'term_premium'), 'termprem10'),
        (('cycle_layers', 'layer_3_rate_regime', 'market_based', 'indicators', 'yield_curve_2s10s'), 't10y2y'),
        # [V22-3 2026-11-07] IG利差接真源（BAMLC0A0CM，%口径）——原值停2026-09-02且
        # 198/203点混入0.1bp单位(3572.23等)，由下方清洗段先÷1000归一+建顶层history
        (('cycle_layers', 'layer_3_rate_regime', 'market_based', 'indicators', 'credit_spread_ig'), 'ig_oas'),
        (('cycle_layers', 'layer_6_merrill', 'us', 'indicators', 'unemployment_rate'), 'unrate'),
    }
    
    # [V22-3 2026-11-07 / D-051 2026-12-03 改] market_based 三序列修复前置：
    # ①credit_spread_ig 值域校验（原「≥100 判 0.1bp ÷1000」已删——那是按量级猜单位，
    #   把 2025-12~2026-09 的 198 点错值洗成 3.587%，属 G21 静默兜底，见 D-051）
    # ②credit_spread_ig/realized_volatility 无顶层 history（数据只在 us.history）→ 迁移建顶层，
    #   否则 mappings 的 'history' in obj 判空静默跳过（breakeven 同款静默断更的教训）
    _mb = v3.get('cycle_layers', {}).get('layer_3_rate_regime', {}).get('market_based', {}).get('indicators', {})
    _csi = _mb.get('credit_spread_ig')
    if _csi is not None:
        # [D-051 2026-12-03] 删除「≥100 判 0.1bp → ÷1000」的按量级猜单位逻辑（G21 静默兜底变体）：
        # 它把 2025-12-02~2026-09-02 共 198 点错值（~3587，非 IG OAS 值域）洗成 3.587%，
        # 让 layer_3 信用环境看 358bp（危机）而真值 81bp（宽松）持续 8 个月且不报警。
        # 现在只做**值域校验 + 显式 WARN**，绝不改数：IG OAS 合理区间 (0, 20]%。
        _cs_bad = []
        for _hk, _hlist in (('history', _csi.get('history') or []),
                            ('us.history', ((_csi.get('us') or {}).get('history') or []))):
            for _h in _hlist:
                if not isinstance(_h, dict):
                    continue
                _v = _h.get('value')
                if isinstance(_v, (int, float)) and not (0 < _v <= 20):
                    _cs_bad.append((_hk, _h.get('date'), _v))
        if _cs_bad:
            _csi['unit_check'] = {'rule': '0<x<=20 (%)', 'status': 'suspect',
                                  'outliers': len(_cs_bad), 'sample': _cs_bad[:5],
                                  'checked_at': datetime.now().strftime('%Y-%m-%d')}
            print(f"  ⚠⚠ credit_spread_ig 值域越界 {len(_cs_bad)} 点（IG OAS 应 0<x<=20%），"
                  f"样例 {_cs_bad[:3]} → 已标 unit_check=suspect，**不自动改数**，需人工核源")
        else:
            _csi['unit_check'] = {'rule': '0<x<=20 (%)', 'status': 'pass',
                                  'checked_at': datetime.now().strftime('%Y-%m-%d')}
        # 顶层 history 缺失时从 us.history 迁移（防 mappings 'history' in obj 判空静默跳过）
        if not _csi.get('history') and (_csi.get('us') or {}).get('history'):
            _csi['history'] = list(_csi['us']['history'])
            print(f"  🔧 credit_spread_ig 顶层history建立: {len(_csi['history'])}点（来源 us.history）")
        _csi['unit'] = '%'
        _csi['source'] = 'FRED BAMLC0A0CM'
    _rv = _mb.get('realized_volatility')
    if _rv is not None and not _rv.get('history'):
        _uh = (_rv.get('us') or {}).get('history') or []
        if _uh:
            _rv['history'] = list(_uh)
            print(f"  🔧 realized_volatility 顶层history建立: {len(_uh)}点")

    # ------------------------------------------------------------------
    # [D-052 附六·CIO 2026-12-04 裁决②走A] 信用环境第二口径：Moody's Baa（BAA10Y）
    # 背景：IG OAS（BAMLC0A0CM）上游起点 2023-12-04，2020-01~2023-11 物理不可得
    # （四条通道互证，见 data/rejected_points.json 的 ig_* 条目）。CIO 裁决：
    #   · IG OAS 主序列该区间**留白**，页面标注「ICE BofA 序列未覆盖，见 Moody's Baa 参照」
    #   · BAA10Y 作为**独立参照序列**单列，不拼接、不换算
    # 为什么不拼接：重叠期 2023-11-30 Baa=1.67 vs 2023-12-04 IG OAS=1.10，差 0.57（约 52%）；
    # 用重叠期算 k 硬拼等于假设 k 恒定，而信用压力期 Baa 先恶化、k 会漂，
    # 拼出来是「看起来连续、实际断层」的假象，比留白更糟。
    # 写法：全量重写 history（上游是完整历史，合并语义「只增不改」在这里只会留下错值）。
    # ------------------------------------------------------------------
    _baa = series.get('baa10y')
    if _baa:
        _mbi = v3.setdefault('cycle_layers', {}).setdefault('layer_3_rate_regime', {}).setdefault(
            'market_based', {}).setdefault('indicators', {})
        _node = _mbi.get('credit_spread_baa') or {}
        _hist = sorted(({'date': d['date'], 'value': d['value']} for d in _baa
                        if isinstance(d, dict) and d.get('value') is not None), key=lambda x: x['date'])
        _node.update({
            'name': "Moody's Baa 企业债利差",
            'source': 'FRED BAA10Y',
            'source_url': 'https://fred.stlouisfed.org/series/BAA10Y',
            'unit': '%',
            'frequency': 'daily',
            'last_updated': datetime.now().strftime('%Y-%m-%d'),
            'history': _hist,
            'current': _hist[-1]['value'] if _hist else None,
            'description': ("Moody's Seasoned Baa 企业债收益率 − 10Y 国债收益率（FRED BAA10Y），1986 年起日频。"
                            "**口径与「投资级信用利差」（ICE BofA OAS，BAMLC0A0CM）不同，不可直接比较数值**："
                            "OAS 是期权调整后利差、成分是投资级指数；Baa 是最低档投资级单评级、未做期权调整，"
                            "同日常高 0.3~0.6pct（2023-11-30 Baa=1.67 vs 2023-12-04 IG OAS=1.10，差 0.57）。"
                            "价值在**历史分位**：IG OAS 只有 2023-12 起三年，Baa 有 40 年，判断「当前利差在历史上什么位置」靠它。"),
            # [CIO 2026-12-04 裁定] 分位结论必须同时报样本窗口长度；3 年分位与 40 年分位不可互换。
            # 水平判断一律用本条（40 年 10228 点）；IG 只有 2023-11 起 3 年，其分位只能作方向参考。
            'caliber_note': ('【水平判断的唯一依据】本条样本 1986 年起约 40 年，分位才具备跨周期可比性。'
                             '具体分位与窗口长度见节点 `percentile_snapshot`（pct / n / window_start / '
                             'window_end / window_years）——不在此写死数值，写死第二天就错。'
                             '与 credit_spread_ig 不是同一条序列，禁止拼接/换算/取均值，只允许各自算分位。'
                             '【硬规则】凡报「分位」必须同时报样本窗口长度，3 年分位与 40 年分位不可互换'
                             '（CIO 2026-12-04：IG 3 年分位 74.9% 曾被误读为「信用环境偏紧」，'
                             '而这三年恰是史上最低区间，会把最松的环境说成偏紧）。'),
            'is_reference_series': True,
        })
        _mbi['credit_spread_baa'] = _node
        print(f"  ✅ credit_spread_baa 全量重写 {len(_hist)} 点（{_hist[0]['date']} → {_hist[-1]['date']}）")

    # IG OAS 覆盖缺口声明：留白不是「没采到」，是上游没有。写进节点，页面与门禁都看得到。
    _csi2 = _mb.get('credit_spread_ig')
    if _csi2 is not None:
        _csi2['coverage_gaps'] = [{
            'from': '2020-01-02', 'to': '2023-11-06',
            # [2026-12-04 12:10 更正] 原写「上游序列起点为 2023-12-04」是错的。ICE BofA 在 FRED 上
            # 只免费提供**滚动约 3 年窗口**：实测 CSV 端点 cosd=1996-01-01 仍只返回 2023-12-04 起 794 行；
            # API 两次抓取各 785 行，起点从 2023-11-07 前移到 2023-12-04，重叠 766 点 0 处值不同
            # → 同一序列、窗口每日前移。所以 2020-2023 不是「上游没覆盖」，是**已永久滑出免费窗口**。
            # 结论（留白 + Baa 参照）不变，理由必须写准——否则会被当成「再等等就能拿到」。
            'reason': 'FRED 对 ICE BofA BAMLC0A0CM 只免费提供**滚动约 3 年窗口**（每日前移），'
                      '2020-01~2023-11 已永久滑出该窗口，任何时刻重新抓取都拿不到；'
                      '不插值、不换算拼接。参照序列见 credit_spread_baa（Moody\'s Baa，1986 起，全历史）。',
            'decided_by': 'CIO 2026-12-04（裁决②走 A：留白 + 独立参照序列）',
        }]
        _csi2['caliber_note'] = (
            '【不得用于水平判断】本条样本仅约 3 年（源是滚动窗口，这三年恰是信用利差史上最低区间）。'
            '短窗口分位没有跨期可比性：窗口内的「高分位」放到 40 年维度可能仍是极低水平，'
            '拿它说「信用环境偏紧」会把最松的环境说成偏紧（CIO 2026-12-04 裁定）。'
            '水平判断一律用 credit_spread_baa 的 40 年分位；本条分位只能作**方向**参考。'
            '【结构性的，不是权宜之计】IG 历史永远超不过 3 年，而且每天丢一天（存量在替它存档）；'
            'Moody\'s Baa 非 ICE 系列、FRED 给全史 1986 起 10229 点，是这个维度上**唯一可行**的跨周期口径。'
            '分工：IG 只配做「当下方向」的读数，任何跨周期的水平判断只能用 Baa（CIO 2026-12-04 12:10 裁定）。'
            '具体数值见节点 `percentile_snapshot`（含 pct / n / window_start / window_end）。'
            '凡报分位必须同时报窗口长度。')
        _csi2['description'] = ('ICE BofA 美国投资级企业债 OAS（FRED BAMLC0A0CM），<1% 表示信用环境宽松。'
                                '⚠ 2020-01~2023-11 未覆盖：该系列在 FRED 只免费提供滚动约 3 年窗口，'
                                '此区间已永久滑出，见「Moody\'s Baa 企业债利差」参照'
                                '（口径不同，只能比分位不能比数值）。')

    updated = 0
    for path, fred_key in mappings:
        if fred_key not in series:
            continue
        # Navigate to the indicator
        obj = v3
        for key in path:
            obj = obj.get(key)
            if obj is None:
                break
        if obj is not None and 'history' in obj:
            update_indicator_history(obj, series[fred_key], alias=path[-1])
            updated += 1
            print(f"  ✅ Updated {path[-1]} ({len(series[fred_key])} points)")
    
    # [V22-3 2026-11-07 / D-052 附七-6 CIO 2026-12-04] realized_volatility 全量重建
    # 原写法只从 asset_prices.json 的 sp500.daily（滚动 60 天窗口）**追加新日期**，
    # 于是这个序列的窗口 = 脚本上线以来累积的约 1 年，前面挂着一个 2020-01-01=35 的孤立锚点。
    # G30 立起来第一条就撞上它：n=259、window=1.0 年，98.5% 分位只说明「比过去一年都高」，
    # 读的人会当成历史极值——**默认拿「我拉得到的数据」当分母，而不是「判断需要的数据」当分母**。
    # 改法：价格源换成 FRED SP500 日频（只保留最近 10 年滚动窗口，实测 2016-12-05 起），
    # 全量重算 20 日年化，不再「只追加」。FRED 落后一天时用 asset_prices 补尾。
    try:
        import math as _math
        _raw = load_json(RAW_FILE)
        _sp_fred = ((_raw or {}).get('series', {}) or {}).get('sp500') or []
        _closes = {}
        for _d in _sp_fred:
            if isinstance(_d, dict) and _d.get('value') is not None and _d.get('date'):
                _closes[_d['date']] = float(_d['value'])
        # 尾补：asset_prices.json sp500.daily（FRED 通常落后 1 个交易日）
        _ap = json.load(open(DATA_DIR / 'asset_prices.json', encoding='utf-8'))
        for _d in ((_ap.get('prices', {}).get('sp500', {}) or {}).get('daily') or []):
            if isinstance(_d, dict) and _d.get('value') is not None and _d.get('date'):
                _closes.setdefault(_d['date'], float(_d['value']))
        _rv = _mb.get('realized_volatility')
        if _rv is not None and len(_closes) > 21:
            _ser = sorted(_closes.items())
            _rej = _rejected_dates().get('realized_volatility') or set()
            _hist = []
            # [CIO 2026-12-04 / G32] 标签必须落在窗口最后一天。原写法 range(21,...) +
            # range(i-20, i) 让「2026-12-03 的波动率」实际只用到 12-02 收盘，整条序列的
            # 标签比数据超前一个交易日。后果不是数值错，是**归因错位**：
            # 2020-06-12 那个 10.09pp 跳变真正由 06-11 的 -5.89% 引起，按旧标签回查
            # 06-12 当天（+1.31%）会判成「无支撑」——二阶量判据整个失效。
            for i in range(20, len(_ser)):
                _rets = [_math.log(_ser[j][1] / _ser[j-1][1]) for j in range(i - 19, i + 1)]
                _mu = sum(_rets) / 20
                _var = sum((r - _mu) ** 2 for r in _rets) / 19
                _dt = _ser[i][0]
                if _dt in _rej:
                    continue
                _hist.append({'date': _dt, 'value': round(_math.sqrt(_var * 252) * 100, 2)})
            _old_n = len(_rv.get('history') or [])
            _rv['history'] = _hist
            _rv['current'] = _hist[-1]['value'] if _hist else None
            _rv['last_updated'] = datetime.now().strftime('%Y-%m-%d')
            _rv['source'] = '自算: SP500(FRED)日收益20日年化'
            _rv['source_url'] = 'https://fred.stlouisfed.org/series/SP500'
            _rv['description'] = ('标普500 20 日已实现波动率年化（%），低波环境=风险偏好稳定。'
                                  '全量重算自 FRED SP500 日频收盘，不依赖滚动窗口累积。')
            _rv['caliber_note'] = ('20 个交易日对数收益、样本方差(ddof=1)、×√252 年化。'
                                   '样本窗口见 percentile_snapshot（FRED SP500 仅保留最近 10 年滚动窗口，'
                                   '2016-12 起，这是免费日频能拿到的最长历史）。'
                                   '跨窗口不可比：10 年分位含 2020-03 与 2022 两个高波期。')
            print(f"  ✅ realized_volatility 全量重建 {_old_n}→{len(_hist)} 点 "
                  f"({_hist[0]['date']}→{_hist[-1]['date']}) 尾{_hist[-1]['value']}")
    except Exception as _e:
        print(f"  ⚠ realized_volatility 重建失败(不阻断): {_e}")

    # [V22-3 2026-11-07] cn_real_rate 自算续更：中债10Y月频 - CPI同比月频
    # 原值12点半年频停2026-01无源(标NBS/FRED无链路)；月频口径，仅追加新月份不覆盖旧半年点
    try:
        _ap = json.load(open(DATA_DIR / 'asset_prices_monthly.json', encoding='utf-8'))
        _y10 = {d['date']: d['yield'] for d in _ap.get('prices', {}).get('cn_10y_yield') or []
                if isinstance(d, dict) and d.get('yield') is not None}
        _cn = json.load(open(DATA_DIR / 'cn_macro.json', encoding='utf-8'))
        _cpi = {d['date']: d['value'] for d in _cn.get('history', {}).get('cpi_yoy') or []
                if isinstance(d, dict) and d.get('value') is not None}
        _crr = _mb.get('cn_real_rate')
        # .cn.history 是 2020-01～2026-01 的半年频**冻结存档**（只作口径对照，不参与计算）。
        # 活序列是顶层 .history（本段自算追加）。manifest 不得把 .cn/.us 存档当监测序列，
        # 否则活序列在父节点、子分支永远停在冻结点 → 永久假断更（2026-12-03 已修，见 backfill fallback 规则）
        _crrh = (_crr.get('cn') or {}).get('history') if _crr else None
        if _crr is not None:
            _tgt = _crr.setdefault('history', [])
            _exist = {h['date'] for h in _tgt}
            _added = 0
            for _m in sorted(set(_y10) & set(_cpi)):
                if _m not in _exist:
                    _tgt.append({'date': _m, 'value': round(_y10[_m] - _cpi[_m], 2)})
                    _exist.add(_m); _added += 1
            if _added:
                _tgt.sort(key=lambda x: x['date'])
                _crr['current'] = _tgt[-1]['value']
                _crr['last_updated'] = datetime.now().strftime('%Y-%m-%d')
                _crr['source'] = '自算: 中债10Y月频-CPI同比(资产价格层+宏观层)'
                print(f"  ✅ cn_real_rate 自算续更 +{_added}点 尾{_tgt[-1]['date']}={_crr['current']}")
    except Exception as _e:
        print(f"  ⚠ cn_real_rate 自算失败(不阻断): {_e}")

    # 更新_meta
    v3['_meta']['update_time'] = datetime.now().strftime('%Y-%m-%dT%H:%M:%S+08:00')
    # P0-1（2026-11-01 CIO）：废除「每次运行 +5 封顶 100」的假新鲜度——
    # 它与数据真实年龄脱钩，导致页面长期谎报 100。改为按各层
    # last_updated 推算（min 口径），算法单一真值见 scripts/freshness_score.py
    _score, _cutoff, _detail = compute_freshness(v3.get('cycle_layers', {}))
    v3['_meta']['data_freshness_score'] = _score
    v3['_meta']['data_cutoff_date'] = _cutoff
    v3['_meta']['freshness_detail'] = _detail
    v3['_meta']['assessment_overdue'] = is_assessment_overdue(v3['_meta'].get('next_assessment_date'))  # Codex评审建议: 与v4契约对称
    
    save_json(V3_FILE, v3)
    print(f"✅ Updated {updated} indicators in cycle_position_v3.json")

if __name__ == '__main__':
    if not RAW_FILE.exists():
        print("❌ fred_raw.json not found. Run fetch_fred_data.py first.")
    else:
        fred_raw = load_json(RAW_FILE)
        update_v3_json(fred_raw)
