#!/usr/bin/env python3
"""
collect_microstructure.py - v3.4.6 第三步第一批真采集
====================================================
采集4个指标的真实数据：
  1. crowding_ratio     交易拥挤度（前5%个股成交额占比）
  2. break_net_rate     破净率（PB<1且PB>0个股占比）
  3. industry_concentration 行业成交集中度（HHI）
  4. concentration_trend    交易集中度趋势

数据源优先级：
  - 主源: akshare ak.stock_zh_a_spot_em()（东财push2）
  - 备用源: 新浪全A快照 API（云端实测可用 2026-09-07）
  - 行业板块: ak.stock_board_industry_name_em()（东财）→ 若不通则跳过置灰

写入目标: data/timing_scores.json 对应 indicators 节点
  - value/score 更新
  - history 追加真实周频点 {date, value}
  - 严禁 random/插值/静态快照冒充

用法:
  python collect_microstructure.py              # 正常运行
  python collect_microstructure.py --dry-run    # 仅打印不写入
"""

import sys
import os
import json
import math
import time
import argparse
import urllib.request
from datetime import datetime, date, timedelta
from pathlib import Path

# ============================================================
# 路径配置
# ============================================================
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
DATA_DIR = PROJECT_ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

import logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("collect_micro")


# ============================================================
# 工具函数
# ============================================================
def today_str():
    return date.today().isoformat()


def safe_float(val, default=None):
    if val is None:
        return default
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else round(f, 6)
    except (ValueError, TypeError):
        return default


def load_timing_scores():
    fp = DATA_DIR / "timing_scores.json"
    if not fp.exists():
        logger.error("timing_scores.json 不存在！")
        return None
    with open(fp, "r", encoding="utf-8") as f:
        return json.load(f)


def save_timing_scores(data):
    fp = DATA_DIR / "timing_scores.json"
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, default=str)
    size_kb = fp.stat().st_size / 1024
    logger.info(f"💾 已保存 timing_scores.json ({size_kb:.1f} KB)")


def get_monday_of_week(d=None):
    """获取本周一日期（用于周频判断）"""
    if d is None:
        d = date.today()
    return d - timedelta(days=d.weekday())


def is_this_week_already_recorded(history_list):
    """检查 history 是否已有本周数据点"""
    if not history_list:
        return False
    this_monday = get_monday_of_week()
    for point in history_list:
        d_str = point.get("date", "")
        try:
            pd = datetime.strptime(d_str, "%Y-%m-%d").date()
            if get_monday_of_week(pd) == this_monday:
                return True
        except (ValueError, TypeError):
            continue
    return False


def append_or_update_history(history_list, new_point):
    """
    追加历史点，周频规则：
    - 若本周已有数据点，则更新
    - 否则追加新点
    """
    this_monday = get_monday_of_week()
    updated = False
    for i, point in enumerate(history_list):
        d_str = point.get("date", "")
        try:
            pd = datetime.strptime(d_str, "%Y-%m-%d").date()
            if get_monday_of_week(pd) == this_monday:
                history_list[i] = new_point
                updated = True
                logger.info(f"  📝 本周已有数据点，更新: {d_str} → {new_point['date']}")
                break
        except (ValueError, TypeError):
            continue
    if not updated:
        history_list.append(new_point)
        logger.info(f"  📝 追加新历史点: {new_point}")
    return history_list


# ============================================================
# 数据获取：东财 → 新浪降级
# ============================================================
def fetch_all_a_stocks_akshare():
    """
    主源：akshare stock_zh_a_spot_em()
    返回: list[dict] with keys: code, amount, pb, turnover_ratio, total_mv
    """
    logger.info("📡 [主源] 尝试 akshare stock_zh_a_spot_em()...")
    try:
        import akshare as ak
        import ak_compat  # noqa: F401  AKShare 改名兼容层（2026-11-17，scripts/ak_compat.py）
        import pandas as pd
        df = ak.stock_zh_a_spot_em()
        if df is None or df.empty:
            raise ValueError("返回空数据")
        
        stocks = []
        for _, row in df.iterrows():
            amount = safe_float(row.get("成交额", 0))
            pb = safe_float(row.get("市净率"))
            if amount is None or amount <= 0:
                continue
            stocks.append({
                "code": str(row.get("代码", "")),
                "name": str(row.get("名称", "")),
                "amount": amount,
                "pb": pb,
            })
        logger.info(f"  ✅ akshare: {len(stocks)} 只有效股票")
        return stocks, "akshare"
    except Exception as e:
        logger.warning(f"  ❌ akshare 失败: {e}")
        return [], None


