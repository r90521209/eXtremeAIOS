"""Launcher of the live demo: ``python -m aios.console.demo_start [--data-root D] [--port N] [--browser EXE]``.

Spec: docs/specs/ops-console.md sections 5.6 and 5.19; the shortcut is ``demo/start-demo.cmd``. It checks what it
needs, starts the console in demo mode on its own data root (never inside the repository's ``var/``), opens the product
page and the operator console in two browser windows with a browser profile of this start, and stops everything when
both windows are closed, or on Ctrl+C, SIGTERM, SIGHUP or (Windows) when its own window is closed.

Exit codes: 0 stopped as asked; 1 the browser did not stay up; 2 refused to start (the reason is printed).

The demo token goes to the browser's command line only: it is never printed, logged or written by this module.

Only the standard library and stdlib-only modules are imported at the top, so that a missing package can be named.
"""

from __future__ import annotations

import argparse
import errno
import importlib
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aios.common.context import DATA_ROOT_NAME, REPO_ROOT

if TYPE_CHECKING:  # it needs PyYAML: at run time imported after the package check
    from aios.common.filelock import FileLock

__all__ = ["main"]

TENANT = "demo-tw-mfg"  # the only tenant with demo scripts (``mcp_agent.TENANT``)
BROWSER_ENV = "AIOS_BROWSER_BIN"
CLAUDE_ENV = "AIOS_CLAUDE_BIN"  # as ``aios.dispatcher.launch``
PACKAGES = ("yaml", "jsonschema", "mcp")
BROWSER_FLAGS = ("--no-first-run", "--no-default-browser-check", "--disable-background-mode", "--disable-extensions",
                 "--disable-sync")  # fmt: skip
LOCK_NAME = "launcher"  # <data root>/launcher.lock: held for the whole life; the OS releases it when we die
PROFILE_WAIT = 15.0  # seconds for the browser to take its profile before the second window is asked for
EARLY_EXIT = 10.0  # a first browser process that ends sooner may have handed over to a relaunched one
RELAUNCH_GRACE = 3.0  # how long a relaunched browser has to take the profile
CLOSE_WAIT = 20.0  # Windows: how long the close handler holds the process while everything stops
EXIT_BROWSER, EXIT_REFUSED = 1, 2


class Refused(Exception):
    """The demo cannot start; the message says what is missing and what to do (for the screen)."""


def _say(text: str) -> None:
    try:
        print(text, flush=True)
    except OSError:
        pass  # the terminal is gone (SIGHUP, closed window): stopping goes on


# --- the checks before anything is written or opened -------------------------------------------


def _check_packages() -> None:
    missing = []
    for name in PACKAGES:
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    if missing:
        raise Refused(f"缺少 Python 套件：{'、'.join(missing)}。請在儲存庫根目錄執行：\n"
                      f'"{sys.executable}" -m pip install -r requirements.txt')


def _default_root() -> Path:
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "AIOS-demo"
    return Path.home() / ".local" / "share" / "aios-demo"


def _data_root(given: str | None) -> Path:
    root = (Path(given).expanduser() if given else _default_root()).resolve()
    runtime = (REPO_ROOT / DATA_ROOT_NAME).resolve()
    if any(path.resolve().is_relative_to(runtime) for path in (root, root / TENANT)):
        raise Refused(f"示範資料目錄不能放在儲存庫的 {runtime} 之內。請用 --data-root 指定別的資料夾，或不要指定。")
    return root


