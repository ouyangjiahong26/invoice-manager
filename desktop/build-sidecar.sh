#!/usr/bin/env bash
# 在 Linux 上构建 PyInstaller 单文件 sidecar，放到 Tauri externalBin 的命名位置。
# 依赖当前 Python 环境已安装 requirements.lock 与 pyinstaller（安装命令见方案文档）。
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
triple="x86_64-unknown-linux-gnu"

python -m PyInstaller \
  --noconfirm --clean \
  --distpath "$repo_root/desktop/binaries/pyinstaller" \
  --workpath "$repo_root/desktop/binaries/build" \
  "$repo_root/desktop/sidecar.spec"

mkdir -p "$repo_root/desktop/binaries"
cp "$repo_root/desktop/binaries/pyinstaller/sidecar" "$repo_root/desktop/binaries/sidecar-$triple"
echo "sidecar 就绪：desktop/binaries/sidecar-$triple"