def fetch_all_a_stocks_sina():
    """
    备用源：新浪全A快照 API
    分页拉取全A股数据
    返回: list[dict] with keys: code, amount, pb, turnover_ratio
    """
    logger.info("📡 [备源] 使用新浪全A快照 API...")
    all_stocks = []
    page = 1
    base_url = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
    
    while True:
        url = f"{base_url}?page={page}&num=100&sort=amount&asc=0&node=hs_a"
        req = urllib.request.Request(url, headers={
            "Referer": "https://finance.sina.com.cn",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        try:
            resp = urllib.request.urlopen(req, timeout=20)
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
        except Exception as e:
            logger.error(f"  ❌ 新浪第{page}页失败: {e}")
            break
        
        if not data:
            break
        
        for item in data:
            amount = safe_float(item.get("amount", 0))
            pb = safe_float(item.get("pb"))
            if amount is None or amount <= 0:
                continue
            all_stocks.append({
                "code": str(item.get("code", "")),
                "name": str(item.get("name", "")),
                "amount": amount,
                "pb": pb,
            })
        
        if len(data) < 100:
            break
        page += 1
        
        # 避免请求过快
        if page % 10 == 0:
            time.sleep(0.3)
    
    logger.info(f"  ✅ 新浪: {len(all_stocks)} 只有效股票 (翻页{page}次)")
    return all_stocks, "sina" if all_stocks else None


# 全A有效股票数下限（2026-12-02 HC-D-041 三次修）。
# 实测：东财全量约 5500-5600 只；新浪备源正常时 5572 只。
# 残缺快照（翻页中途被限流、amount 字段大面积为 0）会让「前 5% 成交额占比」这类
# 结构指标严重失真——12-02 曾用 2371 只（43% 覆盖）算出拥挤度 12.48%，
# 而前一周稳定在 44-47%。低于下限一律视为「没取到」，走降级而非采信。
MIN_VALID_STOCKS = 3500


def fetch_all_a_stocks():
    """
    获取全A股数据，东财优先→新浪降级
    返回: (stocks_list, source_name)；覆盖度不足时返回 ([], None)
    """
    stocks, source = fetch_all_a_stocks_akshare()
    if stocks and len(stocks) >= MIN_VALID_STOCKS:
        return stocks, source
    if stocks:
        logger.warning(f"  ⚠️ akshare 快照不完整：{len(stocks)} 只 < 下限 {MIN_VALID_STOCKS}，视为没取到")
    logger.info("⚠️ 东财不通，降级到新浪...")
    stocks, source = fetch_all_a_stocks_sina()
    if stocks and len(stocks) >= MIN_VALID_STOCKS:
        return stocks, source
    if stocks:
        logger.error(f"  ❌ 新浪快照不完整：{len(stocks)} 只 < 下限 {MIN_VALID_STOCKS}，"
                     f"残缺快照会让拥挤度/破净率严重失真，视为没取到")
    logger.error("❌ 两个数据源均失败！")
    return [], None


def _write_boards_health(ok: bool, boards: int = 0, err: str = ""):
    """记录行业板块采集健康状态，供月度门禁判断"静默停更"。"""
    import json as _json, os as _os
    from datetime import datetime as _dt
    path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                         "data", "collector_health.json")
    try:
        data = {}
        if _os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = _json.load(f) or {}
        key = "micro_structure_boards"
        prev = data.get(key) or {}
        now = _dt.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
        if ok:
            data[key] = {"status": "OK", "boards": boards, "last_success": now[:10], "checked_at": now}
        else:
            data[key] = {"status": "UNAVAILABLE", "boards": 0, "err": err,
                         "last_success": prev.get("last_success"), "checked_at": now}
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:  # 标记失败不得影响主流程
        logger.warning(f"  ⚠️ collector_health 写入失败: {e}")


def fetch_industry_boards_sw():
    """
    [2026-12-02 HC-D-041 换源] 行业成交额 → 申万一级 31 行业（同口径，可续接既有 HHI 历史）

    旧源：东财 push2 stock_board_industry_name_em()。GitHub runner IP 被限流到断连，
          3 次退避（30/60s）全失败，行业集中度自 2026-10-18 起静默停在旧值 44 天。
    为什么选申万一级而不是新浪 49 行业：既有 history（247 点，476~1570，末点 933.4）
    是「申万一级 31 行业 HHI×10000」口径，申万一级 2026-12-02 实测 1131，落在历史分布内；
    新浪 49 行业实测 686，粗分类必然更分散，直接续接会让读数突降约 26%，属口径跳变。

    返回: (boards, source, comparable)
    """
    logger.info("📡 [行业] 申万一级 31 行业成交额 index_spot_sw()...")
    try:
        import akshare as ak
        import ak_compat  # noqa: F401  AKShare 改名兼容层（2026-11-17，scripts/ak_compat.py）
        df = ak.index_spot_sw(symbol="一级行业")
        if df is None or df.empty:
            raise ValueError("返回空数据")
        boards = []
        for _, row in df.iterrows():
            name = str(row.get("指数名称", ""))
            amount = safe_float(row.get("成交额", 0))
            if amount and amount > 0:
                boards.append({"name": name, "amount": amount})
        if len(boards) < 20:
            raise ValueError(f"行业数异常: {len(boards)}（申万一级应 31 个）")
        logger.info(f"  ✅ 行业板块(申万一级): {len(boards)} 个")
        _write_boards_health(ok=True, boards=len(boards))
        return boards, "sw_level1", True
    except Exception as e:
        logger.warning(f"  ❌ 申万一级行业失败: {e}（本次跳过，行业集中度保持旧值）")
        _write_boards_health(ok=False, err=str(e)[:200])
        return [], None, None


def fetch_industry_boards_ths():
    """备源：同花顺 90 行业成交额（stock_board_industry_summary_ths）

    口径与申万一级 31 行业**不同**（90 vs 31 个分类，粗细分不一致），HHI 不可直接续接。
    是否可换算由 tools/healthcheck/boards_overlap_regress.py 的重叠窗口回归给出：
    换算系数 CV<=10% 才允许换算，否则只做「有值但灰灯」。
    返回: (boards, "ths_90", False)
    """
    logger.info("📡 [行业·备源] 同花顺 90 行业 stock_board_industry_summary_ths()...")
    import akshare as ak
    import ak_compat  # noqa: F401
    df = ak.stock_board_industry_summary_ths()
    if df is None or df.empty:
        raise ValueError("返回空数据")
    boards = []
    for _, row in df.iterrows():
        name = str(row.get("板块", ""))
        amount = safe_float(row.get("总成交额", 0))
        if amount and amount > 0:
            boards.append({"name": name, "amount": amount})
    if len(boards) < 60:
        raise ValueError(f"行业数异常: {len(boards)}（同花顺应 90 个）")
    logger.info(f"  ✅ 行业板块(同花顺): {len(boards)} 个（口径不可比，需换算或灰灯）")
    return boards, "ths_90", False


def fetch_industry_boards_em():
    """第三顺位：东财 push2 原口径（同申万 31 类不可比，但属原始 HHI 口径）

    CI runner IP 长期被限流，仅在本地/非限流 IP 上作为兜底；失败不计入主流程错误。
    返回: (boards, "em_push2", True)
    """
    logger.info("📡 [行业·第三顺位] 东财 push2 stock_board_industry_name_em()...")
    import akshare as ak
    import ak_compat  # noqa: F401
    df = ak.stock_board_industry_name_em()
    if df is None or df.empty:
        raise ValueError("返回空数据")
    boards = []
    for _, row in df.iterrows():
        name = str(row.get("板块名称", ""))
        amount = safe_float(row.get("成交额", 0))
        if amount and amount > 0:
            boards.append({"name": name, "amount": amount})
    if len(boards) < 40:
        raise ValueError(f"行业数异常: {len(boards)}")
    logger.info(f"  ✅ 行业板块(东财): {len(boards)} 个")
    return boards, "em_push2", True


def _load_overlap_coef():
    """读重叠窗口回归结果，返回 (k, cv, n)：sw_hhi ≈ k × ths_hhi"""
    import json as _json, os as _os
    path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                         "data", "boards_overlap.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = _json.load(f)
        st = d.get("stats") or {}
        return st.get("k"), st.get("cv"), st.get("n", 0)
    except Exception:
        return None, None, 0


def fetch_industry_boards():
    """主/备/降级链：申万一级（同口径）→ 同花顺 90（口径不同）→ 东财 push2（原口径）

    返回: (boards, source, comparable)
    失败链全程留痕：切备源时写 collector_health 的 source_used / fallback_reason。
    """
    errors = []
    for fn in (fetch_industry_boards_sw, fetch_industry_boards_ths, fetch_industry_boards_em):
        try:
            boards, src, comparable = fn()
            if boards:
                if src != "sw_level1":
                    logger.warning(f"  ⚠️ 主源不可用，已切备源 {src}（不可比={not comparable}）")
                    _write_boards_health(ok=True, boards=len(boards))
                    _record_fallback(src, errors)
                return boards, src, comparable
        except Exception as e:
            errors.append(f"{fn.__name__}: {type(e).__name__}: {e}")
            logger.warning(f"  ❌ {fn.__name__} 失败: {e}")
    _write_boards_health(ok=False, err="; ".join(errors)[:200])
    logger.error("❌ 行业板块三个源全失败")
    return [], None, None


def _record_fallback(src, errors):
    """把「切了备源」写进 collector_health，禁止静默兜底"""
    import json as _json, os as _os
    path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                         "data", "collector_health.json")
    try:
        data = {}
        if _os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = _json.load(f) or {}
        data.setdefault("micro_structure_boards", {})["source_used"] = src
        data["micro_structure_boards"]["fallback_reason"] = "; ".join(errors)[:300]
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"  ⚠️ fallback 留痕写入失败: {e}")