def _registry_paths(name: str) -> list[str]:
    """Windows: where ``App Paths`` says the program is."""
    if sys.platform != "win32":
        return []
    import winreg

    found = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            found.append(winreg.QueryValue(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}"))
        except OSError:
            continue
    return found


def _browser_candidates() -> list[str]:
    """Edge, then Chrome."""
    if os.name != "nt":
        names = ("microsoft-edge", "microsoft-edge-stable", "google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser")  # fmt: skip
        return [found for name in names if (found := shutil.which(name))]
    folders = [os.environ.get(key) for key in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
    candidates = []
    for parts, name in ((("Microsoft", "Edge", "Application"), "msedge.exe"),
                        (("Google", "Chrome", "Application"), "chrome.exe")):  # fmt: skip
        candidates += [str(Path(folder, *parts, name)) for folder in folders if folder]
        candidates += [path.strip('"') for path in _registry_paths(name)]
    return candidates


def _find_browser(given: str | None) -> str:
    """The browser named by ``--browser`` or ``AIOS_BROWSER_BIN``, else Edge, else Chrome."""
    chosen = given or os.environ.get(BROWSER_ENV)
    if chosen:
        if Path(chosen).is_file():
            return str(Path(chosen).resolve())
        if found := shutil.which(chosen):
            return found
        raise Refused(f"找不到瀏覽器：指定的「{chosen}」不存在。請改正 --browser 或 {BROWSER_ENV}，或拿掉它讓系統自己找。")
    for candidate in _browser_candidates():
        if Path(candidate).is_file():
            return candidate
    raise Refused("找不到瀏覽器。請安裝 Microsoft Edge 或 Google Chrome，或用 --browser 指定瀏覽器的執行檔。")


def _has_claude() -> bool:
    chosen = os.environ.get(CLAUDE_ENV) or shutil.which("claude")
    return bool(chosen) and (Path(chosen).is_file() or shutil.which(chosen) is not None)


def _take_data_root(root: Path) -> FileLock:
    """Create the data root and hold its lock; only one launcher works on a data root."""
    from aios.common.filelock import FileLock, LockTimeout

    try:
        root.mkdir(parents=True, exist_ok=True)
        lock = FileLock(root / LOCK_NAME, timeout=0)
        lock.acquire()
    except LockTimeout as exc:
        raise Refused(f"示範系統已經在執行（資料目錄：{root}），不啟動第二份。請使用已經開著的兩個視窗；"
                      "找不到視窗時，先關掉原本的啟動視窗，再重新啟動。") from exc
    except OSError as exc:
        raise Refused(f"無法使用資料目錄 {root}（{type(exc).__name__}）。請用 --data-root 指定可寫入的資料夾。") from exc
    return lock


def _port_busy(port: int) -> Refused:
    return Refused(f"連接埠 {port} 已被其他程式占用。請關掉占用它的程式，或啟動時加上 --port 指定別的連接埠。")


def _check_port(port: int) -> None:
    if port == 0:
        return
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)  # exists on Windows only
        # Elsewhere as the server itself binds: a port in TIME_WAIT is free.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR if exclusive is None else exclusive, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as exc:
            raise _port_busy(port) from exc


def _configured_port() -> int:
    import yaml

    config = yaml.safe_load((REPO_ROOT / "config" / "runtime" / "console.yaml").read_text(encoding="utf-8"))
    return int((config.get("server") or {}).get("port", 8787))


# --- the browser -------------------------------------------------------------------------------


class Browser:
    """The two app windows of one browser profile. The process of the first call lives as long as a window does."""

    def __init__(self, executable: str, profile: Path) -> None:
        self.command = [sys.executable, executable] if executable.endswith(".py") else [executable]
        self.profile = profile
        self._procs: list[subprocess.Popen[str]] = []
        self._started = 0.0
        self._ended: float | None = None
        self._taken_over = False

    def _launch(self, url: str) -> None:
        group: dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                                 else {"start_new_session": True})  # fmt: skip
        # No output is kept: a browser may repeat its command line, which carries the token.
        self._procs.append(subprocess.Popen(
            [*self.command, f"--user-data-dir={self.profile}", *BROWSER_FLAGS, f"--app={url}"], text=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **group))  # fmt: skip

    def open(self, first: str, second: str, stop: Stop) -> None:
        """Start the browser with ``first``; once it holds its profile, hand ``second`` over to it."""
        self._started = time.monotonic()
        self._launch(first)
        while not stop.is_set() and self.running() and self._holder() is None:
            if time.monotonic() - self._started >= PROFILE_WAIT:
                break
            stop.wait(0.1)
        if not stop.is_set() and self.running():
            self._launch(second)

    def _holder(self) -> int | None:
        """The process that holds the profile (0: held, id unknown); ``None``: nobody."""
        if os.name == "nt":
            return 0 if (self.profile / "lockfile").exists() else None  # deleted when its holder ends
        try:
            pid = int(os.readlink(self.profile / "SingletonLock").rsplit("-", 1)[1])  # "<host>-<pid>"
            os.kill(pid, 0)
        except (OSError, ValueError, IndexError):
            return None
        return pid

    def running(self) -> bool:
        """A window is still open."""
        if self._procs[0].poll() is None:
            return True
        if self._ended is None:
            self._ended = time.monotonic()
        if self._ended - self._started >= EARLY_EXIT:
            return False
        # It ended at once: a browser that relaunched itself keeps the profile, so its lock is watched instead.
        if self._holder() is not None:
            self._taken_over = True
            return True
        return not self._taken_over and time.monotonic() - self._ended < RELAUNCH_GRACE

    def close(self) -> None:
        """End the browser processes that still run."""
        from aios.dispatcher.preflight import _kill_tree

        if not self._procs:
            return
        holder = self._holder()
        for proc in self._procs:
            _kill_tree(proc)
        if holder and os.name != "nt":  # a relaunched browser that left the group of the first process
            try:
                os.kill(holder, signal.SIGKILL)
            except OSError:
                pass


