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
TARGET_GLOBS = ("scripts/build_*.py", "scripts/backtest_*.py")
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


def const_str(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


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
                r = const_str(v.right)
                if r and r.endswith(".json"):
                    cand = norm_source("data/" + r)
            elif isinstance(v, ast.Call):
                for a in v.args:
                    c = const_str(a)
                    if c and c.endswith(".json"):
                        cand = norm_source("data/" + c)
            elif isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value.endswith(".json"):
                cand = norm_source(v.value)
            if cand:
                gconst[st.targets[0].id] = cand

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
            r = const_str(node.right)
            if r and r.endswith(".json"):
                return (norm_source("data/" + r), "")
            l = const_str(node.left)
            if l and l.endswith(".json"):
                return (norm_source(l), "")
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
    return refs, writes


def main():
    files = []
    for g in TARGET_GLOBS:
        d, pat = os.path.dirname(g), os.path.basename(g)
        base = os.path.join(ROOT, d)
        if not os.path.isdir(base):
            continue
        prefix = pat.split("*")[0]
        for fn in sorted(os.listdir(base)):
            if fn.startswith(prefix) and fn.endswith(".py"):
                files.append(os.path.join(base, fn))

    all_refs, all_writes = [], []
    for f in files:
        r, w = scan_file(f)
        all_refs += r
        all_writes += w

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
