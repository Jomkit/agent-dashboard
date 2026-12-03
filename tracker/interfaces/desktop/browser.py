"""Browser discovery and standalone window command construction (100% Python stdlib)."""
import json
import os
from pathlib import Path
import platform
import shutil
import tempfile
from typing import List, Optional, Tuple

from tracker.ports.desktop import DesktopWindowConfig

try:
    import winreg  # type: ignore
except ImportError:
    winreg = None  # Non-Windows platforms


def normalize_browser_path(candidate: Optional[str]) -> Optional[str]:
    """Cleans, expands, and verifies executable file existence for candidate browser paths."""
    if not candidate:
        return None
    cleaned = candidate.strip().strip("'\"").strip()
    if not cleaned:
        return None

    # Check both forward and backward slashes for cross-platform paths
    has_sep = ("/" in cleaned) or ("\\" in cleaned)
    if not has_sep:
        resolved = shutil.which(cleaned)
        if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return resolved
        return None

    expanded = os.path.expanduser(os.path.expandvars(cleaned))
    if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
        return expanded
    return None


def has_gui_display() -> bool:
    """Checks whether the current environment has a GUI display attached."""
    system = platform.system().lower()
    if system == "linux":
        return bool(os.environ.get("DISPLAY", "").strip() or os.environ.get("WAYLAND_DISPLAY", "").strip())
    # Windows and macOS environments generally provide GUI display capabilities
    return True


def find_browser_binary(config: Optional[DesktopWindowConfig] = None) -> Optional[str]:
    """Discovers a Chromium-family browser binary honoring precedence and platform nuances."""
    # 1. Explicit argument precedence
    if config and config.browser_path:
        explicit = normalize_browser_path(config.browser_path)
        if explicit:
            return explicit

    # 2. Environment variable overrides
    env_override = normalize_browser_path(os.environ.get("AGENT_DASHBOARD_BROWSER"))
    if env_override:
        return env_override

    chrome_override = normalize_browser_path(os.environ.get("CHROME_PATH"))
    if chrome_override:
        return chrome_override

    # 3. Check GUI display availability (on headless Linux, skip GUI browser search)
    if not has_gui_display():
        return None

    system = platform.system().lower()
    if system == "linux":
        return _find_linux_browser()
    elif system == "windows":
        return _find_windows_browser()
    elif system == "darwin":
        return _find_macos_browser()
    return None


def _safe_resolve_binary(binary_path: str) -> str:
    """Preserves symlink entrypoints for multi-call dispatchers like Snap's /usr/bin/snap."""
    try:
        real_target = os.path.realpath(binary_path)
        if "/snap/" in real_target or real_target.endswith("/snap"):
            return binary_path
        return str(Path(binary_path).resolve())
    except OSError:
        return binary_path


def _find_linux_browser() -> Optional[str]:
    search_order = [
        "google-chrome",
        "google-chrome-stable",
        "microsoft-edge",
        "microsoft-edge-stable",
        "brave-browser",
        "chromium",
        "chromium-browser",
    ]
    for binary_name in search_order:
        found = shutil.which(binary_name)
        if found and os.path.isfile(found) and os.access(found, os.X_OK):
            return _safe_resolve_binary(found)

    # Fallback explicit locations
    explicit_paths = [
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/microsoft-edge",
        "/usr/bin/microsoft-edge-stable",
        "/usr/bin/brave-browser",
        "/opt/brave.com/brave/brave",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/snap/bin/brave",
    ]
    for p in explicit_paths:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return _safe_resolve_binary(p)
    return None


