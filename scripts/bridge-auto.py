#!/usr/bin/env python3
"""Auto-connect resident bridge: supply only the phone's overlay IP.

One hard prerequisite (Apple's trust model, not a bridge limitation):
the phone must have completed a one-time Xcode pairing with THIS Mac —
over USB or while on the same Wi-Fi, with Trust tapped and passcode entered.
This script cannot create that trust, and a pairing held by another Mac does
not transfer. A phone that has never paired anywhere cannot be reached this
way at all: its Developer Mode setting is not even shown until pairing is
initiated. See references/first-time-setup.md.

After that one-time step, this resident service needs only the overlay address
(Tailscale / tailnet or any routed IPv4/IPv6 that reaches the phone) and does
the rest itself:

  * probes the phone's control port to confirm it is alive
  * publishes the Bonjour proxy record while the control port is reachable
  * lays the control relay and follows iOS 27's per-session tunnel-port drift
    (endpoint re-drifts ~every 33s, port counter +1), prefetching the next
    few ports so a relay is listening before remotepairingd connects
  * reaps idle relays, so the process count stays in the low tens instead of
    the fixed 1006 that bridge.py's static port range spawns

Environment:
  PHONE        required — the phone's overlay address (IPv4 or IPv6)
  CONTROL_PORT optional — phone's Bonjour SRV port (default 49152)
  BONJOUR_SSH_HOST / DEVICE_UDID
               optional — trusted Mac on the phone's LAN and its paired iPhone UDID
  LOCAL_IP     optional — override the LAN IPv4 to bind and advertise on
  PREFETCH     optional — ports to pre-lay ahead of the drift (default 8)
  IDLE_TTL     optional — reap idle relays after N seconds (default 600)
  CLEAN_INTERVAL optional — reap sweep cadence (default 60)
  RP_INSTANCE / RP_AUTHTAG / RP_HOSTNAME
               optional — override the generated Bonjour identity with real
                          values captured from the phone if you have them

The generated identity is the empirically uncertain part: an already-paired
phone authenticated through a stale, fabricated authTag during testing, which
suggests the TXT values are not cryptographically bound for a paired peer. If
authentication fails with generated values, capture the phone's real TXT and
set RP_INSTANCE / RP_AUTHTAG.
"""
import asyncio
from datetime import datetime
import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from typing import NamedTuple


try:
    CONTROL_PORT = int(os.environ.get("CONTROL_PORT", "49152"))
except ValueError:
    raise SystemExit("CONTROL_PORT must be an integer from 1 to 65535") from None
if not 1 <= CONTROL_PORT <= 65535:
    raise SystemExit("CONTROL_PORT must be an integer from 1 to 65535")
