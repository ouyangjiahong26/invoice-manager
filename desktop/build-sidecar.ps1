# 在 Windows 上构建 PyInstaller 单文件 sidecar，放到 Tauri externalBin 的命名位置。
# 按 PowerShell 5.1 语法写：不用 && 链，原生命令逐个检查 $LASTEXITCODE。
# 不设 $ErrorActionPreference = "Stop"：原生命令的 stderr 输出（PyInstaller、
# curl 的告警）会被包装成 ErrorRecord，Stop 会让第一条 stderr 就终止脚本。
$ErrorActionPreference = "Continue"

$repoRoot = Split-Path -Parent $PSScriptRoot
$triple = "x86_64-pc-windows-msvc"

python -m PyInstaller `
  --noconfirm --clean `
  --distpath "$repoRoot\desktop\binaries\pyinstaller" `
  --workpath "$repoRoot\desktop\binaries\build" `
  --specpath "$repoRoot\desktop" `
  "$repoRoot\desktop\sidecar.spec"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

New-Item -ItemType Directory -Force -Path "$repoRoot\desktop\binaries" | Out-Null
Copy-Item -Force "$repoRoot\desktop\binaries\pyinstaller\sidecar.exe" "$repoRoot\desktop\binaries\sidecar-$triple.exe"
Write-Host "sidecar 就绪：desktop\binaries\sidecar-$triple.exe"
