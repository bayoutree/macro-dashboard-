"""
fetch_china.py — 使用 akshare 抓取中国宏观数据

设计原则：
  1. 每个指标独立 try/except + 线程超时（25s），单个接口失败/超时不影响整体。
  2. 列名用「模糊匹配」而非硬编码，兼容 akshare 不同版本。
  3. 日期统一清洗为 YYYY-MM / YYYY-MM-DD（见 cn_date）。
  4. 抓取失败时该指标在结果中缺省（不出现），下游与前端需容忍缺失。
  5. 返回 (groups, raw)：groups 是干净的展示结构；raw 保留 10Y 国债等
     完整序列，供 cross 指标（中美利差）精确计算分位数使用。
"""
from __future__ import annotations

import json
import os
import re
import sys
import math
import time
import datetime
import threading
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import akshare as ak
    try:
        import ak_compat  # noqa: F401  AKShare 改名兼容层（2026-11-17，scripts/ak_compat.py）
    except ImportError:  # 兜底：向上找到仓库 scripts/ 再导入
        import os as _os_c, sys as _sys_c
        _p_c = _os_c.path.dirname(_os_c.path.abspath(__file__))
        while _p_c not in ("/", "") and not _os_c.path.exists(_os_c.path.join(_p_c, "scripts", "ak_compat.py")):
            _p_c = _os_c.path.dirname(_p_c)
        _sys_c.path.insert(0, _os_c.path.join(_p_c, "scripts"))
        import ak_compat  # noqa: F401,E402
except Exception:
    ak = None

from normalize import make_indicator

# ----------------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------------
def run_with_timeout(fn, timeout=25, default=None):
    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(fn)
        try:
            return fut.result(timeout=timeout)
        except Exception:
            return default


def cn_date(s):
    s = str(s).strip()
    # 守卫：纯数字（如 pandas 行号 560）不是日期，禁止被下游解析成"0560年"坏点
    if re.fullmatch(r"\d+", s):
        return None
    m = re.search(r"(\d{4})年.*?第(\d+)(?:-(\d+))?季度", s)
    if m:
        y, q = m.group(1), (m.group(3) or m.group(2))
        month = {"1": "03", "2": "06", "3": "09", "4": "12"}.get(q, "03")
        return f"{y}-{month}"
    m = re.search(r"(\d{4})年(\d{1,2})月", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)  # 保留完整 YYYY-MM-DD（日频数据如 DR007）
    m = re.search(r"(\d{4}-\d{2})", s)
    if m:
        return m.group(1)
    return s


def grab_series(fn, retries=3, timeout=30, sleep=2):
    """模块级取数包装（重试 + 线程超时）；供门禁脚本离线/在线复用。
    语义与 get_china_groups 内的 grab 一致：全失败返回 None 并打告警。"""
    last = None
    for i in range(retries):
        try:
            r = run_with_timeout(fn, timeout=timeout)
            if r is not None and len(r) > 0:
                return r
        except Exception as e:
            last = e
        if i < retries - 1:
            time.sleep(sleep)
    if last is not None:
        print(f"[china-warn] {getattr(fn, '__name__', '<lambda>')} 连续 {retries} 次失败: {last}",
              file=sys.stderr)
    return None

def _find_col(cols, kws):
    cols = [str(c) for c in cols]
    lower = {c.lower(): c for c in cols}
    for kw in kws:
        k = str(kw).lower()
        if k in lower:
            return lower[k]
    for kw in kws:
        k = str(kw).lower()
        for c, orig in lower.items():
            if k in c:
                return orig
    return None


def nominal_gdp_yoy_series(df):
    """名义GDP同比（P1-10 双护栏锚定，2026-11-03）：现价累计值同期相比
    （如 2026Q1-3 累计 / 2025Q1-3 累计 − 1），季频；日期=累计季度末月（YYYY-MM）。
    算法经投资分析 NBS 实测验证（2015-2019：7.1-7.6/7.5-8.4/11.3-11.8/10.5-11.0/7.5-7.8%）。"""
    if df is None or len(df) == 0:
        return None
    col_q = _find_col(df.columns, ["季度"])
    col_v = _find_col(df.columns, ["国内生产总值-绝对值", "GDP-绝对值"])
    if not col_q or not col_v:
        return None
    by_key = {}
    rows = []
    for i in range(len(df)):
        m = re.search(r"(\d{4})年.*?第(\d+)(?:-(\d+))?季度", str(df.iloc[i][col_q]))
        if not m:
            continue
        y, q = int(m.group(1)), int(m.group(3) or m.group(2))
        try:
            v = float(df.iloc[i][col_v])
        except Exception:
            continue
        if math.isnan(v):
            continue
        by_key[(y, q)] = v
        rows.append((y, q, v))
    month_map = {1: "03", 2: "06", 3: "09", 4: "12"}
    out = []
    for y, q, v in rows:
        prev = by_key.get((y - 1, q))
        if prev and prev > 0:
            out.append((f"{y}-{month_map.get(q, '12')}", (v / prev - 1) * 100))
    return out or None


