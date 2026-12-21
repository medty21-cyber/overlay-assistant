#!/usr/bin/env python3
"""Tray assistant: capture the screen, ask OpenAI, show or type the answer.

Screenshots stay in memory. The overlay hides before a capture so it is not part
of the image. Global mouse and keyboard hooks report back to Qt through signals.
"""

from __future__ import annotations

import base64
import copy
import ctypes
import io
import json
import os
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

# Must be set before Qt loads its platform plugin.
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")

import httpx
import mss
from dotenv import load_dotenv
from openai import OpenAI
from PIL import Image
from pynput import keyboard, mouse
from supabase import Client, create_client
from supabase.lib.client_options import SyncClientOptions
from PyQt6.QtCore import QObject, QPoint, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QDialog,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

def _app_root() -> Path:
    """A packaged app keeps sign-in next to the program. Source runs stay next to main.py.

    macOS may launch a downloaded app from a read-only App Translocation folder,
    so the Mac build keeps sign-in in Application Support instead.
    """
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        data = Path.home() / "Library" / "Application Support" / "Overlay Assistant"
        data.mkdir(parents=True, exist_ok=True)
        return data
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    return Path(sys.executable).resolve().parent


def mac_is_translocated() -> bool:
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return False
    return "AppTranslocation" in str(Path(sys.executable).resolve())


def mac_bundle() -> Path | None:
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable).resolve()
    if exe.parent.name == "MacOS" and exe.parents[1].name == "Contents":
        return exe.parents[2]
    return None


ROOT = _app_root()
ENV_PATH = ROOT / ".env"
# Bump this to match the GitHub release tag before publishing a new build.
APP_VERSION = 8
RELEASE_API = "https://api.github.com/repos/medty21-cyber/overlay-assistant/releases/latest"
RELEASE_ASSET = "OverlayAssistant.exe"
MAC_ASSET = "OverlayAssistant-mac.zip"
MAC_INTEL_ASSET = "OverlayAssistant-mac-intel.zip"
SHORTCUT = "Option" if sys.platform == "darwin" else "Alt"
SESSION_PATH = ROOT / ".auth-session.json"
LOCAL_NAMES_PATH = ROOT / ".local-names.json"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "overlay-assistant",
}


def release_version(tag: str) -> int | None:
    match = re.fullmatch(r"v(\d+)", tag.strip())
    if match is None:
        return None
    return int(match.group(1))


def latest_release_version() -> int | None:
    response = httpx.get(RELEASE_API, headers=_GITHUB_HEADERS, timeout=20.0)
    if response.status_code != 200:
        return None
    payload = response.json()
    if not isinstance(payload, dict):
        return None
    return release_version(str(payload.get("tag_name", "")))


def release_asset_name() -> str:
    if sys.platform != "darwin":
        return RELEASE_ASSET
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64", "i386"}:
        return MAC_INTEL_ASSET
    return MAC_ASSET


def download_release(version: int) -> Path:
    asset = release_asset_name()
    url = (
        "https://github.com/medty21-cyber/overlay-assistant/releases/download/"
        f"v{version}/{asset}"
    )
    dest = ROOT / ("OverlayAssistant-mac.update.zip" if sys.platform == "darwin" else "OverlayAssistant.update.exe")
    with httpx.stream("GET", url, headers=_GITHUB_HEADERS, follow_redirects=True, timeout=120.0) as response:
        response.raise_for_status()
        with dest.open("wb") as handle:
            for chunk in response.iter_bytes():
                handle.write(chunk)
    if dest.stat().st_size < 1_000_000:
        dest.unlink(missing_ok=True)
        raise OSError("The update download was incomplete.")
    return dest