MIN_PORT, MAX_PORT = 49152, 65535
PREFETCH = int(os.environ.get("PREFETCH", "8"))
IDLE_TTL = float(os.environ.get("IDLE_TTL", "600"))
CLEAN_INTERVAL = float(os.environ.get("CLEAN_INTERVAL", "60"))
HEALTH_INTERVAL = 10.0
HEARTBEAT_INTERVAL = float(os.environ.get("HEARTBEAT_INTERVAL", "300"))
POLL_INTERVAL = 15.0
POLL_DOWN_INTERVAL = float(os.environ.get("POLL_DOWN_INTERVAL", "60"))
BOOTSTRAP_RETRY = 20.0
RECOVERY_RENEW_DELAY = float(os.environ.get("RECOVERY_RENEW_DELAY", "120"))
POLL_LOOKBACK_START = 30
POLL_LOOKBACK_MAX = 600
TUNNEL_BANDS = [(49800, 50000), (55000, 55300)]
# remotepairingd does not re-discover a Bonjour record that stays up: once a
# control channel is invalidated (phone Wi-Fi switch, daemon restart) it waits
# for a fresh browse event. Renewing the record supplies one. Tunnels are
# established on demand, so idle devices emit no endpoint events. Renew only
# once when observed tunnel activity becomes quiet; new activity rearms it.
TUNNEL_QUIET_TTL = float(os.environ.get("TUNNEL_QUIET_TTL", "300"))
# A renew that fails to bring the tunnel back must not permanently disable the
# watchdog: had_tunnel stays false until the next endpoint event, so without a
# retry the daemon can wait forever for a browse event a quiet record never
# generates. After RENEW_RETRY seconds without recovery the loop renews again,
# periodically until the tunnel returns. A device that has never had a tunnel
# still never triggers (last_renew_time stays 0).
RENEW_RETRY = float(os.environ.get("RENEW_RETRY", "600"))
# A bridge that starts while the phone is already gone, or while the daemon is
# in backoff, can live its whole life without a single tunnel endpoint event:
# had_tunnel stays false and last_renew_time stays 0, so neither the quiet
# watchdog nor RENEW_RETRY above ever fires. remotepairingd, having given up,
# then waits forever for a browse event a record that stays published never
# generates. When the control port has been reachable this long without any
# endpoint at all, renew the advert anyway to wake the daemon back up — gated
# on reachability so an unreachable or unpaired device is not hammered, and
# throttled by RENEW_RETRY.
IDLE_RENEW_TTL = float(os.environ.get("IDLE_RENEW_TTL", "1800"))


def _local_lan_ipv4() -> str:
    """Primary IPv4 of the interface that carries the default route.

    The Bonjour proxy and the relays must be published on an address the Mac
    itself can listen on; the phone's overlay address is only the relay target.
    """
    route = subprocess.run(
        ["route", "-n", "get", "default"],
        capture_output=True, text=True).stdout
    match = re.search(r"interface:\s*(\S+)", route)
    iface = match.group(1) if match else "en0"
    out = subprocess.run(
        ["ifconfig", iface], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "inet " in line and "inet6" not in line:
            return line.split()[1]
    raise SystemExit(f"No IPv4 on default-route interface {iface}; set LOCAL_IP")


def _random_auth_tag() -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(alphabet[b & 61] for b in os.urandom(8))


LOG_MAX_BYTES = int(os.environ.get("LOG_MAX_BYTES", str(10 * 1024 * 1024)))
LOG_PATH = os.environ.get("LOG_PATH") or None  # set when stdout is a file


def log(msg: str) -> None:
    """Own state lines carry a timestamp; socat's per-connection notices do
    not, and mixing them made the (month-long) log unreadable for triage."""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def rotate_log_if_needed() -> None:
    """launchd never rotates. Without a cap the resident bridge's log grows
    unbounded (observed: ~7M lines / month, mostly socat notices). Copy-truncate,
    NOT rename: launchd holds the original fd open, so a renamed file would keep
    receiving every new line and rotation would do nothing."""
    if not LOG_PATH:
        return
    try:
        if os.path.getsize(LOG_PATH) < LOG_MAX_BYTES:
            return
    except OSError:
        return
    try:
        shutil.copyfile(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "r+") as fh:
            fh.truncate(0)
    except OSError:
        pass


PHONE = os.environ.get("PHONE") or (sys.argv[1] if len(sys.argv) > 1 else "")
if not PHONE:
    raise SystemExit("Set PHONE to the phone's overlay address (or pass it as argv[1])")

LOCAL_IP = os.environ.get("LOCAL_IP") or _local_lan_ipv4()
LOCAL_VERSION = ipaddress.ip_address(LOCAL_IP).version
REMOTE_VERSION = ipaddress.ip_address(PHONE).version
SPOOF_HOSTNAME = os.environ.get("RP_HOSTNAME", f"phone-bridge-{uuid.uuid4().hex[:6]}.local")
RP_INSTANCE = os.environ.get("RP_INSTANCE") or str(uuid.uuid4())
RP_AUTHTAG = os.environ.get("RP_AUTHTAG") or _random_auth_tag()
RP_VER = os.environ.get("RP_VER", "26")
RP_MINVER = os.environ.get("RP_MINVER", "8")
RP_FLAGS = os.environ.get("RP_FLAGS", "0")
BONJOUR_SSH_HOST = os.environ.get("BONJOUR_SSH_HOST")
DEVICE_UDID = os.environ.get("DEVICE_UDID")
if BONJOUR_SSH_HOST and not re.fullmatch(r"[0-9A-Fa-f-]{20,40}", DEVICE_UDID or ""):
    raise SystemExit("BONJOUR_SSH_HOST requires a valid DEVICE_UDID")

ENDPOINT_RE = re.compile(re.escape(LOCAL_IP) + r"(?:%[A-Za-z0-9]+)?:(\d+)")
LOCAL_PORT_RE = re.compile(rf"^{re.escape(LOCAL_IP)}(?:%[A-Za-z0-9]+)?\.(\d+)$")


def relay_command(port: int, protocol: str) -> list[str]:
    # socat's listener address family must match the LOCAL bind, not the
    # remote target: TCP6-LISTEN rejects an IPv4 bind literal outright, so a
    # phone reached over an IPv6 overlay while the Mac advertises IPv4 would
    # fail to start any relay at all.
    target = f"[{PHONE}]:{port}" if REMOTE_VERSION == 6 else f"{PHONE}:{port}"
    if protocol == "TCP":
        target += ",connect-timeout=5"
    # socat's `-d -d` per-connection notices produced ~7M lines/month; the
    # bridge's own relay up/down lines already cover the lifecycle. Bind and
    # runtime failures still reach the log without any verbosity flag.
    return [shutil.which("socat"),
            f"{protocol}{LOCAL_VERSION}-LISTEN:{port},bind={LOCAL_IP},reuseaddr,fork",
            f"{protocol}:{target}"]


class ControlEndpoint(NamedTuple):
    port: int
    hostname: str
    instance: str
    auth_tag: str
    version: str
    min_version: str
    flags: str


def probe_control(port: int) -> bool:
    try:
        with socket.create_connection((PHONE, port), timeout=5):
            return True
    except OSError:
        return False


def _helper_output(command: str) -> str:
    return subprocess.check_output(
        ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
         "-o", "ServerAliveInterval=2", "-o", "ServerAliveCountMax=2",
         "--", BONJOUR_SSH_HOST, command],
        text=True, errors="replace", stderr=subprocess.DEVNULL, timeout=12,
    )


