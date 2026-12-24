#!/bin/bash
# Quamm TRES 单源发布：本地仓 -> 201 /opt/quamm-tres（代码只读、不碰运行态）
#
# 用法：
#   bash scripts/release-to-201.sh --dry-run     # 只读预演：打印与 /opt 现有版本的差异
#   bash scripts/release-to-201.sh --preflight   # 在 201 临时目录验证依赖和应用导入
#   bash scripts/release-to-201.sh               # 构建 + 上传 + 安装到新版本目录（不切换）
#   bash scripts/release-to-201.sh --activate    # 再切换 current + 重启 + 健康检查
#   bash scripts/release-to-201.sh --build-only  # 只构建 web
#
# 环境变量：
#   TRES_HOST=dbtest@172.16.1.201
#   TRES_SUDO_PW=<sudo 密码>   不设则安装步骤会要求交互输入（ssh -t）
#
# 约束：只同步代码与 web/dist；DB、日志、venv、/etc 环境文件一律不动。
#
# 发版回归守卫：构建后先跑 scripts/check_web_regression.sh（node --test 单测 +
# 虚拟设备卡片浏览器布局回归），再跑布局守卫 scripts/check_release_layout.py 校验
# VERSION / app/_version.py / web/dist/index.html 是否齐备。历史上半截发布让 /api/version 500、前端只剩一个「v」，
# 故 sync/activate 路径必须先过这道本地检查，绝不上传半成品。
set -euo pipefail
cd "$(dirname "$0")/.."
HOST=${TRES_HOST:-dbtest@172.16.1.201}
VER=$(tr -d '[:space:]' < VERSION)
DEST="/opt/quamm-tres/releases/${VER}"
MODE=sync
KEEP_OLD=0
[[ "$VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
for a in "$@"; do
  case "$a" in
    --preflight) MODE=preflight ;;
    --keep-old) KEEP_OLD=1 ;;
    --dry-run) MODE=dry ;;
    --activate) MODE=activate ;;
    --build-only) MODE=build ;;
    *) echo "unknown arg: $a" >&2; exit 2;;
  esac
done

echo "== version ${VER}  target ${HOST}:${DEST}"

if [ "$MODE" != dry ]; then
  if [ ! -d web/node_modules ]; then echo "ERROR: web/node_modules 缺失，先在 web/ 跑 npm ci" >&2; exit 1; fi
  ( cd web && ./node_modules/.bin/vite build >/tmp/tres-vite.log 2>&1 ) || { tail -20 /tmp/tres-vite.log; exit 1; }
  echo "built:" web/dist/assets/index-*.js
  echo "== Web 回归（单测 + 虚拟设备卡片浏览器布局）"
  bash scripts/check_web_regression.sh || { echo "ERROR: Web 回归失败，终止发版" >&2; exit 1; }
fi
[ "$MODE" = build ] && exit 0

echo "== 发版布局守卫"
python3 scripts/check_release_layout.py . || { echo "ERROR: release 布局缺件，终止发版" >&2; exit 1; }

RSYNC=(rsync -a --exclude .git --exclude /vendor/ --exclude /backup/ --exclude .agent-bridge/ --exclude ".AGENT_BRIDGE*" --exclude '.venv' --exclude 'var' --exclude '*.db' --exclude '*.db-*'
  --exclude '*.db.bak*' --exclude 'web/node_modules' --exclude '__pycache__/' --exclude '.pytest_cache/'
  --exclude '.env' --exclude 'scripts/.demo_*' --exclude 'devices_display_names_backup_*.json' --exclude '*.log')

if [ "$MODE" = dry ]; then
  "${RSYNC[@]}" --dry-run --itemize-changes ./ "$HOST:$DEST/"
  echo "(dry-run only)"
  exit 0
fi

STAGE=$(ssh "$HOST" 'mktemp -d /tmp/quamm-tres.XXXXXXXXXX')
[[ "$STAGE" =~ ^/tmp/quamm-tres\.[a-zA-Z0-9]{10}$ ]] || exit 1
trap 'ssh "$HOST" "rm -rf -- $STAGE" || echo "请清理 $STAGE" >&2' EXIT
"${RSYNC[@]}" ./ "$HOST:$STAGE/"
# 单次远程事务，切换、验证、回滚共用同一把锁。通过编码传递可选的反代路径。
BASE=$(printf '%s' "${TRES_PUBLIC_BASE:-}" | base64 -w0)
CMD="python3 -IB $STAGE/scripts/deploy_201.py $VER $MODE $KEEP_OLD '$BASE'"
if [ -n "${TRES_SUDO_PW:-}" ]; then
  # CMD 已在本机组装，所有动态参数均已校验或编码
  # shellcheck disable=SC2029
  printf '%s\n' "$TRES_SUDO_PW" | ssh "$HOST" "sudo -S $CMD"
else
  ssh -t "$HOST" "sudo $CMD"
fi
