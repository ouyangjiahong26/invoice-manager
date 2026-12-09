#!/usr/bin/env bash
# Linux 上一键构建桌面原型：sidecar（PyInstaller）加壳（Tauri，不落安装包）。
# 安装包链路（deb、rpm、AppImage）由 tauri build 去掉 --no-bundle 产出，见方案文档。
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

"$repo_root/desktop/build-sidecar.sh"

cd "$repo_root/desktop/tauri"
npx -y @tauri-apps/cli@^2 build --no-bundle
echo "桌面原型就绪：desktop/tauri/target/release/invoice-manager-desktop"