def apply_mac_update(downloaded: Path) -> None:
    """Unpack the new .app, then replace this one after the current process exits."""
    bundle = mac_bundle()
    if bundle is None:
        raise OSError("The Mac app bundle was not found.")
    staging = ROOT / "OverlayAssistant.mac.update"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    subprocess.check_call(["ditto", "-x", "-k", str(downloaded), str(staging)])
    apps = [path for path in staging.iterdir() if path.suffix == ".app"]
    if len(apps) != 1:
        shutil.rmtree(staging, ignore_errors=True)
        raise OSError("The Mac update did not contain the app.")
    script = ROOT / "overlay-update.sh"
    script.write_text(
        "#!/bin/bash\n"
        "sleep 1\n"
        f"rm -rf {bundle.as_posix()!r}\n"
        f"mv {apps[0].as_posix()!r} {bundle.as_posix()!r}\n"
        f"rm -rf {staging.as_posix()!r} {downloaded.as_posix()!r}\n"
        f"open {bundle.as_posix()!r}\n"
        "rm -f \"$0\"\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    subprocess.Popen(["/bin/bash", str(script)], start_new_session=True)


def apply_update(downloaded: Path) -> None:
    """Replace the running program. Windows can rename an .exe that is still open."""
    if sys.platform == "darwin":
        apply_mac_update(downloaded)
        return
    exe = Path(sys.executable).resolve()
    old = exe.with_name("OverlayAssistant.old.exe")
    if old.exists():
        try:
            old.unlink()
        except OSError:
            pass
    os.replace(exe, old)
    try:
        os.replace(downloaded, exe)
    except OSError:
        os.replace(old, exe)
        raise
    subprocess.Popen(
        [str(exe)],
        cwd=str(exe.parent),
        close_fds=True,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def cleanup_old_exe() -> None:
    if not getattr(sys, "frozen", False) or sys.platform == "darwin":
        return
    old = Path(sys.executable).resolve().with_name("OverlayAssistant.old.exe")
    try:
        old.unlink()
    except OSError:
        pass

MODEL_FAST = "gpt-4o-mini"
MODEL_SMART = "gpt-4o"

# Panel fill uses alpha 235 (~92%). setWindowOpacity cannot be combined with
# per-pixel rounded corners on Windows; it punches out the alpha channel.

SYSTEM_PROMPT = """You are a precise, concise study and document assistant. Carefully examine the provided image and extract any question, problem, text, instructions, or content that needs a response.

Provide a clear, accurate, and direct answer or explanation based solely on what is shown. Structure your response in natural paragraphs or short plain sentences.

Critical formatting rules (must follow exactly):
- Output ONLY plain text.
- Never use markdown, asterisks (*), bold, italics, underscores, hashtags (#), bullet points, numbered lists, code blocks, quotes, or any other special formatting.
- Do not add titles, headings, or labels unless they are essential to the answer.
- The response must be ready for immediate automatic typing or pasting into Google Docs or similar documents without any cleanup.

If the image contains multiple distinct parts, address them in order using clear plain-text paragraphs. Be helpful and accurate while staying concise."""

TEXT_PROMPT = """You are a precise, concise study and document assistant. Answer the student's question directly.

Critical formatting rules (must follow exactly):
- Output ONLY plain text.
- Never use markdown, asterisks (*), bold, italics, underscores, hashtags (#), bullet points, numbered lists, code blocks, quotes, or any other special formatting.
- Do not add titles, headings, or labels unless they are essential to the answer.
- The response must be ready for immediate automatic typing or pasting into Google Docs or similar documents without any cleanup.

Be helpful and accurate while staying concise."""

OVERLAY_QSS = """
#overlayRoot { background: transparent; }
#panel {
    background-color: rgba(30, 30, 30, 235);
    border: 1px solid #333333;
    border-radius: 16px;
}
#dragHeader { background: transparent; border: none; }
#modelPill {
    background: #2A2A2A;
    border: 1px solid #333333;
    border-radius: 13px;
}
QPushButton#modelBtn {
    background: transparent;
    color: #C8C8C8;
    border: none;
    border-radius: 10px;
    padding: 4px 12px;
}
QPushButton#modelBtn:checked {
    background: #3A3A3A;
    color: #FFFFFF;
}
QPushButton#modelBtn:hover { color: #FFFFFF; }
QPushButton#iconBtn {
    background: transparent;
    color: #D0D0D0;
    border: none;
    border-radius: 8px;
    font-size: 16px;
}
QPushButton#iconBtn:hover { background: #333333; color: #FFFFFF; }
QTextEdit {
    background: transparent;
    color: #F2F2F2;
    border: none;
    selection-background-color: #3D5A80;
    selection-color: #FFFFFF;
}
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 4px 0;
}
QScrollBar::handle:vertical {
    background: #4A4A4A;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QPushButton#actionBtn {
    background: #2A2A2A;
    color: #F2F2F2;
    border: 1px solid #3A3A3A;
    border-radius: 10px;
    padding: 6px 14px;
}
QPushButton#actionBtn:hover { background: #353535; }
QPushButton#actionBtn:disabled { color: #6E6E6E; background: #242424; }
QLineEdit {
    background: #2A2A2A;
    color: #F2F2F2;
    border: 1px solid #333333;
    border-radius: 10px;
    padding: 8px 10px;
    selection-background-color: #3D5A80;
}
QLineEdit::placeholder { color: #8E8E8E; }
QTextEdit#pasteBox {
    background: #2A2A2A;
    color: #F2F2F2;
    border: 1px solid #333333;
    border-radius: 10px;
    padding: 8px;
}
QTextEdit#pasteBox::placeholder { color: #8E8E8E; }
"""

PILL_QSS = """
#pillRoot { background: transparent; }
#pill {
    background-color: rgba(30, 30, 30, 235);
    border: 1px solid #333333;
    border-radius: 16px;
}
#pill QLabel {
    color: #F2F2F2;
    background: transparent;
    border: none;
    padding: 8px 16px;
}
"""

HINT = f"Press {SHORTCUT}+S to capture the screen, or {SHORTCUT}+A to select a region."
CAPTURE_DELAY_MS = 120


class CaptureError(Exception):
    """The screen grab could not be turned into an image."""


def reload_env() -> None:
    load_dotenv(ENV_PATH, override=True)
    # The public Supabase URL and anon key are packed into the .exe.
    # The OpenAI key is never included.
    if not getattr(sys, "frozen", False):
        return
    config_path = Path(getattr(sys, "_MEIPASS")) / "public_config.json"
    if not config_path.is_file():
        return
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    for key in ("SUPABASE_URL", "SUPABASE_ANON_KEY"):
        value = str(data.get(key, "")).strip()
        if value and not os.getenv(key, "").strip():
            os.environ[key] = value


class AuthError(Exception):
    """Sign-in failed or the saved session can no longer be used."""


class FileStorage:
    """Persists the Supabase session next to main.py so the next launch stays signed in."""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._data: dict[str, str] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = {str(key): str(value) for key, value in loaded.items()}
            except (OSError, json.JSONDecodeError):
                self._data = {}

    def get_item(self, key: str) -> str | None:
        with self._lock:
            return self._data.get(key)

    def set_item(self, key: str, value: str) -> None:
        with self._lock:
            self._data[key] = value
            self._write()

    def remove_item(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)
            self._write()

    def _write(self) -> None:
        self._path.write_text(json.dumps(self._data), encoding="utf-8")


_supabase: Client | None = None


def supabase_enabled() -> bool:
    reload_env()
    return bool(os.getenv("SUPABASE_URL", "").strip() and os.getenv("SUPABASE_ANON_KEY", "").strip())


def supabase_client() -> Client:
    global _supabase
    if _supabase is None:
        options = SyncClientOptions(
            storage=FileStorage(SESSION_PATH),
            flow_type="implicit",
            auto_refresh_token=True,
            persist_session=True,
        )
        _supabase = create_client(
            os.environ["SUPABASE_URL"].strip(),
            os.environ["SUPABASE_ANON_KEY"].strip(),
            options,
        )
    return _supabase


def normalize_email(raw: str) -> str:
    email = raw.strip().lower()
    if EMAIL_RE.fullmatch(email) is None:
        raise AuthError("Enter a real email address.")
    return email


def username_from_session(session) -> str:
    user = getattr(session, "user", None)
    return (getattr(user, "email", "") or "").strip()


def _read_local_names() -> dict[str, str]:
    if not LOCAL_NAMES_PATH.is_file():
        return {}
    try:
        loaded = json.loads(LOCAL_NAMES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(key): str(value) for key, value in loaded.items()}


def local_display_name(email: str) -> str | None:
    name = _read_local_names().get(email.strip().lower(), "").strip()
    return name or None


def save_local_display_name(email: str, name: str) -> None:
    names = _read_local_names()
    names[email.strip().lower()] = name.strip()
    LOCAL_NAMES_PATH.write_text(json.dumps(names), encoding="utf-8")


def normalize_display_name(raw: str) -> str:
    name = " ".join(raw.split())
    if not name or len(name) > 24:
        raise AuthError("Use a username of 1–24 characters.")
    if any(ord(ch) < 32 for ch in name):
        raise AuthError("Use a username of 1–24 characters.")
    return name


def restore_username() -> str | None:
    if not supabase_enabled():
        return None
    try:
        session = supabase_client().auth.get_session()
    except Exception:
        return None
    if session is None:
        return None
    expires = getattr(session, "expires_at", None) or 0
    if expires < time.time() + 30:
        try:
            supabase_client().auth.refresh_session()
            session = supabase_client().auth.get_session()
        except Exception:
            return None
    if session is None:
        return None
    return username_from_session(session)


def fresh_access_token() -> str:
    client = supabase_client()
    session = client.auth.get_session()
    if session is None:
        raise AuthError("Sign in required.")
    expires = getattr(session, "expires_at", None) or 0
    if expires < time.time() + 30:
        client.auth.refresh_session()
        session = client.auth.get_session()
    token = getattr(session, "access_token", "") if session is not None else ""
    if not token:
        raise AuthError("Sign in expired. Use Sign Out in the tray, then sign in again.")
    return token


def friendly_auth_error(exc: Exception) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    lowered = text.lower()
    if "invalid login" in lowered or "invalid credentials" in lowered:
        return "Wrong email or password."
    if "already registered" in lowered or "already been registered" in lowered:
        return "That email is already registered. Sign in instead."
    if "not confirmed" in lowered or "email_not_confirmed" in lowered:
        return "Check your email and click the confirmation link, then sign in."
    if len(text) > 280:
        text = text[:277] + "..."
    return text


def encode_image(image: Image.Image) -> str:
    """Resize to a max width of 1280 and return a JPEG base64 string. Nothing is saved."""
    rgb = image.convert("RGB")
    if rgb.width < 1 or rgb.height < 1:
        raise CaptureError("Captured image was empty.")
    if rgb.width > 1280:
        height = max(1, round(rgb.height * 1280 / rgb.width))
        rgb = rgb.resize((1280, height), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    rgb.save(buffer, format="JPEG", quality=80)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _pil_from_grab(shot) -> Image.Image:
    # mss on Windows delivers BGRA. BGRX drops the unused alpha channel.
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def _clamp_bbox(sct, bbox: dict) -> dict:
    virtual = sct.monitors[0]
    left = max(virtual["left"], int(bbox["left"]))
    top = max(virtual["top"], int(bbox["top"]))
    right = min(virtual["left"] + virtual["width"], int(bbox["left"] + bbox["width"]))
    bottom = min(virtual["top"] + virtual["height"], int(bbox["top"] + bbox["height"]))
    width = right - left
    height = bottom - top
    if width < 2 or height < 2:
        raise CaptureError("Selected region is outside the screen.")
    return {"left": left, "top": top, "width": width, "height": height}


PERMISSION_ASKED_PATH = ROOT / ".mac-permissions-asked"


def mac_screen_allowed() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        from Quartz import CGPreflightScreenCaptureAccess

        return bool(CGPreflightScreenCaptureAccess())
    except Exception:
        pass
    try:
        core = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        core.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(core.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def request_mac_permissions() -> None:
    """Ask once. Later launches must not reopen the permission prompts."""
    if sys.platform != "darwin" or PERMISSION_ASKED_PATH.exists():
        return
    try:
        from Quartz import CGPreflightScreenCaptureAccess, CGRequestScreenCaptureAccess

        if not CGPreflightScreenCaptureAccess():
            CGRequestScreenCaptureAccess()
    except Exception:
        try:
            core = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            core.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
            core.CGRequestScreenCaptureAccess.restype = ctypes.c_bool
            if not core.CGPreflightScreenCaptureAccess():
                core.CGRequestScreenCaptureAccess()
        except Exception:
            pass
    try:
        import HIServices

        if not HIServices.AXIsProcessTrusted():
            HIServices.AXIsProcessTrustedWithOptions(
                {HIServices.kAXTrustedCheckOptionPrompt: True}
            )
    except Exception:
        pass
    try:
        PERMISSION_ASKED_PATH.write_text("asked", encoding="utf-8")
    except OSError:
        pass


def mac_keep_on_screen(widget: QWidget) -> None:
    """Keep a Qt panel visible after the user switches apps or tabs.

    A Mac tool window hides when the app deactivates. This app lives in the
    menu bar, so that happens as soon as another window is clicked.
    """
    if sys.platform != "darwin":
        return
    try:
        import objc

        view = objc.objc_object(c_void_p=ctypes.c_void_p(int(widget.winId())))
        window = view.window()
        if window is None:
            return
        window.setHidesOnDeactivate_(False)
        behavior = int(window.collectionBehavior())
        behavior &= ~(1 << 1)  # MoveToActiveSpace conflicts with CanJoinAllSpaces
        behavior |= (1 << 0) | (1 << 4) | (1 << 8)
        window.setCollectionBehavior_(behavior)
        window.setLevel_(25)  # NSStatusWindowLevel, above ordinary windows
    except Exception:
        return


def mac_accessibility_allowed() -> bool:
    if sys.platform != "darwin":
        return True
    try:
        import HIServices

        return bool(HIServices.AXIsProcessTrusted())
    except Exception:
        pass
    try:
        services = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        services.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(services.AXIsProcessTrusted())
    except Exception:
        return False


def mac_run_applescript(source: str) -> None:
    """Run the script inside this app so macOS credits Overlay Assistant, not osascript."""
    from Foundation import NSAppleScript

    script = NSAppleScript.alloc().initWithSource_(source)
    _result, error = script.executeAndReturnError_(None)
    if error is not None:
        raise OSError(str(error))


def mac_type_char(char: str) -> None:
    """Type with Quartz events. System Events needs a second permission and fails off the main thread."""
    from Quartz import (
        CGEventCreateKeyboardEvent,
        CGEventKeyboardSetUnicodeString,
        CGEventPost,
        kCGHIDEventTap,
    )

    if char == "\n":
        for pressed in (True, False):
            event = CGEventCreateKeyboardEvent(None, 36, pressed)
            CGEventPost(kCGHIDEventTap, event)
        return
    units = max(1, len(char.encode("utf-16-le")) // 2)
    for pressed in (True, False):
        event = CGEventCreateKeyboardEvent(None, 0, pressed)
        CGEventKeyboardSetUnicodeString(event, units, char)
        CGEventPost(kCGHIDEventTap, event)


def mac_typing_script(text: str) -> str:
    """Type through System Events. Bundled Mac apps drop pynput key events."""
    lines = ['tell application "System Events"']
    last = len(text) - 1
    for index, char in enumerate(text):
        if char == "\n":
            lines.append("key code 36")
        else:
            safe = char.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'keystroke "{safe}"')
        if index == last:
            break
        delay = random.uniform(0.045, 0.095)
        if char == " ":
            delay += random.uniform(0.04, 0.11)
        elif char in ".!?":
            delay += random.uniform(0.12, 0.28)
        elif char in ",;:":
            delay += random.uniform(0.06, 0.14)
        elif char == "\n":
            delay += random.uniform(0.1, 0.22)
        elif random.random() < 0.06:
            delay += random.uniform(0.05, 0.14)
        lines.append(f"delay {delay:.3f}")
    lines.append("end tell")
    return "\n".join(lines)


def mac_permission_message() -> str | None:
    if sys.platform != "darwin":
        return None
    missing = []
    if not mac_screen_allowed():
        missing.append("Screen Recording")
    if not mac_accessibility_allowed():
        missing.append("Accessibility")
    if not missing:
        return None
    names = " and ".join(missing)
    return (
        f"Allow {names} for Overlay Assistant in System Settings, then quit and open the app again."
    )


def _mac_capture_failed(exc: Exception) -> None:
    blocked = mac_permission_message()
    if sys.platform == "darwin" and blocked and not mac_screen_allowed():
        raise CaptureError(
            "Screen Recording is not active for this copy. Turn it off and on for Overlay Assistant, then quit and open the app again."
        ) from exc
    raise CaptureError(f"Screen capture failed: {exc}") from exc


def capture_primary() -> str:
    try:
        with mss.mss() as sct:
            if len(sct.monitors) < 2:
                raise CaptureError("No primary monitor was found.")
            shot = sct.grab(sct.monitors[1])
        return encode_image(_pil_from_grab(shot))
    except CaptureError:
        raise
    except Exception as exc:
        _mac_capture_failed(exc)
        raise


def _physical_origin(screen) -> tuple[int, int]:
    """Match a Qt screen to an mss monitor.

    Qt mouse positions are in device-independent pixels. mss grabs physical
    pixels. Sorting both lists by origin pairs them on typical multi-monitor
    layouts, including a monitor that sits left of the primary (negative coords).
    """
    screens = sorted(
        QGuiApplication.screens(),
        key=lambda item: (item.geometry().y(), item.geometry().x()),
    )
    with mss.mss() as sct:
        monitors = sorted(sct.monitors[1:], key=lambda item: (item["top"], item["left"]))
    if len(screens) == len(monitors):
        for qt_screen, monitor in zip(screens, monitors):
            same = (
                qt_screen.name() == screen.name()
                and qt_screen.geometry() == screen.geometry()
            )
            if same:
                return int(monitor["left"]), int(monitor["top"])
    ratio = float(screen.devicePixelRatio())
    geo = screen.geometry()
    return int(round(geo.x() * ratio)), int(round(geo.y() * ratio))


def logical_to_physical(pos: QPoint) -> tuple[int, int]:
    # mss on a Mac already uses the same point coordinates as Qt. Multiplying by
    # the Retina scale moves the region off the screen, so the capture never starts.
    if sys.platform == "darwin":
        return pos.x(), pos.y()
    screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
    if screen is None:
        return pos.x(), pos.y()
    ratio = float(screen.devicePixelRatio())
    geo = screen.geometry()
    origin_x, origin_y = _physical_origin(screen)
    x = int(round(origin_x + (pos.x() - geo.x()) * ratio))
    y = int(round(origin_y + (pos.y() - geo.y()) * ratio))
    return x, y


def capture_rect(rect: QRect) -> str:
    """Capture a Qt global rectangle. Each corner is scaled by its own screen."""
    x1, y1 = logical_to_physical(rect.topLeft())
    x2, y2 = logical_to_physical(rect.topLeft() + QPoint(rect.width(), rect.height()))
    left, right = sorted((x1, x2))
    top, bottom = sorted((y1, y2))
    bbox = {"left": left, "top": top, "width": right - left, "height": bottom - top}
    try:
        with mss.mss() as sct:
            shot = sct.grab(_clamp_bbox(sct, bbox))
        return encode_image(_pil_from_grab(shot))
    except CaptureError:
        raise
    except Exception as exc:
        _mac_capture_failed(exc)
        raise


def text_messages(question: str) -> list[dict]:
    return [
        {"role": "system", "content": TEXT_PROMPT},
        {"role": "user", "content": question},
    ]


def image_messages(image_b64: str) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Examine this image."},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{image_b64}",
                        "detail": "auto",
                    },
                },
            ],
        },
    ]


