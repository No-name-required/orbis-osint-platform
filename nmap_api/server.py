#!/usr/bin/env python3
"""Local Nmap API for the ORBIS dashboard.

The service binds to loopback only. When a real ``nmap`` executable is
available it runs Nmap and parses the XML output. When it is not, it falls
back to a genuine TCP connect scanner so the UI stays usable; the fallback is
always labelled in the response.

No shell is used anywhere: targets, ports and options are validated and the
process is spawned with an argument list.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0.0"
MAX_BODY = 64 * 1024
MAX_TIMEOUT = 600
DEFAULT_TIMEOUT = 180
MAX_TARGETS_NMAP = 4096
MAX_TARGETS_FALLBACK = 64
MAX_PORTS_FALLBACK = 256
MAX_FALLBACK_JOBS = 12000
FALLBACK_WORKERS = 128
FALLBACK_CONNECT_TIMEOUT = 0.55

if os.name == "nt":  # pragma: no cover - platform specific
    CREATE_NO_WINDOW = 0x08000000
else:  # pragma: no cover - platform specific
    CREATE_NO_WINDOW = 0

HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}\.?$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
    r"(?:\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*\.?$"
)
PORT_TOKEN_RE = re.compile(r"^\d{1,5}(?:-\d{1,5})?$")

PROFILES = {
    "quick": {
        "label": "Quick scan",
        "description": "Top 100 ports with fast timing. Great for a first pass.",
        "flags": ["-T4", "-F"],
    },
    "service": {
        "label": "Service scan",
        "description": "Top 200 ports with lightweight service/version detection.",
        "flags": ["-T4", "-sV", "--version-light", "--top-ports", "200"],
    },
    "intense": {
        "label": "Intense scan",
        "description": "OS detection, version detection, default scripts and traceroute.",
        "flags": ["-T4", "-A"],
    },
    "ping": {
        "label": "Ping sweep",
        "description": "Host discovery only, no port scan.",
        "flags": ["-sn", "-T4"],
    },
    "full": {
        "label": "Full TCP",
        "description": "All 65,535 TCP ports. Slow; use on authorised targets only.",
        "flags": ["-T4", "-p-"],
    },
    "custom": {
        "label": "Custom",
        "description": "Build the scan from the advanced options below.",
        "flags": [],
    },
}

# A pragmatic list used by the built-in fallback scanner. Ordered by how often
# the ports show up in real exposures.
COMMON_PORTS = [
    80, 443, 22, 21, 25, 53, 110, 143, 445, 139, 3389, 5900, 8080, 8443, 8000,
    8888, 3000, 5000, 7001, 9000, 3306, 5432, 1433, 1521, 27017, 6379, 11211,
    9200, 9300, 5672, 15672, 2181, 9092, 2375, 2376, 6443, 10250, 10255, 2379,
    2380, 8500, 8600, 9418, 50000, 8009, 8081, 8082, 8083, 8084, 8085, 8086,
    8088, 8090, 8181, 8282, 8383, 8484, 8585, 8686, 8787, 8880, 8983, 9001,
    9042, 9090, 9091, 9443, 10000, 10443, 15672, 27018, 28017, 50070, 50075,
    61616, 61617, 61613, 1883, 8883, 5060, 5061, 1723, 1194, 4505, 4506, 8500,
    8600, 3001, 4000, 4200, 4443, 4848, 5601, 5984, 6000, 6660, 7000, 7070,
    7443, 7474, 7687, 8001, 8008, 8069, 8087, 8091, 8161, 8243, 8300, 8444,
    8889, 9002, 9003, 9080, 9092, 9201, 9300, 9999, 10001, 10443, 18080, 28017,
]
COMMON_PORTS = list(dict.fromkeys(COMMON_PORTS))

SERVICE_NAMES = {
    21: "ftp", 22: "ssh", 23: "telnet", 25: "smtp", 53: "domain", 80: "http",
    110: "pop3", 111: "rpcbind", 135: "msrpc", 139: "netbios-ssn",
    143: "imap", 161: "snmp", 389: "ldap", 443: "https", 445: "microsoft-ds",
    465: "smtps", 514: "syslog", 587: "submission", 631: "ipp", 636: "ldaps",
    993: "imaps", 995: "pop3s", 1080: "socks", 1433: "ms-sql-s", 1521: "oracle",
    1723: "pptp", 1883: "mqtt", 2049: "nfs", 2181: "zookeeper", 2375: "docker",
    2376: "docker-s", 3000: "http", 3306: "mysql", 3389: "ms-wbt-server",
    4000: "http", 5000: "http", 5432: "postgresql", 5601: "kibana",
    5672: "amqp", 5900: "vnc", 5984: "couchdb", 6379: "redis", 6443: "https",
    7001: "http", 8000: "http", 8001: "http", 8002: "http", 8003: "http",
    8004: "http", 8005: "http", 8006: "http", 8007: "http", 8008: "http",
    8009: "http", 8010: "http", 8765: "http", 8080: "http-proxy", 8081: "http",
    8082: "http", 8086: "influxdb", 8443: "https-alt", 8888: "http",
    9000: "http", 9090: "http", 9092: "kafka", 9200: "elasticsearch",
    9300: "elasticsearch", 9418: "git", 9443: "https", 10000: "http",
    10250: "kubelet", 11211: "memcache", 15672: "rabbitmq", 27017: "mongodb",
    27018: "mongodb", 50000: "sap", 61616: "activemq",
}

NMAP_CANDIDATES = [
    os.environ.get("NMAP_PATH") or "",
    r"C:\Program Files (x86)\Nmap\nmap.exe",
    r"C:\Program Files\Nmap\nmap.exe",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools", "nmap", "nmap.exe"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vendor", "nmap", "nmap.exe"),
]

_nmap_lock = threading.Lock()
_nmap_cache: dict = {"checked": 0.0, "path": None, "version": None}
_npcap_lock = threading.Lock()
_npcap_cache: dict = {"checked": 0.0, "available": False}
_scan_lock = threading.Lock()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def find_nmap(force: bool = False) -> tuple[str | None, str | None]:
    """Return (path, version) for a usable nmap executable, cached for 60s."""
    with _nmap_lock:
        if not force and (time.monotonic() - _nmap_cache["checked"]) < 60:
            return _nmap_cache["path"], _nmap_cache["version"]
        path = None
        for candidate in [shutil.which("nmap"), *NMAP_CANDIDATES]:
            if candidate and os.path.isfile(candidate):
                path = candidate
                break
        version = None
        if path:
            try:
                proc = subprocess.run(
                    [path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    creationflags=CREATE_NO_WINDOW,
                )
                first = (proc.stdout or proc.stderr or "").splitlines()
                version = first[0].strip() if first else None
                match = re.search(r"nmap version\s+([0-9.]+)", version or "", re.IGNORECASE)
                if match:
                    version = f"Nmap {match.group(1)}"
                if not version:
                    version = "nmap"
            except Exception:
                path = None
                version = None
        _nmap_cache.update(checked=time.monotonic(), path=path, version=version)
        return path, version


def npcap_available(force: bool = False) -> bool:
    """True when Nmap can use raw sockets (Npcap installed and service running)."""
    with _npcap_lock:
        if not force and (time.monotonic() - _npcap_cache["checked"]) < 60:
            return _npcap_cache["available"]
        path, _version = find_nmap()
        available = False
        if path:
            try:
                proc = subprocess.run(
                    [path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    creationflags=CREATE_NO_WINDOW,
                )
                blob = ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()
                available = not (
                    "could not import all necessary npcap" in blob
                    or "resorting to connect() mode" in blob
                )
            except Exception:
                available = False
        _npcap_cache.update(checked=time.monotonic(), available=available)
        return available


def parse_ports(text: str) -> list[int]:
    text = (text or "").strip()
    if not text:
        return []
    items = [item.strip() for item in text.split(",") if item.strip()]
    if len(items) > 128:
        raise ValueError("too many port entries (max 128)")
    ports: list[int] = []
    for item in items:
        if not PORT_TOKEN_RE.match(item):
            raise ValueError(f"invalid port entry: {item!r}")
        if "-" in item:
            start_s, end_s = item.split("-", 1)
            start, end = int(start_s), int(end_s)
            if not (1 <= start <= end <= 65535):
                raise ValueError(f"port range out of bounds: {item!r}")
            if end - start > 4096:
                raise ValueError(f"port range too wide: {item!r}")
            ports.extend(range(start, end + 1))
        else:
            port = int(item)
            if not 1 <= port <= 65535:
                raise ValueError(f"port out of bounds: {item!r}")
            ports.append(port)
    return sorted(set(ports))


def validate_target(target: str) -> tuple[str, ipaddress._BaseNetwork | None]:
    target = (target or "").strip()
    if not target:
        raise ValueError("enter a hostname, IP address or CIDR range")
    if len(target) > 253:
        raise ValueError("target is too long")
    try:
        network = ipaddress.ip_network(target, strict=False)
        return target, network
    except ValueError:
        pass
    if not HOSTNAME_RE.match(target):
        raise ValueError("target must be a hostname, IP address or CIDR range")
    return target, None


def _dedupe_flags(flags: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for flag in flags:
        if flag not in seen:
            seen.add(flag)
            out.append(flag)
    return out


TCP_SCAN_FLAGS = ("-sS", "-sT", "-sA", "-sN", "-sF", "-sX", "-sW", "-sM", "-sI", "-sZ")


def build_nmap_flags(
    profile: str,
    ports: str,
    top_ports: int | None,
    timing: int | None,
    options: dict,
) -> list[str]:
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r}")
    flags = list(PROFILES[profile]["flags"])

    if profile != "ping":
        if options.get("version") and "-sV" not in flags:
            flags.append("-sV")
        if options.get("os"):
            flags.append("-O")
        if options.get("scripts"):
            flags.append("-sC")
        if options.get("no_ping"):
            flags.append("-Pn")
        if options.get("open_only"):
            flags.append("--open")
        if options.get("udp"):
            # -sU on its own switches Nmap to UDP-only, so keep a TCP scan too.
            flags.append("-sU")
            if not any(f in flags for f in TCP_SCAN_FLAGS):
                flags.append("-sS")
        if options.get("traceroute"):
            flags.append("--traceroute")

    if options.get("ipv6"):
        flags.append("-6")

    if timing is not None:
        if not isinstance(timing, int) or not 0 <= timing <= 5:
            raise ValueError("timing must be between 0 and 5")
        flags = [f for f in flags if not re.fullmatch(r"-T\d", f)]
        flags.append(f"-T{timing}")

    port_list = parse_ports(ports)
    if port_list:
        cleaned: list[str] = []
        skip_next = False
        for flag in flags:
            if skip_next:
                skip_next = False
                continue
            if flag in ("-F", "-p-", "-p"):
                continue
            if flag == "--top-ports":
                skip_next = True
                continue
            cleaned.append(flag)
        cleaned.append("-p")
        cleaned.append(",".join(str(p) for p in port_list))
        flags = cleaned
    elif top_ports:
        if not isinstance(top_ports, int) or not 1 <= top_ports <= 65535:
            raise ValueError("top_ports must be between 1 and 65535")
        cleaned = []
        skip_next = False
        for flag in flags:
            if skip_next:
                skip_next = False
                continue
            if flag in ("-F", "-p-", "-p"):
                continue
            if flag == "--top-ports":
                skip_next = True
                continue
            cleaned.append(flag)
        cleaned.extend(["--top-ports", str(top_ports)])
        flags = cleaned

    return _dedupe_flags(flags)


def nmap_command(nmap_path: str, target: str, flags: list[str]) -> list[str]:
    return [nmap_path, *flags, target]


def parse_nmap_xml(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    hosts: list[dict] = []
    for host in root.findall("host"):
        status = host.find("status")
        state = status.get("state", "unknown") if status is not None else "unknown"
        if state != "up":
            continue
        address = None
        address_type = None
        mac = None
        vendor = None
        for candidate in host.findall("address"):
            candidate_type = candidate.get("addrtype")
            if candidate_type in ("ipv4", "ipv6"):
                address_type = candidate_type
                address = candidate.get("addr")
            elif candidate_type == "mac" and not mac:
                mac = candidate.get("addr")
                vendor = candidate.get("vendor") or None
        if not address:
            continue
        hostname = None
        hostname_el = host.find("hostnames/hostname")
        if hostname_el is not None:
            hostname = hostname_el.get("name")

        ports: list[dict] = []
        for port in host.findall("ports/port"):
            state_el = port.find("state")
            service_el = port.find("service")
            ports.append(
                {
                    "port": int(port.get("portid", "0") or 0),
                    "protocol": port.get("protocol", "tcp"),
                    "state": state_el.get("state", "unknown") if state_el is not None else "unknown",
                    "reason": state_el.get("reason", "") if state_el is not None else "",
                    "service": (service_el.get("name", "") if service_el is not None else "") or "",
                    "product": (service_el.get("product", "") if service_el is not None else "") or "",
                    "version": (service_el.get("version", "") if service_el is not None else "") or "",
                    "extrainfo": (service_el.get("extrainfo", "") if service_el is not None else "") or "",
                }
            )
        os_matches = [
            match.get("name")
            for match in host.findall("os/osmatch")[:3]
            if match.get("name")
        ]
        latency = None
        times = host.find("times")
        if times is not None and times.get("srtt"):
            try:
                latency = round(float(times.get("srtt")) / 1000.0, 1)
            except ValueError:
                latency = None
        hosts.append(
            {
                "address": address,
                "address_type": address_type,
                "hostname": hostname,
                "state": state,
                "latency_ms": latency,
                "os": os_matches,
                "mac": mac,
                "vendor": vendor,
                "ports": sorted(ports, key=lambda p: (p["protocol"], p["port"])),
            }
        )
    return hosts


def _resolve_targets(target: str, network: ipaddress._BaseNetwork | None) -> tuple[list[dict], bool]:
    truncated = False
    if network is not None:
        if network.num_addresses > MAX_TARGETS_FALLBACK:
            raise ValueError(
                f"the built-in fallback scans at most {MAX_TARGETS_FALLBACK} hosts; "
                "use a smaller range or install Nmap for larger scans"
            )
        addresses = (
            [network.network_address] if network.num_addresses == 1 else list(network.hosts())
        )
        if len(addresses) > MAX_TARGETS_FALLBACK:
            addresses = addresses[:MAX_TARGETS_FALLBACK]
            truncated = True
        return [{"address": str(ip), "hostname": None} for ip in addresses], truncated

    infos = socket.getaddrinfo(target, None, type=socket.SOCK_STREAM)
    seen: set[str] = set()
    resolved: list[dict] = []
    for info in infos:
        address = info[4][0]
        if address in seen:
            continue
        seen.add(address)
        resolved.append({"address": address, "hostname": target})
        if len(resolved) >= 8:
            truncated = True
            break
    if not resolved:
        raise ValueError(f"could not resolve {target!r}")
    return resolved, truncated


def _fallback_ports(profile: str, ports: str, top_ports: int | None) -> tuple[list[int], bool]:
    explicit = parse_ports(ports)
    if explicit:
        if len(explicit) > MAX_PORTS_FALLBACK:
            return explicit[:MAX_PORTS_FALLBACK], True
        return explicit, False
    if top_ports:
        limit = min(max(1, int(top_ports)), len(COMMON_PORTS))
        return COMMON_PORTS[:limit], int(top_ports) > len(COMMON_PORTS)
    if profile == "ping":
        return [80, 443, 22, 53, 3389, 8080, 8443], False
    if profile == "full":
        return COMMON_PORTS[:MAX_PORTS_FALLBACK], True
    if profile == "service":
        return COMMON_PORTS[:200], False
    return COMMON_PORTS[:100], False


def _tcp_probe(address: str, port: int, timeout: float) -> dict:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    started = time.perf_counter()
    try:
        sock.connect((address, port))
        return {
            "port": port,
            "state": "open",
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "error": "",
        }
    except ConnectionRefusedError:
        return {
            "port": port,
            "state": "closed",
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "error": "",
        }
    except (socket.timeout, TimeoutError):
        return {"port": port, "state": "filtered", "latency_ms": None, "error": "timeout"}
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        if winerror == 10061:
            return {
                "port": port,
                "state": "closed",
                "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
                "error": "",
            }
        return {"port": port, "state": "filtered", "latency_ms": None, "error": str(exc)}
    finally:
        try:
            sock.close()
        except OSError:
            pass


def run_fallback_scan(
    target: str,
    network: ipaddress._BaseNetwork | None,
    profile: str,
    ports: str,
    top_ports: int | None,
    timeout: int,
    open_only: bool = False,
) -> dict:
    started = time.perf_counter()
    hosts, targets_truncated = _resolve_targets(target, network)
    port_list, ports_truncated = _fallback_ports(profile, ports, top_ports)
    warnings: list[str] = []
    if targets_truncated:
        warnings.append("target list truncated for the built-in scanner")
    if ports_truncated:
        warnings.append("port list truncated for the built-in scanner")
    jobs = [(host["address"], port) for host in hosts for port in port_list]
    if len(jobs) > MAX_FALLBACK_JOBS:
        jobs = jobs[:MAX_FALLBACK_JOBS]
        warnings.append("probe count capped for the built-in scanner")

    deadline = time.monotonic() + max(5, timeout)
    results: dict[str, list[dict]] = {host["address"]: [] for host in hosts}
    stopped = False
    with ThreadPoolExecutor(max_workers=FALLBACK_WORKERS) as pool:
        futures = {
            pool.submit(_tcp_probe, address, port, FALLBACK_CONNECT_TIMEOUT): (address, port)
            for address, port in jobs
        }
        for future in as_completed(futures):
            if time.monotonic() > deadline:
                stopped = True
                for pending in futures:
                    pending.cancel()
                break
            address, _port = futures[future]
            try:
                results[address].append(future.result())
            except Exception as exc:  # pragma: no cover - defensive
                results[address].append(
                    {"port": _port, "state": "error", "latency_ms": None, "error": str(exc)}
                )
    if stopped:
        warnings.append("scan stopped at the timeout limit")

    out_hosts: list[dict] = []
    for host in hosts:
        probes = sorted(results.get(host["address"], []), key=lambda item: item["port"])
        open_ports = [item for item in probes if item["state"] == "open"]
        responded = [item for item in probes if item["state"] in ("open", "closed")]
        state = "up" if responded else ("filtered" if probes else "down")
        latencies = [item["latency_ms"] for item in responded if item["latency_ms"] is not None]
        ports_out = []
        for item in probes:
            if open_only and item["state"] != "open":
                continue
            if item["state"] == "filtered" and not open_ports:
                continue
            port = item["port"]
            ports_out.append(
                {
                    "port": port,
                    "protocol": "tcp",
                    "state": item["state"],
                    "reason": "connect",
                    "service": SERVICE_NAMES.get(port, _service_name(port)),
                    "product": "",
                    "version": "",
                    "extrainfo": "",
                }
            )
        out_hosts.append(
            {
                "address": host["address"],
                "address_type": "ipv6" if ":" in host["address"] else "ipv4",
                "hostname": host["hostname"],
                "state": state,
                "latency_ms": min(latencies) if latencies else None,
                "os": [],
                "ports": ports_out,
            }
        )

    return {
        "engine": "builtin-tcp",
        "hosts": out_hosts,
        "warnings": warnings,
        "targets_truncated": targets_truncated,
        "ports_truncated": ports_truncated,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }


def _service_name(port: int) -> str:
    try:
        return socket.getservbyport(port, "tcp")
    except OSError:
        return ""


def run_scan(payload: dict) -> dict:
    target, network = validate_target(payload.get("target", ""))
    profile = payload.get("profile") or "quick"
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r}")
    ports = payload.get("ports") or ""
    top_ports = payload.get("top_ports")
    if top_ports in ("", None):
        top_ports = None
    elif not isinstance(top_ports, int):
        try:
            top_ports = int(top_ports)
        except (TypeError, ValueError):
            raise ValueError("top_ports must be a number")
    timing = payload.get("timing")
    if timing in ("", None):
        timing = None
    elif not isinstance(timing, int):
        try:
            timing = int(timing)
        except (TypeError, ValueError):
            raise ValueError("timing must be a number")
    options = payload.get("options") or {}
    if not isinstance(options, dict):
        raise ValueError("options must be an object")
    timeout = payload.get("timeout_seconds") or DEFAULT_TIMEOUT
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        raise ValueError("timeout_seconds must be a number")
    timeout = max(5, min(MAX_TIMEOUT, timeout))

    if network is not None and network.num_addresses > MAX_TARGETS_NMAP:
        raise ValueError(
            f"target range is too large ({network.num_addresses} addresses); "
            f"the limit is {MAX_TARGETS_NMAP}"
        )

    flags = build_nmap_flags(profile, ports, top_ports, timing, options)
    nmap_path, nmap_version = find_nmap()
    started_at = utcnow()
    pre_warnings: list[str] = []
    npcap = npcap_available()

    if nmap_path and not npcap:
        adjusted: list[str] = []
        needs_npcap: list[str] = []
        for flag in flags:
            if flag == "-A":
                adjusted.extend(["-sV", "-sC"])
                needs_npcap.append("intense fingerprinting")
                continue
            if flag in ("-O", "--traceroute", "-sU"):
                needs_npcap.append(flag)
                continue
            if flag == "-sS":
                # SYN scan needs raw sockets; fall back to a connect scan.
                adjusted.append("-sT")
                continue
            adjusted.append(flag)
        if needs_npcap:
            flags = _dedupe_flags(adjusted)
            pre_warnings.append(
                "Npcap is not installed, so OS detection, UDP scanning and traceroute "
                "were skipped (they need an administrator)."
            )
        if "-O" in flags:
            flags = [f for f in flags if f != "-O"]

    if not nmap_path:
        fallback = run_fallback_scan(
            target, network, profile, ports, top_ports, timeout, bool(options.get("open_only"))
        )
        hosts = fallback["hosts"]
        open_ports = sum(
            1 for host in hosts for port in host["ports"] if port["state"] == "open"
        )
        services = {
            port["service"]
            for host in hosts
            for port in host["ports"]
            if port["state"] == "open" and port["service"]
        }
        return {
            "ok": True,
            "engine": "builtin-tcp",
            "engine_label": "Built-in TCP connect scanner (Nmap not installed)",
            "nmap_available": False,
            "target": target,
            "profile": profile,
            "profile_label": PROFILES[profile]["label"],
            "command": "nmap " + " ".join(flags + [target]),
            "started_at": started_at,
            "duration_ms": fallback["duration_ms"],
            "exit_code": None,
            "summary": {
                "hosts_total": len(hosts),
                "hosts_up": sum(1 for host in hosts if host["state"] == "up"),
                "open_ports": open_ports,
                "services": len(services),
            },
            "hosts": hosts,
            "warnings": fallback["warnings"],
            "notice": (
                "Nmap executable not found, so ORBIS used its built-in TCP connect "
                "scanner. Install Nmap to enable OS detection, scripts and large ranges."
            ),
            "error": None,
        }

    command = nmap_command(nmap_path, target, flags)
    proc_started = time.perf_counter()
    try:
        proc = subprocess.run(
            [*command, "-oX", "-"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"nmap did not finish within {timeout} seconds")
    duration_ms = int((time.perf_counter() - proc_started) * 1000)

    xml_text = proc.stdout if "<nmaprun" in (proc.stdout or "") else proc.stderr
    if not xml_text or "<nmaprun" not in xml_text:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        detail_text = detail[-1] if detail else "no XML output"
        raise RuntimeError(f"nmap produced no parsable XML output: {detail_text}")

    try:
        hosts = parse_nmap_xml(xml_text)
    except ET.ParseError as exc:
        raise RuntimeError(f"could not parse nmap XML: {exc}")

    open_ports = sum(1 for host in hosts for port in host["ports"] if port["state"] == "open")
    services = {
        port["service"]
        for host in hosts
        for port in host["ports"]
        if port["state"] == "open" and port["service"]
    }
    warnings: list[str] = list(pre_warnings)
    if proc.returncode not in (0, None):
        warnings.append(f"nmap exited with code {proc.returncode}")
    return {
        "ok": True,
        "engine": "nmap",
        "engine_label": nmap_version or "Nmap",
        "nmap_available": True,
        "npcap": npcap,
        "target": target,
        "profile": profile,
        "profile_label": PROFILES[profile]["label"],
        "command": " ".join([os.path.basename(nmap_path), *flags, target]),
        "started_at": started_at,
        "duration_ms": duration_ms,
        "exit_code": proc.returncode,
        "summary": {
            "hosts_total": len(hosts),
            "hosts_up": sum(1 for host in hosts if host["state"] == "up"),
            "open_ports": open_ports,
            "services": len(services),
        },
        "hosts": hosts,
        "warnings": warnings,
        "notice": None,
        "error": None,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"OrbisNmap/{VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # quieter logs
        sys.stderr.write("[nmap-api] " + (fmt % args) + "\n")

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        allowed = origin if origin else "*"
        self.send_header("Access-Control-Allow-Origin", allowed)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Max-Age", "600")

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path in ("/", "/api", "/api/nmap"):
            self._json(
                200,
                {
                    "service": "orbis-nmap",
                    "version": VERSION,
                    "endpoints": [
                        "GET /api/health",
                        "GET /api/nmap/profiles",
                        "POST /api/nmap/scan",
                    ],
                },
            )
            return
        if path == "/api/health":
            nmap_path, nmap_version = find_nmap()
            self._json(
                200,
                {
                    "status": "ok",
                    "service": "orbis-nmap",
                    "version": VERSION,
                    "timestamp": utcnow(),
                    "nmap": {
                        "available": bool(nmap_path),
                        "path": nmap_path,
                        "version": nmap_version,
                        "npcap": npcap_available() if nmap_path else False,
                    },
                    "fallback": {
                        "available": True,
                        "engine": "builtin-tcp",
                        "label": "Built-in TCP connect scanner",
                    },
                    "bounds": {
                        "max_targets_fallback": MAX_TARGETS_FALLBACK,
                        "max_targets_nmap": MAX_TARGETS_NMAP,
                        "max_timeout_seconds": MAX_TIMEOUT,
                    },
                },
            )
            return
        if path == "/api/nmap/profiles":
            self._json(
                200,
                {
                    "profiles": [
                        {
                            "id": key,
                            "label": value["label"],
                            "description": value["description"],
                            "flags": value["flags"],
                        }
                        for key, value in PROFILES.items()
                    ]
                },
            )
            return
        if path in ("/favicon.ico", "/health"):
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/")
        if path != "/api/nmap/scan":
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json(400, {"ok": False, "error": "empty request body"})
            return
        if length > MAX_BODY:
            self._json(413, {"ok": False, "error": "request body too large"})
            return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "invalid JSON body"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"ok": False, "error": "JSON body must be an object"})
            return
        if not _scan_lock.acquire(blocking=False):
            self._json(429, {"ok": False, "error": "a scan is already running; wait for it to finish"})
            return
        try:
            result = run_scan(payload)
            self._json(200, result)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except RuntimeError as exc:
            self._json(502, {"ok": False, "error": str(exc)})
        except Exception as exc:  # pragma: no cover - defensive
            self._json(500, {"ok": False, "error": f"scan failed: {exc}"})
        finally:
            _scan_lock.release()


class QuietServer(ThreadingHTTPServer):
    """HTTP server that ignores expected client disconnects."""

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main() -> None:
    parser = argparse.ArgumentParser(description="ORBIS local Nmap API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8004)
    args = parser.parse_args()
    server = QuietServer((args.host, args.port), Handler)
    server.daemon_threads = True
    nmap_path, nmap_version = find_nmap()
    print(
        f"ORBIS Nmap API {VERSION} on http://{args.host}:{args.port} "
        f"(nmap: {nmap_version or 'not found, using built-in TCP scan'})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
