#!/usr/bin/env bash
# install_hooks.sh — 一条命令装好本地 push 门禁（幂等，2027-01-02）
#
# 起因：data/ 新增文件未登记已发生 3 次。登记门禁早在 daily_update.yml 里，
# 但那是 CI 里机器人 commit 的路径；人手 git push 那条路没有任何拦截点。
# 本地 hook 是唯一的事前阻断点，而它依赖「克隆后记得配」——靠记性就是会漏，
# 所以配这一步必须有脚本、且脚本本身幂等（跑一次和跑十次结果一样）。
#
# 用法：bash tools/install_hooks.sh [--check]
#   --check  只体检不修改（CI / 巡检可用；未配置时 exit 1）

set -uo pipefail
ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || { echo "✗ 不在 git 仓库内"; exit 1; }
cd "$ROOT" || exit 1
CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

want=".githooks"
cur=$(git config --get core.hooksPath || true)
hook="$ROOT/$want/pre-push"
fail=0

if [ ! -f "$hook" ]; then
  echo "✗ 缺少 $want/pre-push（仓库不完整？）"; fail=1
fi
if [ -f "$hook" ] && [ ! -x "$hook" ]; then
  if [ "$CHECK_ONLY" -eq 1 ]; then
    echo "✗ pre-push 没有可执行权限（推送时会被 git 静默跳过）"; fail=1
  else
    chmod +x "$hook" && echo "· 已补 pre-push 可执行权限"
  fi
fi

if [ "$cur" = "$want" ]; then
  echo "✓ core.hooksPath = $want（已配置）"
else
  if [ "$CHECK_ONLY" -eq 1 ]; then
    echo "✗ core.hooksPath = ${cur:-<未设置>}，应为 $want —— 手动 push 目前没有任何门禁"
    fail=1
  else
    git config core.hooksPath "$want" && echo "· 已设置 core.hooksPath = $want"
  fi
fi

# 反向自测：门禁必须真能拦住「未登记的新数据文件」，否则等于装饰
if [ "$CHECK_ONLY" -eq 0 ] && [ -f "$hook" ] && [ -x "$hook" ]; then
  tmp="data/_hooktest_install.json"
  if [ ! -e "$tmp" ]; then
    echo '{}' > "$tmp"
    if bash "$hook" </dev/null >/dev/null 2>&1; then
      echo "✗ 反向自测失败：未登记文件没有让 hook 变红 —— 门禁是装饰"; fail=1
    else
      echo "✓ 反向自测：未登记 data/*.json 能让 hook 变红（exit≠0）"
    fi
    rm -f "$tmp"
  fi
fi

if [ "$fail" -ne 0 ]; then
  echo "→ 未通过。修复：bash tools/install_hooks.sh"
  exit 1
fi
echo "✓ 本地 push 门禁就绪（file_registry / anchor / undefined_name；data 变更时加 history_guard）"
exit 0
