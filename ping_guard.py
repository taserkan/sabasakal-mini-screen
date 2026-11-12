"""Ping guard: keep Steam off slow Valve relays.

Steam picks one of several relays in a region (SDR) for each CS2 session, and
one relay can be ~10 ms slower than its neighbours (Vienna, 2026-11-12: three
relays at 49 ms, one at 60 ms).  While CS2 is closed this guard measures every
relay of the chosen regions and routes the slow ones to the loopback
interface, so Steam cannot reach them and settles on a fast one.  This works
with the Windows firewall switched off.

Safety:
* only addresses from Valve's own relay list are ever routed;
* routes go to the active store only: a reboot drops them;
* at least ``KEEP_OPEN`` relays stay open in every region;
* nothing changes while the game runs;
* switching the guard off, or quitting the app, removes every route it added.
"""
from __future__ import annotations

import ctypes
import ipaddress
import json
import socket
import struct
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

CONFIG_URL = "https://api.steampowered.com/ISteamApps/GetSDRConfig/v1/?appid=730"
REGIONS = {
    "vie": "Viyana", "fra": "Frankfurt", "waw": "Varşova", "ams": "Amsterdam",
    "par": "Paris", "lhr": "Londra", "sto": "Stockholm", "mad": "Madrid",
}
DEFAULT_REGIONS = ("vie",)
INTERVAL = 30 * 60          # seconds between measurements while the game is closed
THRESHOLD_MS = 8.0          # slower than the region's best by more than this: routed away
KEEP_OPEN = 2
PINGS = 5
LOOPBACK_INTERFACE = "1"    # Windows' loopback pseudo-interface index
CREATE_NO_WINDOW = 0x08000000


@dataclass
class Relay:
    ip: str
    ms: float | None        # average round trip; None when it did not answer
    blocked: bool = False


@dataclass
class RegionResult:
    code: str
    relays: list[Relay] = field(default_factory=list)

    @property
    def name(self) -> str:
        return REGIONS.get(self.code, self.code)


def decide(relays: list[tuple[str, float | None]], threshold: float = THRESHOLD_MS,
           keep: int = KEEP_OPEN) -> set[str]:
    """Addresses to route away: slower than best + threshold, keeping ``keep`` open."""
    reachable = sorted((ms, ip) for ip, ms in relays if ms is not None)
    if len(reachable) <= keep:
        return set()
    best = reachable[0][0]
    open_ips = [ip for ms, ip in reachable if ms <= best + threshold]
    for _ms, ip in reachable:
        if len(open_ips) >= keep:
            break
        if ip not in open_ips:
            open_ips.append(ip)
    return {ip for _ms, ip in reachable if ip not in open_ips}


def relays_by_region(config: dict, codes) -> dict[str, list[str]]:
    pops = (config or {}).get("pops") or {}
    out = {}
    for code in codes:
        ips = []
        for relay in (pops.get(code) or {}).get("relays") or []:
            ip = relay.get("ipv4") if isinstance(relay, dict) else None
            try:
                if ip and ipaddress.ip_address(ip).version == 4 and ipaddress.ip_address(ip).is_global:
                    ips.append(ip)
            except ValueError:
                continue
        if ips:
            out[code] = ips
    return out


