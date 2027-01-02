"""
update.py — 一键抓取并生成标准指标 JSON

本地运行：
    python3 scripts/update.py
    -> 在项目根目录的 data/indicators.json 写入结果

也可被 Vercel Serverless (api/fetch_data.py) 调用 build_payload()。
"""
from __future__ import annotations

import os
import sys
import json
from datetime import datetime, timedelta

# 让 `python3 scripts/update.py` 能直接 import 同级模块
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from fetch_china import get_china_groups
from fetch_us import get_us_groups
from build_five_layer import build_five_layer_payload
from normalize import make_indicator

PROJECT_ROOT = os.path.dirname(_HERE)


# ----------------------------------------------------------------------------
# 交叉指标（cross）
# ----------------------------------------------------------------------------
def _diff_series(a, b):
    """按日期合并两个 (date,value) 序列，输出 a-b。"""
    if not a or not b:
        return None
    da = {d: v for d, v in a}
    db = {d: v for d, v in b}
    common = sorted(set(da) & set(db))
    if not common:
        return None
    return [(d, da[d] - db[d]) for d in common]


def build_cross(china_raw, us_raw, china_groups):
    cross = {}

    # 中美 10Y 利差（中国10Y - 美国10Y），单位 bps
    # SSOT 单位自洽(P0-3, 2026-10-10): cn_10y / ust_10y 均为 % 口径，
    # 相减得到的是「百分点(pp)」；标注 unit=bps 时必须 ×100 换算，
    # 否则会出现 value=-4.8743 却标 bps 的量级错误。
    cn10 = china_raw.get("cn_10y")
    us10 = us_raw.get("ust_10y")
    if cn10 and us10:
        diff = _diff_series(cn10, us10)
        if diff:
            diff_bps = [(d, v * 100.0) for d, v in diff]
            cross["cn_us_10y_spread"] = make_indicator(diff_bps, unit="bps")

    # 美元兑人民币：直接复用中国金融项
    usdcny = china_groups.get("financial", {}).get("usdcny")
    if usdcny:
        cross["usdcny"] = usdcny

    return cross


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def build_payload():
    china_groups, china_raw = get_china_groups()
    us_groups, us_raw = get_us_groups()
    cross = build_cross(china_raw, us_raw, china_groups)

    # 五层结构 adapter：旧分组 → 前端五层
    return build_five_layer_payload(china_groups, us_groups, cross, china_raw, us_raw)



# ----------------------------------------------------------------------------
# 删史守卫（团队硬性约束：严禁脚本静默删 history）
# ----------------------------------------------------------------------------
def _is_series(node):
    """指标序列：含非空 history 列表的 dict。"""
    return (isinstance(node, dict)
            and isinstance(node.get("history"), list)
            and len(node["history"]) > 0)


def _contains_series(node):
    if _is_series(node):
        return True
    if isinstance(node, dict):
        return any(_contains_series(v) for v in node.values())
    return False


def _series_tail_date(node):
    """取序列尾点日期（回填记录要写「原尾点日期」，否则看不出回填的是哪天的旧值）。"""
    if not _is_series(node):
        return ""
    last = node["history"][-1]
    if isinstance(last, dict):
        return str(last.get("date") or last.get("d") or "")
    if isinstance(last, (list, tuple)) and last:
        return str(last[0])
    return ""


def _get_by_path(root, path):
    cur = root
    for seg in path.split("/"):
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur[seg]
    return cur


def _restore_rec(path, old_node):
    """单条回填记录。streak 在 _apply_no_delete_guard 里按上一轮记录补算。"""
    return {"path": path, "tail_date": _series_tail_date(old_node), "streak": 1,
            "first_restored_on": datetime.now().strftime("%Y-%m-%d")}


