#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分级告警链路（队列第 9 项）

设计要点（对应方案 v1.1 第 5 节）：
  分级    P0 = S 级（critical+block）指标 FAIL、心跳缺失、通道自测失败 → 当日必达
          P1 = 非 S 级 FAIL / WARN 连续 2 日 / L2-L4 层异常 → 次日汇总
          P2 = 其余 WARN、趋势类 → 周报
  双通道  邮件（SMTP）+ 群（飞书/钉钉 webhook），任一道成功即记 delivered，双道皆失败 → 退出码 3（作业红）
  ack     告警写入 data/health_snapshot/alerts/<date>.json，状态 pending；owner 用
          `--ack <alert_id> --by <name>` 提交 ack.json（或 workflow_dispatch 输入）
  升级    2h 未 ack：`--escalate` 扫 pending，超时则重发并标 escalated（收件人=主人，主题带 [升级]）
  自测    每周 `--selftest`：两通道各发一条测试，回执写 channel_selftest.json；失败即 P0

用法：
  python3 tools/healthcheck/alert.py --plan                 # 只算分级与收件人，不发（本地/CI 预演）
  python3 tools/healthcheck/alert.py --send                 # 实发（需 SMTP_* / ALERT_WEBHOOK 环境变量）
  python3 tools/healthcheck/alert.py --ack <id> --by 名字
  python3 tools/healthcheck/alert.py --escalate             # 扫 2h 未 ack
  python3 tools/healthcheck/alert.py --selftest             # 通道自测
无凭证时自动降级为 dry-run 并明确打印「未实发」，绝不静默当成已送达。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import smtplib
import ssl
import sys
import urllib.request
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SNAP = ROOT / "data" / "health_snapshot"
ALERTS = SNAP / "alerts"
ACK_FILE = SNAP / "ack.json"
SELFTEST_FILE = SNAP / "channel_selftest.json"
ESCALATE_AFTER_H = 2.0
S_LEVEL_CODES = {"HC-D-001", "HC-D-007", "HC-D-055"}  # S 级样本：恐贪/情绪/DR007；运行时以 manifest critical+block 为准


def _now() -> dt.datetime:
    return dt.datetime.now()