def _helper_dns(*args: str) -> str:
    # dns-sd stays running and buffers its output without a terminal.
    command = shlex.join(["/usr/bin/dns-sd", *args])
    script = f'{command} & pid=$!; sleep 3; kill "$pid"; wait "$pid"; exit 0'
    return _helper_output("/usr/bin/script -q /dev/null /bin/sh -c " + shlex.quote(script))


def _paired_instances(history: str) -> list[str]:
    association = f"to identity associated with udid {DEVICE_UDID}"
    matches = re.findall(
        rf"Resolved bonjour advert ([0-9a-f-]{{36}}) {re.escape(association)}\b",
        history, flags=re.IGNORECASE,
    )
    return list(dict.fromkeys(value.upper() for value in reversed(matches)))


def _discover_paired_instances(visible_instances: set[str]) -> list[str]:
    association = f"to identity associated with udid {DEVICE_UDID}"
    predicate = f'process == "remotepairingd" AND eventMessage CONTAINS[c] "{association}"'
    log_args = ["/usr/bin/log", "show", "--style", "compact", "--predicate", predicate]
    for source, window in (("helper", "10m"), ("local", "2h"), ("helper", "2h"), ("local", "3d")):
        command = [*log_args, "--last", window]
        try:
            if source == "helper":
                history = _helper_output(shlex.join(command))
            else:
                history = subprocess.check_output(
                    command, text=True, errors="replace", stderr=subprocess.DEVNULL, timeout=12,
                )
        except (OSError, subprocess.SubprocessError) as error:
            log(f"[discovery] {source} pairing history ({window}) failed ({type(error).__name__})")
            continue
        instances = [instance for instance in _paired_instances(history) if instance in visible_instances]
        if instances:
            return instances
    return []


