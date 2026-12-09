#!/usr/bin/env bash
# 构建 PyInstaller 单文件本地服务可执行，产物 local/dist/invoice-manager。
# 带 --sidecar 时按 Tauri externalBin 的命名复制到 desktop/binaries/。
# 依赖当前 Python 环境已安装 requirements.lock 与 requirements-build.lock。
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

python -m PyInstaller \
  --noconfirm --clean \
  --distpath "$repo_root/local/dist" \
  --workpath "$repo_root/local/build" \
  "$repo_root/local/local.spec"

if [ "${1:-}" = "--sidecar" ]; then
  triple="x86_64-unknown-linux-gnu"
  mkdir -p "$repo_root/desktop/binaries"
  cp "$repo_root/local/dist/invoice-manager" "$repo_root/desktop/binaries/invoice-manager-$triple"
  echo "sidecar 就绪：desktop/binaries/invoice-manager-$triple"
else
  echo "本地服务可执行就绪：local/dist/invoice-manager"
fi