def _load(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _dump(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def s_level_targets() -> set:
    """从 manifest 取 critical=True 且 severity_on_gap=block 的指标 id（唯一真源，不写死）"""
    m = _load(ROOT / "data" / "freshness_manifest.json", {}) or {}
    out = set()
    for it in m.get("items", []):
        if it.get("critical") and it.get("severity_on_gap") == "block":
            out.add(it["id"])
    return out


def classify(snap: dict, prev_snap: dict | None) -> dict:
    """把快照切成 P0/P1/P2。返回 {P0:[...],P1:[...],P2:[...]}"""
    s_ids = s_level_targets()
    p0, p1, p2 = [], [], []
    for it in snap.get("fail_items", []):
        target = it.get("target", "")
        mid = target.split(".")[0]
        rec = {**it, "why": ""}
        if mid in s_ids or it.get("code") in S_LEVEL_CODES or it.get("code", "").startswith("HC-S-"):
            rec["why"] = "S 级指标断更 / 监控自身故障"
            p0.append(rec)
        else:
            rec["why"] = "非 S 级 FAIL"
            p1.append(rec)
    for it in snap.get("warn_items", []):
        mid = it.get("target", "").split(".")[0]
        rec = {**it, "why": "WARN"}
        if mid in s_ids:
            rec["why"] = "S 级指标 WARN"
            p1.append(rec)
        else:
            p2.append(rec)
    # 连续 2 日 WARN 升 P1
    if prev_snap:
        prev_warn = {w.get("target") for w in prev_snap.get("warn_items", [])}
        for rec in list(p2):
            if rec.get("target") in prev_warn:
                p2.remove(rec)
                rec["why"] = "WARN 连续 2 日"
                p1.append(rec)
    hb = _load(SNAP / "heartbeat.json")
    if not hb or hb.get("date") != snap.get("date"):
        p0.append({"code": "HC-S-HB", "target": "heartbeat",
                   "detail": "心跳缺失或日期不符（快照作业可能没跑/没提交）",
                   "why": "监控自身故障"})
    return {"P0": p0, "P1": p1, "P2": p2}


def alert_id(date: str, sev: str, targets: list) -> str:
    h = hashlib.sha1(("|".join(sorted(str(t) for t in targets))).encode()).hexdigest()[:8]
    return f"{date}-{sev}-{h}"


def render(sev: str, items: list, date: str) -> tuple[str, str]:
    head = {"P0": "【P0 当日必达】", "P1": "【P1 次日汇总】", "P2": "【P2 周报】"}[sev]
    subject = f"{head}看板数据健康 {date} · {len(items)} 项"
    lines = [f"{head}看板数据健康告警 {date}", "",
             f"共 {len(items)} 项：", ""]
    for i in items:
        lines.append(f"- [{i.get('why','')}] {i.get('code')} {i.get('target')}：{i.get('detail')}")
    lines += ["", "ack：python3 tools/healthcheck/alert.py --ack <alert_id> --by <名字>",
              "未 ack 2 小时自动升级主人。"]
    return subject, "\n".join(lines)


def send_email(subject: str, body: str, to: list) -> tuple[bool, str]:
    host = os.environ.get("SMTP_HOST")
    user = os.environ.get("SMTP_USER")
    pwd = os.environ.get("SMTP_PASS")
    if not (host and user and pwd and to):
        return False, "未配置 SMTP_HOST/SMTP_USER/SMTP_PASS/收件人"
    port = int(os.environ.get("SMTP_PORT", "465"))
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            s.login(user, pwd)
            s.send_message(msg)
        return True, f"SMTP 已投递 {len(to)} 人"
    except Exception as exc:
        return False, f"SMTP 失败：{type(exc).__name__}: {exc}"


def send_webhook(subject: str, body: str) -> tuple[bool, str]:
    url = os.environ.get("ALERT_WEBHOOK")
    if not url:
        return False, "未配置 ALERT_WEBHOOK"
    payload = {"msg_type": "text", "content": {"text": f"{subject}\n{body}"}}
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8", "ignore")
        ok = r.status == 200 and ('"code":0' in raw.replace(" ", "") or '"StatusCode":0' in raw.replace(" ", ""))
        return ok, f"webhook {r.status} {raw[:120]}"
    except Exception as exc:
        return False, f"webhook 失败：{type(exc).__name__}: {exc}"


def recipients() -> list:
    raw = os.environ.get("ALERT_TO", "")
    return [x.strip() for x in raw.split(",") if x.strip()]


def cmd_plan() -> int:
    snap = _load(SNAP / "latest.json")
    if not snap:
        print("[FAIL] 无 latest.json，先跑 daily_snapshot.py")
        return 2
    prev = _load(SNAP / "history" / f"{snap['date']}.json")
    cls = classify(snap, prev)
    for sev in ("P0", "P1", "P2"):
        subj, body = render(sev, cls[sev], snap["date"]) if cls[sev] else ("", "")
        print(f"{sev}: {len(cls[sev])} 项" + (f" | {subj}" if cls[sev] else ""))
        for i in cls[sev]:
            print(f"   - [{i['why']}] {i['code']} {i['target']}")
    print(f"S 级指标（manifest critical+block）：{len(s_level_targets())} 个")
    return 0


def cmd_send() -> int:
    snap = _load(SNAP / "latest.json")
    if not snap:
        print("[FAIL] 无 latest.json")
        return 2
    cls = classify(snap, _load(SNAP / "history" / f"{snap['date']}.json"))
    ALERTS.mkdir(parents=True, exist_ok=True)
    ledger_path = ALERTS / f"{snap['date']}.json"
    ledger = _load(ledger_path, {"date": snap["date"], "alerts": []}) or {"date": snap["date"], "alerts": []}
    sent_any_fail = False
    for sev in ("P0", "P1"):
        items = cls[sev]
        if not items:
            continue
        aid = alert_id(snap["date"], sev, [i["target"] for i in items])
        if any(a["alert_id"] == aid for a in ledger["alerts"]):
            print(f"{sev} 已发过 {aid}，跳过重复告警")
            continue
        subj, body = render(sev, items, snap["date"])
        e_ok, e_msg = send_email(subj, body, recipients())
        w_ok, w_msg = send_webhook(subj, body)
        delivered = e_ok or w_ok
        rec = {"alert_id": aid, "severity": sev, "created_at": _now().strftime("%Y-%m-%d %H:%M:%S"),
               "subject": subj, "items": items, "status": "pending" if delivered else "undelivered",
               "channels": {"email": {"ok": e_ok, "msg": e_msg},
                            "webhook": {"ok": w_ok, "msg": w_msg}},
               "acked_by": None, "acked_at": None, "escalated": False}
        ledger["alerts"].append(rec)
        print(f"{sev} {aid} email={e_ok}({e_msg}) webhook={w_ok}({w_msg})")
        if not delivered:
            sent_any_fail = True
    _dump(ledger_path, ledger)
    if not recipients() and not os.environ.get("ALERT_WEBHOOK"):
        print("[DRY-RUN] 无 SMTP/ALERT_WEBHOOK 凭证：只落台账，未实发（不视为已送达）")
    return 3 if sent_any_fail else 0


def cmd_ack(aid: str, by: str) -> int:
    ack = _load(ACK_FILE, {"acks": []}) or {"acks": []}
    ack["acks"].append({"alert_id": aid, "by": by, "at": _now().strftime("%Y-%m-%d %H:%M:%S")})
    _dump(ACK_FILE, ack)
    for p in ALERTS.glob("*.json"):
        led = _load(p)
        if not led:
            continue
        for a in led.get("alerts", []):
            if a["alert_id"] == aid and a.get("status") != "acked":
                a["status"], a["acked_by"], a["acked_at"] = "acked", by, ack["acks"][-1]["at"]
                _dump(p, led)
    print(f"已 ack {aid} by {by}")
    return 0


def cmd_escalate() -> int:
    now = _now()
    escalated = 0
    for p in sorted(ALERTS.glob("*.json")):
        led = _load(p)
        if not led:
            continue
        dirty = False
        for a in led.get("alerts", []):
            if a.get("status") not in ("pending", "undelivered") or a.get("escalated"):
                continue
            try:
                created = dt.datetime.strptime(a["created_at"], "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            if (now - created).total_seconds() / 3600.0 < ESCALATE_AFTER_H:
                continue
            subj = "[升级]" + a["subject"]
            body = a["subject"] + f"\n\n已超 {ESCALATE_AFTER_H:.0f}h 未 ack（alert_id={a['alert_id']}），升级给主人。"
            e_ok, e_msg = send_email(subj, body, recipients())
            w_ok, w_msg = send_webhook(subj, body)
            a["escalated"] = True
            a["escalated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            a["escalation_channels"] = {"email": {"ok": e_ok, "msg": e_msg},
                                        "webhook": {"ok": w_ok, "msg": w_msg}}
            dirty = True
            escalated += 1
            print(f"[升级] {a['alert_id']} email={e_ok} webhook={w_ok}")
        if dirty:
            _dump(p, led)
    print(f"升级完成：{escalated} 条")
    return 0


def cmd_selftest() -> int:
    ts = _now().strftime("%Y-%m-%d %H:%M:%S")
    subj = f"【通道自测】看板告警链路 {ts}"
    body = "这是一条通道自测消息。收到即说明该通道可用；未收到请检查凭证与收件人。"
    e_ok, e_msg = send_email(subj, body, recipients())
    w_ok, w_msg = send_webhook(subj, body)
    rec = {"tested_at": ts, "email": {"ok": e_ok, "msg": e_msg},
           "webhook": {"ok": w_ok, "msg": w_msg},
           "both_ok": e_ok and w_ok}
    _dump(SELFTEST_FILE, rec)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    if not (e_ok or w_ok):
        print("[FAIL] 双通道均不可用 → 按 P0 处置（告警到不了人）")
        return 3
    if not (e_ok and w_ok):
        print("[WARN] 仅单通道可用，另一通道需修")
        return 0
    print("[OK] 双通道均通")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="分级告警链路")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", action="store_true")
    g.add_argument("--send", action="store_true")
    g.add_argument("--escalate", action="store_true")
    g.add_argument("--selftest", action="store_true")
    g.add_argument("--ack", default=None, help="alert_id")
    ap.add_argument("--by", default=None, help="ack 人")
    args = ap.parse_args()
    if args.plan:
        return cmd_plan()
    if args.send:
        return cmd_send()
    if args.escalate:
        return cmd_escalate()
    if args.selftest:
        return cmd_selftest()
    if args.ack:
        if not args.by:
            print("[FAIL] --ack 需同时给 --by")
            return 2
        return cmd_ack(args.ack, args.by)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"[alert] 运行错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
