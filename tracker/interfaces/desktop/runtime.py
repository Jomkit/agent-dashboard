"""Embedded daemon lifecycle, process watcher, and desktop runtime (100% Python stdlib)."""
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

from tracker.adapters.antigravity_adapter import AntigravityTranscriptAdapter
from tracker.adapters.sqlite_store import SqliteSessionStore
from tracker.adapters.sse_broadcaster import StdlibSSEBroadcaster
from tracker.app.engine import Engine
from tracker.interfaces.desktop.browser import (
    allocate_profile_directory,
    build_browser_cmdline,
    find_browser_binary,
    has_gui_display,
    seed_profile_preferences,
)
from tracker.interfaces.web.http_server import DashboardServer
from tracker.ports.desktop import DesktopShellPort, DesktopWindowConfig


def _is_windows() -> bool:
    """Returns True when running on Windows."""
    return sys.platform == "win32" or os.name == "nt"


def normalize_client_host(bind_host: str) -> str:
    """Converts bind addresses (0.0.0.0, ::) into localhost addresses usable by web browsers."""
    cleaned = bind_host.strip()
    if cleaned in ("0.0.0.0", ""):
        return "127.0.0.1"
    if cleaned in ("::", "[::]"):
        return "[::1]"
    if ":" in cleaned and not (cleaned.startswith("[") and cleaned.endswith("]")):
        return f"[{cleaned}]"
    return cleaned