def _remove(directory: Path) -> None:
    """The profile of this start; a browser that just ended may still hold files for a moment."""
    for _ in range(20):
        shutil.rmtree(directory, ignore_errors=True)
        if not directory.exists():
            return
        time.sleep(0.25)
    _say(f"瀏覽器的暫時目錄沒有刪乾淨，請手動刪除：{directory}")


# --- stopping ----------------------------------------------------------------------------------


class Stop:
    """Asked to stop. Set from signal handlers, so without a lock: ``threading.Event`` can deadlock there."""

    def __init__(self) -> None:
        self._set = False

    def set(self) -> None:
        self._set = True

    def is_set(self) -> bool:
        return self._set

    def wait(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while not self._set and (left := deadline - time.monotonic()) > 0:
            time.sleep(min(left, 0.1))
        return self._set


def _install_stop_handlers(stop: Stop, done: threading.Event,
                           at_once: Callable[[], None]) -> Any:  # fmt: skip
    """Ctrl+C, SIGTERM, SIGHUP and (Windows) Ctrl+Break and closing the window ask for a stop."""
    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, lambda *_: stop.set())
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    routine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def handle(event: int) -> bool:
        if event not in (2, 5, 6):  # close, logoff, shutdown; Ctrl+C and Ctrl+Break arrive as signals
            return False
        stop.set()
        try:
            at_once()  # first what spends money: the system ends this process after a few seconds
        finally:
            done.wait(CLOSE_WAIT)  # the process ends when this returns
        return True

    handler = routine(handle)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
    return handler  # must stay referenced


def _kill_children_with_us() -> Any:
    """Windows: a job that ends every process we start when we end, however we end (also a hard kill)."""
    if sys.platform != "win32":
        return None  # elsewhere the children end with their pipes
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]  # fmt: skip

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]  # fmt: skip

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    limits = Extended()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (job
            and kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())):  # fmt: skip
        _say("提醒：無法建立 Windows 工作物件；請用關閉視窗的方式結束，不要從工作管理員強制結束。")
    return job  # never closed: closing it ends us too


# --- the run -----------------------------------------------------------------------------------


