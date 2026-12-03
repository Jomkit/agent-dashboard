"""Unit tests for Standalone Desktop Interface (Phase 2)."""
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tracker.interfaces.cli.app import build_parser, main
from tracker.interfaces.desktop.browser import (
    _safe_resolve_binary,
    allocate_profile_directory,
    build_browser_cmdline,
    detect_snap_confinement,
    find_browser_binary,
    has_gui_display,
    seed_profile_preferences,
)
from tracker.interfaces.desktop.runtime import DesktopRuntime, normalize_client_host
from tracker.ports.desktop import DesktopWindowConfig


class TestDesktopInterface(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    # 1. test_desktop_config_defaults
    def test_desktop_config_defaults(self):
        config = DesktopWindowConfig()
        self.assertEqual(config.title, "Agent Dashboard")
        self.assertEqual(config.width, 1280)
        self.assertEqual(config.height, 840)
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 0)
        self.assertFalse(config.no_browser)
        self.assertIsNone(config.browser_path)

        with self.assertRaises(Exception):
            config.width = 1024  # Immutable dataclass

    # 2. test_browser_discovery_override_env_and_flag
    def test_browser_discovery_override_env_and_flag(self):
        fake_bin = self.base_dir / "custom-browser"
        fake_bin.write_text("#!/bin/sh\nexit 0")
        fake_bin.chmod(0o755)

        # Explicit config path precedence
        cfg = DesktopWindowConfig(browser_path=f"  '{fake_bin}'  ")
        self.assertEqual(find_browser_binary(cfg), str(fake_bin))

        # Environment variable precedence when config.browser_path is None
        cfg_none = DesktopWindowConfig(browser_path=None)
        with patch.dict(os.environ, {"AGENT_DASHBOARD_BROWSER": str(fake_bin), "CHROME_PATH": ""}):
            self.assertEqual(find_browser_binary(cfg_none), str(fake_bin))

        with patch.dict(os.environ, {"AGENT_DASHBOARD_BROWSER": "", "CHROME_PATH": str(fake_bin)}):
            self.assertEqual(find_browser_binary(cfg_none), str(fake_bin))

    # 3. test_browser_discovery_linux_mocked
    def test_browser_discovery_linux_mocked(self):
        with patch("platform.system", return_value="Linux"):
            # Headless detection when DISPLAY and WAYLAND_DISPLAY are missing or empty
            with patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": "", "AGENT_DASHBOARD_BROWSER": "", "CHROME_PATH": ""}):
                self.assertFalse(has_gui_display())
                self.assertIsNone(find_browser_binary())

            # GUI display present
            with patch.dict(os.environ, {"DISPLAY": ":0", "AGENT_DASHBOARD_BROWSER": "", "CHROME_PATH": ""}):
                self.assertTrue(has_gui_display())
                with patch("shutil.which") as mock_which:
                    mock_which.side_effect = lambda name: "/usr/bin/google-chrome" if name == "google-chrome" else None
                    with patch("os.path.isfile", return_value=True):
                        with patch("os.access", return_value=True):
                            with patch("os.path.realpath", return_value="/usr/bin/google-chrome"):
                                found = find_browser_binary()
                                self.assertEqual(found, str(Path("/usr/bin/google-chrome").resolve()))

    # 4. test_browser_discovery_windows_mocked
    def test_browser_discovery_windows_mocked(self):
        mock_winreg = MagicMock()
        mock_key = MagicMock()
        mock_winreg.OpenKey.return_value.__enter__.return_value = mock_key
        mock_winreg.QueryValueEx.return_value = (r"C:\Program Files\Edge\msedge.exe", 1)
        mock_winreg.HKEY_CURRENT_USER = 1
        mock_winreg.HKEY_LOCAL_MACHINE = 2
        mock_winreg.KEY_READ = 0x20019

        with patch.dict(os.environ, {"AGENT_DASHBOARD_BROWSER": "", "CHROME_PATH": ""}):
            with patch("platform.system", return_value="Windows"):
                with patch("tracker.interfaces.desktop.browser.winreg", mock_winreg):
                    with patch("os.path.isfile", return_value=True):
                        with patch("os.access", return_value=True):
                            found = find_browser_binary()
                            self.assertEqual(found, r"C:\Program Files\Edge\msedge.exe")

    # 5. test_browser_discovery_macos_mocked
    def test_browser_discovery_macos_mocked(self):
        mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        with patch.dict(os.environ, {"AGENT_DASHBOARD_BROWSER": "", "CHROME_PATH": ""}):
            with patch("platform.system", return_value="Darwin"):
                with patch("os.path.isfile", side_effect=lambda p: str(p) == str(mac_chrome)):
                    with patch("os.access", return_value=True):
                        found = find_browser_binary()
                        self.assertEqual(found, str(mac_chrome))

    # 6. test_browser_cmdline_construction
    def test_browser_cmdline_construction(self):
        cfg = DesktopWindowConfig(width=1024, height=768)
        cmd = build_browser_cmdline("/usr/bin/chromium", "http://127.0.0.1:8080", "/tmp/profile", cfg)

        self.assertIn("/usr/bin/chromium", cmd[0])
        self.assertIn("--app=http://127.0.0.1:8080", cmd)
        self.assertIn("--window-size=1024,768", cmd)
        self.assertIn("--user-data-dir=/tmp/profile", cmd)
        self.assertIn("--no-first-run", cmd)
        self.assertIn("--no-default-browser-check", cmd)
        self.assertIn("--disable-background-mode", cmd)

        if platform.system().lower() == "linux":
            self.assertIn("--class=AgentDashboard", cmd)
            self.assertIn("--ozone-platform-hint=auto", cmd)

    # 7. test_profile_seeding_local_state_and_preferences
    def test_profile_seeding_local_state_and_preferences(self):
        profile_dir = self.base_dir / "test-profile"
        profile_dir.mkdir()
        seed_profile_preferences(str(profile_dir))

        local_state = profile_dir / "Local State"
        self.assertTrue(local_state.is_file())
        data_ls = json.loads(local_state.read_text(encoding="utf-8"))
        self.assertFalse(data_ls["background_mode"]["enabled"])

        preferences = profile_dir / "Default" / "Preferences"
        self.assertTrue(preferences.is_file())
        data_pref = json.loads(preferences.read_text(encoding="utf-8"))
        self.assertFalse(data_pref["background_mode"]["enabled"])
        self.assertTrue(data_pref["profile"]["exited_cleanly"])

    # 8. test_snap_confinement_profile_path
    def test_snap_confinement_profile_path(self):
        # Direct snap path
        is_snap, pkg = detect_snap_confinement("/snap/bin/brave")
        self.assertTrue(is_snap)
        self.assertEqual(pkg, "brave")

        # Wrapper script invoking snap (unquoted and quoted)
        wrapper = self.base_dir / "chromium-browser"
        wrapper.write_text("#!/bin/sh\nexec /snap/bin/chromium \"$@\"\n")
        is_snap, pkg = detect_snap_confinement(str(wrapper))
        self.assertTrue(is_snap)
        self.assertEqual(pkg, "chromium")

        quoted_wrapper = self.base_dir / "chromium-quoted"
        quoted_wrapper.write_text("#!/bin/sh\nexec \"/snap/bin/chromium\" \"$@\"\n")
        is_snap_q, pkg_q = detect_snap_confinement(str(quoted_wrapper))
        self.assertTrue(is_snap_q)
        self.assertEqual(pkg_q, "chromium")

        # Allocation path under ~/snap/<name>/common/agent-dashboard
        with patch.object(Path, "home", return_value=self.base_dir):
            allocated = allocate_profile_directory("/snap/bin/chromium")
            self.assertTrue(str(allocated).startswith(str(self.base_dir / "snap" / "chromium" / "common" / "agent-dashboard")))
            self.assertTrue(os.path.isdir(allocated))

    # 9. test_runtime_embedded_daemon_ephemeral_port
    def test_runtime_embedded_daemon_ephemeral_port(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            no_browser=True,
        )

        printed = []

        def _stop_on_ready(*args, **kwargs):
            msg = " ".join(str(a) for a in args)
            printed.append(msg)
            if "Ctrl+C" in msg:
                runtime.stop()

        with patch("builtins.print", side_effect=_stop_on_ready):
            res = runtime.launch(cfg)
            self.assertEqual(res, 0)
            self.assertTrue(any("http://127.0.0.1:" in line for line in printed))

    # 10. test_runtime_health_probe_fail_fast
    def test_runtime_health_probe_fail_fast(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            no_browser=True,
        )

        with patch("tracker.interfaces.desktop.runtime.DashboardServer.start"):
            with patch("tracker.interfaces.desktop.runtime.DashboardServer.port", 99999):
                with patch("threading.Thread.is_alive", return_value=False):
                    with self.assertRaises(RuntimeError):
                        runtime.launch(cfg)

    # 11. test_runtime_browser_lifecycle_and_process_group
    def test_runtime_browser_lifecycle_and_process_group(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            browser_path="/usr/bin/google-chrome",
        )

        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.side_effect = [None, 0]  # First running, then user closed window
        mock_proc.wait.return_value = 0

        with patch("tracker.interfaces.desktop.runtime._is_windows", return_value=False):
            with patch("tracker.interfaces.desktop.runtime.has_gui_display", return_value=True):
                with patch("tracker.interfaces.desktop.runtime.find_browser_binary", return_value="/usr/bin/google-chrome"):
                    with patch("os.killpg", create=True):
                        with patch("subprocess.run"):
                            with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
                                res = runtime.launch(cfg)
                                self.assertEqual(res, 0)
                                mock_popen.assert_called_once()
                                self.assertTrue(mock_popen.call_args[1].get("start_new_session"))

    # 12. test_runtime_posix_teardown_handles_timeout_and_errors
    def test_runtime_posix_teardown_handles_timeout_and_errors(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            browser_path="/usr/bin/google-chrome",
        )

        mock_proc = MagicMock()
        mock_proc.pid = 54321

        def _stop_on_poll():
            runtime.stop()
            return None

        mock_proc.poll.side_effect = _stop_on_poll
        mock_proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="chrome", timeout=3.0),
            0,
        ]

        with patch("tracker.interfaces.desktop.runtime._is_windows", return_value=False):
            with patch("tracker.interfaces.desktop.runtime.has_gui_display", return_value=True):
                with patch("tracker.interfaces.desktop.runtime.find_browser_binary", return_value="/usr/bin/google-chrome"):
                    with patch("subprocess.Popen", return_value=mock_proc):
                        with patch("os.killpg", side_effect=[ProcessLookupError, None], create=True):
                            res = runtime.launch(cfg)
                            self.assertEqual(res, 0)
                            mock_proc.kill.assert_called()

    # 13. test_runtime_windows_teardown_handles_taskkill_failure
    def test_runtime_windows_teardown_handles_taskkill_failure(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            browser_path="C:\\Chrome\\chrome.exe",
        )

        mock_proc = MagicMock()
        mock_proc.pid = 9999

        def _stop_on_poll():
            runtime.stop()
            return None

        mock_proc.poll.side_effect = _stop_on_poll
        mock_proc.wait.return_value = 0

        with patch("tracker.interfaces.desktop.runtime._is_windows", return_value=True):
            with patch("tracker.interfaces.desktop.runtime.has_gui_display", return_value=True):
                with patch("tracker.interfaces.desktop.runtime.find_browser_binary", return_value="C:\\Chrome\\chrome.exe"):
                    with patch("subprocess.Popen", return_value=mock_proc):
                        with patch("subprocess.run", side_effect=FileNotFoundError):
                            res = runtime.launch(cfg)
                            self.assertEqual(res, 0)
                            mock_proc.kill.assert_called_once()

    # 14. test_runtime_headless_linux_skips_text_browser
    def test_runtime_headless_linux_skips_text_browser(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
        )

        printed = []

        def _stop_on_ready(*args, **kwargs):
            msg = " ".join(str(a) for a in args)
            printed.append(msg)
            if "Ctrl+C" in msg:
                runtime.stop()

        with patch("tracker.interfaces.desktop.runtime.has_gui_display", return_value=False):
            with patch("webbrowser.open_new") as mock_wb:
                with patch("builtins.print", side_effect=_stop_on_ready):
                    res = runtime.launch(cfg)
                    self.assertEqual(res, 0)
                    mock_wb.assert_not_called()
                    self.assertTrue(any("headless environment detected" in line for line in printed))

    # 15. test_runtime_fallback_webbrowser_gui
    def test_runtime_fallback_webbrowser_gui(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
        )

        with patch("tracker.interfaces.desktop.runtime.has_gui_display", return_value=True):
            with patch("tracker.interfaces.desktop.runtime.find_browser_binary", return_value=None):
                with patch("webbrowser.open_new", side_effect=lambda _url: runtime.stop()) as mock_wb:
                    res = runtime.launch(cfg)
                    self.assertEqual(res, 0)
                    mock_wb.assert_called_once()

    # 16. test_runtime_no_browser_mode
    def test_runtime_no_browser_mode(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            no_browser=True,
        )

        printed = []

        def _stop_on_ready(*args, **kwargs):
            msg = " ".join(str(a) for a in args)
            printed.append(msg)
            if "Ctrl+C" in msg:
                runtime.stop()

        with patch("tracker.interfaces.desktop.runtime.find_browser_binary") as mock_find:
            with patch("builtins.print", side_effect=_stop_on_ready):
                res = runtime.launch(cfg)
                self.assertEqual(res, 0)
                mock_find.assert_not_called()
                self.assertTrue(any("no-browser mode" in line for line in printed))

    # 17. test_cli_desktop_subcommand_parsing
    def test_cli_desktop_subcommand_parsing(self):
        parser = build_parser()
        args = parser.parse_args(["desktop", "--width", "1024", "--height", "768", "--port", "8888", "--no-browser"])
        self.assertEqual(args.command, "desktop")
        self.assertEqual(args.width, 1024)
        self.assertEqual(args.height, 768)
        self.assertEqual(args.port, 8888)
        self.assertTrue(args.no_browser)

    # 18. test_desktop_main_entrypoint
    def test_desktop_main_entrypoint(self):
        with patch("tracker.interfaces.cli.app._run_desktop", return_value=0) as mock_run:
            ret = main(["desktop", "--no-browser"])
            self.assertEqual(ret, 0)
            mock_run.assert_called_once()

    # 19. test_runtime_profile_cleanup_retry_transient_lock
    def test_runtime_profile_cleanup_retry_transient_lock(self):
        profile_dir = self.base_dir / "locked-profile"
        profile_dir.mkdir()
        locked_file = profile_dir / "lock.txt"
        locked_file.write_text("lock")

        call_count = 0
        orig_rmtree = shutil.rmtree

        def flake_rmtree(path, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise PermissionError("File locked by background crashpad handler")
            return orig_rmtree(path, *args, **kwargs)

        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            browser_path="/usr/bin/google-chrome",
            no_browser=False,
        )

        mock_proc = MagicMock()
        mock_proc.pid = 4321
        mock_proc.poll.return_value = 0  # Window closed immediately
        mock_proc.wait.return_value = 0

        with patch("tracker.interfaces.desktop.runtime._is_windows", return_value=False):
            with patch("tracker.interfaces.desktop.runtime.has_gui_display", return_value=True):
                with patch("tracker.interfaces.desktop.runtime.find_browser_binary", return_value="/usr/bin/google-chrome"):
                    with patch("os.killpg", create=True):
                        with patch("subprocess.run"):
                            with patch("subprocess.Popen", return_value=mock_proc):
                                with patch("tracker.interfaces.desktop.runtime.allocate_profile_directory", return_value=str(profile_dir)):
                                    with patch("shutil.rmtree", side_effect=flake_rmtree):
                                        res = runtime.launch(cfg)
                                        self.assertEqual(res, 0)
                                        self.assertGreaterEqual(call_count, 2)

    # 20. test_runtime_signal_restoration_deferred_and_robust
    def test_runtime_signal_restoration_deferred_and_robust(self):
        runtime = DesktopRuntime()
        cfg = DesktopWindowConfig(
            port=0,
            db_path=str(self.base_dir / "test.db"),
            brain_dir=str(self.base_dir / "brain"),
            no_browser=True,
        )

        def _stop_on_ready(*args, **kwargs):
            if "Ctrl+C" in " ".join(str(a) for a in args):
                runtime.stop()

        with patch("signal.signal") as mock_signal:
            mock_signal.return_value = None  # Previous handler was non-python / None
            with patch("builtins.print", side_effect=_stop_on_ready):
                res = runtime.launch(cfg)
                self.assertEqual(res, 0)
                # Verify signal restoration mapped None to signal.SIG_DFL
                restoration_calls = [call for call in mock_signal.call_args_list if call[0][1] == signal.SIG_DFL]
                self.assertTrue(len(restoration_calls) > 0)

    # 21. test_safe_resolve_binary_preserves_snap_symlink
    def test_safe_resolve_binary_preserves_snap_symlink(self):
        with patch("os.path.realpath", return_value="/usr/bin/snap"):
            preserved = _safe_resolve_binary("/snap/bin/chromium")
            self.assertEqual(preserved, "/snap/bin/chromium")

        resolved_target = Path("/opt/google/chrome/chrome")
        with patch("os.path.realpath", return_value="/opt/google/chrome/chrome"):
            with patch("pathlib.Path.resolve", return_value=resolved_target):
                resolved = _safe_resolve_binary("/usr/bin/google-chrome")
                self.assertEqual(resolved, str(resolved_target))

    # 22. test_normalize_client_host_and_ipv6
    def test_normalize_client_host_and_ipv6(self):
        self.assertEqual(normalize_client_host(""), "127.0.0.1")
        self.assertEqual(normalize_client_host(" 0.0.0.0 "), "127.0.0.1")
        self.assertEqual(normalize_client_host("::"), "[::1]")
        self.assertEqual(normalize_client_host(" [::] "), "[::1]")
        self.assertEqual(normalize_client_host("::1"), "[::1]")
        self.assertEqual(normalize_client_host("[::1]"), "[::1]")
        self.assertEqual(normalize_client_host(" 127.0.0.1 "), "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
