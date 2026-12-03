#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""未定义名门禁（G26）：门禁代码自己不能有 NameError

背景（2026-12-03，D-052 附五）
`collect_microstructure.py` 在 `_update_timing_scores()` 里直接引用 `main()` 的局部变量
`board_source` → NameError。该分支只在「行业板块取数成功」时进入，属间歇性致命：
本地跑、前几日跑都不触发。`run_all.py` 里它是必需脚本，失败即 exit 1
→ 当晚两轮 daily_update 全部在「Run all data scripts」失败，commit/push skipped，
整条数据链白丢一天（fred_raw 停在 12-02T05:40）。

`python -m py_compile` 查不出这类问题（语法合法），`pyflakes` 能查（F821 undefined name）。

判据：对 scripts/ 与 tools/ 下全部 .py 跑 pyflakes，只取 `undefined name` 类；
命中即 FAIL。pyflakes 未安装 → 显式打印 SKIP（不静默 PASS：静默 PASS 就是幻影门禁）。

用法：
  python3 tools/healthcheck/undefined_name_gate.py
  python3 tools/healthcheck/undefined_name_gate.py --selftest
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TARGET_DIRS = ("scripts", "tools")


def _py_files():
    out = []
    for d in TARGET_DIRS:
        for dirpath, _dirs, files in os.walk(os.path.join(ROOT, d)):
            if "__pycache__" in dirpath:
                continue
            for f in files:
                if f.endswith(".py"):
                    out.append(os.path.join(dirpath, f))
    return sorted(out)


def _run_pyflakes(files) -> tuple[int, list[str]]:
    try:
        import pyflakes  # noqa: F401
    except Exception:
        return 2, []
    r = subprocess.run([sys.executable, "-m", "pyflakes", *files],
                       capture_output=True, text=True)
    hits = [ln for ln in (r.stdout or "").splitlines() if "undefined name" in ln]
    return 0, hits


def _selftest() -> int:
    bad = textwrap.dedent('''
        def f():
            return undefined_thing_xyz + 1
    ''')
    good = textwrap.dedent('''
        def f(board_source=None):
            return board_source or "sw_level1"
    ''')
    ok = 0
    for name, src, want in (("未定义名应被抓", bad, True), ("形参应放行", good, False)):
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as fh:
            fh.write(src)
            path = fh.name
        try:
            rc, hits = _run_pyflakes([path])
            if rc == 2:
                print("  [SKIP] pyflakes 未安装，自测无法进行")
                return 1
            got = bool(hits)
            ok += (got == want)
            print(f"  {'✓' if got == want else '✗'} {name}（命中 {len(hits)} 条）")
        finally:
            os.unlink(path)
    print(f"[undefined-name --selftest] {ok}/2")
    return 0 if ok == 2 else 1


def main() -> int:
    files = _py_files()
    rc, hits = _run_pyflakes(files)
    if rc == 2:
        print("[undefined-name] SKIP：pyflakes 未安装（pip install pyflakes），本门禁未生效"
              "—— 这是「没查」不是「查了没事」")
        return 0
    print(f"[undefined-name] 扫描 {len(files)} 个 py 文件（scripts/ + tools/），"
          f"F821 未定义名命中 {len(hits)} 条")
    for h in hits:
        print(f"  ✗ {h.replace(ROOT + os.sep, '')}")
    if hits:
        print("[undefined-name] FAIL：有跨作用域引用的未定义名——这类 bug 只在特定分支触发，"
              "一旦命中整批数据脚本失败（2026-12-03 事故）")
        return 1
    print("[undefined-name] PASS")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    raise SystemExit(main())