# ============================================================
# 指标计算
# ============================================================
def calc_crowding_ratio(stocks):
    """
    交易拥挤度：全A个股成交额降序，前5%个股成交额之和 ÷ 全市场总成交额
    返回: (value_pct, score)
      value_pct: 百分比数值（如 52.3 表示 52.3%）
      score: 0-100 评分
    """
    if not stocks:
        return None, None
    
    # 按成交额降序排列
    sorted_stocks = sorted(stocks, key=lambda x: x["amount"], reverse=True)
    total_amount = sum(s["amount"] for s in sorted_stocks)
    
    if total_amount <= 0:
        return None, None
    
    # 前5%个股
    top_n = max(1, int(len(sorted_stocks) * 0.05))
    top_amount = sum(s["amount"] for s in sorted_stocks[:top_n])
    
    crowding_pct = round(top_amount / total_amount * 100, 2)
    
    # 评分逻辑：
    # <35%: 25分（极度分散，市场冷淡）
    # 35-40%: 40分（正常偏低）
    # 40-48%: 55分（正常区间）
    # 48-55%: 70分（偏热）
    # 55-65%: 80分（过热）
    # >65%: 90分（极度集中）
    if crowding_pct < 35:
        score = 25
    elif crowding_pct < 40:
        score = 40
    elif crowding_pct < 48:
        score = 55
    elif crowding_pct < 55:
        score = 70
    elif crowding_pct < 65:
        score = 80
    else:
        score = 90
    
    logger.info(f"  📊 拥挤度: {crowding_pct}% (前{top_n}只占总成交额, score={score})")
    return crowding_pct, score


def calc_break_net_rate(stocks):
    """
    破净率：PB<1 且 PB>0 个股占比（排除负净资产异常）
    返回: (value_pct, score)
      value_pct: 百分比数值（如 7.7 表示 7.7%）
      score: 0-100 评分
    """
    if not stocks:
        return None, None
    
    # 过滤有效PB数据
    valid_pb = [s for s in stocks if s.get("pb") is not None]
    total_with_pb = len(valid_pb)
    
    if total_with_pb == 0:
        logger.warning("  ⚠️ 无有效PB数据")
        return None, None
    
    # PB<1 且 PB>0
    below_net = [s for s in valid_pb if 0 < s["pb"] < 1]
    rate_pct = round(len(below_net) / total_with_pb * 100, 2)
    
    # 评分逻辑：破净率高 → 底部信号 → 低分(安全)
    # >10%: 25分（极端底部信号）
    # 7-10%: 35分
    # 5-7%: 45分
    # 3-5%: 55分
    # <3%: 70分（市场高位）
    if rate_pct > 10:
        score = 25
    elif rate_pct > 7:
        score = 35
    elif rate_pct > 5:
        score = 45
    elif rate_pct > 3:
        score = 55
    else:
        score = 70
    
    logger.info(f"  📊 破净率: {rate_pct}% ({len(below_net)}/{total_with_pb}, score={score})")
    return rate_pct, score