# ---- system calls ----------------------------------------------------------------
def fetch_config(timeout: float = 10.0) -> dict:
    request = urllib.request.Request(CONFIG_URL, headers={"User-Agent": "Sabasakal-Mini-Screen"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def icmp_ping(ip: str, timeout_ms: int = 1000) -> float | None:
    """One ICMP echo through iphlpapi (needs no raw socket); round trip in ms."""
    iphlpapi = ctypes.windll.iphlpapi
    iphlpapi.IcmpCreateFile.restype = ctypes.c_void_p
    handle = iphlpapi.IcmpCreateFile()
    if not handle or handle == ctypes.c_void_p(-1).value:
        return None
    try:
        payload = b"sabasakal-ping-32-bytes-payload!"
        reply = ctypes.create_string_buffer(64 + len(payload) + 8)
        address = struct.unpack("<I", socket.inet_aton(ip))[0]
        count = iphlpapi.IcmpSendEcho(ctypes.c_void_p(handle), ctypes.c_uint32(address), payload,
                                      len(payload), None, reply, len(reply), timeout_ms)
        if not count:
            return None
        _address, status, rtt = struct.unpack_from("<III", reply.raw, 0)
        return float(rtt) if status == 0 else None
    finally:
        iphlpapi.IcmpCloseHandle(ctypes.c_void_p(handle))


def measure(ip: str, ping: Callable[[str], float | None] = icmp_ping, count: int = PINGS) -> float | None:
    times = [t for t in (ping(ip) for _ in range(count)) if t is not None]
    if len(times) < (count + 1) // 2:
        return None
    return sum(times) / len(times)


def _netsh(action: str, ip: str) -> bool:
    ipaddress.IPv4Address(ip)  # never pass anything else to netsh
    result = subprocess.run(
        ["netsh", "interface", "ipv4", action, "route", f"{ip}/32", LOOPBACK_INTERFACE, "store=active"],
        capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=15,
    )
    return result.returncode == 0


def route_add(ip: str) -> bool:
    return _netsh("add", ip)


def route_delete(ip: str) -> bool:
    return _netsh("delete", ip)


# ---- the guard -------------------------------------------------------------------
class PingGuard:
    def __init__(
        self,
        settings: Callable[[], dict],
        game_running: Callable[[], bool],
        state_path: Path,
        log: Callable[[str], None] | None = None,
        fetch: Callable[[], dict] = fetch_config,
        ping: Callable[[str], float | None] = icmp_ping,
        add: Callable[[str], bool] = route_add,
        delete: Callable[[str], bool] = route_delete,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._game_running = game_running
        self._state_path = state_path
        self._log = log or (lambda _m: None)
        self._fetch, self._ping, self._add, self._delete = fetch, ping, add, delete
        self._clock = clock
        self._lock = threading.Lock()
        self.blocked: set[str] = set()
        self.results: list[RegionResult] = []
        self.measured_at: float | None = None
        self.error = ""
        self._force = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._clear_stale()

    # ---- settings
    def enabled(self) -> bool:
        return bool(self._settings().get("ping_guard", False))

    def regions(self) -> list[str]:
        chosen = self._settings().get("ping_guard_regions") or list(DEFAULT_REGIONS)
        return [code for code in chosen if code in REGIONS]

    def threshold(self) -> float:
        try:
            return max(3.0, min(30.0, float(self._settings().get("ping_guard_threshold", THRESHOLD_MS))))
        except (TypeError, ValueError):
            return THRESHOLD_MS

    def request_measure(self) -> None:
        self._force = True

    # ---- one step
    def tick(self) -> None:
        if not self.enabled():
            if self.blocked:
                self.clear()
                self._log("ping guard: off, all routes removed")
            return
        if self._game_running():
            return  # never change routes during a match
        due = self.measured_at is None or self._clock() - self.measured_at >= INTERVAL
        if due or self._force:
            self._force = False
            self.run_cycle()

    def run_cycle(self) -> None:
        try:
            config = self._fetch()
        except Exception as exc:  # network down: keep the current routes
            self.error = "Valve sunucu listesi alınamadı"
            self._log(f"ping guard: relay list failed: {type(exc).__name__}")
            self.measured_at = self._clock()
            return
        regions = relays_by_region(config, self.regions())
        self.clear()  # measure every relay unrouted
        results, wanted = [], set()
        for code, ips in regions.items():
            measured = [(ip, measure(ip, self._ping)) for ip in ips]
            slow = decide(measured, self.threshold())
            wanted |= slow
            results.append(RegionResult(code, [Relay(ip, ms, ip in slow) for ip, ms in measured]))
        for ip in sorted(wanted):
            if self._add(ip):
                self.blocked.add(ip)
            else:
                self._log(f"ping guard: route for {ip} failed")
        self._save()
        with self._lock:
            self.results = results
        self.measured_at = self._clock()
        self.error = ""
        if self.blocked:
            self._log(f"ping guard: {len(self.blocked)} slow relay(s) routed away: {', '.join(sorted(self.blocked))}")

    def clear(self) -> None:
        for ip in sorted(self.blocked):
            self._delete(ip)
        self.blocked = set()
        self._save()
        with self._lock:
            for region in self.results:
                for relay in region.relays:
                    relay.blocked = False

    def snapshot(self) -> list[dict]:
        """[{"name", "relays": [(ms, blocked), ...] fastest first}] for the control panel."""
        with self._lock:
            return [
                {"name": region.name,
                 "relays": [(r.ms, r.blocked) for r in sorted(
                     region.relays, key=lambda r: (r.ms is None, r.ms or 0))]}
                for region in self.results
            ]

    # ---- crash safety: routes from a previous run are removed at start
    def _save(self) -> None:
        try:
            self._state_path.write_text(json.dumps({"blocked": sorted(self.blocked)}), encoding="utf-8")
        except OSError:
            pass

    def _clear_stale(self) -> None:
        try:
            stale = json.loads(self._state_path.read_text(encoding="utf-8")).get("blocked") or []
        except (OSError, ValueError, AttributeError):
            return
        for ip in stale:
            try:
                self._delete(str(ip))
            except (ValueError, OSError, subprocess.SubprocessError):
                pass
        self._save()

    # ---- thread
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ping-guard", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None
        self.clear()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                self._log(f"ping guard: tick failed: {type(exc).__name__}: {exc}")
            self._stop.wait(15.0)
