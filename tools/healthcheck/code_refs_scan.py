#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
代码引用扫描器（免疫方案 v1.1 队列第 1 项）

静态扫描 build_*.py / backtest_*.py，找出它们真正读取的「数据文件 + 字段路径」，
产出 `data/code_refs.json` 供第 2 项做 manifest 双向差集、第 3 项做 writer 校验。

支持的静态形态（够用即可，不做完整解释器）：
    d = json.load(open("data/x.json"))         -> d 绑定到 x.json
    a = d["k"] / d.get("k") / d.k              -> a = k
    b = a["x"][0]["y"]                         -> b = k.x[].y
    for it in d["list"]: it["v"]               -> list[].v
    deep_get(d, "a.b.c")                       -> a.b.c
    d["k"] = ...                               -> 记为写入（kind=write）

输出：data/code_refs.json
    {"generated_at":..., "files":[...], "refs":[{"file","source","path","line","kind"}],
     "by_source": {"data/us_macro.json": {"read": N, "write": M, "paths": [...]}}}
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(ROOT, "data", "code_refs.json")
# 扫描范围（第 3.5 项扩围）：凡是「读 data/*.json 的 .py」都要扫，不能只扫 build_*/backtest_*
# 教训：macro-econ-dashboard/scripts/build_five_layer.py 读 indicators.json 且硬编码
# FREQUENCY_POLICY["daily"]=["dr007",...]，旧范围完全看不见 → dr007 无门禁被漏了很久。
TARGET_GLOBS = (
    "scripts/**/*.py",
    "macro-econ-dashboard/scripts/**/*.py",
    "tools/**/*.py",
    "collect_*.py",
    "update_data.py",
)
EXCLUDE_DIR_PARTS = ("__pycache__", "/tests/", "/test/", "/fixtures/", "/node_modules/",
                     "tools/healthcheck/output/", "tools/healthcheck/evidence/",
                     "/.git/", "/archive/", "/_archive/")


def discover_files():
    """按 TARGET_GLOBS 递归发现扫描目标，返回 [(abs_path, category)]。

    category: prod=产出链脚本（scripts/、macro-econ-dashboard/scripts/、collect_*、update_data）
              tool=运维/门禁脚本（tools/）
    """
    import glob as _glob
    found = {}
    for g in TARGET_GLOBS:
        for f in _glob.glob(os.path.join(ROOT, g), recursive=True):
            r = os.path.relpath(f, ROOT).replace("\\", "/")
            if not r.endswith(".py"):
                continue
            if any(part in ("/" + r + "/") for part in EXCLUDE_DIR_PARTS):
                continue
            if "/tests/" in "/" + r or "/fixtures/" in "/" + r:
                continue
            cat = "tool" if r.startswith("tools/") else "prod"
            found[r] = (f, cat)
    return [(v[0], v[1]) for k, v in sorted(found.items())]
PATH_HELPERS = {"deep_get", "get_path", "get_field", "read_path"}


def norm_source(s: str) -> str:
    s = s.replace("\\", "/")
    if s.startswith("./"):
        s = s[2:]
    # 绝对路径转 repo 相对；保留子目录前缀（macro-econ-dashboard/data/... 与 data/... 是两个文件）
    if s.startswith("file://"):
        s = s[7:]
    if os.path.isabs(s):
        try:
            s = os.path.relpath(s, ROOT)
        except Exception:
            pass
    return s


def is_data_source(s: str) -> bool:
    return s.endswith(".json") and ("/data/" in s or s.startswith("data/"))


def div_tail(node):
    """取 `A / "b" / "c" / "x.json"` 整条 Div 链的常量尾，遇到非常量（DATA_DIR 之类）即停。

    只取 node.right 会丢掉中间段：`ROOT.parent / "macro-econ-dashboard" / "data" / "x.json"`
    会被误判成 `data/x.json`，凭空制造「文件不存在」的假 FAIL。
    """
    segs, cur = [], node
    while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
        c = const_str(cur.right)
        if c is None:
            break
        segs.insert(0, c)
        cur = cur.left
    return "/".join(segs)