def hhi_score_of(hhi_rounded):
    """HHI×10000 → 0-100 评分（切点等价于原 0.05/0.08/0.12/0.18）"""
    if hhi_rounded < 500:
        return 30
    if hhi_rounded < 800:
        return 45
    if hhi_rounded < 1200:
        return 55
    if hhi_rounded < 1800:
        return 70
    return 80


def calc_industry_concentration(boards, guard=True):
    """
    行业成交集中度：HHI = Σ(占比²)
    返回: (hhi_value, score, top3_names, top3_pcts)
    """
    if not boards:
        return None, None, [], []
    
    total_amount = sum(b["amount"] for b in boards)
    if total_amount <= 0:
        return None, None, [], []
    
    # 计算各行业占比和HHI
    hhi = 0
    board_shares = []
    for b in boards:
        share = b["amount"] / total_amount * 100  # 百分比
        board_shares.append((b["name"], share))
        hhi += (share / 100) ** 2  # HHI 用小数计算
    
    # 按占比降序排列
    board_shares.sort(key=lambda x: x[1], reverse=True)
    top3 = board_shares[:3]
    top3_names = [t[0] for t in top3]
    top3_pcts = [round(t[1], 2) for t in top3]
    top3_sum = sum(top3_pcts)
    
    # [2026-12-02 HC-D-041] 统一到 HHI×10000 尺度。既有 history（247 点）即该尺度（末点 933.4）；
    # 原实现返回 0-1 小数，一旦真采集成功就会往 933 量级的序列里塞 0.02，属口径冲突。
    hhi_rounded = round(hhi * 10000, 1)
    if not guard:
        return hhi_rounded, hhi_score_of(hhi_rounded), top3_names, top3_pcts
    
    # 评分逻辑（HHI×10000 尺度，切点等价于原 0.05/0.08/0.12/0.18）：
    # <500: 30分（分散） / 500-800: 45 / 800-1200: 55 / 1200-1800: 70 / >1800: 80（高度集中）
    if hhi_rounded < 500:
        score = 30
    elif hhi_rounded < 800:
        score = 45
    elif hhi_rounded < 1200:
        score = 55
    elif hhi_rounded < 1800:
        score = 70
    else:
        score = 80

    # 换源后防口径漂移：历史区间 476~1570，超出 [300, 2500] 视为源异常，不采信
    if not (300 <= hhi_rounded <= 2500):
        logger.warning(f"  ⚠️ HHI {hhi_rounded} 超出历史区间 [300,2500]，疑似源口径变化，本次不采信")
        return None, None, [], []
    
    logger.info(f"  📊 HHI: {hhi_rounded} (score={score})")
    logger.info(f"  📊 前三行业: {top3_names} ({top3_pcts}%, 合计{top3_sum:.1f}%)")
    
    return hhi_rounded, score, top3_names, top3_pcts


def resolve_hhi(boards, board_source, board_comparable):
    """由「板块成交额 + 源标识 + 是否同口径」得到最终 HHI（含备源换算/灰灯判定）

    主源同口径 → 直接算（带值域守卫）
    备源不同口径 → 仅在重叠窗口回归证明系数稳定（n>=5 且 CV<=10%）时换算，否则灰灯（不写值）
    """
    if not boards:
        return None, None, [], []
    if board_comparable is False:
        k, cv, n = _load_overlap_coef()
        raw, _s, t3n, t3p = calc_industry_concentration(boards, guard=False)
        if k and cv is not None and cv <= 0.10 and n >= 5:
            hhi_val = round(raw * k, 1)
            logger.warning(f"  ⚠️ 备源 HHI {raw} × 换算系数 {k:.3f}（CV={cv:.1%}, n={n}）→ {hhi_val}")
            if not (300 <= hhi_val <= 2500):
                logger.error(f"  ❌ 换算后 HHI {hhi_val} 仍越界 → 灰灯")
                return None, None, [], []
            return hhi_val, hhi_score_of(hhi_val), t3n, t3p
        logger.error(f"  ❌ 备源口径不可比且换算系数不可用（k={k}, CV={cv}, n={n}）→ HHI 本轮灰灯")
        return None, None, [], []
    return calc_industry_concentration(boards)


def calc_csi1000_hs300():
    """
    [2026-12-02 HC-D-041 换源] 中证1000/沪深300 比值：直接由指数日线算，不再依赖 legulegu。
    口径不变（两个指数收盘价比值），可无缝续接既有 history（末点 1.6426 @2026-10-18）。
    返回 (ratio, score, status, date)
    """
    try:
        import akshare as ak
        import ak_compat  # noqa: F401
        import pandas as pd
        a = ak.stock_zh_index_daily(symbol="sh000852")   # 中证1000
        b = ak.stock_zh_index_daily(symbol="sh000300")   # 沪深300
        if a is None or b is None or a.empty or b.empty:
            raise ValueError("指数日线为空")
        sa = a.assign(date=pd.to_datetime(a["date"])).set_index("date")["close"].astype(float).dropna()
        sb = b.assign(date=pd.to_datetime(b["date"])).set_index("date")["close"].astype(float).dropna()
        common = sa.index.intersection(sb.index)
        if len(common) < 60:
            raise ValueError(f"重叠交易日不足: {len(common)}")
        ratio = (sa.loc[common] / sb.loc[common]).sort_index()
        cur = float(ratio.iloc[-1])
        d = ratio.index[-1].date().isoformat()
        if len(ratio) >= 250:
            ma = ratio.tail(242).mean()
            sd = ratio.tail(242).std()
            up, lo = ma + 2 * sd, ma - 2 * sd
            pct_b = (cur - lo) / (up - lo) if up != lo else 0.5
        else:
            pct_b = 0.5
        if pct_b < 0.1:
            score, status = 55, f"小盘极弱(%B={pct_b:.2f})"
        elif pct_b < 0.3:
            score, status = 50, f"小盘偏弱(%B={pct_b:.2f})"
        elif pct_b < 0.7:
            score, status = 45, f"小盘中性(%B={pct_b:.2f})"
        else:
            score, status = 35, f"小盘走强(%B={pct_b:.2f})"
        logger.info(f"  📊 中证1000/300: {cur:.4f} @{d}, %B={pct_b:.2f} → {status}")
        return round(cur, 4), score, status, d
    except Exception as e:
        logger.warning(f"  ⚠️ 中证1000/300 比值失败: {e}")
        return None, None, None, None