def discover_control() -> ControlEndpoint | None:
    if not BONJOUR_SSH_HOST:
        return None
    try:
        zone = _helper_dns("-Z", "_remotepairing._tcp", "local.")
        records = {
            instance.upper(): (int(port), hostname.rstrip("."))
            for instance, port, hostname in re.findall(
                r"^([0-9a-fA-F-]{36})\._remotepairing\._tcp\s+SRV\s+\d+\s+\d+\s+(\d+)\s+([\w.-]+)",
                zone, flags=re.MULTILINE,
            )
            if 1 <= int(port) <= 65535
        }
        if not records:
            return None
        rejected_ports = set()
        for instance in _discover_paired_instances(set(records)):
            port, hostname = records[instance]
            if port in rejected_ports:
                continue
            if not probe_control(port):
                rejected_ports.add(port)
                continue
            record = _helper_dns("-L", instance, "_remotepairing._tcp", "local.")
            resolved = re.search(r"can be reached at (\S+):(\d+) \(interface", record)
            if not resolved or (int(resolved[2]), resolved[1].rstrip(".").lower()) != (port, hostname.lower()):
                continue
            txt = dict(re.findall(r"\b(identifier|authTag|ver|minVer|flags)=([^\s]+)", record))
            if txt.get("identifier", "").upper() == instance and {"authTag", "ver", "minVer", "flags"} <= txt.keys():
                return ControlEndpoint(port, hostname, instance, txt["authTag"], txt["ver"], txt["minVer"], txt["flags"])
    except subprocess.CalledProcessError as error:
        log(f"[discovery] helper query exited with status {error.returncode}")
    except (OSError, subprocess.SubprocessError) as error:
        log(f"[discovery] helper query failed ({type(error).__name__})")
    return None


def tunnel_endpoints(line: str) -> list[tuple[float, int]]:
    try:
        event = json.loads(line)
        timestamp = datetime.fromisoformat(event["timestamp"])
        message = event["eventMessage"]
    except (ValueError, KeyError, TypeError):
        return []
    if timestamp.tzinfo is None or not isinstance(message, str):
        return []
    return [(timestamp.timestamp(), int(match[1])) for match in ENDPOINT_RE.finditer(message)]


