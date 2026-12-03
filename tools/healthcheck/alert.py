#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分级告警链路（队列第 9 项）

设计要点（对应方案 v1.1 第 5 节）：
  分级    P0 = S 级（critical+block）指标 FAIL、心跳缺失、通道自测失败 → 当日必达
          P1 = 非 S 级 FAIL / WARN 连续 2 日 / L2-L4 层异常 → 次日汇总
          P2 = 其余 WARN、趋势类 → 周报
  通道    **GitHub Issue（默认，零凭证）**：仓库内自动开 issue、label 分级（alert / alert:P0）、@人；
          同标题 open issue 已存在则追加评论，不刷屏。邮件（SMTP）/群（webhook）保留但降为**可选**通道
          （CIO 2026-12-03 裁决：5 个凭证成本太高，改 issue 零凭证可追溯，再叠 undelivered.json 兜底）
          任一道成功即记 delivered，全道失败 → 退出码 3（作业红）+ 写 undelivered.json
  ack     告警写入 data/health_snapshot/alerts/<date>.json，状态 pending；owner 用
          `--ack <alert_id> --by <name>` 提交 ack.json（或 workflow_dispatch 输入）
  升级    2h 未 ack：`--escalate` 扫 pending，超时则重发并标 escalated（收件人=主人，主题带 [升级]）
  自测    每周 `--selftest`：两通道各发一条测试，回执写 channel_selftest.json；失败即 P0

用法：
  python3 tools/healthcheck/alert.py --plan                 # 只算分级与收件人，不发（本地/CI 预演）
  python3 tools/healthcheck/alert.py --send                 # 实发（默认 issue 通道，用 GITHUB_TOKEN）
  python3 tools/healthcheck/alert.py --send --channel email,webhook   # 可选通道（需 SMTP_* / ALERT_WEBHOOK）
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
import urllib.error
import urllib.parse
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
S_LEVEL_CODES = set()  # 监控自身故障统一用 HC-S-* 前缀；HC-D-* 是指标类，别混进来
# 业务 S 级 8 条（《指标业务分级_20261203.md》）：只有这 8 个指标断更才配「当日必达」
BUSINESS_P0 = {"timing_right", "timing_composite", "treasury_2y", "cn_m1",
               "cn_m2", "social_financing", "us_cpi", "gdp"}
P0_HARD_CAP = 10   # P0 超过 10 条 = 分级失效，--plan 直接断言失败
UNDELIVERED = SNAP / "undelivered.json"
# GitHub Issue 通道（零凭证方案）：Actions 内置 GITHUB_TOKEN 即可，本地可用 GH_TOKEN
GH_API = "https://api.github.com"
GH_REPO = os.environ.get("GITHUB_REPOSITORY") or "bayoutree/macro-dashboard-"
ISSUE_LABEL = "alert"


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
        if mid in BUSINESS_P0:
            rec["why"] = "业务 S 级断更（当日必达）"
            p0.append(rec)
        elif it.get("code") in S_LEVEL_CODES or it.get("code", "").startswith("HC-S-"):
            rec["why"] = "监控自身故障"
            p0.append(rec)
        else:
            # critical+block 但非业务 S 级：技术动作是 CI 自动阻断，不需要人当天动手 → P1
            rec["why"] = "技术阻断类 FAIL（critical+block，CI 已拦）" if mid in s_ids else "非 S 级 FAIL"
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


def _gh_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def _gh(method: str, path: str, payload=None, timeout: int = 20) -> tuple[dict | list | None, str | None]:
    """极简 GitHub REST 调用（不依赖 gh CLI / requests，Actions 与本地同构）。"""
    tok = _gh_token()
    if not tok:
        return None, "无 GITHUB_TOKEN/GH_TOKEN：issue 通道需要 Actions 内置 token 或本地 GH_TOKEN"
    req = urllib.request.Request(f"{GH_API}/repos/{GH_REPO}{path}", method=method)
    req.add_header("Authorization", f"Bearer {tok}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "macro-dashboard-alert")
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}"), None
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode("utf-8", "replace")
        return None, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def send_issue(subject: str, body: str, sev: str = "P1", targets: list | None = None) -> tuple[bool, str]:
    """GitHub Issue 投递：同标题 open issue 存在 → 追加评论；否则新建。label 分级 + @人。"""
    labels = [ISSUE_LABEL, f"alert:{sev}"]
    who = " ".join(f"@{t}" for t in (targets or []) if t)
    text = body + (f"\n\n---\n需要关注：{who}" if who else "")
    q = urllib.parse.quote(",".join(labels))
    found, err = _gh("GET", f"/issues?state=open&labels={q}&per_page=100")
    if err:
        return False, err
    for it in found or []:
        if "pull_request" in it:
            continue
        if (it.get("title") or "").strip() == subject.strip():
            res, err2 = _gh("POST", f"/issues/{it['number']}/comments", {"body": text})
            return (True, f"已追加评论 #{it['number']}") if not err2 else (False, f"评论失败：{err2}")
    res, err2 = _gh("POST", "/issues", {"title": subject, "body": text, "labels": labels})
    if err2:
        return False, err2
    return True, f"已开 issue #{res.get('number')} {res.get('html_url', '')}"


def channels_of(channel: str | None = None) -> list:
    """通道选择：默认 issue（零凭证）；email/webhook 需显式指定或配好凭证后 auto。"""
    raw = (channel or os.environ.get("ALERT_CHANNEL") or "issue").strip().lower()
    if raw in ("auto", "all"):
        ch = ["issue"]
        if os.environ.get("SMTP_HOST") and recipients():
            ch.append("email")
        if os.environ.get("ALERT_WEBHOOK"):
            ch.append("webhook")
        return ch
    return [c.strip() for c in raw.split(",") if c.strip()]