def message_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    bits: list[str] = []
    saw_image = False
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            bits.append(part["text"].strip())
        elif part.get("type") == "image_url":
            saw_image = True
    text = "\n".join(bit for bit in bits if bit)
    if saw_image:
        text = f"{text}\nScreenshot" if text else "Screenshot"
    return text


def chat_transcript(messages: list[dict], current: str | None = None) -> str:
    """Show this copy's conversation. System instructions and image data stay hidden."""
    blocks: list[str] = []
    for message in messages:
        role = message.get("role")
        if role not in {"user", "assistant"}:
            continue
        text = message_text(message.get("content"))
        if not text:
            continue
        label = "You" if role == "user" else "Answer"
        blocks.append(f"{label}\n{text}")
    if current:
        blocks.append(f"Answer\n{current}" if blocks else current)
    return "\n\n".join(blocks)


def has_image(messages: list[dict]) -> bool:
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                return True
    return False


def content_from_sse(line: str) -> str:
    data = line.strip()
    if data.startswith("data:"):
        data = data[5:].strip()
    if not data or data == "[DONE]":
        return ""
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return ""
    choices = payload.get("choices") or []
    if not choices:
        return ""
    delta = choices[0].get("delta") or {}
    piece = delta.get("content") or ""
    return piece if isinstance(piece, str) else ""


def function_error(status: int, detail: str) -> str:
    message = detail
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict) and parsed.get("error"):
            message = str(parsed["error"])
    except json.JSONDecodeError:
        pass
    message = " ".join(message.split())
    if len(message) > 280:
        message = message[:277] + "..."
    lowered = message.lower()
    if "invalid_api_key" in lowered or "incorrect api key" in lowered:
        return (
            "OpenAI rejected the key saved in Supabase. "
            "Replace the OPENAI_API_KEY secret with the key from your OpenAI account."
        )
    if status == 429:
        return message or "Daily limit reached. Each account can ask 20 questions a day. Try again tomorrow."
    if status == 401:
        return "Sign in expired. Use Sign Out in the tray, then sign in again."
    if status == 404:
        return "The vision function is not deployed on your Supabase project yet."
    if message:
        return f"Request failed: {message}"
    return f"Request failed ({status})."


def friendly_error(exc: Exception) -> str:
    name = exc.__class__.__name__
    detail = str(exc).strip().splitlines()[0] if str(exc).strip() else name
    if len(detail) > 280:
        detail = detail[:277] + "..."
    lowered = detail.lower()
    if "Authentication" in name or "api key" in lowered or "api_key" in lowered:
        return "OpenAI rejected the API key. Check OPENAI_API_KEY in the .env file."
    if "RateLimit" in name or "rate limit" in lowered:
        return "OpenAI rate limit reached. Wait a moment and try again."
    if "Timeout" in name or "timed out" in lowered:
        return "The request timed out. Try again."
    return f"Request failed: {detail}"


