#!/usr/bin/env bash
# 起一个本地冒烟实例：独立 sqlite 库与媒体目录，种子数据就绪后启动开发服务器。
#
# 用法：
#   scripts/smoke-instance.sh            # 建库、种子数据、启动
#   scripts/smoke-instance.sh --reset    # 先清空既有库与媒体目录再启动
#   SMOKE_PORT=8741 scripts/smoke-instance.sh
#   SMOKE_VISION_KEY=... scripts/smoke-instance.sh   # 打开识别服务（会真实调用并计费）
#
# 起来之后按 scripts/smoke-drive.js 的场景驱动浏览器验证。
set -euo pipefail

cd "$(dirname "$0")/.."

PORT="${SMOKE_PORT:-8740}"
SMOKE_ROOT="${SMOKE_ROOT:-/tmp/invoice-smoke}"
PY="${PY:-.venv/bin/python}"

# 先规范化成绝对路径再判安全：相对路径与含 .. 的路径按字面匹配会绕过守卫，
# 规范化后才会落到仓库目录或家目录上被拒绝。
SMOKE_ROOT="$(realpath -m -- "$SMOKE_ROOT")"

if [ ! -x "$PY" ]; then
  echo "找不到 $PY，先建虚拟环境：uv venv --python 3.12 && uv pip install -r requirements.lock" >&2
  exit 1
fi

if [ "${1:-}" = "--reset" ]; then
  # 只删本实例自己的目录：根目录、家目录、仓库目录与过短的路径一律拒绝，
  # 避免 SMOKE_ROOT 写错时 rm -rf 掉别的东西
  case "$SMOKE_ROOT" in
    /|""|"$HOME"|"$HOME"/*|"$PWD"|"$PWD"/*)
      echo "SMOKE_ROOT=$SMOKE_ROOT 不安全，拒绝清空。请指向仓库外的独立目录。" >&2
      exit 1
      ;;
  esac
  if [ "${#SMOKE_ROOT}" -lt 8 ]; then
    echo "SMOKE_ROOT=$SMOKE_ROOT 过短，拒绝清空。请指向仓库外的独立目录。" >&2
    exit 1
  fi
  echo "清空 $SMOKE_ROOT"
  rm -rf -- "$SMOKE_ROOT"
fi

mkdir -p "$SMOKE_ROOT/media"
export SMOKE_ROOT
export DJANGO_SETTINGS_MODULE=config.settings_smoke

echo "库与媒体目录：$SMOKE_ROOT"
"$PY" manage.py migrate --noinput >/dev/null
"$PY" manage.py seed_demo_data --force >/dev/null

cat <<EOF

冒烟实例就绪
  地址      http://127.0.0.1:$PORT/
  登录      本地口令（OIDC_ALLOW_LOCAL_LOGIN=1）
  账号      demo_admin / demo_student / demo_student2 / demo_invoice
  密码      demo-pass-2026
  识别服务  $([ -n "${SMOKE_VISION_KEY:-}" ] && echo "已配置（真实调用 DeepSeek）" || echo "未配置（批量提交页走未配置分支）")
  媒体目录  $SMOKE_ROOT/media

按 Ctrl-C 结束。

EOF

# 本地冒烟按开发配置运行：runserver 只代理 DEBUG 下的静态文件，
# 非 DEBUG 需要先 collectstatic 且由前置服务器下发（#175 起脚本出仓到 /static/）
DEBUG=1 exec "$PY" manage.py runserver "127.0.0.1:$PORT" --noreload