def data_path_of(tail: str, keep_missing: bool = False):
    """把常量路径尾落成仓库相对路径。

    裸文件名（"indicators.json"）在仓库里有两个候选位置，只认**真实存在**的那个；
    keep_missing=True 时都不存在也退回 data/<name>（Div 分支沿用旧行为，避免本次改动
    顺带改变「哪些读取被记账」，那会一次性打开一批新的未登记项）。
    """
    tail = norm_source(tail)
    if "/" in tail:
        return tail
    for alt in ("data/" + tail, "macro-econ-dashboard/data/" + tail):
        if os.path.exists(os.path.join(ROOT, alt)):
            return alt
    return ("data/" + tail) if keep_missing else None


def const_str(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _src(tail: str):
    p = data_path_of(tail)
    return (p, "") if p else None


def scan_file(path: str):
    rel = os.path.relpath(path, ROOT).replace("\\", "/")
    try:
        tree = ast.parse(open(path, encoding="utf-8").read(), filename=rel)
    except SyntaxError as e:
        print(f"⚠️ 语法错误跳过 {rel}: {e}")
        return [], []

    # 先识别「本地读文件助手」：函数体内调用 json.load/loads，且形参用于 open()
    loaders = {}
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        has_json_load = any(
            isinstance(c, ast.Call) and getattr(c.func, "attr", getattr(c.func, "id", "")) in ("load", "loads")
            for c in ast.walk(fn))
        if not has_json_load:
            continue
        params = [a.arg for a in fn.args.args]
        used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
        hit = [i for i, p in enumerate(params) if p in used]
        if hit:
            loaders[fn.name] = hit[0]

    # 模块级常量：DAILY_FILE = DATA / "asset_prices_daily.json"
    gconst: dict[str, str] = {}
    for st in tree.body:
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            v = st.value
            cand = None
            if isinstance(v, ast.BinOp) and isinstance(v.op, ast.Div):
                tail = div_tail(v)
                if tail.endswith(".json"):
                    cand = data_path_of(tail, keep_missing=True)
            elif isinstance(v, ast.Call):
                # os.path.join(PROJECT_ROOT, "data", "indicators.json") —— 取尾部连续常量拼成相对路径
                consts = [const_str(a) for a in v.args]
                tail = []
                for c in reversed(consts):
                    if c is None:
                        break
                    tail.insert(0, c)
                if tail and tail[-1].endswith(".json"):
                    cand = norm_source("/".join(tail))
                else:
                    for a in v.args:
                        c = const_str(a)
                        if c and c.endswith(".json"):
                            cand = norm_source("data/" + c)
            elif isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value.endswith(".json"):
                cand = norm_source(v.value)
            if cand:
                # 子项目脚本里的 "data/x.json" 实际是 macro-econ-dashboard/data/x.json
                if cand.startswith("data/") and rel.startswith("macro-econ-dashboard/"):
                    cand = "macro-econ-dashboard/" + cand
                gconst[st.targets[0].id] = cand

    # 政策型硬编码指标 id（FREQUENCY_POLICY / NAME_MAP / REQUIRED_IDS ...）
    # 这些 id 决定「哪些指标被读、按什么频率判新鲜」，必须与 manifest 登记对齐；
    # dr007 就是藏在 FREQUENCY_POLICY["daily"] 里、旧扫描范围完全看不见的那条。
    policy_refs = []
    # 只认「决定指标频率/是否必读」的清单；REQUIRED_*/LAYERS 这类是 manifest 自身的结构键，不是指标 id
    POLICY_NAME = re.compile(r"(FREQUENCY_POLICY|_INDICATORS?$|INDICATOR_IDS|_IDS$)", re.I)
    ID_RE = re.compile(r"^[a-z][a-z0-9_]{2,}$")

    def collect_ids(node, var):
        out = []
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if ID_RE.match(node.value):
                out.append((node.value, getattr(node, "lineno", 0)))
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for e in node.elts:
                out += collect_ids(e, var)
        elif isinstance(node, ast.Dict):
            for v2 in node.values:
                out += collect_ids(v2, var)
        return out

    for st in tree.body:
        if not (isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)):
            continue
        var = st.targets[0].id
        if not POLICY_NAME.search(var):
            continue
        for ident, ln in collect_ids(st.value, var):
            policy_refs.append({"file": rel, "source": f"<policy:{var}>", "path": ident,
                                "line": ln, "kind": "policy"})

    env: dict[str, tuple[str, str]] = {}   # 变量名 -> (源文件, 路径)
    refs = []
    writes = []

    def resolve(node):
        """把表达式解析成 (source, path)；解析不出返回 None。"""
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id in gconst:
                return (gconst[node.id], "")
            return None
        if isinstance(node, ast.Subscript):
            base = resolve(node.value)
            key = const_str(node.slice)
            if base and key is not None:
                return (base[0], f"{base[1]}.{key}" if base[1] else key)
            if base:  # 非字面量下标，视为列表遍历
                return (base[0], f"{base[1]}[]" if base[1] else "[]")
            return None
        if isinstance(node, ast.Attribute):
            base = resolve(node.value)
            if base:
                return (base[0], f"{base[1]}.{node.attr}" if base[1] else node.attr)
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            # 整条 Div 链取常量尾（见 div_tail 说明）
            tail = div_tail(node)
            if tail.endswith(".json"):
                return (data_path_of(tail, keep_missing=True), "")
            return None
        if isinstance(node, ast.BoolOp):  # (x or {}).get(...)
            for v in node.values:
                r = resolve(v)
                if r:
                    return r
            return None
        if isinstance(node, ast.Call):
            fname = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if fname in ("get", "setdefault") and node.args:
                base = resolve(node.func.value if isinstance(node.func, ast.Attribute) else node.args[0])
                key = const_str(node.args[0]) if isinstance(node.func, ast.Attribute) else (
                    const_str(node.args[1]) if len(node.args) > 1 else None)
                if base and key is not None:
                    return (base[0], f"{base[1]}.{key}" if base[1] else key)
            if fname in ("join", "read_text", "read_bytes") and node.args:
                last = const_str(node.args[-1])
                if last and last.endswith(".json"):
                    return (norm_source("data/" + last), "")
                base = resolve(node.func.value if isinstance(node.func, ast.Attribute) else node.args[0])
                if base:
                    return base
            if fname in loaders and len(node.args) > loaders[fname]:
                p0 = const_str(node.args[loaders[fname]])
                if p0:
                    return (norm_source(p0), "")
                sub = resolve(node.args[loaders[fname]])
                if sub:
                    return (sub[0], "")
            if fname in PATH_HELPERS and len(node.args) >= 2:
                base = resolve(node.args[0])
                p = const_str(node.args[1])
                if base and p:
                    return (base[0], p.strip("."))
        return None

    class V(ast.NodeVisitor):
        def visit_Assign(self, node):
            # 先解析右侧，再登记左侧变量
            src = None
            val = node.value
            if isinstance(val, ast.Call):
                fname = getattr(val.func, "attr", getattr(val.func, "id", ""))
                if fname in ("load", "loads"):
                    arg = val.args[0] if val.args else None
                    # json.load(open("data/x.json"))
                    if isinstance(arg, ast.Call):
                        for a in arg.args:
                            p = const_str(a)
                            if p:
                                src = (norm_source(p), "")
                                break
                    else:
                        p = const_str(arg)
                        if p:
                            src = (norm_source(p), "")
                    if src:
                        refs.append({"file": rel, "source": src[0], "path": "<root>",
                                     "line": node.lineno, "kind": "load"})
            if src is None:
                src = resolve(val)

            # 左值是下标/属性 = 写入
            if isinstance(node.targets[0], (ast.Subscript, ast.Attribute)):
                w = resolve(node.targets[0])
                if w and is_data_source(w[0]):
                    writes.append({"file": rel, "source": w[0], "path": w[1],
                                   "line": node.lineno, "kind": "write"})
            for t in node.targets:
                if isinstance(t, ast.Name) and src:
                    env[t.id] = src
                elif isinstance(t, ast.Tuple):
                    for el in t.elts:
                        if isinstance(el, ast.Name) and src:
                            env[el.id] = (src[0], f"{src[1]}[]" if src[1] else "[]")
            self.generic_visit(node)

        def visit_For(self, node):
            src = resolve(node.iter)
            if src and isinstance(node.target, ast.Name):
                env[node.target.id] = (src[0], f"{src[1]}[]" if src[1] else "[]")
            elif src and isinstance(node.target, ast.Tuple):
                for el in node.target.elts:
                    if isinstance(el, ast.Name):
                        env[el.id] = (src[0], f"{src[1]}[]" if src[1] else "[]")
            self.generic_visit(node)

        def visit_Call(self, node):
            fname = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if fname in ("join", "read_text", "read_bytes") and node.args:
                last = const_str(node.args[-1])
                if last and last.endswith(".json"):
                    return (norm_source("data/" + last), "")
                base = resolve(node.func.value if isinstance(node.func, ast.Attribute) else node.args[0])
                if base:
                    return base
            if fname in loaders and len(node.args) > loaders[fname]:
                p0 = const_str(node.args[loaders[fname]])
                if p0:
                    return (norm_source(p0), "")
                sub = resolve(node.args[loaders[fname]])
                if sub:
                    return (sub[0], "")
            if fname in PATH_HELPERS and len(node.args) >= 2:
                base = resolve(node.args[0])
                p = const_str(node.args[1])
                if base and p:
                    refs.append({"file": rel, "source": base[0], "path": p.strip("."),
                                 "line": node.lineno, "kind": "read"})
            # 普通读取：d["k"] / d.get("k")
            if fname == "get" and isinstance(node.func, ast.Attribute):
                r = resolve(node)
                if r and is_data_source(r[0]):
                    refs.append({"file": rel, "source": r[0], "path": r[1],
                                 "line": node.lineno, "kind": "read"})
            self.generic_visit(node)

        def visit_Subscript(self, node):
            if isinstance(node.ctx, ast.Load):
                r = resolve(node)
                if r and is_data_source(r[0]):
                    refs.append({"file": rel, "source": r[0], "path": r[1],
                                 "line": node.lineno, "kind": "read"})
            self.generic_visit(node)

    V().visit(tree)

    # 兜底：文件级覆盖。很多采集/构建脚本用 f-string / pathlib / 变量拼路径，
    # AST 解析不出精确字段，但仍能看出「这个脚本碰了哪个 data 文件」。
    # 这类记 kind=file_touch，只用于覆盖度统计，不参与「字段未登记」判定（避免掩盖漏检）。
    touched = {(r["source"], r["path"]) for r in refs}
    touched_src = {r["source"] for r in refs}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        v = node.value.strip()
        if not v.endswith(".json"):
            continue
        # 裸文件名（"indicators.json"）在 data/ 与 macro-econ-dashboard/data/ 两处都有候选，
        # 只认真实存在的那个，都不存在就丢弃 —— 否则凭空造出 data/indicators.json 这种假 FAIL
        cand = norm_source(v) if "/" in v else data_path_of(v)
        if not cand:
            continue
        if cand.startswith("data/") and rel.startswith("macro-econ-dashboard/"):
            cand = "macro-econ-dashboard/" + cand
        if not is_data_source(cand):
            continue
        if cand in touched_src:
            continue
        touched_src.add(cand)
        refs.append({"file": rel, "source": cand, "path": "<root>",
                     "line": getattr(node, "lineno", 0), "kind": "file_touch"})

    if policy_refs:
        refs = refs + policy_refs
    return refs, writes