class DesktopRuntime(DesktopShellPort):
    """Zero-dependency runtime implementing DesktopShellPort."""

    def __init__(self):
        self._stop_requested = False

    def stop(self) -> None:
        """Signals the runtime to exit cleanly."""
        self._stop_requested = True

    def launch(self, config: DesktopWindowConfig) -> int:
        self._stop_requested = False
        store = None
        broadcaster = None
        adapter = None
        engine = None
        server = None
        server_thread = None
        proc = None
        pgid = None
        profile_dir = None
        prev_handlers = {}
        stop_requested = False

        client_host = normalize_client_host(config.host)
        # Strip whitespace and square brackets if passed as server host binding
        cleaned_host = config.host.strip()
        server_host = cleaned_host.strip("[]") if cleaned_host not in ("", "0.0.0.0") else cleaned_host

        try:
            # 1. Register signal handlers early if running on main thread
            if threading.current_thread() is threading.main_thread():
                def _signal_handler(signum, frame):
                    nonlocal stop_requested
                    stop_requested = True
                    self._stop_requested = True

                sigs = [signal.SIGINT, signal.SIGTERM]
                if hasattr(signal, "SIGBREAK"):
                    sigs.append(signal.SIGBREAK)

                for sig in sigs:
                    try:
                        prev_handlers[sig] = signal.signal(sig, _signal_handler)
                    except (ValueError, OSError):
                        pass

            # 2. Embedded daemon initialization
            default_db = str(Path.home() / ".local" / "share" / "agent-dashboard" / "dashboard.db")
            db_path = str(Path(config.db_path).expanduser().resolve()) if config.db_path else default_db
            brain_dir = (
                Path(config.brain_dir).expanduser().resolve()
                if config.brain_dir
                else (Path.home() / ".gemini" / "antigravity-cli" / "brain").resolve()
            )

            store = SqliteSessionStore(db_path=db_path)
            broadcaster = StdlibSSEBroadcaster()
            adapter = AntigravityTranscriptAdapter(base_dir=brain_dir)
            engine = Engine(
                adapter=adapter,
                store=store,
                broadcaster=broadcaster,
                poll_interval=config.poll_interval,
            )
            server = DashboardServer(
                host=server_host,
                port=config.port,
                store=store,
                broadcaster=broadcaster,
            )

            engine.start()
            server_thread = threading.Thread(target=server.start, daemon=True)
            server_thread.start()

            bound_port = server.port
            client_url = f"http://{client_host}:{bound_port}"

            # 3. Proxy-bypassing health probe
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            health_url = f"{client_url}/api/health"
            deadline = time.time() + 5.0
            healthy = False

            while time.time() < deadline and not (stop_requested or self._stop_requested):
                if server_thread and not server_thread.is_alive():
                    raise RuntimeError("Dashboard server thread terminated unexpectedly during startup.")
                try:
                    with opener.open(health_url, timeout=0.5) as resp:
                        if resp.status == 200:
                            healthy = True
                            break
                except Exception:
                    time.sleep(0.05)

            if not healthy and not (stop_requested or self._stop_requested):
                raise RuntimeError(f"Dashboard server failed to respond at {health_url} within 5 seconds.")

            # 4. Mode determination & process launch
            if not (stop_requested or self._stop_requested):
                if config.no_browser:
                    print(f"Agent Dashboard running at {client_url} (no-browser mode).")
                    print("Press Ctrl+C to stop.")
                elif not has_gui_display():
                    print(f"Agent Dashboard running at {client_url} (headless environment detected, browser skipped).")
                    print("Press Ctrl+C to stop.")
                else:
                    browser_bin = find_browser_binary(config)
                    if browser_bin:
                        profile_dir = allocate_profile_directory(browser_bin)
                        seed_profile_preferences(profile_dir)
                        cmd = build_browser_cmdline(browser_bin, client_url, profile_dir, config)

                        print(f"Starting standalone app window via {browser_bin}...")
                        if not _is_windows():
                            proc = subprocess.Popen(
                                cmd,
                                start_new_session=True,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            pgid = proc.pid
                        else:
                            creation_flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                            proc = subprocess.Popen(
                                cmd,
                                creationflags=creation_flag,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                    else:
                        print("No Chromium-family browser found. Opening system default browser...")
                        try:
                            webbrowser.open_new(client_url)
                        except Exception:
                            pass
                        print(f"Dashboard running at {client_url}. Press Ctrl+C to stop.")

            # 5. Non-blocking wait loop
            while not (stop_requested or self._stop_requested):
                if proc is not None:
                    ret = proc.poll()
                    if ret is not None:
                        # Standalone window closed by user
                        break
                time.sleep(0.05)

        finally:
            # Step 1: Process-tree termination & child reaping
            if proc is not None:
                try:
                    if not _is_windows():
                        target_pgid = pgid if pgid else proc.pid
                        try:
                            os.killpg(target_pgid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass

                        try:
                            proc.wait(timeout=3.0)
                        except (subprocess.TimeoutExpired, OSError):
                            try:
                                os.killpg(target_pgid, signal.SIGKILL)
                            except (ProcessLookupError, PermissionError, OSError):
                                pass
                            try:
                                proc.kill()
                            except OSError:
                                pass
                            try:
                                proc.wait(timeout=1.0)
                            except (subprocess.TimeoutExpired, OSError):
                                pass
                    else:
                        try:
                            res = subprocess.run(
                                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=5.0,
                            )
                            if res.returncode != 0 and proc.poll() is None:
                                proc.kill()
                        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
                            try:
                                proc.kill()
                            except OSError:
                                pass
                        try:
                            proc.wait(timeout=2.0)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                except Exception:
                    pass

            # Step 2: Daemon teardown (individually guarded)
            if server is not None:
                try:
                    if server_thread is not None and server_thread.is_alive():
                        server.stop()
                    else:
                        server.close()
                except Exception:
                    pass
            if server_thread is not None:
                try:
                    if server_thread.is_alive():
                        server_thread.join(timeout=2.0)
                except Exception:
                    pass
            if engine is not None:
                try:
                    engine.stop()
                except Exception:
                    pass
            if broadcaster is not None:
                try:
                    broadcaster.shutdown()
                except Exception:
                    pass
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass

            # Step 3: Profile cleanup with backoff retry
            if profile_dir is not None and os.path.isdir(profile_dir):
                def _clean_readonly(func, path, exc):
                    mode = stat.S_IWRITE if _is_windows() else stat.S_IRWXU
                    try:
                        os.chmod(path, mode)
                    except OSError:
                        pass
                    # Let func(path) raise on failure to drive the retry loop
                    func(path)

                for attempt in range(5):
                    try:
                        if sys.version_info >= (3, 12):
                            shutil.rmtree(profile_dir, onexc=_clean_readonly)
                        else:
                            shutil.rmtree(profile_dir, onerror=_clean_readonly)
                        break
                    except Exception:
                        if attempt < 4:
                            time.sleep(0.1 * (2 ** attempt))
                else:
                    try:
                        shutil.rmtree(profile_dir, ignore_errors=True)
                    except Exception:
                        pass

            # Step 4: Deferred signal restoration
            for sig, prev in prev_handlers.items():
                try:
                    handler = prev if prev is not None else signal.SIG_DFL
                    signal.signal(sig, handler)
                except (TypeError, ValueError, OSError):
                    pass

        return 0