def _restore_lost_series(new, old, path, restored):
    """将旧 payload 中存在、新 payload 中整键丢失的指标序列回填（last-known-good）。

    采集源瞬时失败时，add() 会直接丢弃该序列，导致全量重建把既有历史静默抹掉。
    此守卫把「整键消失」的序列用上一版回填，并记录告警；仅处理含 history 的
    真实序列，不动派生字段（派生块键始终存在，不受影响）。
    回填后按旧文件的键序重排，避免「追加到末尾」产生幻影 diff。
    """
    if not isinstance(new, dict) or not isinstance(old, dict):
        return
    for key, old_val in old.items():
        if key in new:
            # [V22 2026-11-07] 派生层空壳回填：build 重组时源缺失会产出 "shrzgm": None
            # （键存在→旧"整键消失"判定漏过→history_guard 判 REMOVED）。None 且旧含序列→回填。
            if new[key] is None and _contains_series(old_val):
                new[key] = old_val
                restored.append(_restore_rec("/".join(path + [str(key)]), old_val))
                continue
            _restore_lost_series(new[key], old_val, path + [str(key)], restored)
    missing = [k for k in old if k not in new and _contains_series(old[k])]
    if not missing:
        return
    for k in missing:
        new[k] = old[k]
        restored.append(_restore_rec("/".join(path + [str(k)]), old[k]))
    # 按旧键序重建本层（旧有键在前，仅新有键追加到末尾）
    rebuilt = {}
    for k in old:
        if k in new:
            rebuilt[k] = new[k]
    for k in new:
        if k not in rebuilt:
            rebuilt[k] = new[k]
    new.clear()
    new.update(rebuilt)