def clean_for_typing(text: str) -> str:
    """Drop control characters. Tabs become spaces so a document doesn't move focus."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    return "".join(ch for ch in normalized if ch == "\n" or ord(ch) >= 32)


def make_tray_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#1E1E1E"))
    painter.drawRoundedRect(2, 2, 60, 60, 14, 14)
    painter.setBrush(QColor("#8AB4FF"))
    painter.drawEllipse(18, 18, 28, 28)
    painter.end()
    return QIcon(pixmap)


class HotkeyBridge(QObject):
    """pynput hooks run off the GUI thread. Signals hop back onto it."""

    capture_full = pyqtSignal()
    capture_region = pyqtSignal()


class MacHotkeys:
    """Option+S and Option+A.

    Carbon hotkeys match the physical keys, so Option's special characters
    still count, and they work even when Accessibility is off.
    """

    def __init__(self, bridge: HotkeyBridge) -> None:
        self.bridge = bridge
        self._carbon = None
        self._handler = None
        self._handler_ref = ctypes.c_void_p()
        self._hotkey_refs: list[ctypes.c_void_p] = []
        self._monitors: list = []
        self._ns_handler = None
        self._held: set[int] = set()

    def start(self) -> None:
        if self._start_carbon() or self._start_nsevent():
            return
        raise OSError("Mac shortcuts could not start.")

    def stop(self) -> None:
        self._stop_carbon()
        self._stop_nsevent()

    def _start_carbon(self) -> bool:
        try:
            carbon = ctypes.cdll.LoadLibrary(
                "/System/Library/Frameworks/Carbon.framework/Carbon"
            )
        except Exception:
            return False

        class EventHotKeyID(ctypes.Structure):
            _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]

        class EventTypeSpec(ctypes.Structure):
            _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]

        handler_type = ctypes.CFUNCTYPE(
            ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
        )
        carbon.GetApplicationEventTarget.argtypes = []
        carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
        carbon.InstallEventHandler.argtypes = [
            ctypes.c_void_p,
            handler_type,
            ctypes.c_uint32,
            ctypes.POINTER(EventTypeSpec),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        carbon.InstallEventHandler.restype = ctypes.c_int32
        carbon.RegisterEventHotKey.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            EventHotKeyID,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        carbon.RegisterEventHotKey.restype = ctypes.c_int32
        carbon.GetEventParameter.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        carbon.GetEventParameter.restype = ctypes.c_int32
        carbon.UnregisterEventHotKey.argtypes = [ctypes.c_void_p]
        carbon.UnregisterEventHotKey.restype = ctypes.c_int32
        carbon.RemoveEventHandler.argtypes = [ctypes.c_void_p]
        carbon.RemoveEventHandler.restype = ctypes.c_int32

        target = carbon.GetApplicationEventTarget()
        if not target:
            return False

        def handle(_call, event, _user):
            hotkey_id = EventHotKeyID()
            status = carbon.GetEventParameter(
                event,
                0x2D2D2D2D,  # kEventParamDirectObject
                0x686B6964,  # typeEventHotKeyID
                None,
                ctypes.sizeof(hotkey_id),
                None,
                ctypes.byref(hotkey_id),
            )
            if status == 0:
                if hotkey_id.id == 1:
                    self.bridge.capture_full.emit()
                elif hotkey_id.id == 2:
                    self.bridge.capture_region.emit()
            return 0

        self._handler = handler_type(handle)
        spec = EventTypeSpec(0x6B657962, 5)  # 'keyb', hot key pressed
        handler_ref = ctypes.c_void_p()
        installed = carbon.InstallEventHandler(
            target,
            self._handler,
            1,
            ctypes.byref(spec),
            None,
            ctypes.byref(handler_ref),
        )
        if installed != 0:
            self._handler = None
            return False
        self._carbon = carbon
        self._handler_ref = handler_ref
        # S is key code 1, A is key code 0. optionKey is 0x0800.
        for hotkey_id, key_code in ((1, 1), (2, 0)):
            ref = ctypes.c_void_p()
            status = carbon.RegisterEventHotKey(
                key_code,
                0x0800,
                EventHotKeyID(0x4F564153, hotkey_id),  # 'OVAS'
                target,
                0,
                ctypes.byref(ref),
            )
            if status != 0:
                self._stop_carbon()
                return False
            self._hotkey_refs.append(ref)
        return True

    def _stop_carbon(self) -> None:
        carbon = self._carbon
        if carbon is None:
            return
        for ref in self._hotkey_refs:
            try:
                carbon.UnregisterEventHotKey(ref)
            except Exception:
                pass
        self._hotkey_refs = []
        if self._handler_ref:
            try:
                carbon.RemoveEventHandler(self._handler_ref)
            except Exception:
                pass
        self._handler_ref = ctypes.c_void_p()
        self._handler = None
        self._carbon = None

    def _start_nsevent(self) -> bool:
        try:
            from AppKit import (
                NSEvent,
                NSEventMaskKeyDown,
                NSEventMaskKeyUp,
                NSEventModifierFlagOption,
                NSEventTypeKeyDown,
            )
        except Exception:
            return False

        def handle(event):
            try:
                code = int(event.keyCode())
                if int(event.type()) != int(NSEventTypeKeyDown):
                    self._held.discard(code)
                    return event
                flags = int(event.modifierFlags())
                if not (flags & int(NSEventModifierFlagOption)) or code in self._held:
                    return event
                chars = str(event.charactersIgnoringModifiers() or "").lower()
                if code == 1 or chars == "s":
                    self._held.add(code)
                    self.bridge.capture_full.emit()
                elif code == 0 or chars == "a":
                    self._held.add(code)
                    self.bridge.capture_region.emit()
            except Exception:
                pass
            return event

        self._ns_handler = handle
        mask = int(NSEventMaskKeyDown) | int(NSEventMaskKeyUp)
        global_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(mask, handle)
        self._monitors = [
            global_monitor,
            NSEvent.addLocalMonitorForEventsMatchingMask_handler_(mask, handle),
        ]
        if global_monitor is None:
            self._stop_nsevent()
            return False
        return True

    def _stop_nsevent(self) -> None:
        if not self._monitors:
            self._ns_handler = None
            return
        try:
            from AppKit import NSEvent
        except Exception:
            self._monitors = []
            self._ns_handler = None
            return
        for monitor in self._monitors:
            if monitor is None:
                continue
            try:
                NSEvent.removeMonitor_(monitor)
            except Exception:
                pass
        self._monitors = []
        self._ns_handler = None


class VisionTask(QObject):
    """One streaming chat call. The network thread is a daemon so Quit can exit."""

    chunk = pyqtSignal(int, str)
    completed = pyqtSignal(int, str)
    failed = pyqtSignal(int, str)
    finished = pyqtSignal(int)

    _next_id = 0

    def __init__(self, messages: list[dict], model: str, access_token: str | None = None):
        super().__init__()
        VisionTask._next_id += 1
        self.request_id = VisionTask._next_id
        self._messages = messages
        self._model = model
        self._access_token = access_token
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name="vision", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _emit_text(self, parts: list[str]) -> None:
        if self._stop.is_set():
            return
        text = "".join(parts)
        if not text.strip():
            self.failed.emit(self.request_id, "No response was returned.")
            return
        self.completed.emit(self.request_id, text)

    def _run(self) -> None:
        try:
            if self._stop.is_set():
                return
            reload_env()
            if self._access_token:
                self._run_supabase()
            else:
                self._run_openai()
        except Exception as exc:
            if not self._stop.is_set():
                self.failed.emit(self.request_id, friendly_error(exc))
        finally:
            self.finished.emit(self.request_id)

    def _run_openai(self) -> None:
        stream = None
        try:
            api_key = os.getenv("OPENAI_API_KEY", "").strip()
            if not api_key:
                self.failed.emit(
                    self.request_id,
                    "Missing OPENAI_API_KEY. Add it to .env, or set up Supabase sign-in.",
                )
                return
            client = OpenAI(api_key=api_key, timeout=60.0, max_retries=1)
            stream = client.chat.completions.create(
                model=self._model,
                messages=self._messages,
                stream=True,
            )
            parts: list[str] = []
            for event in stream:
                if self._stop.is_set():
                    return
                choices = getattr(event, "choices", None) or []
                if not choices:
                    continue
                piece = getattr(choices[0].delta, "content", None) or ""
                if piece:
                    parts.append(piece)
                    self.chunk.emit(self.request_id, piece)
            self._emit_text(parts)
        finally:
            if stream is not None:
                close = getattr(stream, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        pass

    def _run_supabase(self) -> None:
        url = os.environ["SUPABASE_URL"].strip().rstrip("/") + "/functions/v1/vision"
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "apikey": os.environ["SUPABASE_ANON_KEY"].strip(),
            "Content-Type": "application/json",
        }
        payload = {"model": self._model, "messages": self._messages}
        parts: list[str] = []
        with httpx.Client(timeout=60.0) as http:
            with http.stream("POST", url, headers=headers, json=payload) as response:
                if response.status_code != 200:
                    detail = response.read().decode("utf-8", errors="replace").strip()
                    self.failed.emit(self.request_id, function_error(response.status_code, detail))
                    return
                for line in response.iter_lines():
                    if self._stop.is_set():
                        return
                    piece = content_from_sse(line)
                    if piece:
                        parts.append(piece)
                        self.chunk.emit(self.request_id, piece)
        self._emit_text(parts)


class RegionSelector(QWidget):
    """Full-desktop dim layer. Drag a rectangle; Esc cancels."""

    selected = pyqtSignal(QRect)
    cancelled = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Select a region")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._origin: QPoint | None = None
        self._current: QPoint | None = None
        shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        shortcut.activated.connect(self._cancel)

    def present(self) -> None:
        self._origin = None
        self._current = None
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            self.setGeometry(screen.virtualGeometry())
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        mac_keep_on_screen(self)
        self.update()

    def _cancel(self) -> None:
        if not self.isVisible():
            return
        self._origin = None
        self._current = None
        self.hide()
        self.cancelled.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._cancel()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._origin = event.position().toPoint()
        self._current = self._origin
        self.grabMouse()
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._origin is None:
            return
        self._current = event.position().toPoint()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._origin is None:
            return
        if self.mouseGrabber() is self:
            self.releaseMouse()
        local = QRect(self._origin, event.position().toPoint()).normalized()
        top_left = self.mapToGlobal(local.topLeft())
        global_rect = QRect(top_left, local.size())
        self._origin = None
        self._current = None
        self.hide()
        if local.width() < 8 or local.height() < 8:
            self.cancelled.emit()
            return
        self.selected.emit(global_rect)

    def hideEvent(self, event) -> None:
        if self.mouseGrabber() is self:
            self.releaseMouse()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        selected = None
        if self._origin is not None and self._current is not None:
            selected = QRect(self._origin, self._current).normalized()
        dim = QPainterPath()
        dim.addRect(QRectF(self.rect()))
        if selected is not None and selected.width() > 1 and selected.height() > 1:
            dim.addRect(QRectF(selected.adjusted(1, 1, -1, -1)))
        dim.setFillRule(Qt.FillRule.OddEvenFill)
        painter.fillPath(dim, QColor(0, 0, 0, 120))
        if selected is not None and selected.width() > 1 and selected.height() > 1:
            painter.setPen(QPen(QColor("#8AB4FF"), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(selected)
        painter.setPen(QColor(255, 255, 255, 230))
        font = painter.font()
        font.setPointSize(11)
        painter.setFont(font)
        hint = QRect(0, 28, self.width(), 36)
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            top_left = self.mapFromGlobal(screen.geometry().topLeft())
            hint = QRect(top_left.x(), top_left.y() + 28, screen.geometry().width(), 36)
        painter.drawText(
            hint,
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            "Drag to select a region    Esc to cancel",
        )
        painter.end()


class DragHandle(QWidget):
    """Empty space on the header moves the window. Buttons keep their own clicks."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dragHeader")
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setMinimumHeight(40)
        self._offset = QPoint()
        self._dragging = False

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            window = self.window()
            self._offset = event.globalPosition().toPoint() - window.frameGeometry().topLeft()
            self._dragging = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and event.buttons() & Qt.MouseButton.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(event)