def deliver(subject: str, body: str, sev: str = "P1", targets: list | None = None,
            channel: str | None = None) -> dict:
    """投递层（唯一出口）：返回 {通道: {ok, msg}}；调用方只看 any(ok)。"""
    out: dict = {}
    for ch in channels_of(channel):
        if ch == "issue":
            ok, msg = send_issue(subject, body, sev, targets)
        elif ch == "email":
            ok, msg = send_email(subject, body, recipients())
        elif ch == "webhook":
            ok, msg = send_webhook(subject, body)
        else:
            ok, msg = False, f"未知通道 {ch}（可选 issue/email/webhook/auto）"
        out[ch] = {"ok": ok, "msg": msg}
    return out or {"none": {"ok": False, "msg": "未选任何通道"}}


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
    n_p0 = len(cls["P0"])
    print(f"业务 S 级 8 条：{sorted(BUSINESS_P0)}")
    print(f"critical+block（进 P1 技术阻断）：{len(s_level_targets())} 个")
    if n_p0 > P0_HARD_CAP:
        print(f"[FAIL] P0={n_p0} 超过硬上限 {P0_HARD_CAP} 条 → 分级失效（P0 应≤10，当日必达才有意义）")
        return 1
    print(f"P0 条数 {n_p0} ≤ 硬上限 {P0_HARD_CAP} ✓")
    return 0


def cmd_send(channel: str | None = None) -> int:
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
        chans = deliver(subj, body, sev, [i.get("target") for i in items], channel)
        delivered = any(v["ok"] for v in chans.values())
        rec = {"alert_id": aid, "severity": sev, "created_at": _now().strftime("%Y-%m-%d %H:%M:%S"),
               "subject": subj, "items": items, "status": "pending" if delivered else "undelivered",
               "channels": chans,
               "acked_by": None, "acked_at": None, "escalated": False}
        ledger["alerts"].append(rec)
        print(f"{sev} {aid} " + " ".join(f"{k}={'ok' if v['ok'] else 'FAIL'}({v['msg']})"
                                         for k, v in chans.items()))
        if not delivered:
            sent_any_fail = True
    _dump(ledger_path, ledger)
    # 未送达留痕：心跳作业据此判红，形成「作业红→有人看」的闭环（无凭证时不静默）
    und = _load(UNDELIVERED, {"updated_at": None, "items": []}) or {"updated_at": None, "items": []}
    today = snap["date"]
    und["items"] = [x for x in und.get("items", []) if x.get("date") != today]
    for sev in ("P0", "P1"):
        for a in ledger["alerts"]:
            if a["severity"] == sev and a.get("status") == "undelivered":
                und["items"].append({"date": today, "alert_id": a["alert_id"], "severity": sev,
                                     "targets": [i.get("target") for i in a.get("items", [])],
                                     "at": a.get("created_at"),
                                     "reason": {k: v.get("msg") for k, v in a.get("channels", {}).items()}})
    und["updated_at"] = _now().strftime("%Y-%m-%d %H:%M:%S")
    _dump(UNDELIVERED, und)
    if und["items"]:
        print(f"[UNDELIVERED] {len(und['items'])} 条未送达，已写 {UNDELIVERED.relative_to(ROOT)}（心跳作业会因此判红）")
    if not any(v["ok"] for a in ledger["alerts"] for v in (a.get("channels") or {}).values()):
        print("[DRY-RUN] 无可用通道（缺 GITHUB_TOKEN / SMTP / ALERT_WEBHOOK）：只落台账，未实发（不视为已送达）")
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


def cmd_escalate(channel: str | None = None) -> int:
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
            chans = deliver(subj, body, "P0", None, channel)
            a["escalated"] = True
            a["escalated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            a["escalation_channels"] = chans
            dirty = True
            escalated += 1
            print(f"[升级] {a['alert_id']} " + " ".join(f"{k}={'ok' if v['ok'] else 'FAIL'}" for k, v in chans.items()))
        if dirty:
            _dump(p, led)
    print(f"升级完成：{escalated} 条")
    return 0


def cmd_selftest(channel: str | None = None) -> int:
    ts = _now().strftime("%Y-%m-%d %H:%M:%S")
    subj = f"【通道自测】看板告警链路 {ts}"
    body = "这是一条通道自测消息。收到即说明该通道可用；未收到请检查凭证与收件人。"
    chans = deliver(subj, body, "P2", None, channel)
    ok_all = [v["ok"] for v in chans.values()]
    rec = {"tested_at": ts, "channel_arg": channel or os.environ.get("ALERT_CHANNEL") or "issue",
           "channels": chans, "all_ok": all(ok_all) and bool(ok_all),
           "any_ok": any(ok_all)}
    _dump(SELFTEST_FILE, rec)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    if not rec["any_ok"]:
        print("[FAIL] 所有通道均不可用 → 按 P0 处置（告警到不了人）")
        return 3
    if not rec["all_ok"]:
        print("[WARN] 部分通道不可用，需修")
        return 0
    print("[OK] 通道均通")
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
    ap.add_argument("--channel", default=None,
                    help="投递通道：issue（默认，零凭证）/ email / webhook / auto（有凭证就都发）/ 逗号组合")
    args = ap.parse_args()
    if args.plan:
        return cmd_plan()
    if args.send:
        return cmd_send(args.channel)
    if args.escalate:
        return cmd_escalate(args.channel)
    if args.selftest:
        return cmd_selftest(args.channel)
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