class Bridge:
    def __init__(self) -> None:
        self.relays: dict[tuple[int, str], subprocess.Popen] = {}
        self.last_seen: dict[int, float] = {}
        self.last_real = 0.0
        self.last_real_port: int | None = None
        self.prefetched: set[int] = set()
        self.publisher: subprocess.Popen | None = None
        self.log_proc: asyncio.subprocess.Process | None = None
        self.last_tunnel_activity = time.time()
        self.had_tunnel: bool = False
        self.last_renew_time: float = 0.0
        self.stopping = False
        self.control_ok = False
        self.ever_tunnel = False
        self.control_since = 0.0
        self.lookback = POLL_LOOKBACK_MAX
        self.poll_due = 0.0
        self.bootstrap_retry = 0.0
        self.recovery_renew_due = 0.0
        self.control = ControlEndpoint(CONTROL_PORT, SPOOF_HOSTNAME, RP_INSTANCE,
                                       RP_AUTHTAG, RP_VER, RP_MINVER, RP_FLAGS)

    def replace_control(self, endpoint: ControlEndpoint) -> None:
        self.unpublish()
        if (endpoint.port, endpoint.instance.upper(), endpoint.auth_tag) != (
            self.control.port, self.control.instance.upper(), self.control.auth_tag
        ):
            # Old control and data sockets can keep the previous RSD tunnel alive.
            for port in list(self.last_seen):
                self.down(port)
        self.last_real_port = None
        self.control = endpoint
        self.up(endpoint.port)

    def _spawn(self, cmd: list[str]) -> subprocess.Popen:
        return subprocess.Popen(cmd, start_new_session=True)

    @staticmethod
    def _terminate(child: subprocess.Popen,
                   *, sig: int = signal.SIGTERM, timeout: float = 5.0) -> None:
        """Deliver a signal and wait for the tracked child to exit."""
        if child.poll() is not None:
            return
        try:
            child.send_signal(sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except (ProcessLookupError, PermissionError):
                pass
            try:
                child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass

    def _terminate_relay(self, child: subprocess.Popen) -> None:
        # Forked socat workers retain the session created by _spawn.
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        self._terminate(child)

    def up(self, port: int, *, warmup: bool = False) -> None:
        if port != self.control.port and not (MIN_PORT <= port <= MAX_PORT):
            return
        now = time.time()
        self.last_seen[port] = now
        # A relay recorded here may be a zombie: socat can have exited while
        # the dict still holds it, so a naive membership check re-spawns a
        # listener that cannot bind ("Address already in use") forever.
        for protocol in ("TCP", "UDP"):
            child = self.relays.get((port, protocol))
            if child is not None and child.poll() is not None:
                self.relays.pop((port, protocol), None)
        if (port, "TCP") not in self.relays or (port, "UDP") not in self.relays:
            # Preserve a live half of the pair and replace only missing relays.
            self._clear_orphan_listeners(port)
            for protocol in ("TCP", "UDP"):
                if (port, protocol) not in self.relays:
                    self.relays[(port, protocol)] = self._spawn(relay_command(port, protocol))
            log(f"[relay:{'warmup' if warmup else 'dynamic'}] up {port} "
                  f"(TCP+UDP) -> [{PHONE}]:{port}")
            if warmup:
                self.prefetched.add(port)
        if not warmup and port != self.control.port:
            self.prefetched.discard(port)
            self.last_real = now
            self.last_real_port = port
            for nxt in range(port + 1, port + 1 + PREFETCH):
                self.up(nxt, warmup=True)

    def _active_prefetch_window(self) -> range:
        """Keep the active drift frontier warm while the control port is up."""
        if not self.control_ok or self.last_real_port is None:
            return range(0)
        return range(self.last_real_port + 1, min(MAX_PORT, self.last_real_port + PREFETCH) + 1)

    def _clear_orphan_listeners(self, port: int) -> None:
        """Kill socat listeners left behind by a crashed or SIGKILLed bridge.

        A forcible bridge death orphans its socat relays to init; a LISTEN
        socket never closes on its own, so the restarted bridge cannot rebind
        the control port and Xcode connections are refused. Only orphans are
        touched: a listener whose parent is still alive belongs to a running
        bridge and must not be shot.
        """
        try:
            out = subprocess.run(
                ["ps", "-eo", "pid=,ppid=,command="],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return
        listener_re = re.compile(rf"(?:TCP|UDP)[46]?-LISTEN:{port}(?:,|\s|$)")
        self_pid = os.getpid()
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 3 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            ppid, cmd = parts[1], parts[2]
            if pid == self_pid or ppid != "1":
                continue
            if PHONE not in cmd or not listener_re.search(cmd):
                continue
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                gone = subprocess.run(["ps", "-p", str(pid)],
                                      capture_output=True, timeout=10)
                if gone.returncode != 0:
                    break
            log(f"[relay] reclaimed orphan listener {pid} on {port}")

    def down(self, port: int) -> None:
        for protocol in ("TCP", "UDP"):
            child = self.relays.pop((port, protocol), None)
            if child is not None:
                self._terminate_relay(child)
        self.prefetched.discard(port)
        self.last_seen.pop(port, None)
        log(f"[relay] down {port} (idle)")

    def publish(self) -> None:
        if self.stopping:
            return
        if self.publisher is not None and self.publisher.poll() is None:
            return
        endpoint = self.control
        self.publisher = self._spawn([
            "dns-sd", "-P", endpoint.instance, "_remotepairing._tcp", "local",
            str(endpoint.port), endpoint.hostname, LOCAL_IP,
            f"identifier={endpoint.instance}", f"authTag={endpoint.auth_tag}",
            f"ver={endpoint.version}", f"minVer={endpoint.min_version}", f"flags={endpoint.flags}"])
        log(f"[publish] {endpoint.instance} @ {LOCAL_IP}:{endpoint.port}")

    def renew_advert(self) -> None:
        """Force a Bonjour remove/add so remotepairingd re-discovers the device.

        A record that stays published never generates a new browse event, so
        after an invalidated control channel the daemon waits indefinitely.
        SIGKILL lets mDNSResponder reclaim the record through client-death
        detection; the health loop then republishes it.
        """
        if self.publisher is None or self.publisher.poll() is not None:
            return
        self.unpublish()
        log("[publish] renewing advert to re-trigger discovery")

    def unpublish(self) -> None:
        if self.publisher is not None:
            self._terminate(self.publisher, sig=signal.SIGKILL)
            self.publisher = None

    def reap_dead(self) -> None:
        for key in list(self.relays):
            child = self.relays[key]
            if child.poll() is not None:
                self.relays.pop(key, None)
                log(f"[relay] {key} exited early (rc={child.returncode})")
        # A relay that died — usually a lost bind to a leftover listener —
        # must be re-laid, or the bridge advertises a port it cannot serve.
        for port in list(self.last_seen):
            if (port, "TCP") not in self.relays or \
                    (port, "UDP") not in self.relays:
                self.up(port)

    def note_tunnel_endpoint(self, timestamp: float, port: int) -> bool:
        if (not self.control_ok or timestamp < self.control_since
                or timestamp <= max(self.last_tunnel_activity, self.last_renew_time)
                or port == self.control.port or not MIN_PORT <= port <= MAX_PORT):
            return False
        self.last_tunnel_activity = timestamp
        self.had_tunnel = True
        self.ever_tunnel = True
        self.last_renew_time = 0.0
        self.recovery_renew_due = 0.0
        self.bootstrap_retry = 0.0
        return True

    def poll_endpoints(self) -> list[tuple[float, int]]:
        try:
            out = subprocess.run(
                ["log", "show", "--last", f"{self.lookback}s", "--style", "ndjson",
                 "--predicate", 'process == "remotepairingd" AND eventMessage CONTAINS "tunnel endpoint"'],
                capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        return [endpoint for line in out.splitlines() for endpoint in tunnel_endpoints(line)]

    def sweep_tunnel_bands(self) -> None:
        """Probe known bands so remotepairingd emits a tunnel-endpoint event."""
        for start, end in TUNNEL_BANDS:
            for port in range(start, end + 1, 64):
                self.up(port, warmup=True)

    def bootstrap_tunnel(self) -> None:
        endpoints = [(timestamp, port) for timestamp, port in self.poll_endpoints()
                     if port != self.control.port and MIN_PORT <= port <= MAX_PORT]
        self.lookback = POLL_LOOKBACK_START
        if endpoints:
            timestamp, port = max(endpoints)
            if self.note_tunnel_endpoint(timestamp, port):
                self.up(port)
                log(f"[bootstrap] current endpoint {port}")
                return
            if not self.bootstrap_retry:
                self.up(port)
                log(f"[bootstrap] prefetching from historical endpoint {port}")
        if self.had_tunnel:
            return
        if not any(port != self.control.port for port in self.last_seen):
            self.sweep_tunnel_bands()
        self.bootstrap_retry = time.time() + BOOTSTRAP_RETRY

    async def watch(self) -> None:
        while not self.stopping:
            proc = await asyncio.create_subprocess_exec(
                "log", "stream", "--style", "ndjson",
                "--predicate", 'process == "remotepairingd" AND eventMessage CONTAINS "tunnel endpoint"',
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            self.log_proc = proc
            assert proc.stdout
            async for raw in proc.stdout:
                for timestamp, port in tunnel_endpoints(raw.decode("utf-8", "replace")):
                    if self.note_tunnel_endpoint(timestamp, port):
                        self.up(port)
            if not self.stopping:
                log("[watch] log stream ended; restarting")
                await asyncio.sleep(5)

    async def _busy_ports(self) -> set[int]:
        proc = await asyncio.create_subprocess_exec(
            "netstat", "-anW", "-p", "tcp",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        assert proc.stdout
        result: set[int] = set()
        async for raw in proc.stdout:
            parts = raw.decode("utf-8", "replace").split()
            if len(parts) >= 6 and parts[5] == "ESTABLISHED":
                match = LOCAL_PORT_RE.match(parts[3])
                if match:
                    result.add(int(match.group(1)))
        await proc.wait()
        return result

    async def cleanup_loop(self) -> None:
        while not self.stopping:
            await asyncio.sleep(CLEAN_INTERVAL)
            busy = await self._busy_ports()
            now = time.time()
            protected = self._active_prefetch_window()
            for port in list(self.last_seen):
                if port == self.control.port or port in busy or port in protected:
                    continue
                base = self.last_seen[port]
                if port in self.prefetched:
                    base = max(base, self.last_real)
                if now - base > IDLE_TTL:
                    self.down(port)

    def stop(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        if self.log_proc is not None and self.log_proc.returncode is None:
            self.log_proc.terminate()
        # dns-sd reacts to SIGTERM by forking an untrackable background process
        # to finish the mDNS deregistration handshake, which then lingers on the
        # LAN as a stale _remotepairing._tcp publisher. SIGKILL lets mDNSResponder
        # reclaim the record through its client-death detection instead.
        self.unpublish()
        for child in self.relays.values():
            self._terminate_relay(child)


def _resolve_log_path() -> None:
    global LOG_PATH
    if LOG_PATH:
        return
    # launchd redirects stdout to the plist's StandardOutPath; sys.stdout then
    # carries that absolute path, so rotation can cap exactly that file.
    try:
        path = getattr(sys.stdout, "name", None)
        if path and os.path.isabs(path):
            LOG_PATH = path
    except Exception:
        pass


async def main() -> int:
    for tool in ("socat", "dns-sd", "log", "netstat", "ps"):
        if not shutil.which(tool):
            print(f"Missing tool: {tool}", file=sys.stderr)
            return 1

    bridge = Bridge()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, bridge.stop)

    # The control port can still answer after the phone rotates its Bonjour TXT.
    # Verify the current paired record before publishing the saved identity.
    endpoint = await asyncio.to_thread(discover_control) if BONJOUR_SSH_HOST else None
    if bridge.stopping:
        return 0
    if endpoint is not None:
        bridge.control = endpoint
        bridge.control_ok = True
        log(f"[discovery] verified startup Bonjour record on port {endpoint.port}")
    else:
        bridge.control_ok = await asyncio.to_thread(probe_control, bridge.control.port)
    if bridge.stopping:
        return 0
    bridge.control_since = time.time() if bridge.control_ok else 0.0
    log(f"[probe] [{PHONE}]:{bridge.control.port} "
          f"{'OPEN' if bridge.control_ok else 'CLOSED'}")
    if not bridge.control_ok:
        log("[health] waiting for the phone's control port before publishing")

    _resolve_log_path()
    rotate_log_if_needed()
    bridge.up(bridge.control.port)
    await asyncio.sleep(0.2)
    if bridge.stopping:
        return 0
    bridge.reap_dead()
    if bridge.control_ok:
        bridge.bootstrap_tunnel()
        bridge.publish()

    tasks = [asyncio.create_task(bridge.watch()),
             asyncio.create_task(bridge.cleanup_loop())]
    try:
        last_heartbeat = time.time()
        while not bridge.stopping:
            await asyncio.sleep(HEALTH_INTERVAL)
            if bridge.stopping:
                continue
            now = time.time()
            bridge.reap_dead()
            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                last_heartbeat = now
                rotate_log_if_needed()
                relay_ports = {port for port, _ in bridge.relays}
                age = int(now - bridge.last_tunnel_activity)
                log("[heartbeat] "
                      f"control={bridge.control_ok} relays={len(relay_ports)} "
                      f"tunnel_activity={age}s_ago ever_tunnel={bridge.ever_tunnel}")
            if now >= bridge.poll_due:
                alive = await asyncio.to_thread(probe_control, bridge.control.port)
                if bridge.stopping:
                    continue
                if not alive:
                    bridge.unpublish()
                if not alive or not bridge.control_ok:
                    endpoint = await asyncio.to_thread(discover_control)
                    if bridge.stopping:
                        continue
                    if endpoint is not None:
                        if endpoint != bridge.control:
                            log(f"[discovery] verified Bonjour record on port {endpoint.port}")
                            bridge.replace_control(endpoint)
                            bridge.control_ok = False
                        alive = True
                now = time.time()
                bridge.poll_due = now + (POLL_INTERVAL if alive else POLL_DOWN_INTERVAL)
                if alive != bridge.control_ok:
                    log(f"[health] control {bridge.control_ok} -> {alive}")
                    bridge.control_ok = alive
                    bridge.control_since = now if alive else 0.0
                    bridge.had_tunnel = False
                    bridge.last_renew_time = 0.0
                    if not alive:
                        log("[publish] withdrawing advert while control port is closed")
                        bridge.bootstrap_retry = 0.0
                        bridge.recovery_renew_due = 0.0
                    else:
                        bridge.lookback = POLL_LOOKBACK_MAX
                        bridge.bootstrap_tunnel()
                        if not bridge.had_tunnel:
                            bridge.recovery_renew_due = time.time() + RECOVERY_RENEW_DELAY

            if not bridge.control_ok:
                continue
            if bridge.publisher is None or bridge.publisher.poll() is not None:
                bridge.publish()
                continue
            if bridge.bootstrap_retry and now >= bridge.bootstrap_retry:
                bridge.bootstrap_tunnel()

            # remotepairingd gives no signal when a control channel dies while
            # the TCP control port still answers, so probe_control() alone
            # reports health while the device is in fact unavailable. Renew
            # once when observed tunnel activity goes quiet, then wait for
            # new activity to rearm: an idle device needs no tunnel. A renew
            # that brought nothing back is retried after RENEW_RETRY, so a
            # single failed renew cannot strand the device forever.
            quiet = now - bridge.last_tunnel_activity > TUNNEL_QUIET_TTL
            retry_due = bool(bridge.last_renew_time) and \
                now - bridge.last_renew_time > RENEW_RETRY
            recovery_due = bridge.recovery_renew_due and now >= bridge.recovery_renew_due
            stale = (not bridge.ever_tunnel and bridge.control_since
                     and now - bridge.control_since > IDLE_RENEW_TTL
                     and (not bridge.last_renew_time or retry_due))
            if (bridge.had_tunnel and quiet) or retry_due or recovery_due or stale:
                bridge.last_renew_time = now
                bridge.recovery_renew_due = 0.0
                if bridge.had_tunnel:
                    reason = f"no tunnel endpoint for {TUNNEL_QUIET_TTL:.0f}s"
                elif retry_due:
                    reason = f"no recovery {RENEW_RETRY:.0f}s after renew"
                elif recovery_due:
                    reason = "no new tunnel endpoint after control recovered"
                else:
                    reason = f"no tunnel endpoint {IDLE_RENEW_TTL:.0f}s after " \
                        "control came up"
                log(f"[health] {reason}; renewing advert")
                bridge.renew_advert()
                bridge.had_tunnel = False
                if bridge.publisher is None and not bridge.stopping:
                    await asyncio.sleep(0.5)
                    bridge.publish()

    finally:
        for task in tasks:
            task.cancel()
        bridge.stop()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
