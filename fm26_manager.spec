# -*- mode: python ; coding: utf-8 -*-
import subprocess
import sys
import platform
from importlib.metadata import distribution
from pathlib import Path


project_root = Path(SPEC).resolve().parent
version_namespace = {}
exec(
    (project_root / "src" / "fm26_manager" / "__init__.py").read_text(
        encoding="utf-8"
    ),
    version_namespace,
)
app_version = version_namespace["__version__"]
app_build = version_namespace["__build__"]


def distribution_file(distribution_name, suffix):
    package = distribution(distribution_name)
    for item in package.files or ():
        if str(item).endswith(suffix):
            return str(package.locate_file(item))
    raise RuntimeError(
        "{} 배포판에서 {} 파일을 찾지 못했습니다.".format(
            distribution_name, suffix
        )
    )


license_data = [
    (str(project_root / "LICENSE"), "licenses"),
    (str(project_root / "THIRD_PARTY_NOTICES.md"), "licenses"),
    (str(project_root / "licenses" / "GPL-3.0.txt"), "licenses/Qt"),
    (str(project_root / "licenses" / "LGPL-3.0.txt"), "licenses/Qt"),
    (distribution_file("zstandard", "licenses/LICENSE"), "licenses/zstandard"),
    (
        distribution_file("pyinstaller", "licenses/COPYING.txt"),
        "licenses/PyInstaller",
    ),
    (
        distribution_file("pyinstaller-hooks-contrib", "licenses/LICENSE"),
        "licenses/pyinstaller-hooks-contrib",
    ),
]
for package_name in (
    "PySide6-Essentials",
    "shiboken6",
):
    license_data.append(
        (
            distribution_file(package_name, ".dist-info/METADATA"),
            "licenses/{}".format(package_name),
        )
    )
native_scanner_source = (
    project_root / "src" / "fm26_manager" / "native" / "uint32_index_scanner.c"
)
native_scanner_binary = (
    project_root / "build" / "native" / "libfm26_uint32_scanner.dylib"
)
subprocess.run(
    [
        sys.executable,
        str(project_root / "tools" / "build_uint32_scanner.py"),
        "--source",
        str(native_scanner_source),
        "--output",
        str(native_scanner_binary),
        "--arch",
        platform.machine(),
    ],
    check=True,
)

a = Analysis(
    [str(project_root / "main.py")],
    pathex=[str(project_root / "src")],
    binaries=[(str(native_scanner_binary), "fm26_manager/native")],
    datas=license_data,
    hiddenimports=[
        "fm26_manager.uint32_scanner",
        "zstandard",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PySide6.QtNetwork"],
    noarchive=False,
)

# QtGui's generic hook collects optional input/network plugins from the wheel.
# This offline widgets app does not display PDFs or use QML/Qt Quick, virtual
# keyboards, touch input, or Qt networking; keep those unrelated frameworks out.
excluded_qt_components = (
    "QtPdf",
    "QtQml",
    "QtQuick",
    "QtVirtualKeyboard",
    "QtNetwork",
    "libqpdf",
    "libqtvirtualkeyboardplugin",
    "libqtuiotouchplugin",
    "plugins/networkinformation",
    "plugins/tls",
)


def keep_required_qt_entry(entry):
    identity = "|".join(str(value) for value in entry[:2])
    return not any(component in identity for component in excluded_qt_components)


def keep_required_data(entry):
    destination = str(entry[0]).replace("\\", "/")
    if "/PySide6/Qt/translations/" in "/" + destination:
        return destination.endswith(("/qt_ko.qm", "/qtbase_ko.qm"))
    return keep_required_qt_entry(entry)


a.binaries = [entry for entry in a.binaries if keep_required_qt_entry(entry)]
a.datas = [entry for entry in a.datas if keep_required_data(entry)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FM26PlayerManager",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="FM26PlayerManager",
)
app = BUNDLE(
    coll,
    name="FM26 Player Manager.app",
    icon=None,
    bundle_identifier="local.fm26tools.player-manager",
    info_plist={
        "CFBundleDisplayName": "FM26 생성선수 관리자",
        "CFBundleName": "FM26 생성선수 관리자",
        "CFBundleShortVersionString": app_version,
        "CFBundleVersion": app_build,
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "FM26 Player Manager",
    },
)
