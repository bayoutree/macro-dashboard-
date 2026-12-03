#!/usr/bin/env python3
"""
获取美国宏观经济数据 → data/us_macro.json
数据源: FRED API (fredapi)
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import json
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from config import (
    FRED_API_KEY, logger, today_str, safe_float, save_json,
    series_to_history, ts_to_date_str, DATA_DIR
)

# ============================================================
# FRED 连接
# ============================================================

def _yoy_calendar(series, periods=12):
    """日历月对齐同比：t 与 t-periods 个月（按年月配对），任一端缺值则该月不可算。

    不能用 series.shift(periods)：上游存在整月缺值（FRED CPIAUCSL 2025-10 为空，
    BLS 当月停发），shift 会静默跳到 13 个月前，把 2026-09 的 3.7173 算成 4.0233。
    """
    if series is None or series.empty:
        return pd.Series(dtype=float)
    s = series.dropna().sort_index()
    if s.empty:
        return pd.Series(dtype=float)
    idx = pd.to_datetime(s.index)
    keyed = pd.Series(s.values, index=idx.to_period("M"))
    keyed = keyed[~keyed.index.duplicated(keep="last")]
    out = {}
    for per, val in keyed.items():
        prev = per - periods
        if prev in keyed.index:
            out[per.to_timestamp()] = (float(val) / float(keyed.loc[prev]) - 1) * 100
    return pd.Series(out).sort_index() if out else pd.Series(dtype=float)


def get_fred():
    if not FRED_API_KEY:
        raise RuntimeError("FRED_API_KEY 环境变量未设置")
    from fredapi import Fred
    return Fred(api_key=FRED_API_KEY)


def fetch_series(fred, series_id, start="2020-01-01"):
    """安全获取单个 FRED 序列"""
    try:
        s = fred.get_series(series_id, observation_start=start)
        s = s.dropna()
        logger.info(f"  ✓ {series_id}: {len(s)} 个数据点, 最新={s.index[-1]}")
        return s
    except Exception as e:
        logger.warning(f"  ✗ {series_id}: {e}")
        return pd.Series(dtype=float)


def _sina_usdcny_spot():
    """新浪在岸人民币现货（hq.sinajs.cn fx_susdcny）→ (date, value) 或 None。

    [2026-12-02] 背景：FRED DEXCHUS（H.10 系）发布节奏滞后——2026-11-23 之后连续 7 个
    交易日无新值，而同期 H.15 系（DGS10/VIXCLS/SP500）已到 11-27/11-30，导致
    `usdcny_market` 被判 STALE（critical/block）。实测新浪现货 12-02 有值，故用现货兜底。
    边界：只补「卡值 + 日期」，history 仍用 FRED 官方序列，不混源；source 字段留痕。
    """
    try:
        import requests
        r = requests.get('https://hq.sinajs.cn/list=fx_susdcny',
                         headers={'Referer': 'https://finance.sina.com.cn',
                                  'User-Agent': 'Mozilla/5.0'},
                         timeout=20)
        r.encoding = 'gbk'
        body = r.text.split('"')[1] if '"' in r.text else ''
        cells = body.split(',')
        if len(cells) < 18:
            return None
        date = (cells[17] or '').strip()
        raw = (cells[8] or '').strip() or (cells[1] or '').strip()
        val = float(raw)
        if len(date) != 10 or val <= 0:
            return None
        return date, val
    except Exception as e:
        logger.warning(f"  ⚠ 新浪 USDCNY 现货不可用（{type(e).__name__}），沿用 FRED 末点")
        return None


def _biz_days_between(d0: str, d1: str) -> int:
    """d0→d1 之间的工作日数（不含 d0，含 d1）；解析失败返回 -1。"""
    try:
        a = datetime.strptime(d0[:10], '%Y-%m-%d').date()
        b = datetime.strptime(d1[:10], '%Y-%m-%d').date()
    except Exception:
        return -1
    n, cur = 0, a
    while cur < b:
        cur = cur + timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


_AUTO = object()   # 哨兵：区分「未传参→自动探现货」与「显式无现货」


def resolve_usdcny(dexchus, spot=_AUTO, min_lag=2):
    """决定 USD/CNY 卡值取哪个源 → (value, date, source)。

    规则（2026-12-02 巡检 HC-D-015 处置）：
      · FRED DEXCHUS 有值且落后现货 < min_lag 个交易日 → 用 FRED（官方口径）；
      · 落后 ≥ min_lag 个交易日 → 用新浪现货补卡值（history 不混源，source 留痕）；
      · 现货取不到 / 解析失败 → 退回 FRED 末点，不因兜底失败而中断采集。
    """
    if dexchus is not None and not dexchus.empty:
        val = safe_float(dexchus.iloc[-1])
        date = ts_to_date_str(dexchus.index[-1])
    else:
        val, date = None, None

    if spot is _AUTO:
        spot = _sina_usdcny_spot()
    if not spot:
        return val, date, 'fred:DEXCHUS'
    if date is None:
        logger.warning(f"  ⚠ FRED DEXCHUS 无数据，卡值改用新浪现货 {spot[0]}={spot[1]}")
        return spot[1], spot[0], 'sina:fx_susdcny（FRED 无值兜底）'
    lag = _biz_days_between(str(date), spot[0])
    if lag >= min_lag and spot[0] > str(date)[:10]:
        logger.warning(f"  ⚠ FRED DEXCHUS 末点 {date} 落后 {lag} 个交易日，"
                       f"卡值改用新浪现货 {spot[0]}={spot[1]}")
        return spot[1], spot[0], 'sina:fx_susdcny（FRED DEXCHUS 发布滞后，仅补卡值）'
    return val, date, 'fred:DEXCHUS'


# ============================================================
# 主逻辑
# ============================================================
def main():
    logger.info("=" * 60)
    logger.info("开始获取美国宏观数据 (FRED)")
    logger.info("=" * 60)

    fred = get_fred()

    # ---------- 领先指标 ----------
    logger.info("\n[1/4] 领先指标...")
    # NAPM (ISM PMI) may not be available in current FRED API; try alternatives
    pmi = fetch_series(fred, "NAPM", "2019-01-01")
    if pmi.empty:
        # Fallback: try ISM Manufacturing PMI via alternative FRED series
        pmi = fetch_series(fred, "MANPISMI", "2019-01-01")
    if pmi.empty:
        logger.info("  ⚠ ISM PMI 不可用，将从 ISM 网站获取或留空")
    # OECD Composite Leading Indicator (CLI)
    # Primary FRED series; if stale, try alternatives
    oecd_cli = fetch_series(fred, "USALORSGPNOSTSAM", "2019-01-01")
    # Check staleness: if data older than 6 months, try fallback series
    oecd_cli_stale = False
    if not oecd_cli.empty:
        from datetime import timedelta as _td
        _cutoff = pd.Timestamp.today() - _td(days=180)
        if pd.Timestamp(oecd_cli.index[-1]) < _cutoff:
            oecd_cli_stale = True
            logger.warning(f"  ⚠ OECD CLI 数据陈旧 (最新: {oecd_cli.index[-1]}), 尝试备用系列...")
            # Try alternative FRED series for OECD CLI
            oecd_cli_alt = fetch_series(fred, "CLIMNTH02_USA_OECDST", "2019-01-01")
            if oecd_cli_alt.empty:
                oecd_cli_alt = fetch_series(fred, "USAORSGPNOSTSAM", "2019-01-01")
            if not oecd_cli_alt.empty and pd.Timestamp(oecd_cli_alt.index[-1]) > pd.Timestamp(oecd_cli.index[-1]):
                oecd_cli = oecd_cli_alt
                oecd_cli_stale = False
                logger.info(f"  ✓ 使用备用 OECD CLI 序列, 最新: {oecd_cli.index[-1]}")

    # ---------- 同步指标 ----------
    logger.info("\n[2/4] 同步指标...")
    # SSOT(T-1, 2026-10-10): 与主源 macro-econ-dashboard/scripts/fetch_us.py 对齐口径——
    # 美国 GDP 同比改用 FRED "GDP"(实际GDP水平) 的 4 季度同比，替代 A191RL1Q225SBEA
    # (环比折年率)，消除表3 #1 跨文件口径冲突。
    gdp = fetch_series(fred, "GDP", "2016-01-01")
    unemployment = fetch_series(fred, "UNRATE", "2019-01-01")

    # ---------- 滞后指标 ----------
    logger.info("\n[3/4] 滞后指标...")
    cpi = fetch_series(fred, "CPIAUCSL", "2019-01-01")
    # SSOT(T-1, 2026-10-10): PPI 改用 PPIFIS(最终服务)同比，与主源 fetch_us.py 对齐，
    # 消除表3 #3 跨文件冲突（PPIACO 综合口径波动更大）。
    ppi = fetch_series(fred, "PPIFIS", "2019-01-01")
    fed_funds = fetch_series(fred, "FEDFUNDS", "2019-01-01")

    # ---------- 利率 & 市场 ----------
    logger.info("\n[4/4] 利率与市场...")
    dgs10 = fetch_series(fred, "DGS10", "2019-01-01")
    dgs2 = fetch_series(fred, "DGS2", "2019-01-01")
    # [V22-3 2026-11-07] 3月国债+零售销售接入——freshness_gate裁决清单条目，
    # 原manifest自认"无此序列按GAP处理"致每日BLOCK误报（50个open issue无人看的根源之一）
    dgs3m = fetch_series(fred, "DGS3MO", "2019-01-01")
    rsafs = fetch_series(fred, "RSAFS", "2019-01-01")
    tips = fetch_series(fred, "DFII10", "2019-01-01")
    breakeven = fetch_series(fred, "T10YIE", "2019-01-01")
    term_prem = fetch_series(fred, "THREEFYTP10", "2019-01-01")
    sp500 = fetch_series(fred, "SP500", "2019-01-01")
    vix = fetch_series(fred, "VIXCLS", "2019-01-01")
    walcl = fetch_series(fred, "WALCL", "2019-01-01")
    # v3.4: USD/CNY exchange rate for external liquidity card
    dexchus = fetch_series(fred, "DEXCHUS", "2019-01-01")
    if dexchus.empty:
        # Fallback: DEXCNUS (same series, different FRED code)
        dexchus = fetch_series(fred, "DEXCNUS", "2019-01-01")

    # ---- USD/CNY 卡值兜底（2026-12-02，对应 12 月巡检 HC-D-015）----
    usdcny_val, usdcny_date, usdcny_src = resolve_usdcny(dexchus)

    # ---- P2-1 补齐美国灰灯缺口：工业产出 / 非农 / 领先指标 ----
    indpro = fetch_series(fred, "INDPRO", "2019-01-01")   # 工业产出指数
    payems = fetch_series(fred, "PAYEMS", "2019-01-01")   # 非农就业人数
    lei = fetch_series(fred, "USSLIND", "2019-01-01")     # 费城联储领先指数(LEI 代理)
    if lei.empty:
        lei = fetch_series(fred, "ICSA", "2019-01-01")    # 备用：初请失业金(反向领先)

    # ============================================================
    # 计算衍生指标
    # ============================================================
    # CPI 同比（日历月对齐，勿用 shift——见 _yoy_calendar 注释）
    cpi_yoy = _yoy_calendar(cpi, 12)

    # PPI 同比
    ppi_yoy = pd.Series(dtype=float)
    if not ppi.empty and len(ppi) >= 13:
        ppi_yoy = _yoy_calendar(ppi, 12)
        ppi_yoy = ppi_yoy.dropna()

    # GDP 同比（4 季度，SSOT 口径）
    gdp_yoy = pd.Series(dtype=float)
    if not gdp.empty and len(gdp) >= 5:
        gdp_yoy = (gdp / gdp.shift(4) - 1) * 100
        gdp_yoy = gdp_yoy.dropna()

    # 工业产出同比（12 月）
    indpro_yoy = pd.Series(dtype=float)
    if not indpro.empty and len(indpro) >= 13:
        indpro_yoy = _yoy_calendar(indpro, 12)
        indpro_yoy = indpro_yoy.dropna()

    # 非农就业同比（12 月）
    payems_yoy = pd.Series(dtype=float)
    if not payems.empty and len(payems) >= 13:
        payems_yoy = _yoy_calendar(payems, 12)
        payems_yoy = payems_yoy.dropna()

    # 10Y-2Y 利差
    yield_spread = pd.Series(dtype=float)
    if not dgs10.empty and not dgs2.empty:
        common_idx = dgs10.index.intersection(dgs2.index)
        if len(common_idx) > 0:
            yield_spread = dgs10.loc[common_idx] - dgs2.loc[common_idx]

    # ============================================================
    # 构建输出 JSON
    # ============================================================
    logger.info("\n构建输出 JSON...")

    def latest_val(s):
        if s.empty:
            return None, None
        return safe_float(s.iloc[-1]), ts_to_date_str(s.index[-1])

    def latest_month(s):
        if s.empty:
            return None, None
        dt = s.index[-1]
        return safe_float(s.iloc[-1]), pd.Timestamp(dt).strftime("%Y-%m")

    pmi_val, pmi_date = latest_month(pmi)

    # [2026-11-13 修·数据真实性] FRED 已因版权下架 ISM 系列（NAPM / MANPISMI 均取不到），
    # leading.ism_pmi 恒为 null、history.ism_pmi 恒为空；前端此前用 `?? 51.8` 加 12 个月
    # 编造序列兜底，与真值 55.5@2026-10 相差 3.7 点且方向相反。此处回落到
    # data/ism_pmi.json —— fetch_ism_pmi.py 经 PR Newswire 的 ISM 官方稿续采，
    # 683 点、1969-12 起，与 akshare 金十源在重叠月 2025-08 互验一致（48.7）。
    _ism_direct_hist = None
    if pmi_val is None:
        try:
            _p = DATA_DIR / "ism_pmi.json"
            if _p.exists():
                _d = json.loads(_p.read_text(encoding="utf-8"))
                _lat = _d.get("latest") or {}
                if _lat.get("value") is not None:
                    pmi_val = _lat["value"]
                    pmi_date = _lat.get("date")
                    _ism_direct_hist = _d.get("history") or []
                    logger.info(f"  ISM PMI 回落直采源: {pmi_val} @ {pmi_date}"
                                f"（{len(_ism_direct_hist)} 点，{_d.get('source')}）")
            else:
                logger.warning("  ISM PMI: FRED 无数据且 data/ism_pmi.json 不存在，保持 null")
        except Exception as _e:
            logger.warning(f"  ISM PMI 直采源读取失败: {type(_e).__name__}: {_e}")
    unemp_val, unemp_date = latest_month(unemployment)
    gdp_val, gdp_date_raw = latest_val(gdp_yoy if not gdp_yoy.empty else gdp)
    cpi_yoy_val, cpi_yoy_date = latest_month(cpi_yoy)
    ppi_yoy_val, ppi_yoy_date = latest_month(ppi_yoy)
    ff_val, ff_date = latest_month(fed_funds)
    indpro_val, indpro_date = latest_month(indpro_yoy)
    payems_val, payems_date = latest_month(payems_yoy)
    lei_val, lei_date = latest_month(lei)
    d10_val, _ = latest_val(dgs10)
    d2_val, _ = latest_val(dgs2)
    spread_val, _ = latest_val(yield_spread)

    # GDP 日期格式化为 Qx
    gdp_date_str = None
    if gdp_date_raw:
        try:
            dt = pd.Timestamp(gdp_date_raw)
            q = (dt.month - 1) // 3 + 1
            gdp_date_str = f"{dt.year}Q{q}"
        except:
            gdp_date_str = str(gdp_date_raw)[:7]

    # PMI 趋势判断
    pmi_trend = "unknown"
    if pmi_val is not None:
        if pmi_val > 50:
            pmi_trend = "expanding"
        else:
            pmi_trend = "contracting"

    # 联邦基金利率格式化
    ff_str = None
    if ff_val is not None:
        ff_str = f"{ff_val:.2f}%"

    # ---------- 历史数据 ----------
    history = {}

    # GDP 历史 (季度, 4 季度同比)
    if not gdp_yoy.empty:
        h = []
        for dt, val in gdp_yoy.tail(16).items():
            try:
                ts = pd.Timestamp(dt)
                q = (ts.month - 1) // 3 + 1
                h.append({"date": f"{ts.year}Q{q}", "value": safe_float(val)})
            except:
                pass
        history["gdp_growth"] = h

    # CPI 同比历史 (月度)
    history["cpi_yoy"] = series_to_history(cpi_yoy, freq="monthly", max_points=36)

    # PPI 同比历史
    history["ppi_yoy"] = series_to_history(ppi_yoy, freq="monthly", max_points=36)

    # 失业率历史
    history["unemployment"] = series_to_history(unemployment, freq="monthly", max_points=36)

    # P2-1 补齐历史：工业产出 / 非农 / 领先指标
    history["industrial_production"] = series_to_history(indpro_yoy, freq="monthly", max_points=36)
    history["nonfarm_payrolls_yoy"] = series_to_history(payems_yoy, freq="monthly", max_points=36)
    # [2026-11-13 主人令] lei 已删除：Conference Board 收回 USSLIND 版权，FRED 止于
    # 2020-02（约 2480 天），前端从未渲染。不再输出该字段，避免以陈旧数据冒充有效。

    # PMI 历史
    history["ism_pmi"] = (_ism_direct_hist
                          if _ism_direct_hist
                          else series_to_history(pmi, freq="monthly", max_points=36))

    # 联邦基金利率历史
    history["fed_funds"] = series_to_history(fed_funds, freq="monthly", max_points=36)

    # 10Y 国债收益率历史 (日频)
    history["yield_10y"] = series_to_history(dgs10, freq="daily", max_points=250)

    # 2Y 国债收益率历史
    history["yield_2y"] = series_to_history(dgs2, freq="daily", max_points=250)

    # [V22-3] 3M 国债收益率历史（日频）
    history["yield_3m"] = series_to_history(dgs3m, freq="daily", max_points=250)

    # [V22-3] 零售销售历史（月频，level 十亿美元）
    history["retail_sales"] = series_to_history(rsafs, freq="monthly", max_points=36)

    # 期限溢价历史
    history["term_premium"] = series_to_history(term_prem, freq="daily", max_points=250)

    # 通胀预期历史
    history["inflation_expectation"] = series_to_history(breakeven, freq="daily", max_points=250)

    # 实际利率历史
    history["real_rate_10y"] = series_to_history(tips, freq="daily", max_points=250)

    # S&P 500 历史
    history["sp500"] = series_to_history(sp500, freq="daily", max_points=250)

    # VIX 历史
    history["vix"] = series_to_history(vix, freq="daily", max_points=250)

    # 美联储资产负债表历史
    history["fed_balance"] = series_to_history(walcl, freq="daily", max_points=250)

    # 10Y-2Y 利差历史
    history["yield_spread_10y_2y"] = series_to_history(yield_spread, freq="daily", max_points=250)

    # OECD CLI 历史
    # [2026-11-13 主人令] oecd_cli 已删除：FRED 该系列止于 2023-11（1108 天），
    # 前端 js/app.js 早已摘除该卡。不再输出，防止陈旧值被误接回渲染。

    # v3.4: USD/CNY 汇率历史
    history["usdcny"] = series_to_history(dexchus, freq="daily", max_points=250)

    # ============================================================
    # 最终 JSON
    # ============================================================
    output = {
        "update_time": today_str(),
        "leading": {
            "ism_pmi": {"value": pmi_val, "date": pmi_date, "trend": pmi_trend},
            "yield_curve_10y_2y": {"value": safe_float(spread_val), "date": ts_to_date_str(yield_spread.index[-1]) if not yield_spread.empty else None},
            # [2026-11-13 主人令] lei / oecd_cli 已删除（上游永久停更，前端不渲染）
        },
        "coincident": {
            "gdp_growth": {"value": gdp_val, "date": gdp_date_str},
            "unemployment": {"value": unemp_val, "date": unemp_date},
            "industrial_production": {"value": indpro_val, "date": indpro_date},
            "nonfarm_payrolls_yoy": {"value": payems_val, "date": payems_date}
        },
        "cyclical": {
            # [V22-3 2026-11-07] 零售销售接入（RSAFS月频level）——freshness_gate裁决清单条目
            "retail_sales": {"value": safe_float(rsafs.iloc[-1]) if not rsafs.empty else None,
                             "date": rsafs.index[-1].strftime('%Y-%m') if not rsafs.empty else None,
                             "unit": "十亿美元", "freq": "monthly"}
        },
        "lagging": {
            "cpi_yoy": {"value": cpi_yoy_val, "date": cpi_yoy_date},
            "ppi_yoy": {"value": ppi_yoy_val, "date": ppi_yoy_date},
            "fed_funds_rate": {"value": ff_str, "date": ff_date}
        },
        "rates": {
            "yield_10y": {"value": safe_float(d10_val), "date": ts_to_date_str(dgs10.index[-1]) if not dgs10.empty else None},
            "yield_2y": {"value": safe_float(d2_val), "date": ts_to_date_str(dgs2.index[-1]) if not dgs2.empty else None},
            "yield_3m": {"value": safe_float(dgs3m.iloc[-1]) if not dgs3m.empty else None,
                         "date": ts_to_date_str(dgs3m.index[-1]) if not dgs3m.empty else None},
            "real_rate_10y": {"value": safe_float(tips.iloc[-1]) if not tips.empty else None,
                              "date": ts_to_date_str(tips.index[-1]) if not tips.empty else None},
            "inflation_expectation": {"value": safe_float(breakeven.iloc[-1]) if not breakeven.empty else None,
                                      "date": ts_to_date_str(breakeven.index[-1]) if not breakeven.empty else None},
            "term_premium": {"value": safe_float(term_prem.iloc[-1]) if not term_prem.empty else None,
                             "date": ts_to_date_str(term_prem.index[-1]) if not term_prem.empty else None}
        },
        "market": {
            "sp500": {"value": safe_float(sp500.iloc[-1]) if not sp500.empty else None,
                      "date": ts_to_date_str(sp500.index[-1]) if not sp500.empty else None},
            "vix": {"value": safe_float(vix.iloc[-1]) if not vix.empty else None,
                    "date": ts_to_date_str(vix.index[-1]) if not vix.empty else None},
            "fed_balance": {"value": safe_float(walcl.iloc[-1]) if not walcl.empty else None,
                            "date": ts_to_date_str(walcl.index[-1]) if not walcl.empty else None},
            "usdcny": {"value": usdcny_val, "date": usdcny_date, "source": usdcny_src}
        },
        "history": history
    }

    save_json(output, "us_macro.json")
    logger.info("\n✅ us_macro.json 生成完成!")
    return output


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logger.error(f"❌ 获取美国宏观数据失败: {e}", exc_info=True)
        sys.exit(1)
