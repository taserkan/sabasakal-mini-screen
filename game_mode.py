"""Game mode: Windows services paused while a game runs.

While cs2.exe runs, chosen services (Chrome Remote Desktop ``chromoting``,
``AnyDesk``) are stopped; they capture the screen and hook input, which is a
suspect for short mouse freezes. Off by default (``game_pause_services``).

Rules:

* only services that are *running* are stopped, and every stopped name is
  written to ``state_path`` before anything else happens;
* the game counts as gone only after ``QUIET_SECONDS`` without the process
  (alt-tab or a short restart never bounces the services);
* the list is started again when the game ends, when the app quits and when
  the app starts (a crash in the middle of a game never leaves them stopped);
* ``sc.exe`` runs hidden (CREATE_NO_WINDOW). The app is built with
  ``uac_admin=True``; without admin rights the stop fails, is logged once and
  nothing else is tried (no UAC prompt is ever raised from here).
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Callable, Iterable

QUIET_SECONDS = 4.0
DEFAULT_SERVICES = ("chromoting", "AnyDesk")


def _hidden() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def run_sc(*args: str) -> tuple[int, str]:
    """Hidden ``sc.exe`` call; returns (exit code, stdout)."""
    result = subprocess.run(
        ["sc.exe", *args], capture_output=True, text=True, timeout=20, creationflags=_hidden(),
    )
    return result.returncode, result.stdout or ""


class ServicePauser:
    def __init__(
        self,
        settings: Callable[[], dict],
        state_path: Path,
        log: Callable[[str], None] | None = None,
        sc: Callable[..., tuple[int, str]] = run_sc,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._state_path = Path(state_path)
        self._log = log or (lambda _m: None)
        self._sc = sc
        self._clock = clock
        self._paused = False
        self._gone_since: float | None = None

    # ---- settings ----------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self._settings().get("game_pause_services", False))

    def names(self) -> list[str]:
        names = self._settings().get("game_services") or DEFAULT_SERVICES
        return [str(name) for name in names if str(name).strip()]

    # ---- state file -----------------------------------------------------------------
    def _read_state(self) -> list[str]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return [str(name) for name in data.get("stopped", [])]
        except (OSError, ValueError, AttributeError):
            return []

    def _write_state(self, names: Iterable[str]) -> None:
        names = list(names)
        try:
            if names:
                self._state_path.parent.mkdir(parents=True, exist_ok=True)
                self._state_path.write_text(json.dumps({"stopped": names}), encoding="utf-8")
            elif self._state_path.exists():
                self._state_path.unlink()
        except OSError as exc:
            self._log(f"game mode: state file failed: {exc}")

    # ---- sc.exe -----------------------------------------------------------------------
    def _is_running(self, name: str) -> bool:
        try:
            code, out = self._sc("query", name)
        except (OSError, subprocess.SubprocessError):
            return False
        return code == 0 and "RUNNING" in out.upper()

    # ---- game edges --------------------------------------------------------------------
    def tick(self, game_running: bool) -> None:
        if game_running:
            self._gone_since = None
            if not self._paused and self.enabled():
                self._pause()
            return
        if not self._paused:
            return
        now = self._clock()
        if self._gone_since is None:
            self._gone_since = now
        if now - self._gone_since >= QUIET_SECONDS:
            self.restore()

    def _pause(self) -> None:
        self._paused = True  # one attempt per game, even if nothing was running
        running = [name for name in self.names() if self._is_running(name)]
        if not running:
            return
        stopped = self._read_state()
        for name in running:
            # Written before the stop: a crash right after still restores it.
            self._write_state(stopped + [name])
            try:
                code, _out = self._sc("stop", name)
            except (OSError, subprocess.SubprocessError) as exc:
                code = -1
                self._log(f"game mode: stop {name} failed: {type(exc).__name__}")
            if code in (0, 1062):
                stopped.append(name)
                self._log(f"game mode: {name} stopped")
            else:
                self._write_state(stopped)
                self._log(f"game mode: {name} not stopped (sc exit {code}; admin rights?)")

    def restore(self) -> list[str]:
        """Start every service this app stopped (also leftovers of a crash)."""
        self._paused = False
        self._gone_since = None
        names = self._read_state()
        failed = []
        for name in names:
            try:
                code, _out = self._sc("start", name)
            except (OSError, subprocess.SubprocessError):
                code = -1
            # 1056 = already running.
            if code in (0, 1056):
                self._log(f"game mode: {name} started again")
            else:
                failed.append(name)
                self._log(f"game mode: start {name} failed (sc exit {code})")
        self._write_state(failed)
        return [name for name in names if name not in failed]
