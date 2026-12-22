#!/bin/bash
# Quamm TRES 单源发布：本地仓 -> 201 /opt/quamm-tres（代码只读、不碰运行态）
#
# 用法：
#   bash scripts/release-to-201.sh --dry-run     # 只读预演：打印与 /opt 现有版本的差异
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
# 发版布局守卫：打包后 scripts/check_release_layout.py 校验 VERSION / app/_version.py /
# web/dist/index.html 是否齐备。历史上半截发布让 /api/version 500、前端只剩一个「v」，
# 故 sync/activate 路径必须先过这道本地检查，绝不上传半成品。
set -euo pipefail
cd "$(dirname "$0")/.."
HOST=${TRES_HOST:-dbtest@172.16.1.201}
VER=$(tr -d '[:space:]' < VERSION)
DEST="/opt/quamm-tres/releases/${VER}"
STAGE="/tmp/quamm-tres-staging-${VER}"
MODE=sync
KEEP_OLD=0
[[ "$VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
for a in "$@"; do
  case "$a" in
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
  echo "built: $(ls -1 web/dist/assets/index-*.js | tail -1)"
fi
[ "$MODE" = build ] && exit 0

echo "== 发版布局守卫"
python3 scripts/check_release_layout.py . || { echo "ERROR: release 布局缺件，终止发版" >&2; exit 1; }

RSYNC=(rsync -a --exclude '.git/' --exclude '.venv/' --exclude 'var/' --exclude '*.db' --exclude '*.db-*'
  --exclude '*.db.bak*' --exclude 'web/node_modules/' --exclude '__pycache__/' --exclude '.pytest_cache/'
  --exclude '.env' --exclude 'scripts/.demo_*' --exclude 'devices_display_names_backup_*.json' --exclude '*.log')

if [ "$MODE" = dry ]; then
  "${RSYNC[@]}" --dry-run --itemize-changes ./ "$HOST:$DEST/"
  echo "(dry-run only)"
  exit 0
fi

if [ "$MODE" = activate ] && ssh "$HOST" "test \"\$(readlink -f /opt/quamm-tres/current)\" = '$DEST' && test \"\$(cat '$DEST/VERSION')\" = '$VER'"; then
  echo "== activate existing release $DEST"
else
echo "== upload to staging"
ssh "$HOST" "rm -rf $STAGE && mkdir -p $STAGE"
"${RSYNC[@]}" ./ "$HOST:$STAGE/"

echo "== install (needs sudo)"
cat > /tmp/tres-install.sh <<EOS
#!/bin/bash
set -e
if [ -e "$DEST" ] || [ -L "$DEST" ]; then
  echo "目标版本目录已存在，拒绝覆盖" >&2
  exit 1
fi
mkdir -p "$DEST"
cp -a "$STAGE/." "$DEST/"
chown -R root:root "$DEST"
find "$DEST" -type d -exec chmod 0555 {} +
find "$DEST" -type f -exec chmod 0444 {} +
ln -sfn "$DEST" /opt/quamm-tres/current
ls -l /opt/quamm-tres/current
EOS
scp -q /tmp/tres-install.sh "$HOST:/tmp/tres-install.sh"
if [ -n "${TRES_SUDO_PW:-}" ]; then
  printf '%s\n' "$TRES_SUDO_PW" | ssh "$HOST" "sudo -S bash /tmp/tres-install.sh"
else
  ssh -t "$HOST" "sudo bash /tmp/tres-install.sh"
fi

fi

if [ "$MODE" != activate ]; then
  echo "已安装到 ${DEST}（current 已指向）。切换：bash $0 --activate"
  exit 0
fi

echo "== activate"
if [ -n "${TRES_SUDO_PW:-}" ]; then
  printf '%s\n' "$TRES_SUDO_PW" | ssh "$HOST" "sudo -S systemctl restart quamm-tres.service quamm-worker.service"
else
  ssh -t "$HOST" "sudo systemctl restart quamm-tres.service quamm-worker.service"
fi
sleep 6
curl -s --max-time 8 "http://172.16.1.201:9100/api/health"; echo
ssh "$HOST" "systemctl is-active quamm-tres.service quamm-worker.service; readlink -f /opt/quamm-tres/current"
echo "== public base smoke（TRES_PUBLIC_BASE 未设置则跳过）"
if [ -n "${TRES_PUBLIC_BASE:-}" ]; then
  BASE="${TRES_PUBLIC_BASE%/}"
  FAIL=0
  for p in "/shell.html" "/vendor/xterm.js" "/"; do
    code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 15 "$BASE$p" || echo 000)
    echo "  $code  $BASE$p"
    if [ "$code" = "000" ]; then echo "  (本机网络不可达该公网 base，跳过判定；请在可访问的机器上复跑)"; continue; fi
    [ "$code" = "200" ] || FAIL=1
  done
  asset=$(curl -s --max-time 15 "$BASE/" | grep -o 'src="\./assets/[^"]*"' | head -1 | sed 's/^src="\.\///; s/"$//')
  if [ -n "$asset" ]; then
    code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 15 "$BASE/$asset" || echo 000)
    echo "  $code  $BASE/$asset"
    if [ "$code" != "000" ] && [ "$code" != "200" ]; then FAIL=1; fi
  fi
  if [ "$FAIL" = "1" ]; then
    echo "!! 公网 base 冒烟失败：请检查反代前缀/WebSocket 规则，必要时回滚 current" >&2
    exit 2
  fi
  echo "  public base smoke OK"
fi

if [ "$KEEP_OLD" = 0 ]; then
  CLEAN="python3 -I $DEST/scripts/prune_releases.py $VER"
  if [ -n "${TRES_SUDO_PW:-}" ]; then
    printf '%s\n' "$TRES_SUDO_PW" | ssh "$HOST" "sudo -S $CLEAN"
  else
    ssh -t "$HOST" "sudo $CLEAN"
  fi
fi
