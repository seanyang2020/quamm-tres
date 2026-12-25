#!/bin/bash
# Web 回归守卫：前端单测 + 虚拟设备卡片浏览器布局回归，release-to-201.sh 发版前必跑。
# 依赖：node；浏览器测试需 playwright-core 与 Chrome/Chromium（可用 NODE_PATH / CHROME 覆盖）。
# 应急跳过浏览器布局测试：SKIP_BROWSER_LAYOUT=1（仅限临时排障，不作为常态）。
set -euo pipefail
cd "$(dirname "$0")/.."

node --test web/tests/*.test.mjs

if [ "${SKIP_BROWSER_LAYOUT:-0}" = "1" ]; then
  echo "WARN: SKIP_BROWSER_LAYOUT=1，已跳过虚拟设备卡片浏览器布局回归" >&2
  exit 0
fi

NODE_MODULES_DIR=${NODE_PATH:-}
if [ -z "$NODE_MODULES_DIR" ]; then
  for cand in \
    "$HOME/github_gitee/OpenHands/node_modules" \
    "$PWD/web/node_modules" \
    "$(npm root -g 2>/dev/null || true)"; do
    if [ -n "$cand" ] && [ -d "$cand/playwright-core" ]; then
      NODE_MODULES_DIR="$cand"
      break
    fi
  done
fi
if [ -z "$NODE_MODULES_DIR" ] || [ ! -d "$NODE_MODULES_DIR/playwright-core" ]; then
  echo "ERROR: 找不到 playwright-core（可设置 NODE_PATH 指向含 playwright-core 的 node_modules）" >&2
  exit 1
fi

if [ -z "${CHROME:-}" ]; then
  for cand in /bin/google-chrome /usr/bin/google-chrome /bin/chromium-browser /usr/bin/chromium-browser /usr/bin/chromium; do
    if [ -x "$cand" ]; then CHROME="$cand"; break; fi
  done
fi
if [ -z "${CHROME:-}" ] || [ ! -x "$CHROME" ]; then
  echo "ERROR: 找不到 Chrome/Chromium（可设置 CHROME 指向浏览器可执行文件）" >&2
  exit 1
fi

echo "== 浏览器布局回归：虚拟设备卡片"
NODE_PATH="$NODE_MODULES_DIR" CHROME="$CHROME" node web/tests/debug-cards.browser.cjs
echo "== 浏览器回归：手机登录协助"
NODE_PATH="$NODE_MODULES_DIR" CHROME="$CHROME" node web/tests/phone-assist.browser.cjs