def calc_concentration_trend(hhi_current, timing_data, today=None):
    """
    交易集中度趋势：HHI 相对「上一有效交易日」的环比变化率。

    [2026-12-02 HC-D-041 二次修] 三处对齐，避免同日重跑把口径撕开：
    1. prev 取 industry_concentration.history 中 **date != 今日** 的末点 ——
       首跑与同日重跑得到同一个 delta（幂等），不再出现
       value=0.0 / history=197.7 这种「同日值不一致」；
    2. history 落 delta_pct（%），与 value 首数同源同单位，门禁可直接比对；
    3. 由本函数统一返回 delta_pct，写入侧不再自己算一遍（原来两处各算一遍
       才分叉成 0.0 与 197.7）。
    返回: (val_str, score, delta_pct)
    """
    hist = (timing_data
            .get("dimensions", {})
            .get("micro_structure", {})
            .get("indicators", {})
            .get("industry_concentration", {})
            .get("history", []))

    if not hist or len(hist) == 0:
        return "基线建立中", 50, None

    prev_hhi = None
    for point in reversed(hist):
        v = point.get("value")
        if not isinstance(v, (int, float)) or math.isnan(v):
            continue
        if today and str(point.get("date", "")) == today:
            continue
        prev_hhi = v
        break

    if prev_hhi is None or prev_hhi == 0:
        return "基线建立中", 50, None

    delta_pct = (hhi_current - prev_hhi) / prev_hhi * 100

    if delta_pct > 10:
        val_str, score = "加速集中", 75
    elif delta_pct > 3:
        val_str, score = "温和集中", 60
    elif delta_pct > -3:
        val_str, score = "持平", 50
    elif delta_pct > -10:
        val_str, score = "温和分散", 40
    else:
        val_str, score = "加速分散", 30

    dp = round(delta_pct, 1)
    logger.info(f"  📊 集中度趋势: {val_str} (HHI {dp:+.1f}%, 基准 {prev_hhi}) (score={score})")
    return val_str, score, dp


# ============================================================
# 主采集流程
# ============================================================
def _last_other_date_value(ts, dim, key, today):
    """取该指标 history 中「日期 != 今天」的最后一个有效数值（用于突变守卫）。"""
    hist = (ts.get("dimensions", {}).get(dim, {})
              .get("indicators", {}).get(key, {})
              .get("history") or [])
    for p in reversed(hist):
        if str(p.get("date", "")) == today:
            continue
        v = p.get("value")
        if isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)):
            return v
    return None