def extract_series(df, date_kws, value_kws, date_fn=cn_date, index_as_date=False):
    if df is None or len(df) == 0:
        return None
    date_col = _find_col(df.columns, date_kws)
    use_index = (date_col is None) or index_as_date
    val_col = None
    for kw in value_kws:
        c = _find_col(df.columns, [kw])
        if c:
            val_col = c
            break
    if val_col is None:
        return None
    out = []
    for i in range(len(df)):
        d = df.index[i] if use_index else df.iloc[i][date_col]
        v = df.iloc[i][val_col]
        if v is None:
            continue
        try:
            fv = float(v)
        except Exception:
            continue
        if math.isnan(fv):
            continue
        ds = date_fn(d) if date_fn else str(d)
        if ds is None:
            continue
        out.append((ds, fv))
    return out or None


# ----------------------------------------------------------------------------
# #12 出口系列：NBS 官方(A) → 东财(B) 降级链（CIO 终裁 2026-10-11 · 裁决_#12）
#   旧源 jin10 系（macro_china_exports_yoy / imports_yoy / trade_balance）：
#     - date 为「发布日」（如 2025-08-07），非自然月 → #12 年份错位；
#     - 最新有效值止于 2025-07，滞后约 1 年。
#   新源（同口径 = 海关总署）：
#     A 国家统计局 ak.macro_china_nbs_nation("月度数据", "对外经济>货物进出口总额")
#       出口总值_同比增长(%) / 进口总值_同比增长(%)  → 当月同比(%)
#       进出口差额_当期值(千美元)                   → 当月差额(亿美元, ×1e-5)
#     B 东方财富 ak.macro_china_hgjck()（RPT_ECONOMY_CUSTOMS）
#       当月出口额-同比增长 / 当月进口额-同比增长 → 当月同比(%)
#       (当月出口额-金额 − 当月进口额-金额) ×1e-5 → 当月差额(亿美元)
#   两源 2026-08 逐项一致（出口 +25.0 / 进口 +28.2 / 差额 1190.9 亿美元）；
#   实测版本差 ≤0.1pp，A/B 交叉校验容差取 0.2pp（CIO 裁决）。
# ----------------------------------------------------------------------------
NBS_EXIM_PATH = "对外经济>货物进出口总额"

# NBS 指标行名（index）→ 输出键；差额为「当期值」，NBS 无「差额同比」行。
NBS_EXT_ROWS = {
    "export": "出口总值_同比增长(%)",
    "import": "进口总值_同比增长(%)",
    "trade_balance": "进出口差额_当期值(千美元)",
}
NBS_EXT_UNITS = {"export": "%", "import": "%", "trade_balance": "亿美元"}


def _fai_cum_yoy_series(df):
    """gdzctz「自年初累计」(亿元) → FAI 累计同比 %。数据反序(head=最新)。"""
    import re as _re
    pts = []
    for _, row in df.iterrows():
        m = _re.match(r"(\d{4})年(\d{2})月份", str(row.get("月份", "")))
        cum = row.get("自年初累计")
        if not m or cum is None or cum != cum:
            continue
        try:
            pts.append((f"{m.group(1)}-{m.group(2)}", float(cum)))
        except (TypeError, ValueError):
            continue
    by = dict(pts)
    out = []
    for ym, cum in pts:
        y, mm = ym.split("-")
        prev = by.get(f"{int(y) - 1}-{mm}")
        if prev:
            out.append((ym, round((cum / prev - 1) * 100, 2)))
    out.sort(key=lambda x: x[0])
    return out

