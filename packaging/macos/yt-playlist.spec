# PyInstaller spec — builds "TuneConsole.app", a self-contained bundle with Python + all deps.
# Build with packaging/macos/build.sh (which installs the project + pyinstaller into a venv first).
import importlib.metadata
import base64
import os
from pathlib import Path
import platform

# Read shared audio tool versions so build-audio.sh and yt-playlist.spec stay in sync.
_AUDIO_VERSIONS = dict(
    line.strip().split("=", 1)
    for line in Path("audio-versions.env").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.strip().startswith("#")
)
_FFMPEG_VERSION = _AUDIO_VERSIONS["ffmpeg_version"]
_CHROMAPRINT_VERSION = _AUDIO_VERSIONS["chromaprint_version"]

# Version comes from the git tag via hatch-vcs, baked into the installed package metadata — nothing to
# bump here. Sanitize a dev version (0.1.3.dev3+g...) to plain X.Y.Z for the CFBundle keys.
_VERSION = importlib.metadata.version("yt-playlist").split(".dev")[0].split("+")[0]
_PUBLIC_KEY = os.environ["SPARKLE_PUBLIC_ED_KEY"].strip()
if len(base64.b64decode(_PUBLIC_KEY, validate=True)) != 32:
    raise ValueError("SPARKLE_PUBLIC_ED_KEY must contain a base64 Ed25519 public key")
_ARCH = platform.machine()
if _ARCH not in ("arm64", "x86_64"):
    raise ValueError(f"Unsupported macOS architecture: {_ARCH}")

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

# Bundle the package data the server needs at runtime, plus libraries that load their own data.
datas = []
datas += collect_data_files("yt_playlist")        # web/templates/*.html, web/static/** (incl. vendor JS)
datas += collect_data_files("ytmusicapi")          # bundled locale/i18n JSON
datas += copy_metadata("yt_playlist")              # version metadata (importlib.metadata lookups)
datas += [
    (f".audio/ffmpeg-{_FFMPEG_VERSION}.tar.xz", "audio-sources"),
    (f".audio/ffmpeg-{_FFMPEG_VERSION}/COPYING.LGPLv2.1", "audio-sources"),
    (f".audio/chromaprint-{_CHROMAPRINT_VERSION}.tar.gz", "audio-sources"),
    (f".audio/chromaprint-{_CHROMAPRINT_VERSION}/LICENSE.md", "audio-sources"),
    ("audio-versions.env", "audio-sources"),
    ("build-audio.sh", "audio-sources"),
]

# uvicorn picks its loop/protocol implementations by dynamic import — make them discoverable.
hiddenimports = []
hiddenimports += collect_submodules("uvicorn")
hiddenimports += [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
]
# Belt-and-suspenders for two deps loaded via lazy/indirect imports: python-multipart (starlette
# imports it only when parsing a form POST — e.g. the setup wizard) and websockets (the /bridge/ws
# extension endpoint). collect_submodules is a no-op if a package is absent, so this is safe.
hiddenimports += collect_submodules("multipart")
hiddenimports += collect_submodules("websockets")
hiddenimports += collect_submodules("sqlean")
hiddenimports += ["objc", "AppKit", "Foundation"]  # Cocoa event loop + dynamically loaded Sparkle

icon = "TuneConsole.icns" if os.path.exists("TuneConsole.icns") else None

a = Analysis(
    ["entry.py"],
    pathex=["../../src"],
    binaries=[
        (f".audio/ffmpeg-{_FFMPEG_VERSION}/ffmpeg", "audio-tools"),
        (f".audio/ffmpeg-{_FFMPEG_VERSION}/ffprobe", "audio-tools"),
        (".audio/fpcalc", "audio-tools"),
    ],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
mcp_a = Analysis(
    ["entry_mcp.py"],
    pathex=["../../src"],
    binaries=[],
    datas=[],
    hiddenimports=collect_submodules(
        "mcp",
        # mcp.cli exits with SystemExit(1) when optional mcp[cli] (typer) is absent,
        # and mcp.server.fastmcp is a removed v1 stub in mcp 2.x.
        filter=lambda name: (
            name not in ("mcp.cli", "mcp.server.fastmcp")
            and not name.startswith("mcp.cli.")
        ),
    ),
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
mcp_pyz = PYZ(mcp_a.pure)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="yt-playlist",
    console=False,            # GUI launch: no terminal window
    icon=icon,
    codesign_identity=os.environ.get("MACOS_SIGNING_IDENTITY") or None,
)
mcp_exe = EXE(
    mcp_pyz, mcp_a.scripts, [],
    exclude_binaries=True,
    name="yt-playlist-mcp",
    console=True,
    codesign_identity=os.environ.get("MACOS_SIGNING_IDENTITY") or None,
)
# COLLECT shares the runtime without MERGE's dependencies, which BUNDLE cannot package.
coll = COLLECT(exe, mcp_exe, a.binaries, a.datas, mcp_a.binaries, mcp_a.datas,
               name="yt-playlist")

app = BUNDLE(
    coll,
    name="TuneConsole.app",
    icon=icon,
    bundle_identifier="com.tuneconsole.TuneConsole",
    version=_VERSION,
    info_plist={
        "CFBundleShortVersionString": _VERSION,
        "CFBundleVersion": _VERSION,
        "NSHighResolutionCapable": True,
        # the server has no window; keep it a normal app so it appears in the Dock and can be quit
        "LSBackgroundOnly": False,
        "LSMinimumSystemVersion": "11.0",
        "SUFeedURL": f"https://github.com/reubenfirmin/TuneConsole/releases/latest/download/appcast-macos-{_ARCH}.xml",
        "SUPublicEDKey": _PUBLIC_KEY,
        "SUEnableAutomaticChecks": True,
        "SUVerifyUpdateBeforeExtraction": True,
    },
)