def _apply_no_delete_guard(payload, out_path):
    """读取既有 indicators.json，回填本轮丢失的序列；返回被回填的记录列表。

    [CIO 2027-01-02] 这里原先只 print，是七种幻影门禁里最毒的一种：
      采集失败 → grab() 重试 3 次全抛错 → add() 只记 fail 不阻断 → 序列整键消失
      → 本函数用旧值顶上 → workflow **success**。
    dr007 失明 7 周没人发现，就是因为这一条。所以回填必须**落盘**成机器可读记录：
      indicators.json._meta.restored = [{path, restored_on, tail_date, streak, first_restored_on}]
    下游 daily_snapshot.py 读它 → 进 fail/warn items → alert.py 自动开 issue。
    同一序列连续 ≥2 天被回填 → 升级为 HC-S-（P0 当日必达），不再只是 WARN。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    records = []
    prev = {}
    if os.path.exists(out_path):
        try:
            with open(out_path, encoding="utf-8") as f:
                prev = json.load(f)
        except Exception as e:
            print(f"[update] WARN 读取既有 indicators.json 失败，跳过删史守卫：{e}")
            payload["_meta"] = {"restored": [], "checked_at": today,
                                "guard_error": f"读取既有文件失败：{e}"}
            return records
    if not isinstance(prev, dict):
        prev = {}

    prev_recs = {}
    for r in ((prev.get("_meta") or {}).get("restored") or []):
        if isinstance(r, dict) and r.get("path"):
            prev_recs[r["path"]] = r

    restored = []
    if prev:
        _restore_lost_series(payload, prev, [], restored)

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    for rec in restored:
        p = rec["path"]
        pr = prev_recs.get(p) or {}
        last_on = str(pr.get("restored_on") or "")
        # 连续计数（CIO 2027-01-02 F3）：**必须是「昨天也回填过」才 +1**。
        # 原实现只判「上一轮日期不是今天」，CI 停 5 天后重启一次回填就 streak=2 → 假 P0，
        # 假阳性会消耗告警信誉，真出事就没人看了。
        streak = (int(pr.get("streak") or 1) + 1) if last_on == yesterday else 1
        records.append({
            "path": p,
            "restored_on": today,
            "tail_date": rec.get("tail_date") or _series_tail_date(_get_by_path(payload, p)),
            "streak": streak,
            "streak_basis": "natural_day",
            "first_restored_on": (pr.get("first_restored_on") or last_on or today) if streak > 1 else today,
        })

    # 无论有无回填都写 _meta：空列表 = 「今天跑过、没回填」，与「键不存在」是两件事。
    # archived / caliber_correction / deployed_at 属历史存档，跨轮保留（CIO 非阻断项1：
    # 「不可拼接 ≠ 应该删除」，旧口径的点要留档，不能只靠 git 兜底）。
    _pm = prev.get("_meta") if isinstance(prev.get("_meta"), dict) else {}
    meta = {"restored": records, "checked_at": today,
            "schema": _pm.get("schema") or "silent_restore/v1"}
    for _k in ("archived", "caliber_correction", "deployed_at", "note"):
        if _pm.get(_k):
            meta[_k] = _pm[_k]
    payload["_meta"] = meta

    if records:
        print(f"[update] WARN 删史守卫：检测到 {len(records)} 个序列本轮丢失"
              f"（采集源瞬时失败），已回填 last-known-good 并写入 _meta.restored：")
        for r in records:
            flag = "  ⚠ 连续≥2 天（升级告警）" if r["streak"] >= 2 else ""
            print(f"[update]   - {r['path']}  尾点 {r['tail_date']}  连续 {r['streak']} 天{flag}")
    return records


def main():
    payload = build_payload()
    out_dir = os.path.join(PROJECT_ROOT, "data")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "indicators.json")

    # ---- 删史守卫：源瞬时失败不得静默删除既有序列 ----
    _apply_no_delete_guard(payload, out_path)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    cn_n = sum(len(v) for v in payload["china"].values())
    us_n = sum(len(v) for v in payload["us"].values())
    print(f"[update] 已写入 {out_path}")
    print(f"[update] 中国指标 {cn_n} 项，美国指标 {us_n} 项，交叉 {len(payload['cross'])} 项")
    print(f"[update] update_time = {payload['update_time']}")
    return payload


# ----------------------------------------------------------------------------
# 自检（G33：新判据必须能自证，且断言验数值不只验状态）
# 不出网、不写仓库文件，全在临时目录里跑。
# ----------------------------------------------------------------------------
def _selftest():
    import tempfile, shutil
    ok = total = 0
    tmp = tempfile.mkdtemp()
    try:
        def _ser(tail, n=3):
            return {"unit": "x", "history": [[f"2026-11-{10+i:02d}", float(i)] for i in range(n - 1)]
                    + [[tail, 9.9]]}

        def _payload(keys):
            return {"china": {k: _ser("2026-11-13") for k in keys}}

        # ① 整键丢失 → 回填 + 记录路径/尾点日期/连续 1 天
        total += 1
        f1 = os.path.join(tmp, "a.json")
        json.dump({"china": {"x": _ser("2026-11-13"), "y": _ser("2026-11-12")}},
                  open(f1, "w", encoding="utf-8"))
        pay = _payload(["x"])                       # y 丢了
        recs = _apply_no_delete_guard(pay, f1)
        meta = pay.get("_meta") or {}
        r0 = (meta.get("restored") or [{}])[0]
        if (len(recs) == 1 and r0.get("path") == "china/y" and r0.get("tail_date") == "2026-11-12"
                and r0.get("streak") == 1 and meta.get("checked_at")):
            ok += 1
            print("  PASS ① 整键丢失 → 回填 china/y，尾点 2026-11-12，streak=1，_meta 落盘")
        else:
            print(f"  FAIL ① recs={recs} meta={meta}")

        # ② 昨天回填过 + 今天又回填 → streak=2（这是升级告警的触发条件）
        #    日期必须动态取「昨天」：streak 的语义已从「连续两次运行」改成「连续两个自然日」
        #    （CIO 2027-01-02 F3），写死日期会让这条用例随日历失效。
        total += 1
        f2 = os.path.join(tmp, "b.json")
        _yst = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        # 真实时序：昨天丢 y → 回填并写盘 → 今天文件里 x、y 都在 → 今天又丢 y
        json.dump({"china": {"x": _ser("2026-11-13"), "y": _ser("2026-11-12")},
                   "_meta": {"restored": [{"path": "china/y", "restored_on": _yst,
                                           "tail_date": "2026-11-12", "streak": 1,
                                           "first_restored_on": _yst}],
                             "checked_at": _yst}},
                  open(f2, "w", encoding="utf-8"))
        pay = _payload(["x"])
        _apply_no_delete_guard(pay, f2)
        r0 = (pay["_meta"]["restored"] or [{}])[0]
        if r0.get("streak") == 2 and r0.get("first_restored_on") == _yst \
                and r0.get("streak_basis") == "natural_day":
            ok += 1
            print(f"  PASS ② 昨天({_yst})也回填过 → streak=2，first_restored_on 保持")
        else:
            print(f"  FAIL ② {r0}")

        # ⑤ 上一轮是 5 天前（CI 停摆后重启）→ streak 必须重置为 1，不得假升级 P0
        total += 1
        f5 = os.path.join(tmp, "e.json")
        _old = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        json.dump({"china": {"x": _ser("2026-11-13"), "y": _ser("2026-11-12")},
                   "_meta": {"restored": [{"path": "china/y", "restored_on": _old,
                                           "tail_date": "2026-11-12", "streak": 3,
                                           "first_restored_on": _old}],
                             "checked_at": _old}},
                  open(f5, "w", encoding="utf-8"))
        pay = _payload(["x"])
        _apply_no_delete_guard(pay, f5)
        r0 = (pay["_meta"]["restored"] or [{}])[0]
        if r0.get("streak") == 1:
            ok += 1
            print(f"  PASS ⑤ 上轮在 5 天前({_old}) → streak 重置 1（不按「连续运行次数」误升级）")
        else:
            print(f"  FAIL ⑤ {r0}")

        # ⑥ 上一版文件读不动（损坏 JSON）→ 必须写 guard_error，供 L1b 判 FAIL 而非 PASS
        total += 1
        f6 = os.path.join(tmp, "f.json")
        open(f6, "w", encoding="utf-8").write("{ this is not json")
        pay = _payload(["x"])
        _apply_no_delete_guard(pay, f6)
        if pay.get("_meta", {}).get("guard_error"):
            ok += 1
            print("  PASS ⑥ 既有文件损坏 → _meta.guard_error 落盘（L1b 据此报 FAIL，不再假 PASS）")
        else:
            print(f"  FAIL ⑥ {pay.get('_meta')}")

        # ③ 没丢序列 → _meta.restored 必须是空列表（「跑过没回填」≠「键不存在」）
        total += 1
        f3 = os.path.join(tmp, "c.json")
        json.dump({"china": {"x": _ser("2026-11-13")}}, open(f3, "w", encoding="utf-8"))
        pay = _payload(["x"])
        _apply_no_delete_guard(pay, f3)
        if pay["_meta"].get("restored") == [] and pay["_meta"].get("checked_at"):
            ok += 1
            print("  PASS ③ 无丢失 → _meta.restored=[] 且 checked_at 存在（不是键缺失）")
        else:
            print(f"  FAIL ③ {pay.get('_meta')}")

        # ④ 上一版文件不存在（首跑）→ 不崩、仍写 _meta
        total += 1
        pay = _payload(["x"])
        recs = _apply_no_delete_guard(pay, os.path.join(tmp, "none.json"))
        if recs == [] and pay["_meta"]["restored"] == []:
            ok += 1
            print("  PASS ④ 首跑无既有文件 → 不崩、_meta.restored=[]")
        else:
            print(f"  FAIL ④ recs={recs} meta={pay.get('_meta')}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"[update] selftest {ok}/{total}")
    return 0 if ok == total else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    main()