def cn_month_date(s):
    """月度标签 → 自然月 'YYYY-MM'（与其它中国指标一致）。
    支持 '2026年8月' / '2026年08月份' / '2026-08' / '2026-08-01'。
    返回 None 表示无法识别（调用方跳过该点，不猜日期）。"""
    s = str(s).strip()
    m = re.search(r"(\d{4})年\s*(\d{1,2})\s*月", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.search(r"(\d{4})-(\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    return None

def _nbs_extract(nbs_df, key, date_fn=cn_month_date):
    """从 NBS 透视表（index=指标名，columns=自然月）取单指标序列。
    trade_balance 单位千美元 → 亿美元（×1e-5）。"""
    if nbs_df is None or len(nbs_df) == 0:
        return None
    row = NBS_EXT_ROWS.get(key)
    if row is None:
        return None
    if row not in nbs_df.index:
        cand = [i for i in nbs_df.index if row in str(i)]
        if not cand:
            return None
        row = cand[0]
    scale = 1e-5 if key == "trade_balance" else 1.0
    out = []
    for col in nbs_df.columns:
        v = nbs_df.loc[row, col]
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if math.isnan(fv):
            continue
        ds = date_fn(col)
        if ds is None:
            continue
        out.append((ds, fv * scale))
    return out or None

# #15 工业企业利润：NBS「工业>工业企业主要经济指标」指标行（累计同比）
NBS_PROFIT_PATH = "工业>工业企业主要经济指标"
NBS_PROFIT_ROWS = ["利润总额累计增长(%)", "营业利润累计增长(%)"]

def _nbs_profit_series(nbs_df, date_fn=cn_month_date):
    """NBS 工业企业利润总额累计同比（%）。接口不可用/无该行返回 None。"""
    if nbs_df is None or len(nbs_df) == 0:
        return None
    row = None
    for name in NBS_PROFIT_ROWS:
        if name in nbs_df.index:
            row = name
            break
    if row is None:
        cand = [i for i in nbs_df.index if "利润" in str(i) and "累计增长" in str(i)]
        if not cand:
            return None
        row = cand[0]
    out = []
    for col in nbs_df.columns:
        v = nbs_df.loc[row, col]
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if math.isnan(fv):
            continue
        d = date_fn(col)
        if d:
            out.append((d, fv))
    return out or None



def fetch_em_external(em_df=None):
    """东财「海关进出口增减情况一览表」→ {key: [(YYYY-MM, v)]}（B 降级源）。

    em_df 缺省时自行调用 ak.macro_china_hgjck()（RPT_ECONOMY_CUSTOMS）。
    口径：当月出口额-同比增长 / 当月进口额-同比增长 → 当月同比(%)；
          当月差额 = (当月出口额 − 当月进口额) × 1e-5 → 亿美元。
    """
    if em_df is None:
        try:
            em_df = ak.macro_china_hgjck()
        except Exception:
            return None
    if em_df is None or len(em_df) == 0:
        return None
    date_col = _find_col(em_df.columns, ["月份"])
    ex_col = _find_col(em_df.columns, ["当月出口额-同比增长", "出口额-同比增长"])
    im_col = _find_col(em_df.columns, ["当月进口额-同比增长", "进口额-同比增长"])
    ex_lvl = _find_col(em_df.columns, ["当月出口额-金额"])
    im_lvl = _find_col(em_df.columns, ["当月进口额-金额"])
    if date_col is None or ex_col is None or im_col is None:
        return None
    out = {"export": [], "import": [], "trade_balance": []}
    for i in range(len(em_df)):
        d = cn_month_date(em_df.iloc[i][date_col])
        if d is None:
            continue
        ex_s, im_s = em_df.iloc[i][ex_col], em_df.iloc[i][im_col]
        if ex_s == ex_s and ex_s is not None:
            out["export"].append((d, float(ex_s)))
        if im_s == im_s and im_s is not None:
            out["import"].append((d, float(im_s)))
        if ex_lvl and im_lvl:
            ex, im = em_df.iloc[i][ex_lvl], em_df.iloc[i][im_lvl]
            if ex == ex and im == im and ex is not None and im is not None:
                out["trade_balance"].append((d, (float(ex) - float(im)) / 1e5))
    out = {k: v for k, v in out.items() if v}
    return out or None

def cross_check_dual_source(nbs_df, em_ext, tolerance_pp=0.2, recent=3, tol_relative=0.02):
    """A(NBS) vs B(东财) 双源交叉校验（CIO 终裁 2026-10-11：容差 ≥0.2pp）。

    判定范围 = **最近 recent 个重叠月**（看板展示的就是最近值；更早月份存在官方
    初值修订，两源版本差会放大，不参与判定）。
    容差：同比字段(export/import) 绝对 tolerance_pp 个百分点；
          差额(trade_balance) 官方对初值有修订，用相对 tol_relative(2%)、绝对下限 2 亿美元。

    返回 dict：
      per_field    {key: {"unit", "recent_max_diff", "full_history_max_diff", "allowed", "breaches"}}
      breaches     全部超差项（含字段名与单位），空列表 = 通过
      recent_max_diff / full_history_max_diff
                   **仅统计同比字段（% 口径）**，避免与「亿美元」的差额混在一个数里。
    """
    result = {"per_field": {}, "breaches": [],
              "recent_max_diff": 0.0, "full_history_max_diff": 0.0,
              "tolerance_pp": tolerance_pp, "recent": recent}
    if not em_ext:
        return result
    for key in NBS_EXT_UNITS:
        a = dict(_nbs_extract(nbs_df, key) or [])
        b = dict(em_ext.get(key) or [])
        common = sorted(set(a) & set(b))
        info = {"unit": NBS_EXT_UNITS[key], "recent_max_diff": 0.0,
                "full_history_max_diff": 0.0, "breaches": []}
        if not common:
            result["per_field"][key] = info
            continue
        for d in common:
            info["full_history_max_diff"] = max(info["full_history_max_diff"], abs(a[d] - b[d]))
        for d in common[-recent:]:
            diff = abs(a[d] - b[d])
            allowed = max(2.0, tol_relative * abs(a[d])) if key == "trade_balance" else tolerance_pp
            info["allowed"] = allowed
            if key != "trade_balance":
                info["recent_max_diff"] = max(info["recent_max_diff"], diff)
                result["recent_max_diff"] = max(result["recent_max_diff"], diff)
                result["full_history_max_diff"] = max(result["full_history_max_diff"],
                                                      info["full_history_max_diff"])
            if diff > allowed + 1e-9:
                msg = (f"{key} {d}: A={a[d]} vs B={b[d]} "
                       f"(Δ{diff:.2f}{NBS_EXT_UNITS[key]} > {allowed:.2f})")
                info["breaches"].append(msg)
                result["breaches"].append(msg)
        result["per_field"][key] = info
    return result

def _house_price_series(df):
    if df is None or len(df) == 0:
        return None
    val_col = _find_col(df.columns, ["新建商品住宅价格指数-同比", "新建商品住宅价格指数"])
    date_col = _find_col(df.columns, ["日期"])
    if val_col is None or date_col is None:
        return None
    g = df.groupby(date_col)[val_col].mean()
    # [B5 修复 2026-11-11] 上游「新建商品住宅价格指数-同比」是上年=100的指数口径
    # （97.3=同比跌2.7%），原代码直接当百分比显示 → 100.0% 错值。统一转换为涨跌幅。
    return [(cn_date(d), round(float(v) - 100, 2)) for d, v in g.items() if v == v]


# ----------------------------------------------------------------------------
# DR007（口径换源，2027-01-02 CIO 派单②）
# ----------------------------------------------------------------------------
# 历史包袱：原实现用 ak.macro_china_shibor_all 的「1W-定价」当 DR007 代理，
#   1.20.42 该接口更名 interest_rate_shibor_js → AttributeError → 序列静默失明 7 周
#   （尾点停在 2026-11-13），且页面一直标着「DR007」= 名不符实。
# 现改用中国外汇交易中心（CFETS / chinamoney.com.cn）「银银间回购定盘利率」FDR007：
#   存款类机构 7 天质押式回购**定盘**利率，与 DR007（同主体、同期限的**加权**利率）
#   是公开免费源里最近的口径。加权口径 DR007 无免费公开源，不假装能拿到。
#   定盘 ≠ 加权，两者水平可差几个 bp，**不可与旧 Shibor 1W 值拼接**（不同口径不同序列），
#   所以本函数只在上一版 caliber 已是 CFETS 时才继承历史，否则整段重建。
# 上游若整体断更（CFETS 全站不可达）：本函数返回 None → add() 记 fail → 序列整键缺失
#   → update.py 删史守卫回填 last-known-good 并写 _meta.restored（连续 2 天升级告警）。
#   这就是 CIO 要的「C：保留代理但加降级告警」，只不过告警由①的守卫承担，不再另起一套。
DR007_CALIBER = "CFETS 银银间回购定盘利率 FDR007（存款类机构 7 天质押式回购定盘，非加权）"
# 口径版本戳：历史继承判据只认这个显式字段，**不做业务语义的字符串匹配**。
# 教训（CIO 2027-01-02 F1）：原判据 `caliber.startswith("CFETS")` 判的对象是口径描述串，
# 而该串以「7 天期」开头 → 恒 False → 每次全量回填 5 年，且「不继承历史」的告警恒假。
# 判据逻辑写对了、判错对象，全绿也没人发现 —— G33 精神的反面教材。
DR007_CALIBER_VERSION = "cfets_fdr007_v1"
_DR007_URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-currency/FrrHis"
_DR007_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/108.0.0.0 Safari/537.36")


def _fdr007_fetch(start, end):
    """按自然月分段拉 FDR007（CFETS 单次查询上限约一个月）。
    返回 {YYYY-MM-DD: float}；任一段失败即抛错，由调用方决定降级，不静默吞点。"""
    import requests
    out = {}
    cur = start
    while cur <= end:
        nxt = (cur.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)
        seg_end = min(nxt - datetime.timedelta(days=1), end)
        r = requests.post(_DR007_URL, timeout=20, headers={"User-Agent": _DR007_UA},
                          params={"lang": "CN", "startDate": cur.isoformat(),
                                  "endDate": seg_end.isoformat()})
        r.raise_for_status()
        for it in (r.json().get("records") or []):
            m = it.get("frValueMap") or {}
            d, v = m.get("date"), m.get("FDR007")
            if not d or v in (None, ""):
                continue
            try:
                out[str(d)] = float(v)
            except (TypeError, ValueError):
                continue
        cur = nxt
    return out


def dr007_same_caliber(node) -> bool:
    """上一版 dr007 节点是否与当前同口径（决定能否继承历史）。

    [CIO 2027-01-02 F1] 原判据 `caliber.startswith("CFETS")` 判错了对象：caliber 是口径描述串
    （以「7 天期」开头），CFETS 在 source 里 → 恒 False → 每次全量回填 5 年，且
    「不继承历史」的告警恒假。现在以显式版本戳为准，字符串只作无戳旧节点的兼容兜底。
    """
    if not isinstance(node, dict) or not node:
        return False
    ver = node.get("caliber_version")
    if ver is not None:
        return ver == DR007_CALIBER_VERSION
    src = str(node.get("source") or "")
    cal = str(node.get("caliber") or "")
    # 注意：口径串里写的是「（DR007 定盘口径…）」，FDR007 只在 source 里 —— 两侧合并判，
    # 不要只判 caliber（这行是被自检②打出来才改对的）。
    return ("CFETS" in src) and ("FDR007" in src + cal)


def _dr007_series(backfill_days=1825, tail_pad_days=30):
    """返回 [(date, value), ...]。有可继承历史时只补尾段（日常 1–2 次请求），
    无历史（首次换源 / 口径不符）时全量回填 5 年（CFETS 存档自 2022-01-04 起）。"""
    today = datetime.date.today()
    hist = {}
    prev_node = {}
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "indicators.json")
    try:
        with open(p, encoding="utf-8") as f:
            _d = json.load(f)
        prev_node = (((_d.get("china") or {}).get("economic_cycle") or {})
                     .get("monetary_indicators") or {}).get("dr007") or {}
    except Exception as e:
        print(f"[china-warn] 读取既有 dr007 节点失败，按全量回填处理：{e}", file=sys.stderr)

    _same_caliber = dr007_same_caliber(prev_node)
    if _same_caliber:
        for pt in (prev_node.get("history") or []):
            if isinstance(pt, dict) and pt.get("date"):
                try:
                    hist[str(pt["date"])] = float(pt["value"])
                except (TypeError, ValueError):
                    continue
    elif prev_node:
        print("[china] dr007 上一版为 Shibor 1W 代理口径，不继承其历史（不同口径不可拼接）",
              file=sys.stderr)

    inherited = bool(hist)
    if inherited:
        try:
            start = datetime.date.fromisoformat(max(hist)) - datetime.timedelta(days=tail_pad_days)
        except ValueError:
            start = today - datetime.timedelta(days=backfill_days)
    else:
        start = today - datetime.timedelta(days=backfill_days)

    try:
        hist.update(_fdr007_fetch(start, today))
    except Exception as e:
        # 不写代理值兜底：宁缺不假。缺的由删史守卫回填并进 _meta.restored 升级告警。
        print(f"[china-warn] CFETS FDR007 抓取失败，不回退代理口径：{e}", file=sys.stderr)
        return None

    # 全量模式的断崖护栏（CIO 2027-01-02 F1 后果③）：全量回填时 hist 从空开始，
    # 若 CFETS 分页/限流导致只回来几十点，落盘就是一次真断崖，而且会被①守卫
    # 用旧值顶上、只记一条 streak=1，看起来像「瞬时失败」。宁可这次不写。
    if not inherited and len(hist) < 1000:
        print(f"[china-warn] FDR007 全量回填仅 {len(hist)} 点（<1000），疑似抓取不完整，"
              f"本次不落盘（宁缺不假）", file=sys.stderr)
        return None
    return sorted(hist.items()) or None


# ----------------------------------------------------------------------------
# 抓取主流程
# ----------------------------------------------------------------------------
def get_china_groups():
    groups = {
        "leading": {}, "coincident": {}, "lagging": {},
        "financial": {}, "sectors": {}, "external": {}, "valuation": {},
        "government": {}, "fiscal": {},
    }
    raw = {}
    ok, fail = [], []

    if ak is None:
        print("[china] akshare 未安装，全部中国指标降级为空")
        return groups, raw

    def grab(fn, retries=3, timeout=30, sleep=2):
        last = None
        for i in range(retries):
            try:
                r = run_with_timeout(fn, timeout=timeout)
                if r is not None and len(r) > 0:
                    return r
            except Exception as e:
                last = e
            if i < retries - 1:
                time.sleep(sleep)
        if last is not None:
            print(f"[china-warn] {fn.__name__ if hasattr(fn, '__name__') else '<lambda>'} 连续 {retries} 次失败: {last}", file=sys.stderr)
        return None

    def add(cat, key, points, unit="", hist_limit=120):
        if not points:
            fail.append(f"{cat}.{key}")
            return
        ind = make_indicator(points, unit=unit, hist_limit=hist_limit)
        if ind is None:
            fail.append(f"{cat}.{key}")
            return
        groups[cat][key] = ind
        ok.append(f"{cat}.{key}")

    # ---- 领先指标 ----
    df = grab(ak.macro_china_pmi)
    add("leading", "pmi", extract_series(df, ["月份"], ["制造业-指数", "制造业 PMI"]), unit="")

    # [2026-11-17 AKShare 1.20.42 改名] macro_china_caijin_pmi -> macro_china_pmi_manufacturing_cx
    # 列口径同时变化：旧「月份 / 制造业-指数」→ 新「日期(月末) / 制造业PMI」，日期归一到 YYYY-MM
    df = grab(lambda: ak.macro_china_caijin_pmi())
    add("leading", "caixin_pmi",
        extract_series(df, ["月份", "日期"], ["制造业-指数", "制造业- PMI", "制造业PMI"],
                       date_fn=lambda s: (cn_date(s) or "")[:7]),
        unit="")

    df = grab(ak.macro_china_shrzgm)
    add("leading", "shrzgm", extract_series(df, ["月份"], ["同比增速", "同比"]), unit="%", hist_limit=300)
    # P0-3 C2 裁决（投资分析 2026-11-01）：akshare 社融存量同比断更 → 回退央行官方采集
    # （存量序列自算同比；流量不可顶替存量）。来源 pbc.gov.cn。
    if "shrzgm" not in groups.get("leading", {}):
        try:
            import os as _os, sys as _sys
            # [V22 2026-11-07] 路径修正：fetch_pbc_social_financing.py 在仓库根 scripts/，
            # 原 _rs 指向 macro-econ-dashboard/scripts/（无此文件→回退静默失效）
            _here = _os.path.dirname(_os.path.abspath(__file__))
            _cands = [_os.path.join(_os.path.dirname(_os.path.dirname(_here)), "scripts"), _here]
            for _rs in _cands:
                if _os.path.exists(_os.path.join(_rs, "fetch_pbc_social_financing.py")):
                    if _rs not in _sys.path:
                        _sys.path.insert(0, _rs)
                    break
            from fetch_pbc_social_financing import fetch_social_financing
            _sf = fetch_social_financing() or {}
            _stock = _sf.get("stock") or []
            _yoy_off = {d["date"]: d["value"] for d in _sf.get("stock_yoy_official") or []}
            # P1-10b：合并 supplement 社融存档（2016-2019 央行 .xls 回填，历史段不变，新抓优先）
            try:
                _sup_p = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))), "data", "cn_macro_supplement.json")
                _sup = json.load(open(_sup_p, encoding="utf-8"))
                _arc = {d["date"]: d["value"] for d in _sup.get("shrzgm_stock", [])}
                _arc.update({d["date"]: d["value"] for d in _stock})
                _stock = [{"date": k, "value": v} for k, v in sorted(_arc.items())]
                _arcg = {d["date"]: d["value_pct"] for d in _sup.get("shrzgm_yoy_official", [])}
                _arcg.update(_yoy_off)
                _yoy_off = _arcg
            except Exception as _ae:
                print(f"[fetch_china] 社融存档合并跳过: {_ae}")
            # P1-10b 口径：同比优先用各年表自带官方增速列（央行官方衔接口径：
            # 2018-07/09 完善、2019-12 纳入国债等断点由官方处理）；缺失月自算兜底
            _by = {d["date"]: d["value"] for d in _stock}
            _yoy = []
            for d in _stock:
                if d["date"] in _yoy_off:
                    _yoy.append((d["date"], round(_yoy_off[d["date"]], 2)))
                    continue
                _y, _m = d["date"].split("-")
                _pp = _by.get(f"{int(_y) - 1}-{_m}")
                if _pp:
                    _yoy.append((d["date"], round((d["value"] / _pp - 1) * 100, 2)))
            add("leading", "shrzgm", _yoy, unit="%", hist_limit=300)
            # 回退成功则撤销首轮 akshare 空列口径留下的失败标记（否则报告误报缺失）
            if "shrzgm" in groups.get("leading", {}) and "leading.shrzgm" in fail:
                fail.remove("leading.shrzgm")
        except Exception as _e:
            print(f"[fetch_china] 社融央行回退失败(降级缺口): {_e}")

    df = grab(ak.macro_china_money_supply)
    # P1-10 裁决方案③（2026-11-03）：M1 保留全历史（2008-01 起，hist_limit=300），
    # 双序列并行/段内分位在 build_five_layer._m1_dual_caliber 处理，严禁跨口径混算分位
    add("leading", "m1", extract_series(df, ["月份"], ["货币(M1)-同比增长", "M1-同比增长"]), unit="%", hist_limit=300)

    # ---- 同步指标 ----
    df = grab(ak.macro_china_gdp)
    add("coincident", "gdp", extract_series(df, ["季度"], ["国内生产总值-同比增长", "GDP-同比增长"]), unit="%")
    # P1-10 双护栏（2026-11-03）：名义GDP同比=M1绝对锚的分母，季频→护栏内插值到月
    add("coincident", "nominal_gdp_yoy", nominal_gdp_yoy_series(df), unit="%", hist_limit=120)

    df = grab(ak.macro_china_gyzjz)
    add("coincident", "industrial_prod",
        extract_series(df, ["月份"], ["同比增长", "今值", "同比"]), unit="%")

    df = grab(ak.macro_china_consumer_goods_retail)
    add("coincident", "retail",
        extract_series(df, ["月份"], ["同比增长", "今值"]), unit="%")

    # ---- 滞后指标 ----
    df = grab(ak.macro_china_cpi)
    add("lagging", "cpi", extract_series(df, ["月份"], ["今值", "同比增长", "CPI"]), unit="%")

    df = grab(ak.macro_china_ppi)
    add("lagging", "ppi", extract_series(df, ["月份"], ["今值", "同比增长"]), unit="%")

    df = grab(ak.macro_china_money_supply)
    add("lagging", "m2",
        extract_series(df, ["月份"], ["货币和准货币(M2)-同比增长", "M2-同比增长"]), unit="%")

    df = grab(ak.macro_china_urban_unemployment)
    # [2026-11-19 AKShare 1.20.42 结构变更] 由「月份/今值」宽表改为长表 date/item/value，
    # 旧 extract_series 取不到列 → 失业率长期置灰。现按 item 取「全国城镇调查失业率」主口径，
    # date=YYYYMM 归一 YYYY-MM；接口若回退旧结构仍走原解析。
    _unemp = None
    if df is not None and len(df) > 0:
        if {"date", "item", "value"} <= set(df.columns):
            _u = df[df["item"].astype(str).str.contains("全国城镇调查失业率", na=False)]
            _pts = []
            for _, _row in _u.iterrows():
                _d = str(_row["date"])[:6]
                try:
                    _v = float(_row["value"])
                except (TypeError, ValueError):
                    continue
                if len(_d) == 6 and _d.isdigit():
                    _pts.append((f"{_d[:4]}-{_d[4:6]}", _v))
            _unemp = sorted(_pts) or None
        else:
            _unemp = extract_series(df, ["月份"], ["今值", "失业率", "调查失业率", "城镇调查"])
    add("lagging", "unemployment", _unemp, unit="%")

    # ---- 金融条件 ----
    # [2027-01-02 换源] DR007 不再用 Shibor 1W 代理（旧实现 ak.macro_china_shibor_all，
    # 1.20.42 更名后 AttributeError，序列静默失明 7 周且页面仍标「DR007」）。
    # 现走 CFETS 银银间回购定盘利率 FDR007，见 _dr007_series() 上方注释。
    dr_series = run_with_timeout(_dr007_series, timeout=300)
    add("financial", "dr007", dr_series, unit="%", hist_limit=1400)

    # 10Y 国债收益率（东方财富 - 数据到最新，覆盖 2002 至今）
    # 替代 bond_china_yield（只到 2021-01，无法与 US 10Y 计算利差）
    cn10 = None
    df_bond = grab(ak.bond_zh_us_rate)
    if df_bond is not None and len(df_bond) > 0:
        # 列名: 日期, 中国国债收益率10年, 美国国债收益率10年, ...
        date_col = None
        val_col = None
        for c in df_bond.columns:
            cs = str(c).lower()
            if "日期" in cs or "date" in cs:
                date_col = c
            # [P1-11 验收打回修复 2026-11-07] 精确匹配，严禁子串命中「中国国债收益率10年-2年」覆盖错列
            if cs == "中国国债收益率10年":
                val_col = c
        if date_col and val_col:
            cn10 = []
            for _, row in df_bond.iterrows():
                try:
                    d = str(row[date_col]).strip()
                    v = float(row[val_col])
                    if math.isnan(v):
                        continue
                    # 保留完整 YYYY-MM-DD 日期
                    m = re.search(r"(\d{4}-\d{2}-\d{2})", d)
                    if m:
                        cn10.append((m.group(1), v))
                except Exception:
                    continue
            cn10 = cn10 or None
    if cn10:
        raw["cn_10y"] = cn10
        add("financial", "cn_10y", cn10, unit="%")
        groups["financial"]["cgb_10y"] = groups["financial"]["cn_10y"]

    df = grab(ak.currency_boc_safe)
    # 口径纠正(2026-09 P0)：外管局「美元」列为人民币元/百美元(如 674.89)，
    # 统一换算为直盘汇率 USDCNY(6.7489)，与 us_market 口径及国际行情一致
    _usdcny_raw = extract_series(df, ["日期"], ["美元", "USDCNY", "美元兑人民币"])
    _usdcny = [(d, round(v / 100.0, 4)) for d, v in _usdcny_raw] if _usdcny_raw else None
    add("financial", "usdcny", _usdcny, unit="")

    # ---- 居民 / 企业（sectors）----
    if "retail" in groups["coincident"]:
        groups["sectors"]["retail_sales"] = groups["coincident"]["retail"]

    df = grab(ak.macro_china_new_house_price)
    add("sectors", "house_price_index", _house_price_series(df), unit="%")

    # #15（CIO 裁决 2026-10-11）：旧代码在 akshare 无利润接口时**静默回退工业增加值**，
    # 导致 industrial_profit ≡ industrial_prod（同为 5.2%），是数据可信度事故。
    # 现改为：主源 = NBS 工业企业利润总额累计同比；接口缺失即置灰（灰灯），
    # 绝不复用工业增加值冒充。旧 jin10 系 macro_china_industrial_profit* 仅作次级降级源。
    s, s_src = None, None
    for fn_name in ("macro_china_industrial_profit", "macro_china_industrial_profit_yoy"):
        fn = getattr(ak, fn_name, None)
        if fn is None:
            continue
        df = grab(fn)
        s = extract_series(df, ["月份", "日期"], ["同比增长", "今值", "利润"])
        if s:
            s_src = f"akshare {fn_name}"
            break
    if s is None:
        df = grab(lambda: ak.macro_china_nbs_nation(
            kind="月度数据", path=NBS_PROFIT_PATH, period="2014-"))
        s = _nbs_profit_series(df)
        if s:
            s_src = "NBS 工业企业利润总额累计同比"
    if s:
        add("sectors", "industrial_profit", s, unit="%")
        groups["sectors"]["industrial_profit"]["source"] = s_src
        groups["sectors"]["industrial_profit"]["caliber"] = "累计同比 %（非当月）"
    else:
        # 灰灯：接口不可用 → 不写值、登记缺失，由前端按 null 降级
        fail.append("sectors.industrial_profit")
        print("[china-warn] 工业企业利润：NBS/akshare 利润接口均不可用 → 置灰（不复用工业增加值）",
              file=sys.stderr)

    df = grab(ak.macro_china_gdzctz)
    add("sectors", "mfg_investment",
        extract_series(df, ["月份"], ["同比增长", "制造业", "自年初累计同比增长"]), unit="%")
    # FAI 累计同比（补采工单 2026-11-11，CIO 立项）：gdzctz 无累计同比列，
    # 用「自年初累计」绝对额按年月对齐自算：(cum[y,m]/cum[y-1,m]-1)*100。
    # 供 v4 周期看板 juglar.cn.fixed_asset_investment 回灌（层内同口径累计同比）。
    add("sectors", "fai_yoy_cum", _fai_cum_yoy_series(df), unit="%", hist_limit=300)

    # ---- 对外（external）----
    # #12 换源（CIO 终裁 2026-10-11）：旧 jin10 系 date=发布日且止于 2025-07（滞后约1年）；
    # 改用 A(NBS 官方) → B(东财) 降级链；两源均为当月同比 + 自然月日期，双源皆失败才置灰。
    nbs_ext = grab(lambda: ak.macro_china_nbs_nation(
        kind="月度数据", path=NBS_EXIM_PATH, period="2014-"))
    em_ext = grab(lambda: fetch_em_external())
    ext_vals, ext_src = {}, {}
    for key in NBS_EXT_UNITS:
        s_ = _nbs_extract(nbs_ext, key)
        if s_:
            ext_vals[key], ext_src[key] = s_, "NBS国家统计局"
    for key in NBS_EXT_UNITS:                     # A 缺失项由 B 补齐（降级链）
        if key not in ext_vals and (em_ext or {}).get(key):
            ext_vals[key] = em_ext[key]
            ext_src[key] = "东方财富"
    # A/B 双源交叉校验（CIO 容差 0.2pp）：仅告警不阻断，以 A 为准
    xchk = cross_check_dual_source(nbs_ext, em_ext)
    xchk["breaches"] = xchk["breaches"][:5]
    raw["external_cross_check"] = xchk
    if xchk["breaches"]:
        print(f"[china-warn] 进出口 A/B 双源超差(近3月同比 maxΔ="
              f"{xchk['recent_max_diff']:.2f}pp): {xchk['breaches'][:3]}", file=sys.stderr)
    for key, unit in NBS_EXT_UNITS.items():
        add("external", key, ext_vals.get(key), unit=unit)
        if key in groups["external"]:
            groups["external"][key]["source"] = (
                f"{ext_src[key]}·海关总署口径（#12 换源 2026-10-11，自然月）")
    if not ext_vals:
        print("[china-warn] 对外三指标：NBS 与东财源均不可用 → 置灰", file=sys.stderr)

    # ---- 政府部门（government）----
    # 财政收入同比增速：使用 macro_china_czsr（数据到最新月份）
    df = grab(ak.macro_china_czsr)
    if df is not None and len(df) > 0:
        # 列名: 月份, 当月, 当月-同比增长, 当月-环比增长, 累计, 累计-同比增长
        fiscal_rev = extract_series(df, ["月份"], ["当月-同比增长"])
        if fiscal_rev:
            add("government", "fiscal_revenue_growth", fiscal_rev, unit="%")

    # ---- 财政政策（fiscal）----
    # 暂无独立数据源，财政相关指标从 government 部门映射

    # ---- 估值 ----
    df = grab(ak.stock_index_pe_lg)
    add("valuation", "csi300_pe",
        extract_series(df, ["日期"], ["滚动市盈率", "市盈率", "静态市盈率"]), unit="x")

    print(f"[china] 成功 {len(ok)} 项，失败/缺失 {len(fail)} 项: {fail}")
    return groups, raw