def _serve(root: Path, port: int, browser_path: str, claude: bool) -> int:
    """Start the console, open the windows and wait; stop everything on every way out."""
    stop, done = Stop(), threading.Event()
    holder: dict[str, Any] = {}

    def stop_spending() -> None:
        if "service" in holder:
            holder["service"].demo_session.begin_shutdown()

    handlers = (_install_stop_handlers(stop, done, stop_spending), _kill_children_with_us())
    profile: Path | None = None
    browser: Browser | None = None
    try:
        os.environ.update(AIOS_DATA_DIR=str(root), AIOS_TENANT=TENANT, AIOS_MODE="build", PYTHONIOENCODING="utf-8")
        from aios.console.server import ConsoleService, ConsoleStartError

        _say(f"示範系統啟動中（資料目錄：{root}）…")
        try:
            holder["service"] = service = ConsoleService("demo", port=port)
        except ConsoleStartError as exc:
            if stop.is_set():
                return 0
            raise Refused(f"無法啟動主控台：{exc}") from exc
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE)):
                raise _port_busy(port) from exc
            raise Refused(f"無法啟動主控台（{type(exc).__name__}）。") from exc
        service.start()
        if stop.is_set():
            return 0
        address = f"http://127.0.0.1:{service.port}"
        token = service.demo_token
        profile = Path(tempfile.mkdtemp(prefix="aios-demo-browser-"))
        browser = Browser(browser_path, profile)
        try:
            browser.open(f"{address}/#demo={token}", f"{address}/console#demo={token}", stop)
        except OSError as exc:
            _say(f"無法啟動瀏覽器（{type(exc).__name__}）：{browser_path}")
            return EXIT_BROWSER
        if not stop.is_set():
            if not browser.running():
                _say("瀏覽器啟動後立刻結束，沒有開出視窗。請確認瀏覽器可以正常開啟，再重新啟動。")
                return EXIT_BROWSER
            _say(f"示範系統已啟動：{address}")
            _say("已開啟兩個視窗：產品畫面與操控台。兩個視窗都關掉（或關掉這個啟動視窗），系統就停止。")
            if claude:
                _start_dispatcher(service)
        while not stop.wait(0.2) and browser.running():
            pass
        return 0
    finally:
        # The order matters: what spends money first, then the service, the browser and its profile.
        _say("正在停止…")
        try:
            try:
                stop_spending()
            finally:
                if "service" in holder:
                    holder["service"].close()
        finally:
            if browser is not None:
                browser.close()
            if profile is not None:
                _remove(profile)
            _say("已停止。")
            done.set()
            del handlers


def _start_dispatcher(service: Any) -> None:
    """The preflight takes a minute or two: done now, the first real-agent case does not wait for it."""
    try:
        if not service.demo_session.start_dispatcher():
            _say("資料中有沒有處理者標記的開啟中案件，派工程式先不啟動（開第一件真實 Agent 案件時才啟動）。")
    except Exception as exc:  # noqa: BLE001 - class only; the first real-agent case tries again
        _say(f"派工程式沒有先啟動（{type(exc).__name__}）；開第一件真實 Agent 案件時會再試。")


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # a redirected stream on Windows would not take Chinese
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="python -m aios.console.demo_start", description="啟動示範系統。")
    parser.add_argument("--data-root", help="示範資料的根目錄（預設在使用者目錄之下）")
    parser.add_argument("--port", type=int, help="主控台的連接埠（預設見 config/runtime/console.yaml；0 表示任意空埠）")
    parser.add_argument("--browser", help=f"瀏覽器執行檔（預設 ${BROWSER_ENV}，再來 Edge、Chrome）")
    args = parser.parse_args(argv)
    if args.port is not None and not 0 <= args.port <= 65535:
        parser.error("--port 必須在 0 到 65535 之間")  # exit 2
    lock: FileLock | None = None
    try:
        _check_packages()
        root = _data_root(args.data_root)
        browser = _find_browser(args.browser)
        claude = _has_claude()
        if not claude:
            _say("提醒：找不到 claude。仍會啟動，腳本案件照常；只有「真實 Agent」的案件不能用。")
        port = _configured_port() if args.port is None else args.port
        if root.is_dir():  # first, so that a second double click is told that the demo runs, not that its port is taken
            lock = _take_data_root(root)
        _check_port(port)
        if lock is None:
            lock = _take_data_root(root)
        return _serve(root, port, browser, claude)
    except Refused as exc:
        _say(f"無法啟動：{exc}")
        return EXIT_REFUSED
    finally:
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())