def main():
    parser = argparse.ArgumentParser(description="微观结构+估值指标真采集")
    parser.add_argument("--dry-run", action="store_true", help="仅打印不写入")
    args = parser.parse_args()
    today = today_str()   # [2026-12-02] 集中度趋势的 prev 基准要排除当日点，需显式传 today
    
    logger.info("=" * 60)
    logger.info("🔬 v3.4.6 第三步第一批真采集 - 微观结构+估值")
    logger.info(f"   日期: {today_str()}")
    logger.info("=" * 60)
    
    # ---- Step 1: 获取全A股数据 ----
    stocks, source = fetch_all_a_stocks()
    if not stocks:
        logger.error("❌ 全A股数据获取失败，无法采集任何指标")
        # [2026-12-02 HC-D-041 二次修] 原来这里把 4 个 micro 指标全部置灰（"数据待获取"）
        # 并落盘，然后 return False → exit 1：既拖红整批（后续门禁/commit 全 skipped），
        # 又把页面上原本正常的读数擦成占位符——比"这轮不采"更糟。
        # 改为「保留既有数据 + exit 2 降级」：与 12-02 定的降级退出码制度一致
        # （2 = 取不到新数据但已保留旧数据），整批照常入库，序列是否真断档由
        # freshness 门禁（非阻断 + 开 issue）暴露。
        # 只有"从来没有过数据"（首次部署/新环境）才置灰，避免页面留空。
        if not args.dry_run:
            ts = load_timing_scores()
            if ts:
                _prev_hist = (ts.get("dimensions", {}).get("micro_structure", {})
                              .get("indicators", {}).get("crowding_ratio", {})
                              .get("history") or [])
                if _prev_hist:
                    logger.warning("⚠️ 保留既有 micro 指标读数，不覆盖（exit 2 降级，不阻断整批入库）")
                else:
                    _mark_all_pending(ts)
                    save_timing_scores(ts)
                    logger.warning("⚠️ 无历史数据可保留，已置灰")
        return 2
    
    logger.info(f"\n✅ 数据源: {source}, {len(stocks)} 只有效股票")
    
    # ---- Step 2: 计算拥挤度 ----
    logger.info("\n--- [1/4] 交易拥挤度 ---")
    crowding_val, crowding_score = calc_crowding_ratio(stocks)
    
    # ---- Step 3: 计算破净率 ----
    logger.info("\n--- [2/4] 破净率 ---")
    breaknet_val, breaknet_score = calc_break_net_rate(stocks)
    
    # ---- Step 4: 获取行业板块数据，计算集中度 ----
    logger.info("\n--- [3/4] 行业成交集中度 ---")
    boards, board_source, board_comparable = fetch_industry_boards()
    
    hhi_val, hhi_score = None, None
    top3_names, top3_pcts = [], []
    
    if boards:
        hhi_val, hhi_score, top3_names, top3_pcts = resolve_hhi(boards, board_source, board_comparable)
    else:
        logger.warning("  ⚠️ 行业板块数据不可用，行业集中度本次跳过置灰")
    
    # ---- Step 5: 计算集中度趋势 ----
    logger.info("\n--- [4/4] 交易集中度趋势 ---")
    ts = load_timing_scores()
    if not ts:
        logger.error("❌ timing_scores.json 加载失败")
        return False
    
    trend_val, trend_score, trend_delta = None, None, None
    if hhi_val is not None:
        trend_val, trend_score, trend_delta = calc_concentration_trend(hhi_val, ts, today)
    else:
        # [P1 2026-10-14] HHI缺失时从concentration_trend.history末值派生，避免占位符覆盖425点有效历史
        ct_hist = (ts.get("dimensions", {})
                     .get("micro_structure", {})
                     .get("indicators", {})
                     .get("concentration_trend", {})
                     .get("history", []))
        if ct_hist and len(ct_hist) >= 2:
            last_point = ct_hist[-1]
            last_val = last_point.get("value")
            last_date = last_point.get("date", "")
            if isinstance(last_val, (int, float)) and not math.isnan(last_val):
                # 从末值派生趋势描述（负值=分散，正值=集中）
                # [2026-12-02] history 量纲已改为「环比变化率(%)」，阈值同步到百分比尺度
                if last_val < -10:
                    trend_val = f"分散({last_val:+.1f}%@{last_date})"
                    trend_score = 40
                elif last_val < -3:
                    trend_val = f"温和分散({last_val:+.1f}%@{last_date})"
                    trend_score = 45
                elif last_val < 3:
                    trend_val = f"持平({last_val:+.1f}%@{last_date})"
                    trend_score = 50
                else:
                    trend_val = f"集中({last_val:+.1f}%@{last_date})"
                    trend_score = 60
                logger.info(f"  ⚠️ HHI不可用，从history末值派生: {trend_val}")
            else:
                trend_val, trend_score = "数据待获取(依赖HHI)", None
                logger.info("  ⚠️ HHI不可用且history末值无效，趋势无法计算")
        else:
            trend_val, trend_score = "数据待获取(依赖HHI)", None
            logger.info("  ⚠️ HHI不可用且无history，趋势无法计算")
    
    # ---- 中证1000/沪深300 比值（HC-D-041 换源：指数日线直算）----
    logger.info("\n--- 中证1000/300 比值 ---")
    csi_ratio, csi_score, csi_status, csi_date = calc_csi1000_hs300()

    # ---- 合理性检查（2026-12-02 起是「守卫」，不是「提示」）----
    logger.info("\n--- 合理性检查 ---")
    # [2026-12-02 HC-D-041 三次修] 原来只打 warning、值照样落盘：
    # 12-02 新浪备源只拿到 2371/5572 只，拥挤度被算成 12.48%（前一周 44-47%），
    # 一条残缺快照直接改写了当日历史点，全程零阻断。
    # 值域外 = 读数不可信，一律不采信、保留上一轮读数。
    _rejected = []
    if crowding_val is not None:
        if 20 <= crowding_val <= 80:
            logger.info(f"  ✅ 拥挤度 {crowding_val}% 在合理区间 (20-80%)")
        else:
            _rejected.append(f"拥挤度 {crowding_val}% 超出 20-80%")
            crowding_val, crowding_score = None, None
    # 突变守卫：拥挤度是「结构占比」，一周内不会腰斩/翻倍。相对上一有效点偏离 >40%
    # 只可能来自残缺快照（12-02 实测：2371 只 → 12.48%，上一有效点 45.59%）。不采信。
    if crowding_val is not None:
        _prev_cr = _last_other_date_value(ts, "micro_structure", "crowding_ratio", today)
        if _prev_cr:
            _dev = abs(crowding_val - _prev_cr) / abs(_prev_cr)
            if _dev > 0.4:
                _rejected.append(f"拥挤度 {crowding_val}% 相对上一有效点 {_prev_cr}% 偏离 {_dev:.0%}（>40%）")
                crowding_val, crowding_score = None, None
    if breaknet_val is not None:
        if 0.5 <= breaknet_val <= 30:
            logger.info(f"  ✅ 破净率 {breaknet_val}% 在合理区间 (0.5-30%)")
        else:
            _rejected.append(f"破净率 {breaknet_val}% 超出 0.5-30%")
            breaknet_val, breaknet_score = None, None
    if hhi_val is not None:
        if 300 <= hhi_val <= 2500:
            logger.info(f"  ✅ HHI {hhi_val} 在合理区间 (300-2500, HHI×10000)")
        else:
            _rejected.append(f"HHI {hhi_val} 超出 300-2500")
            hhi_val, hhi_score = None, None
            top3_names, top3_pcts = [], []
            # 趋势依赖 HHI，一并作废（否则会用被拒的 HHI 算出假趋势）
            trend_val, trend_score, trend_delta = None, None, None
    if _rejected:
        logger.error("  ❌ 值域守卫拒绝写入：" + "；".join(_rejected) + " → 保留上一轮读数")
    if crowding_val is None and breaknet_val is None and hhi_val is None:
        logger.error("  ❌ 快照类指标全部不可信，本轮按降级处理（exit 2，不阻断整批入库）")
        return 2
    
    # ---- Step 6: 写入 timing_scores.json ----
    if args.dry_run:
        logger.info("\n🔸 DRY-RUN 模式，不写入文件")
        _print_results(crowding_val, crowding_score, breaknet_val, breaknet_score,
                       hhi_val, hhi_score, top3_names, top3_pcts, trend_val, trend_score)
        logger.info(f"  csi1000_hs300: {csi_ratio} ({csi_status})")
        return True
    
    _update_timing_scores(ts, source,
                          crowding_val, crowding_score,
                          breaknet_val, breaknet_score,
                          hhi_val, hhi_score, top3_names, top3_pcts,
                          trend_val, trend_score, trend_delta,
                          csi_ratio, csi_score, csi_status, csi_date,
                          board_source=board_source)
    save_timing_scores(ts)
    
    # ---- 输出采集摘要 ----
    logger.info("\n" + "=" * 60)
    logger.info("📋 采集摘要")
    logger.info("=" * 60)
    logger.info(f"  数据源: {source}")
    logger.info(f"  股票数量: {len(stocks)}")
    logger.info(f"  crowding_ratio: {crowding_val}% (score={crowding_score})")
    logger.info(f"  break_net_rate: {breaknet_val}% (score={breaknet_score})")
    logger.info(f"  industry_concentration HHI: {hhi_val} (score={hhi_score})")
    logger.info(f"  concentration_trend: {trend_val} (score={trend_score})")
    logger.info(f"  行业板块源: {board_source or '不可用'}")
    logger.info(f"  csi1000_hs300: {csi_ratio} ({csi_status})")
    logger.info("=" * 60)
    
    return True


