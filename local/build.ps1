# 构建 PyInstaller 单文件本地服务可执行，产物 local\dist\invoice-manager.exe。
# 带 -Sidecar 时按 Tauri externalBin 的命名复制到 desktop\binaries\。
# 按 PowerShell 5.1 语法写：不用 && 链，原生命令逐个检查 $LASTEXITCODE。
# 不设 $ErrorActionPreference = "Stop"：原生命令的 stderr 输出（PyInstaller
# 的告警）会被包装成 ErrorRecord，Stop 会让第一条 stderr 就终止脚本。
param(
    [switch]$Sidecar
)
$ErrorActionPreference = "Continue"

$repoRoot = Split-Path -Parent $PSScriptRoot

python -m PyInstaller `
  --noconfirm --clean `
  --distpath "$repoRoot\local\dist" `
  --workpath "$repoRoot\local\build" `
  "$repoRoot\local\local.spec"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($Sidecar) {
  $triple = "x86_64-pc-windows-msvc"
  New-Item -ItemType Directory -Force -Path "$repoRoot\desktop\binaries" | Out-Null
  Copy-Item -Force "$repoRoot\local\dist\invoice-manager.exe" "$repoRoot\desktop\binaries\invoice-manager-$triple.exe"
  if (-not (Test-Path "$repoRoot\desktop\binaries\invoice-manager-$triple.exe")) { exit 1 }
  Write-Host "sidecar 就绪：desktop\binaries\invoice-manager-$triple.exe"
} else {
  Write-Host "本地服务可执行就绪：local\dist\invoice-manager.exe"
}