if __name__ == "__main__":
    import json
    g, r = get_china_groups()
    print(json.dumps(g, ensure_ascii=False, indent=2)[:2000])


def _selftest() -> int:
    """G33：新增/修改判据必须自证。这里覆盖 F1 那个「判错对象」的口径继承判据。"""
    ok = total = 0

    total += 1
    if dr007_same_caliber({"caliber_version": "cfets_fdr007_v1",
                           "source": "CFETS 中国货币网 FDR007",
                           "caliber": "7 天期、存款类机构质押式回购定盘利率（DR007 定盘口径，非加权）%"}):
        ok += 1
        print("  PASS ① 版本戳 cfets_fdr007_v1 → 同口径（可继承历史）")
    else:
        print("  FAIL ① 版本戳相同却判为不同口径")

    total += 1
    if dr007_same_caliber({"source": "CFETS 中国货币网 FDR007",
                           "caliber": "7 天期、存款类机构质押式回购定盘利率（DR007 定盘口径，非加权）%"}):
        ok += 1
        print("  PASS ② 无版本戳的旧节点但 source=CFETS / caliber 含 FDR007 → 兼容判同口径")
    else:
        print("  FAIL ② 兼容兜底失效（这正是 F1 的形状：caliber 以「7 天期」开头）")

    total += 1
    if not dr007_same_caliber({"caliber_version": "shibor_1w_proxy_v1",
                               "source": "akshare macro_china_shibor_all",
                               "caliber": "7 天期、Shibor 1W 代理 %"}):
        ok += 1
        print("  PASS ③ 旧 Shibor 代理节点（另一版本戳）→ 不同口径（不继承）")
    else:
        print("  FAIL ③ Shibor 代理被判为同口径，会拼接两种口径")

    total += 1
    if not dr007_same_caliber({"source": "akshare macro_china_shibor_all",
                               "caliber": "1W-定价"}):
        ok += 1
        print("  PASS ④ 无版本戳的旧 Shibor 节点 → 不同口径（source 无 CFETS）")
    else:
        print("  FAIL ④ 无戳 Shibor 节点被误判同口径")

    total += 1
    if not dr007_same_caliber({}):
        ok += 1
        print("  PASS ⑤ 空节点（首跑）→ 不同口径，走全量回填")
    else:
        print("  FAIL ⑤ 空节点被判同口径")

    print(f"[china] dr007 selftest {ok}/{total}")
    return 0 if ok == total else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv or "--self-test" in sys.argv:
        sys.exit(_selftest())