def _find_windows_browser() -> Optional[str]:
    executables = ["msedge.exe", "chrome.exe", "brave.exe"]

    # Try Windows Registry App Paths
    if winreg is not None:
        hives = [winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE]
        for exe in executables:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
            for hive in hives:
                try:
                    with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                        raw_val, _ = winreg.QueryValueEx(key, "")
                        if raw_val:
                            normalized = normalize_browser_path(str(raw_val))
                            if normalized:
                                return normalized
                except (FileNotFoundError, PermissionError, OSError):
                    continue

    # Try common environment directory locations
    env_dirs = [
        os.environ.get("PROGRAMFILES"),
        os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    rel_paths = [
        Path("Microsoft/Edge/Application/msedge.exe"),
        Path("Google/Chrome/Application/chrome.exe"),
        Path("BraveSoftware/Brave-Browser/Application/brave.exe"),
    ]
    for base in env_dirs:
        if not base:
            continue
        base_path = Path(base)
        for rel in rel_paths:
            candidate = base_path / rel
            if os.path.isfile(str(candidate)) and os.access(str(candidate), os.X_OK):
                return str(candidate)

    return None


def _find_macos_browser() -> Optional[str]:
    candidates = [
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        Path.home() / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        Path.home() / "Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        Path.home() / "Applications/Chromium.app/Contents/MacOS/Chromium",
    ]
    for candidate in candidates:
        if os.path.isfile(str(candidate)) and os.access(str(candidate), os.X_OK):
            return str(candidate)
    return None


def detect_snap_confinement(binary_path: str) -> Tuple[bool, str]:
    """Detects whether the target binary runs under Linux Snap confinement and extracts package name."""
    path_str = str(binary_path)

    # 1. Direct path check
    if "/snap/bin/" in path_str or "/var/lib/snapd/snap/" in path_str:
        file_name = Path(path_str).name
        snap_name = file_name.split(".")[0]
        return True, snap_name if snap_name != "snap" else "chromium"

    # 2. Check if symlink resolves to /snap/ or /usr/bin/snap
    try:
        if os.path.islink(path_str):
            target = os.path.realpath(path_str)
            if "/snap/" in target or target.endswith("/snap"):
                file_name = Path(path_str).name
                snap_name = file_name.split(".")[0]
                return True, snap_name if snap_name != "snap" else "chromium"
    except OSError:
        pass

    # 3. Check shell wrappers in /usr/bin or /bin
    try:
        if os.path.isfile(path_str):
            with open(path_str, "rb") as f:
                header = f.read(4096)
                if b"snap run" in header or b"/snap/bin/" in header:
                    text = header.decode("utf-8", errors="ignore")
                    for word in text.split():
                        cleaned_word = word.strip("'\"")
                        if "/snap/bin/" in cleaned_word:
                            pkg = Path(cleaned_word).name.split(".")[0]
                            return True, pkg if pkg != "snap" else "chromium"
                    file_name = Path(path_str).name
                    snap_name = file_name.split(".")[0]
                    return True, snap_name if snap_name != "snap" else "chromium"
    except OSError:
        pass

    return False, ""


def allocate_profile_directory(binary_path: Optional[str] = None) -> str:
    """Allocates an ephemeral profile directory, taking Snap AppArmor boundaries into account."""
    if binary_path:
        is_snap, snap_name = detect_snap_confinement(binary_path)
        if is_snap:
            base_dir = Path.home() / "snap" / snap_name / "common" / "agent-dashboard"
            os.makedirs(base_dir, exist_ok=True)
            return tempfile.mkdtemp(prefix="profile-", dir=str(base_dir))

    return tempfile.mkdtemp(prefix="agent-dashboard-profile-")


def seed_profile_preferences(profile_dir: str) -> None:
    """Pre-seeds Local State and Preferences to prevent background app residency and startup wizards."""
    profile_path = Path(profile_dir)

    # 1. Local State (controls root-level background mode)
    local_state_file = profile_path / "Local State"
    try:
        local_state_file.write_text(
            json.dumps({"background_mode": {"enabled": False}}),
            encoding="utf-8",
        )
    except OSError:
        pass

    # 2. Default/Preferences (controls first-run and clean-exit markers)
    default_dir = profile_path / "Default"
    try:
        default_dir.mkdir(parents=True, exist_ok=True)
        pref_file = default_dir / "Preferences"
        pref_file.write_text(
            json.dumps({
                "background_mode": {"enabled": False},
                "profile": {"exited_cleanly": True},
            }),
            encoding="utf-8",
        )
    except OSError:
        pass


def build_browser_cmdline(
    binary_path: str,
    url: str,
    profile_dir: str,
    config: DesktopWindowConfig,
) -> List[str]:
    """Builds Chromium-family command line arguments for standalone app mode."""
    cmd = [
        binary_path,
        f"--app={url}",
        f"--window-size={config.width},{config.height}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
    ]

    # Linux-specific window manager & Wayland hints
    if platform.system().lower() == "linux":
        cmd.append("--class=AgentDashboard")
        cmd.append("--ozone-platform-hint=auto")

    return cmd