def _mark_all_pending(ts):
    """所有指标置为'数据待获取'（灰灯）"""
    today = today_str()
    dims = ts.get("dimensions", {})
    
    # crowding_ratio
    ind = dims.get("micro_structure", {}).get("indicators", {}).get("crowding_ratio", {})
    ind["value"] = "数据待获取"
    ind["score"] = 50
    
    # break_net_rate
    ind2 = dims.get("valuation", {}).get("indicators", {}).get("break_net_rate", {})
    ind2["value"] = "数据待获取"
    ind2["score"] = 50
    
    # industry_concentration
    ind3 = dims.get("micro_structure", {}).get("indicators", {}).get("industry_concentration", {})
    ind3["value"] = "数据待获取"
    ind3["score"] = 50
    
    # concentration_trend
    ind4 = dims.get("micro_structure", {}).get("indicators", {}).get("concentration_trend", {})
    ind4["value"] = "数据待获取"
    ind4["score"] = 50
    
    logger.warning("⚠️ 所有指标已置灰（数据待获取）")


def _update_timing_scores(ts, source,
                          crowding_val, crowding_score,
                          breaknet_val, breaknet_score,
                          hhi_val, hhi_score, top3_names, top3_pcts,
                          trend_val, trend_score, trend_delta=None,
                          csi_ratio=None, csi_score=None, csi_status=None, csi_date=None,
                          board_source=None):
    """更新 timing_scores.json

    [P0 2026-12-03] board_source 必须显式传入：4b6b324（队列第11项）在函数体内直接引用
    `board_source`，而它只是 main() 的局部变量 → NameError → collect_microstructure.py
    整体 exit 1 → run_all 关键脚本失败 → 整批数据不入库（12-03 18:00/21:40 两轮 CI 全红，
    fred_raw 停在 12-02 05:40，30Y 盈亏平衡等序列因此 STALE）。
    教训：脚本内跨函数引用局部变量，py_compile 查不出，只有真跑到该分支才炸——
    而该分支仅在「行业板块取数成功」时才进，属于间歇性致命。
    """
    today = today_str()
    dims = ts.get("dimensions", {})
    
    # ---- 1. crowding_ratio (micro_structure) ----
    ms = dims.get("micro_structure", {})
    cr = ms.get("indicators", {}).get("crowding_ratio", {})
    if crowding_val is not None:
        cr["value"] = f"{crowding_val}%"
        cr["score"] = crowding_score
        cr["data_source"] = source
        cr["collect_time"] = datetime.now().isoformat(timespec="seconds")
        # 初始化 history（如果没有）
        if "history" not in cr or not isinstance(cr["history"], list):
            cr["history"] = []
        # 周频追加
        cr["history"] = append_or_update_history(cr["history"], {"date": today, "value": crowding_val})
        logger.info(f"  ✅ crowding_ratio 已更新: {crowding_val}%, history点数={len(cr['history'])}")
    else:
        # [2026-12-02 HC-D-041 三次修] 单个指标被覆盖度/值域/突变守卫拒掉时，不能把卡片
        # 擦成「数据待获取」——那是拿一个可信的旧读数去换占位符。有历史就沿用旧读数。
        if cr.get("history"):
            logger.warning(f"  ⚠️ crowding_ratio 本轮不采信，沿用上一有效读数 {cr.get('value')}")
        else:
            cr["value"] = "数据待获取"
            cr["score"] = 50
            logger.warning("  ⚠️ crowding_ratio 数据不可用且无历史，置灰")
    
    # ---- 2. break_net_rate (valuation) ----
    val_dim = dims.get("valuation", {})
    bnr = val_dim.get("indicators", {}).get("break_net_rate", {})
    if breaknet_val is not None:
        bnr["value"] = round(breaknet_val, 1)
        bnr["score"] = breaknet_score
        bnr["data_source"] = source
        bnr["collect_time"] = datetime.now().isoformat(timespec="seconds")
        if "history" not in bnr or not isinstance(bnr["history"], list):
            bnr["history"] = []
        bnr["history"] = append_or_update_history(bnr["history"], {"date": today, "value": breaknet_val})
        logger.info(f"  ✅ break_net_rate 已更新: {breaknet_val}%, history点数={len(bnr['history'])}")
    else:
        if bnr.get("history"):
            logger.warning(f"  ⚠️ break_net_rate 本轮不采信，沿用上一有效读数 {bnr.get('value')}")
        else:
            bnr["value"] = "数据待获取"
            bnr["score"] = 50
            logger.warning("  ⚠️ break_net_rate 数据不可用且无历史，置灰")
    
    # ---- 3. industry_concentration (micro_structure) ----
    ic = ms.get("indicators", {}).get("industry_concentration", {})
    if hhi_val is not None:
        top3_str = "/".join(top3_names) if top3_names else "N/A"
        top3_pct_str = "/".join([f"{p:.1f}%" for p in top3_pcts]) if top3_pcts else "N/A"
        ic["value"] = f"HHI={hhi_val} (前三:{top3_str})"
        ic["hhi"] = hhi_val
        ic["top3_names"] = top3_names
        ic["top3_pcts"] = top3_pcts
        ic["score"] = hhi_score
        ic["data_source"] = board_source or "sw_level1"
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
            from source_used import stamp as _stamp
            _stamp(ic, f"akshare:{board_source or 'sw_level1'}",
                   primary="akshare:sw_level1" if (board_source or "sw_level1") != "sw_level1" else None,
                   reason=f"主源失败，切 {board_source}")
        except Exception as _e:
            logger.warning(f"  ⚠️ source_used 打标失败: {_e}")
        ic["collect_time"] = datetime.now().isoformat(timespec="seconds")
        if "history" not in ic or not isinstance(ic["history"], list):
            ic["history"] = []
        ic["history"] = append_or_update_history(ic["history"], {"date": today, "value": hhi_val})
        logger.info(f"  ✅ industry_concentration 已更新: HHI={hhi_val}, history点数={len(ic['history'])}")
    else:
        # [P1 2026-10-14] HHI缺失时从history末值派生，避免占位符覆盖445点有效历史
        ic_hist = ic.get("history", [])
        if ic_hist and len(ic_hist) >= 2:
            last_point = ic_hist[-1]
            last_hhi = last_point.get("value")
            last_date = last_point.get("date", "")
            if isinstance(last_hhi, (int, float)) and not math.isnan(last_hhi):
                ic["value"] = f"HHI={last_hhi:.0f}@{last_date}（派生）"
                # HHI 越小越集中(红色)，越大越分散(绿色)
                ic["score"] = max(20, min(80, 60 - int((last_hhi - 1000) / 50)))
                logger.info(f"  ⚠️ HHI不可用，从history末值派生: {ic['value']}")
            else:
                ic["value"] = "数据待获取"
                ic["score"] = 50
        else:
            ic["value"] = "数据待获取"
            ic["score"] = 50
            logger.warning("  ⚠️ industry_concentration 置灰（行业板块数据不可用且无history）")
    
    # ---- 4. concentration_trend (micro_structure) ----
    ct = ms.get("indicators", {}).get("concentration_trend", {})
    if trend_val is not None:
        # value 首数必须与 history 尾同源同单位（门禁「同日值一致性」），
        # 故统一为 "+21.2%｜加速集中"，delta 由 calc_concentration_trend 唯一给出。
        ct["value"] = f"{trend_delta:+.1f}%｜{trend_val}" if trend_delta is not None else trend_val
        ct["score"] = trend_score if trend_score is not None else 50
        ct["data_source"] = "derived_from_hhi"
        ct["collect_time"] = datetime.now().isoformat(timespec="seconds")
        # [2026-12-02 HC-D-041] 趋势 history 是月度门禁 date_path（...indicators.*.history）的一部分，
        # 不追加就会被判"历史停更"。新点定义 = HHI 环比变化率(%)，基准=上一有效交易日
        # （此前 228 点为 legulegu 原始趋势值，点位量纲，跨 2026-10-18 断点不做斜率/动量计算）。
        ct_hist = ct.get("history")
        if not isinstance(ct_hist, list):
            ct_hist = []
        if trend_delta is not None:
            ct["history"] = append_or_update_history(ct_hist, {"date": today, "value": trend_delta})
            ct["note"] = ("history 自 2026-12-02 起为 HHI 环比变化率(%)（申万一级口径，基准=上一有效交易日）；"
                          "此前为 legulegu 原始趋势值（点位量纲），跨 2026-10-18 断点不做斜率/动量计算")
        logger.info(f"  ✅ concentration_trend 已更新: {trend_val}")
    else:
        ct["value"] = "数据待获取"
        ct["score"] = 50
        logger.warning("  ⚠️ concentration_trend 置灰")
    
    # ---- 5. csi1000_hs300_ratio (micro_structure) ----
    csi = ms.get("indicators", {}).get("csi1000_hs300_ratio", {})
    if csi_ratio is not None:
        csi["value"] = f"{csi_ratio}｜{csi_status}" if csi_status else f"{csi_ratio}"
        if csi_score is not None:
            csi["score"] = csi_score
        csi["data_source"] = "index_daily_direct"
        csi["collect_time"] = datetime.now().isoformat(timespec="seconds")
        if "history" not in csi or not isinstance(csi["history"], list):
            csi["history"] = []
        csi["history"] = append_or_update_history(
            csi["history"], {"date": today, "value": csi_ratio})
        logger.info(f"  ✅ csi1000_hs300_ratio 已更新: {csi_ratio}, history点数={len(csi['history'])}")
    else:
        logger.warning("  ⚠️ csi1000_hs300_ratio 不可用，保留旧值")

    # ---- 更新 update_date ----
    ts["update_date"] = today


def _print_results(crowding_val, crowding_score, breaknet_val, breaknet_score,
                   hhi_val, hhi_score, top3_names, top3_pcts, trend_val, trend_score):
    """打印结果（dry-run模式）"""
    logger.info("\n" + "=" * 40)
    logger.info("📊 采集结果 (dry-run)")
    logger.info("=" * 40)
    logger.info(f"  拥挤度:     {crowding_val}% → score={crowding_score}")
    logger.info(f"  破净率:     {breaknet_val}% → score={breaknet_score}")
    logger.info(f"  HHI:        {hhi_val} → score={hhi_score}")
    if top3_names:
        logger.info(f"  前三行业:   {top3_names} ({top3_pcts}%)")
    logger.info(f"  集中度趋势: {trend_val} → score={trend_score}")


if __name__ == "__main__":
    rc = main()
    # main() 约定：True=成功 / False=真失败(exit 1) / 2=降级(exit 2，取不到新数据但保留旧数据)
    sys.exit(0 if rc is True else (2 if rc == 2 else 1))
