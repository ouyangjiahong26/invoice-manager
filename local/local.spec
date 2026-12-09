# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：把 Django 应用与依赖冻结成单文件本地服务可执行。

数据文件（core 的模板、静态资源与内嵌中文字体）与仓库根的 CHANGELOG.md
（更新公告与版本页读取）显式收集；全部子模块按包收集，migrate、
collectstatic、runserver 由 call_command 按名加载，静态分析发现不了，作为
hiddenimports 补上。测试模块不进包。
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

spec_dir = Path(SPECPATH).resolve()
repo_root = spec_dir.parent

hiddenimports = (
    collect_submodules("core")
    + collect_submodules("config")
    + collect_submodules("waitress")
    + collect_submodules("whitenoise")
    + [
        "django.core.management.commands.migrate",
        "django.core.management.commands.collectstatic",
        "django.core.management.commands.runserver",
    ]
)

datas = [
    *collect_data_files("core"),
    (str(repo_root / "CHANGELOG.md"), "."),
]

a = Analysis(
    [str(spec_dir / "entry.py")],
    pathex=[str(repo_root)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "core.tests",
        "core.tests_filelocks",
        "core.tests_local",
        "core.tests_media_isolation",
        "core.tests_oidc",
        "core.tests_onboarding",
        "core.tests_seed",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="invoice-manager",
    debug=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