def _selftest() -> int:
    """喂坏样自检：证明扫描器会红，也证明它不再凭空造「文件不存在」。"""
    ok = fail = 0

    def chk(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  PASS {name}")
        else:
            fail += 1
            print(f"  FAIL {name} {extra}")

    # 1-2 整条 Div 链取常量尾
    t = ast.parse('A = ROOT.parent / "macro-econ-dashboard" / "data" / "indicators.json"')
    chk("div_tail 多段", div_tail(t.body[0].value) == "macro-econ-dashboard/data/indicators.json",
        div_tail(t.body[0].value))
    t = ast.parse('B = DATA / "us_macro.json"')
    chk("div_tail 单段", div_tail(t.body[0].value) == "us_macro.json", div_tail(t.body[0].value))

    # 3-5 裸文件名落盘：只认真实存在的候选
    chk("裸名→macro-econ-dashboard", data_path_of("indicators.json") == "macro-econ-dashboard/data/indicators.json",
        data_path_of("indicators.json"))
    chk("裸名→data", data_path_of("us_macro.json") == "data/us_macro.json", data_path_of("us_macro.json"))
    chk("裸名不存在时按旧口径落 data/", data_path_of("no_such_zzz.json", keep_missing=True) == "data/no_such_zzz.json")
    chk("裸名不存在时严格口径丢弃", data_path_of("no_such_zzz.json") is None)

    # 6-8 端到端：真跑一遍 scan_file
    fx = os.path.join(ROOT, "_selftest_refs_tmp.py")
    src = (
        "import json\n"
        "from pathlib import Path\n"
        "DATA = Path(\"data\")\n"
        "A = DATA.parent / \"macro-econ-dashboard\" / \"data\" / \"indicators.json\"\n"
        "FREQUENCY_POLICY = {\"daily\": [\"dr007\"]}\n"
        "def run():\n"
        "    a = json.loads(A.read_text())\n"
        "    b = json.loads((DATA / \"us_macro.json\").read_text())\n"
        "    return a, b, open(\"no_such_file_zzz.json\").read()\n"
    )
    try:
        open(fx, "w", encoding="utf-8").write(src)
        refs, _w = scan_file(fx)
        srcs = {r["source"] for r in refs}
        chk("端到端 宏路径正确", "macro-econ-dashboard/data/indicators.json" in srcs, sorted(srcs))
        chk("端到端 无假 data/indicators.json", "data/indicators.json" not in srcs, sorted(srcs))
        chk("端到端 无假缺失文件", "data/no_such_file_zzz.json" not in srcs, sorted(srcs))
        chk("端到端 策略 id 捕获", any(r["kind"] == "policy" and r["path"] == "dr007" for r in refs))
    finally:
        if os.path.exists(fx):
            os.remove(fx)

    print(f"[code-refs-scan] selftest {ok}/{ok + fail}")
    return 0 if fail == 0 else 1


def main():
    if "--selftest" in sys.argv or "--self-test" in sys.argv:
        return _selftest()
    pairs = discover_files()
    files = [p for p, _ in pairs]
    cat_of = {os.path.relpath(p, ROOT).replace("\\", "/"): c for p, c in pairs}

    all_refs, all_writes = [], []
    per_file = []
    for f in files:
        r, w = scan_file(f)
        for x in r + w:
            x["category"] = cat_of.get(os.path.relpath(f, ROOT).replace("\\", "/"), "prod")
        all_refs += r
        all_writes += w
        per_file.append({
            "file": os.path.relpath(f, ROOT).replace("\\", "/"),
            "category": cat_of.get(os.path.relpath(f, ROOT).replace("\\", "/"), "prod"),
            "reads": len({(x["source"], x["path"]) for x in r}),
            "writes": len({(x["source"], x["path"]) for x in w}),
            "data_files": sorted({x["source"] for x in r + w}),
        })

    # 去重（同文件同源同路径只留最早行号）
    def dedup(rows):
        seen, out = {}, []
        for r in rows:
            k = (r["file"], r["source"], r["path"], r["kind"])
            if k in seen:
                continue
            seen[k] = 1
            out.append(r)
        return out

    refs, writes = dedup(all_refs), dedup(all_writes)

    by_source = {}
    for r in refs + writes:
        e = by_source.setdefault(r["source"], {"read": 0, "write": 0, "paths": []})
        e["read" if r["kind"] != "write" else "write"] += 1
        if r["path"] not in e["paths"]:
            e["paths"].append(r["path"])

    payload = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "scanned_files": [os.path.relpath(f, ROOT).replace("\\", "/") for f in files],
        "scanned_detail": per_file,
        "n_refs": len(refs),
        "n_writes": len(writes),
        "refs": sorted(refs, key=lambda x: (x["source"], x["path"])),
        "writes": sorted(writes, key=lambda x: (x["source"], x["path"])),
        "by_source": {k: {"read": v["read"], "write": v["write"], "paths": sorted(v["paths"])}
                      for k, v in sorted(by_source.items())},
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"扫描文件 {len(files)} 个；读取引用 {len(refs)} 条、写入 {len(writes)} 条；涉及数据文件 {len(by_source)} 个")
    for s, v in payload["by_source"].items():
        print(f"  {s}: read={v['read']} write={v['write']} paths={len(v['paths'])}")
    print(f"✅ 写出 {os.path.relpath(OUT, ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