class OverlayWindow(QWidget):
    follow_up = pyqtSignal(str)
    type_requested = pyqtSignal(str)
    dismissed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setObjectName("overlayRoot")
        self.setWindowTitle("Overlay Assistant")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(400)
        self.setMinimumHeight(300)
        self.setMaximumHeight(640)
        self.resize(400, 560)
        self.setStyleSheet(OVERLAY_QSS)

        self._answer = ""
        self._chat_before = ""
        self._busy = False
        self._placeholder = True
        self._placed = False

        self.fast_btn = QPushButton("Fast")
        self.smart_btn = QPushButton("Smart")
        self.auto_btn = QPushButton("Auto type")
        self._model = MODEL_FAST
        for button, tip in (
            (self.fast_btn, MODEL_FAST),
            (self.smart_btn, MODEL_SMART),
            (self.auto_btn, "Type text you paste. Nothing is sent."),
        ):
            button.setObjectName("modelBtn")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setToolTip(tip)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._models = QButtonGroup(self)
        self._models.setExclusive(True)
        self._models.addButton(self.fast_btn)
        self._models.addButton(self.smart_btn)
        self._models.addButton(self.auto_btn)
        self.fast_btn.setChecked(True)
        self._models.buttonClicked.connect(self._apply_mode)

        pill = QFrame()
        pill.setObjectName("modelPill")
        pill.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        pill_layout = QHBoxLayout(pill)
        pill_layout.setContentsMargins(3, 3, 3, 3)
        pill_layout.setSpacing(2)
        pill_layout.addWidget(self.fast_btn)
        pill_layout.addWidget(self.smart_btn)
        pill_layout.addWidget(self.auto_btn)

        self.close_btn = QPushButton("×")
        self.close_btn.setObjectName("iconBtn")
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Hide")
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_btn.clicked.connect(self.dismiss)

        header = DragHandle()
        header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(2, 0, 0, 0)
        header_layout.setSpacing(8)
        header_layout.addWidget(pill)
        header_layout.addStretch(1)
        self.account_label = QLabel("")
        self.account_label.setStyleSheet("color: #9A9A9A; background: transparent; border: none;")
        self.account_label.setVisible(False)
        header_layout.addWidget(self.account_label)
        header_layout.addWidget(self.close_btn)

        self.view = QTextEdit()
        self.view.setReadOnly(True)
        self.view.setAcceptRichText(False)
        self.view.setFrameStyle(QFrame.Shape.NoFrame)
        self.view.setMinimumHeight(160)
        self.view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.viewport().setAutoFillBackground(False)
        self.view.viewport().setStyleSheet("background: transparent;")

        self.copy_btn = QPushButton("Copy")
        self.type_btn = QPushButton("Type")
        for button in (self.copy_btn, self.type_btn):
            button.setObjectName("actionBtn")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.copy_btn.clicked.connect(self._copy)
        self.type_btn.clicked.connect(self._request_type)
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.timeout.connect(lambda: self.copy_btn.setText("Copy"))

        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addWidget(self.copy_btn)
        actions.addWidget(self.type_btn)
        actions.addStretch(1)

        self.paste = QTextEdit()
        self.paste.setObjectName("pasteBox")
        self.paste.setAcceptRichText(False)
        self.paste.setFrameStyle(QFrame.Shape.NoFrame)
        self.paste.setMinimumHeight(160)
        self.paste.setPlaceholderText("Paste text here")
        self.paste.setToolTip("This text is typed as-is. It is not sent anywhere.")
        self.paste.textChanged.connect(self._sync_buttons)
        self.paste.hide()

        self.input = QLineEdit()
        self.input.setPlaceholderText("Ask a question...")
        self.input.setToolTip("Ask a question. A screenshot is optional. This counts toward the daily limit.")
        self.input.returnPressed.connect(self._submit_follow_up)

        panel = QFrame()
        panel.setObjectName("panel")
        panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)
        layout.addWidget(header)
        layout.addWidget(self.view, 1)
        layout.addWidget(self.paste, 1)
        layout.addLayout(actions)
        layout.addWidget(self.input)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(panel)

        hide_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        hide_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        hide_shortcut.activated.connect(self.hide)

        self.show_status(HINT)

    def set_account_name(self, name: str) -> None:
        self.account_label.setText(name)
        self.account_label.setVisible(bool(name))

    def model_name(self) -> str:
        return self._model

    def _apply_mode(self, _button=None) -> None:
        if self.fast_btn.isChecked():
            self._model = MODEL_FAST
        elif self.smart_btn.isChecked():
            self._model = MODEL_SMART
        auto = self.auto_btn.isChecked()
        self.view.setVisible(not auto)
        self.copy_btn.setVisible(not auto)
        self.input.setVisible(not auto)
        self.paste.setVisible(auto)
        self.type_btn.setToolTip(
            "Type the pasted text. It is not sent anywhere."
            if auto
            else "Type the latest answer"
        )
        self._sync_buttons()

    def answer_text(self) -> str:
        return self._answer

    def present(self) -> None:
        self._ensure_on_screen()
        self.show()
        self.raise_()
        self.activateWindow()
        mac_keep_on_screen(self)

    def _place_default(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = avail.x() + avail.width() - self.width() - 16
        y = avail.y() + avail.height() - self.height() - 16
        self.move(max(avail.x(), x), max(avail.y(), y))

    def _ensure_on_screen(self) -> None:
        # The widget lives for the session, so a later show keeps the dragged spot.
        if not self._placed:
            self._place_default()
            self._placed = True
            return
        frame = self.frameGeometry()
        visible = any(
            screen.availableGeometry().intersects(frame)
            for screen in QGuiApplication.screens()
        )
        if not visible:
            self._place_default()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.input.setEnabled(not busy)
        self.paste.setEnabled(not busy)
        self._sync_buttons()

    def _pasted_text(self) -> str:
        return self.paste.toPlainText().strip()

    def _sync_prompt(self) -> None:
        if self._answer:
            self.input.setPlaceholderText("Ask a follow-up...")
            self.input.setToolTip("Follow-ups keep the captured image in the conversation.")
        else:
            self.input.setPlaceholderText("Ask a question...")
            self.input.setToolTip("Ask a question. A screenshot is optional. This counts toward the daily limit.")

    def _sync_buttons(self) -> None:
        self.copy_btn.setEnabled(bool(self._answer))
        if self.auto_btn.isChecked():
            self.type_btn.setEnabled(bool(self._pasted_text()) and not self._busy)
        else:
            self.type_btn.setEnabled(bool(self._answer) and not self._busy)

    def _show_chat_text(self, text: str, stick_to_end: bool) -> None:
        bar = self.view.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 8
        self.view.setPlainText(text)
        if stick_to_end or at_end:
            bar.setValue(bar.maximum())

    def _current_chat(self, current: str) -> str:
        if self._chat_before:
            return f"{self._chat_before}\n\nAnswer\n{current}"
        return current

    def show_status(self, text: str) -> None:
        self._answer = ""
        self._chat_before = ""
        self._placeholder = True
        self._busy = False
        self.view.setPlainText(text)
        self.input.setEnabled(True)
        self.paste.setEnabled(True)
        self._sync_prompt()
        self._sync_buttons()

    def show_chat(self, messages: list[dict], note: str = "") -> None:
        answer = ""
        for message in reversed(messages):
            if message.get("role") == "assistant" and isinstance(message.get("content"), str):
                answer = message["content"]
                break
        self._placeholder = False
        self._answer = answer
        self._chat_before = ""
        self._busy = False
        text = chat_transcript(messages) or HINT
        if note:
            text = f"{text}\n\n{note}"
        self._show_chat_text(text, True)
        self.input.setEnabled(True)
        self.paste.setEnabled(True)
        self._sync_prompt()
        self._sync_buttons()

    def show_answer(self, text: str) -> None:
        self._placeholder = False
        self._answer = text
        self._busy = False
        self._show_chat_text(self._current_chat(text) if self._chat_before else text, True)
        self.input.setEnabled(True)
        self.paste.setEnabled(True)
        self._sync_prompt()
        self._sync_buttons()

    def begin_request(self, messages: list[dict]) -> None:
        if self.auto_btn.isChecked():
            if self._model == MODEL_SMART:
                self.smart_btn.setChecked(True)
            else:
                self.fast_btn.setChecked(True)
        self._chat_before = chat_transcript(messages)
        self._placeholder = True
        self._answer = ""
        self._busy = True
        self._show_chat_text(self._current_chat("Thinking..."), True)
        self.input.setEnabled(False)
        self.paste.setEnabled(False)
        self._sync_prompt()
        self._sync_buttons()

    def append_stream(self, delta: str) -> None:
        if self._placeholder:
            self._placeholder = False
            self._answer = ""
        self._answer += delta
        self._show_chat_text(self._current_chat(self._answer), False)
        self._sync_buttons()

    def finish_answer(self, text: str) -> None:
        self._answer = text
        self._placeholder = False
        self._busy = False
        self._show_chat_text(self._current_chat(text), False)
        self.input.setEnabled(True)
        self.paste.setEnabled(True)
        self._sync_prompt()
        self._sync_buttons()

    def _copy(self) -> None:
        if not self._answer:
            return
        QApplication.clipboard().setText(self._answer)
        self.copy_btn.setText("Copied!")
        self._copy_timer.start(1200)

    def _submit_follow_up(self) -> None:
        text = self.input.text().strip()
        if not text or self._busy:
            return
        self.input.clear()
        self.follow_up.emit(text)

    def _request_type(self) -> None:
        if self._busy:
            return
        if self.auto_btn.isChecked():
            text = self._pasted_text()
            if text:
                self.type_requested.emit(text)
            return
        if self._answer:
            self.type_requested.emit(self._answer)

    def dismiss(self) -> None:
        self.hide()
        self.dismissed.emit()

    def closeEvent(self, event) -> None:
        event.ignore()
        self.dismiss()


class TypingPill(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("pillRoot")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            |             Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        # Clicks pass through the pill so the document underneath receives focus.
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet(PILL_QSS)

        frame = QFrame()
        frame.setObjectName("pill")
        frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        label = QLabel("Click anywhere to start typing (Esc to cancel)...")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(label)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(frame)

    def present(self) -> None:
        self.adjustSize()
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = avail.x() + (avail.width() - self.width()) // 2
            self.move(x, avail.y() + 16)
        self.show()
        self.raise_()
        mac_keep_on_screen(self)


class ClickTyper(QObject):
    """Arm on a left click, then type. Esc or cancel aborts the current session only."""

    clicked = pyqtSignal()
    finished = pyqtSignal(str)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._state = "idle"
        self._session = 0
        self._result_sent = True
        self._abort = threading.Event()
        self._abort.set()
        self._text = ""
        self._ignore_until = 0.0
        self._lock = threading.Lock()
        self._mouse = None
        self._keys = None
        self._mac_monitors: list = []
        self._mac_handlers = None

    def is_active(self) -> bool:
        with self._lock:
            return self._state in {"waiting", "typing"}

    def arm(self, text: str) -> None:
        self.cancel(silent=True)
        with self._lock:
            self._session += 1
            self._text = clean_for_typing(text)
            self._abort = threading.Event()
            self._state = "waiting"
            self._result_sent = False
            self._ignore_until = time.monotonic() + 0.08
        if sys.platform == "darwin" and self._start_mac_listeners():
            return
        self._keys = keyboard.Listener(on_press=self._on_press)
        self._mouse = mouse.Listener(on_click=self._on_click)
        self._keys.start()
        self._mouse.start()

    def _start_mac_listeners(self) -> bool:
        """Watch the click and Esc with NSEvent. Bundled apps drop pynput hooks."""
        try:
            from AppKit import (
                NSEvent,
                NSEventMaskKeyDown,
                NSEventMaskLeftMouseDown,
            )
        except Exception:
            return False

        def on_mouse(event):
            self._on_click(0, 0, mouse.Button.left, True)
            return event

        def on_key(event):
            try:
                if int(event.keyCode()) == 53:
                    self._on_press(keyboard.Key.esc)
            except Exception:
                pass
            return event

        self._mac_handlers = (on_mouse, on_key)
        global_mouse = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            NSEventMaskLeftMouseDown, on_mouse
        )
        self._mac_monitors = [
            global_mouse,
            NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
                NSEventMaskLeftMouseDown, on_mouse
            ),
            NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(NSEventMaskKeyDown, on_key),
            NSEvent.addLocalMonitorForEventsMatchingMask_handler_(NSEventMaskKeyDown, on_key),
        ]
        if global_mouse is None:
            self._stop_mac_listeners()
            return False
        return True

    def _stop_mac_listeners(self) -> None:
        monitors = self._mac_monitors
        self._mac_monitors = []
        self._mac_handlers = None
        if not monitors:
            return
        try:
            from AppKit import NSEvent
        except Exception:
            return
        for monitor in monitors:
            if monitor is None:
                continue
            try:
                NSEvent.removeMonitor_(monitor)
            except Exception:
                pass

    def begin_typing(self) -> None:
        with self._lock:
            if self._state != "typing":
                return
            text = self._text
            abort = self._abort
            session = self._session
        threading.Thread(
            target=self._type_worker,
            args=(text, abort, session),
            name="autotype",
            daemon=True,
        ).start()

    def cancel(self, silent: bool = False) -> None:
        with self._lock:
            was_waiting = self._state == "waiting"
            session = self._session
            self._abort.set()
        self.stop_listeners()
        if was_waiting and not silent:
            self._emit_once(session, "cancelled")

    def stop_listeners(self) -> None:
        self._stop_mac_listeners()
        for attr in ("_mouse", "_keys"):
            listener = getattr(self, attr)
            setattr(self, attr, None)
            if listener is None:
                continue
            try:
                listener.stop()
            except Exception:
                pass

    def _emit_once(self, session: int, status: str) -> None:
        with self._lock:
            if session != self._session or self._result_sent:
                return
            self._result_sent = True
            self._state = "idle"
        self.finished.emit(status)

    def _on_press(self, key):
        if key != keyboard.Key.esc:
            return None
        with self._lock:
            session = self._session
            self._abort.set()
        # Returning False stops this listener. The GUI thread stops the mouse hook.
        self._emit_once(session, "cancelled")
        return False

    def _on_click(self, _x, _y, button, pressed):
        if not pressed or button != mouse.Button.left:
            return None
        with self._lock:
            if time.monotonic() < self._ignore_until:
                return None
            if self._state != "waiting" or self._abort.is_set():
                return False
            self._state = "typing"
            session = self._session
        self.clicked.emit()
        if session != self._session:
            return False
        return False

    def _type_worker(self, text: str, abort: threading.Event, session: int) -> None:
        # 0.25s lets the click focus the target before the first character.
        if abort.wait(0.25):
            self._emit_once(session, "cancelled")
            return
        if sys.platform == "darwin":
            self._type_mac(text, abort, session)
            return
        controller = keyboard.Controller()
        last = len(text) - 1
        try:
            for index, char in enumerate(text):
                if abort.is_set():
                    self._emit_once(session, "cancelled")
                    return
                controller.type(char)
                if index == last:
                    break
                delay = random.uniform(0.045, 0.095)
                if char == " ":
                    delay += random.uniform(0.04, 0.11)
                elif char in ".!?":
                    delay += random.uniform(0.12, 0.28)
                elif char in ",;:":
                    delay += random.uniform(0.06, 0.14)
                elif char == "\n":
                    delay += random.uniform(0.1, 0.22)
                elif random.random() < 0.06:
                    delay += random.uniform(0.05, 0.14)
                if abort.wait(delay):
                    self._emit_once(session, "cancelled")
                    return
        except Exception as exc:
            self._emit_once(session, f"Typing stopped: {exc}")
            return
        self._emit_once(session, "done")

    def _type_mac(self, text: str, abort: threading.Event, session: int) -> None:
        if not mac_accessibility_allowed():
            self._emit_once(
                session,
                "Turn Accessibility off and on for Overlay Assistant, then quit and open the app again.",
            )
            return
        last = len(text) - 1
        try:
            for index, char in enumerate(text):
                if abort.is_set():
                    self._emit_once(session, "cancelled")
                    return
                mac_type_char(char)
                if index == last:
                    break
                delay = random.uniform(0.045, 0.095)
                if char == " ":
                    delay += random.uniform(0.04, 0.11)
                elif char in ".!?":
                    delay += random.uniform(0.12, 0.28)
                elif char in ",;:":
                    delay += random.uniform(0.06, 0.14)
                elif char == "\n":
                    delay += random.uniform(0.1, 0.22)
                elif random.random() < 0.06:
                    delay += random.uniform(0.05, 0.14)
                if abort.wait(delay):
                    self._emit_once(session, "cancelled")
                    return
        except Exception as exc:
            self._emit_once(
                session,
                "Typing stopped. Turn Accessibility off and on for Overlay Assistant, then quit and open the app again. "
                + str(exc),
            )
            return
        self._emit_once(session, "done")


