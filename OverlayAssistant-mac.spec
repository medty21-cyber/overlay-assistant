# -*- mode: python ; coding: utf-8 -*-

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=[("build/public_config.json", ".")],
    hiddenimports=[
        "pynput.keyboard._darwin",
        "pynput.mouse._darwin",
        "AppKit",
        "Foundation",
        "Quartz",
        "HIServices",
        "objc",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Overlay Assistant",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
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
    name="Overlay Assistant",
)
app = BUNDLE(
    coll,
    name="Overlay Assistant.app",
    icon="overlay-assistant.icns",
    bundle_identifier="com.medty21.overlayassistant",
    info_plist={
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "NSScreenCaptureUsageDescription": "Overlay Assistant captures the homework on your screen.",
        "NSAppleEventsUsageDescription": "Overlay Assistant types the answer into the document you click.",
    },
)