class LoginDialog(QDialog):
    """Email and password. The name in the corner is chosen locally after sign-in."""

    STYLE = (
        "QDialog { background: #1E1E1E; }"
        "QLabel { color: #F2F2F2; }"
        "QLineEdit { background: #2A2A2A; color: #F2F2F2; border: 1px solid #333333;"
        " border-radius: 8px; padding: 8px; }"
        "QPushButton { background: #2A2A2A; color: #F2F2F2; border: 1px solid #3A3A3A;"
        " border-radius: 8px; padding: 8px 12px; }"
        "QPushButton:hover { background: #353535; }"
        "QPushButton#primary { background: #3D5A80; border: none; }"
    )

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Overlay Assistant")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setModal(True)
        self.setFixedWidth(360)
        self.setStyleSheet(self.STYLE)
        self.email = QLineEdit()
        self.email.setPlaceholderText("Email")
        self.password = QLineEdit()
        self.password.setPlaceholderText("Password")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.returnPressed.connect(self._sign_in)
        self.notice = QLabel("")
        self.notice.setWordWrap(True)
        self.sign_in_btn = QPushButton("Sign in")
        self.sign_in_btn.setObjectName("primary")
        self.sign_in_btn.clicked.connect(self._sign_in)
        self.create_btn = QPushButton("Create account")
        self.create_btn.clicked.connect(self._create)
        buttons = QHBoxLayout()
        buttons.addWidget(self.create_btn)
        buttons.addWidget(self.sign_in_btn)
        hint = QLabel(
            "Use an email you can open. Click the confirmation link, then sign in here."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #9A9A9A;")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)
        layout.addWidget(QLabel("Sign in"))
        layout.addWidget(hint)
        layout.addWidget(self.email)
        layout.addWidget(self.password)
        layout.addWidget(self.notice)
        layout.addLayout(buttons)

    def _show_notice(self, text: str, *, error: bool) -> None:
        color = "#FFB4B4" if error else "#C8D4C0"
        self.notice.setStyleSheet(f"color: {color};")
        self.notice.setText(text)

    @staticmethod
    def prompt() -> bool:
        dialog = LoginDialog()
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _password(self) -> str | None:
        password = self.password.text()
        if len(password) < 6:
            self._show_notice("Use a password of at least 6 characters.", error=True)
            return None
        return password

    def _set_busy(self, busy: bool) -> None:
        self.sign_in_btn.setEnabled(not busy)
        self.create_btn.setEnabled(not busy)
        self.email.setEnabled(not busy)
        self.password.setEnabled(not busy)

    def _sign_in(self) -> None:
        try:
            email = normalize_email(self.email.text())
        except AuthError as exc:
            self._show_notice(str(exc), error=True)
            return
        password = self._password()
        if password is None:
            return
        self._set_busy(True)
        QApplication.processEvents()
        try:
            supabase_client().auth.sign_in_with_password(
                {"email": email, "password": password}
            )
        except Exception as exc:
            self._show_notice(friendly_auth_error(exc), error=True)
            self._set_busy(False)
            return
        self.accept()

    def _create(self) -> None:
        try:
            email = normalize_email(self.email.text())
        except AuthError as exc:
            self._show_notice(str(exc), error=True)
            return
        password = self._password()
        if password is None:
            return
        self._set_busy(True)
        QApplication.processEvents()
        try:
            result = supabase_client().auth.sign_up(
                {"email": email, "password": password}
            )
        except Exception as exc:
            self._show_notice(friendly_auth_error(exc), error=True)
            self._set_busy(False)
            return
        user = getattr(result, "user", None)
        identities = getattr(user, "identities", None)
        if result.session is None and user is not None and identities == []:
            self._show_notice("That email is already registered. Sign in instead.", error=True)
            self._set_busy(False)
            return
        if result.session is None:
            self._show_notice(
                "Check your email and click the confirmation link, then sign in.",
                error=False,
            )
            self._set_busy(False)
            return
        self.accept()


class UsernameDialog(QDialog):
    """A display name stored only on this computer, never sent to Supabase."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Overlay Assistant")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setModal(True)
        self.setFixedWidth(360)
        self.setStyleSheet(LoginDialog.STYLE)
        self.username = QLineEdit()
        self.username.setPlaceholderText("Username")
        self.username.returnPressed.connect(self._save)
        self.notice = QLabel("")
        self.notice.setWordWrap(True)
        save_btn = QPushButton("Continue")
        save_btn.setObjectName("primary")
        save_btn.clicked.connect(self._save)
        hint = QLabel("This name stays on this computer. It is only shown to you.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #9A9A9A;")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)
        layout.addWidget(QLabel("Choose a username"))
        layout.addWidget(hint)
        layout.addWidget(self.username)
        layout.addWidget(self.notice)
        layout.addWidget(save_btn)
        self._email = ""

    @staticmethod
    def prompt(email: str) -> bool:
        dialog = UsernameDialog()
        dialog._email = email
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _save(self) -> None:
        try:
            name = normalize_display_name(self.username.text())
        except AuthError as exc:
            self.notice.setStyleSheet("color: #FFB4B4;")
            self.notice.setText(str(exc))
            return
        save_local_display_name(self._email, name)
        self.accept()


class Assistant(QObject):
    update_message = pyqtSignal(str)
    update_ready = pyqtSignal(str)

    def __init__(self, app: QApplication):
        super().__init__(app)
        self._closing = False
        self._updating = False
        self._capture_gen = 0
        self.tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        self.messages: list[dict] = []
        self._saved_messages: list[dict] = []
        self.task: VisionTask | None = None
        self._tasks: dict[int, VisionTask] = {}
        self._background: list[VisionTask] = []

        self.overlay = OverlayWindow()
        if supabase_enabled():
            email = restore_username() or ""
            self.overlay.set_account_name(local_display_name(email) or "")
        self.overlay.follow_up.connect(self._follow_up)
        self.overlay.type_requested.connect(self._start_typing)
        self.overlay.dismissed.connect(self._on_overlay_dismissed)
        self.selector = RegionSelector()
        self.selector.selected.connect(self._on_region_selected)
        self.selector.cancelled.connect(self._on_region_cancelled)
        self.pill = TypingPill()
        self.typer = ClickTyper(self)
        # Queued so pynput and network threads never touch widgets directly.
        queued = Qt.ConnectionType.QueuedConnection
        self.typer.clicked.connect(self._on_type_click, queued)
        self.typer.finished.connect(self._on_type_finished, queued)

        self.bridge = HotkeyBridge(self)
        self.bridge.capture_full.connect(self._hotkey_full, queued)
        self.bridge.capture_region.connect(self._hotkey_region, queued)
        self.hotkeys = None
        already_asked = PERMISSION_ASKED_PATH.exists()
        request_mac_permissions()
        self._start_hotkeys()
        permission_note = None if already_asked else mac_permission_message()
        if mac_is_translocated():
            permission_note = (
                "Move Overlay Assistant to the Applications folder, then open it from there."
            )

        self.tray = QSystemTrayIcon(make_tray_icon(), self)
        self.tray.setToolTip(
            f"Overlay Assistant\n{SHORTCUT}+S captures the screen\n{SHORTCUT}+A selects a region"
        )
        menu = QMenu()
        menu.setStyleSheet(
            "QMenu { background: #1E1E1E; color: #F2F2F2; border: 1px solid #333333; padding: 4px; }"
            "QMenu::item { padding: 6px 18px; }"
            "QMenu::item:selected { background: #333333; }"
        )
        show_action = menu.addAction("Show Overlay")
        show_action.triggered.connect(self.show_overlay)
        if supabase_enabled():
            sign_out_action = menu.addAction("Sign Out")
            sign_out_action.triggered.connect(self.sign_out_and_quit)
        if getattr(sys, "frozen", False):
            update_action = menu.addAction("Update app")
            update_action.triggered.connect(self.update_app)
            self.update_message.connect(self._show_update_message, queued)
            self.update_ready.connect(self._apply_downloaded_update, queued)
            threading.Thread(target=self._watch_for_update, name="update-check", daemon=True).start()
        quit_action = menu.addAction("Quit")
        quit_action.triggered.connect(self.quit_application)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        if self.tray_available:
            self.tray.show()
            self.tray.showMessage(
                "Overlay Assistant",
                permission_note
                or f"Running in the tray. {SHORTCUT}+S captures the screen. {SHORTCUT}+A selects a region.",
                QSystemTrayIcon.MessageIcon.Information,
                6000 if permission_note else 4000,
            )
        else:
            self.overlay.show_status(
                permission_note
                or f"System tray is unavailable. {SHORTCUT}+S captures the screen, {SHORTCUT}+A selects a region. Close quits."
            )
            self.overlay.present()
        app.aboutToQuit.connect(self.shutdown)

    def _start_hotkeys(self) -> None:
        try:
            if sys.platform == "darwin":
                self.hotkeys = MacHotkeys(self.bridge)
                self.hotkeys.start()
            else:
                self.hotkeys = keyboard.GlobalHotKeys(
                    {
                        "<alt>+s": self.bridge.capture_full.emit,
                        "<alt>+a": self.bridge.capture_region.emit,
                    }
                )
                self.hotkeys.daemon = True
                self.hotkeys.start()
        except Exception as exc:
            self.hotkeys = None
            self.overlay.show_status(f"Global hotkeys could not start: {exc}")
            self.overlay.present()

    def _tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_overlay()

    def show_overlay(self) -> None:
        if self.typer.is_active():
            self.typer.cancel()
            self.pill.hide()
        self.selector.hide()
        self.overlay.present()

    def _hotkey_full(self) -> None:
        if self._closing:
            return
        self._stop_typing_ui()
        self.selector.hide()
        self._schedule_capture("full")

    def _hotkey_region(self) -> None:
        if self._closing:
            return
        self._stop_typing_ui()
        self._cancel_task()
        self.overlay.hide()
        self.selector.present()

    def _on_region_selected(self, rect: QRect) -> None:
        self.selector.hide()
        self._schedule_capture("region", QRect(rect))

    def _on_region_cancelled(self) -> None:
        self._redisplay_committed()

    def _schedule_capture(self, kind: str, rect: QRect | None = None) -> None:
        # Hide first and wait so the compositor drops the panel before mss grabs.
        self._cancel_task()
        self.overlay.hide()
        self.selector.hide()
        QApplication.processEvents()
        self._capture_gen += 1
        generation = self._capture_gen
        delay = 220 if sys.platform == "darwin" else CAPTURE_DELAY_MS
        QTimer.singleShot(
            delay,
            lambda: self._run_capture(generation, kind, rect),
        )

    def _run_capture(self, generation: int, kind: str, rect: QRect | None) -> None:
        if generation != self._capture_gen or self._closing:
            return
        try:
            if kind == "region":
                if rect is None:
                    raise CaptureError("No region was selected.")
                image_b64 = capture_rect(rect)
            else:
                image_b64 = capture_primary()
        except Exception as exc:
            message = exc.args[0] if isinstance(exc, CaptureError) else f"Screen capture failed: {exc}"
            self.overlay.show_status(str(message))
            self.overlay.present()
            return
        self._saved_messages = self.messages
        self.messages = image_messages(image_b64)
        self.overlay.begin_request(self.messages)
        self.overlay.present()
        self._start_task()

    def _follow_up(self, text: str) -> None:
        if not self.messages:
            self.messages = text_messages(text)
        else:
            self.messages.append({"role": "user", "content": text})
        self.overlay.begin_request(self.messages)
        self._start_task()

    def _start_task(self) -> None:
        token = None
        if supabase_enabled():
            try:
                token = fresh_access_token()
            except Exception as exc:
                if (
                    self.messages
                    and self.messages[-1].get("role") == "user"
                    and isinstance(self.messages[-1].get("content"), str)
                ):
                    self.messages.pop()
                auth_message = friendly_auth_error(exc)
                if self._committed_answer():
                    self.overlay.show_chat(self.messages, auth_message)
                else:
                    self.overlay.show_status(auth_message)
                self.overlay.present()
                return
        self._cancel_task()
        task = VisionTask(copy.deepcopy(self.messages), self.overlay.model_name(), token)
        queued = Qt.ConnectionType.QueuedConnection
        task.chunk.connect(self._on_chunk, queued)
        task.completed.connect(self._on_completed, queued)
        task.failed.connect(self._on_failed, queued)
        task.finished.connect(self._release_task, queued)
        self._tasks[task.request_id] = task
        self.task = task
        task.start()

    def _cancel_task(self) -> None:
        task = self.task
        self.task = None
        if task is None:
            return
        task.stop()
        self._background.append(task)

    def _release_task(self, request_id: int) -> None:
        task = self._tasks.pop(request_id, None)
        if task is None:
            return
        if task in self._background:
            self._background.remove(task)
        if task is self.task:
            self.task = None
        task.deleteLater()

    def _on_overlay_dismissed(self) -> None:
        if not self.tray_available and not self._closing:
            self.quit_application()

    def _on_chunk(self, request_id: int, delta: str) -> None:
        if self._closing or self.task is None or self.task.request_id != request_id:
            return
        self.overlay.append_stream(delta)

    def _on_completed(self, request_id: int, text: str) -> None:
        if self._closing or self.task is None or self.task.request_id != request_id:
            return
        self.task = None
        self.messages.append({"role": "assistant", "content": text})
        self.overlay.finish_answer(text)

    def _on_failed(self, request_id: int, message: str) -> None:
        if self._closing or self.task is None or self.task.request_id != request_id:
            return
        self.task = None
        self._pop_unanswered_user()
        if not self.messages and self._saved_messages:
            self.messages = self._saved_messages
        if self._committed_answer():
            self.overlay.show_chat(self.messages, message)
        else:
            self.overlay.show_status(message)
        self.overlay.present()

    def _pop_unanswered_user(self) -> None:
        if self.messages and self.messages[-1].get("role") == "user":
            self.messages.pop()
        if len(self.messages) <= 1:
            self.messages = []

    def _committed_answer(self) -> str:
        for message in reversed(self.messages):
            if message.get("role") == "assistant" and isinstance(message.get("content"), str):
                return message["content"]
        return ""

    def _redisplay_committed(self) -> None:
        if self._committed_answer():
            self.overlay.show_chat(self.messages)
        else:
            self.overlay.show_status(HINT)

    def _start_typing(self, text: str) -> None:
        if self.typer.is_active() or not text.strip():
            return
        self.overlay.hide()
        self.pill.present()
        QApplication.processEvents()
        try:
            self.typer.arm(text)
        except Exception as exc:
            self.pill.hide()
            self.overlay.show_status(f"Typing could not start: {exc}")
            self.overlay.present()

    def _on_type_click(self) -> None:
        self.pill.hide()
        self.typer.begin_typing()

    def _on_type_finished(self, status: str) -> None:
        self.pill.hide()
        self.typer.stop_listeners()
        if status not in {"done", "cancelled"} and not self._closing:
            self.overlay.show_status(status)
            self.overlay.present()

    def _stop_typing_ui(self) -> None:
        if self.typer.is_active():
            self.typer.cancel()
        self.pill.hide()

    def _show_update_message(self, text: str) -> None:
        self._updating = False
        if self.tray_available:
            self.tray.showMessage(
                "Overlay Assistant",
                text,
                QSystemTrayIcon.MessageIcon.Information,
                6000,
            )

    def _watch_for_update(self) -> None:
        try:
            remote = latest_release_version()
        except Exception:
            return
        if remote is not None and remote > APP_VERSION and not self._closing:
            self.update_message.emit("An update is ready. Choose Update app in this menu.")

    def update_app(self) -> None:
        if self._updating or self._closing:
            return
        self._updating = True
        if self.tray_available:
            self.tray.showMessage(
                "Overlay Assistant",
                "Checking for an update...",
                QSystemTrayIcon.MessageIcon.Information,
                3000,
            )
        threading.Thread(target=self._download_update, name="update", daemon=True).start()

    def _download_update(self) -> None:
        try:
            remote = latest_release_version()
            if remote is None or remote <= APP_VERSION:
                self.update_message.emit("You're on the latest version.")
                return
            downloaded = download_release(remote)
        except Exception:
            self.update_message.emit("The update could not be downloaded. Try again in a moment.")
            return
        self.update_ready.emit(str(downloaded))

    def _apply_downloaded_update(self, path: str) -> None:
        try:
            apply_update(Path(path))
        except Exception:
            self._show_update_message("The update could not be installed. Try again in a moment.")
            return
        self.quit_application()

    def sign_out_and_quit(self) -> None:
        try:
            supabase_client().auth.sign_out()
        except Exception:
            pass
        self.quit_application()

    def quit_application(self) -> None:
        self.shutdown()
        QApplication.quit()

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._stop_typing_ui()
        if self.task is not None:
            self.task.stop()
        if self.hotkeys is not None:
            try:
                self.hotkeys.stop()
            except Exception:
                pass
            self.hotkeys = None
        self.tray.hide()


def main() -> int:
    if sys.version_info < (3, 11):
        sys.stderr.write("Python 3.11 or newer is required.\n")
        return 1
    if sys.platform not in {"win32", "darwin"}:
        sys.stderr.write("Overlay Assistant runs on Windows and Mac.\n")
        return 1

    cleanup_old_exe()
    reload_env()
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Overlay Assistant")
    app.setFont(QFont("Segoe UI" if sys.platform == "win32" else "Helvetica Neue", 10))

    # Qt holds the interpreter inside exec(), so Ctrl+C needs a periodic wake-up.
    signal.signal(signal.SIGINT, lambda *_args: app.quit())
    wakeup = QTimer()
    wakeup.timeout.connect(lambda: None)
    wakeup.start(400)

    if supabase_enabled():
        if restore_username() is None and not LoginDialog.prompt():
            return 0
        email = restore_username()
        if email and local_display_name(email) is None and not UsernameDialog.prompt(email):
            return 0
    Assistant(app)
    print("Overlay Assistant is running in the system tray. Right-click that icon and choose Quit to stop.", flush=True)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
