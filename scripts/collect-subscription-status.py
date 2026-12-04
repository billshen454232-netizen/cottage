#!/usr/bin/env python3
"""Generate TTLINK subscription status JSON.

Collects:
- systemd service status (nginx, xray, hysteria)
- listening ports via ss
- active subscription YAML metadata
- Hysteria2 trafficStats API (/traffic, /online) & journalctl client IPs
- nftables inet hy2_accounting per-IP UDP 443 rx/tx byte counters
- Xray StatsService API (xray api statsquery / statsonline)
- nginx access log VLESS WS client IPs and byte counts
- persistent daily/monthly/7-day node & per-IP traffic counters
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any


DEFAULT_SUBS_DIR = Path("/etc/letsencrypt/subs")
DEFAULT_SUBS_BASE_URL = "https://subs.ttlink.asia/subs"
DEFAULT_ACCESS_LOG = Path("/var/log/nginx/access.log")
DEFAULT_KNOWN_CLIENTS = Path("/opt/ttlink-known-clients.json")
DEFAULT_HYSTERIA_CONFIG = Path("/etc/hysteria/config.yaml")
DEFAULT_STATE_FILE = Path("/var/lib/ttlink-collector/traffic-state.json")
DEFAULT_XRAY_API_SERVER = "127.0.0.1:10085"
DEFAULT_XRAY_INBOUND_TAG = "vless-ws-in"
DEFAULT_XRAY_USER_EMAIL = "vless@ttlink"
DEFAULT_NFT_TABLE = "hy2_accounting"

PROXY_PATH_RULES = (
    ("/vless-", "vless"),
)
EXCLUDED_CLIENT_IPS = {"127.0.0.1", "::1", "47.253.212.27"}
STATE_RETENTION_DAYS = 90


def now_local() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def now_iso() -> str:
    return now_local().isoformat(timespec="seconds")


def run_command(args: list[str], timeout: int = 5) -> tuple[int, str, str]:
    try:
        result = subprocess.run(args, check=False, capture_output=True, text=True, timeout=timeout)
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except Exception as exc:  # noqa: BLE001 - collector should report and continue
        return 1, "", str(exc)


def parse_nginx_time(raw: str) -> datetime | None:
    try:
        return datetime.strptime(raw, "%d/%b/%Y:%H:%M:%S %z").astimezone()
    except ValueError:
        return None


def parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def extract_ip_from_addr(addr: str) -> str | None:
    raw = addr.strip()
    if not raw:
        return None
    if raw.startswith("["):
        end = raw.find("]")
        candidate = raw[1:end] if end != -1 else raw
    elif raw.count(":") == 1:
        candidate = raw.rsplit(":", 1)[0]
    else:
        candidate = raw
    try:
        ipaddress.ip_address(candidate)
        return candidate
    except ValueError:
        return None


def service_status(name: str) -> dict[str, str]:
    if not shutil.which("systemctl"):
        return {"name": name, "status": "unknown"}

    code, stdout, _stderr = run_command(["systemctl", "is-active", name])
    status = stdout if code == 0 and stdout else "unknown"
    if status not in {"active", "inactive", "failed"}:
        status = "unknown"
    return {"name": name, "status": status}


def collect_ports() -> list[dict[str, Any]]:
    expected = [
        {"name": "nginx-https", "protocol": "tcp", "port": 443},
        {"name": "hysteria-quic", "protocol": "udp", "port": 443},
        {"name": "xray-vless", "protocol": "tcp", "host": "127.0.0.1", "port": 10000},
    ]

    if not shutil.which("ss"):
        return [{**item, "status": "unknown"} for item in expected]

    code, stdout, _stderr = run_command(["ss", "-lntup"])
    if code != 0:
        return [{**item, "status": "unknown"} for item in expected]

    rows = stdout.lower().splitlines()
    collected = []
    for item in expected:
        port_marker = f":{item['port']}"
        protocol = item["protocol"].lower()
        listening = any(protocol in row and port_marker in row for row in rows)
        collected.append({**item, "status": "listening" if listening else "missing"})
    return collected


def load_known_clients(path: Path) -> tuple[dict[str, str], list[tuple[ipaddress._BaseNetwork, str]]]:
    if not path.exists():
        return {}, []

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}, []

    exact: dict[str, str] = {}
    networks: list[tuple[ipaddress._BaseNetwork, str]] = []
    for label, entries in data.items():
        if not isinstance(label, str) or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str):
                continue
            item = entry.strip()
            if not item:
                continue
            if "/" in item:
                try:
                    networks.append((ipaddress.ip_network(item, strict=False), label))
                except ValueError:
                    continue
            else:
                exact[item] = label

    networks.sort(key=lambda pair: pair[0].prefixlen, reverse=True)
    return exact, networks


def resolve_known_label(
    ip: str,
    exact: dict[str, str],
    networks: list[tuple[ipaddress._BaseNetwork, str]],
) -> str | None:
    if ip in exact:
        return exact[ip]
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    for net, label in networks:
        if addr.version == net.version and addr in net:
            return label
    return None


def parse_hysteria_traffic_stats_config(config_path: Path) -> tuple[str | None, str | None]:
    """Read trafficStats.listen and trafficStats.secret without requiring PyYAML."""
    if not config_path.exists():
        return None, None
    try:
        lines = config_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None, None

    in_block = False
    block_indent = 0
    listen: str | None = None
    secret: str | None = None

    for raw_line in lines:
        stripped = raw_line.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        text = stripped.strip()

        if not in_block:
            if text == "trafficStats:":
                in_block = True
                block_indent = indent
            continue

        if indent <= block_indent:
            break

        if ":" in text:
            key, val = text.split(":", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key == "listen" and val:
                listen = val
            elif key == "secret" and val:
                secret = val

    return listen, secret


def http_get_json(url: str, secret: str | None = None, timeout: int = 3) -> Any:
    headers = {}
    if secret:
        headers["Authorization"] = secret
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def collect_hysteria_stats(
    hysteria_active: bool,
    config_path: Path,
    stats_url_override: str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    errors: list[dict[str, str]] = []
    if not hysteria_active and not stats_url_override:
        return None, errors

    base_url = stats_url_override
    secret: str | None = None
    if not base_url:
        listen, secret = parse_hysteria_traffic_stats_config(config_path)
        if not listen:
            return None, errors
        if listen.startswith(":"):
            listen = f"127.0.0.1{listen}"
        base_url = f"http://{listen}"
    base_url = base_url.rstrip("/")

    try:
        traffic_raw = http_get_json(f"{base_url}/traffic", secret=secret)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        if hysteria_active:
            errors.append({
                "source": "hysteria-traffic-api",
                "message": f"Failed to query Hysteria trafficStats API: {exc}",
                "severity": "warning",
            })
        return None, errors

    uplink = 0
    downlink = 0
    if isinstance(traffic_raw, dict):
        for stats in traffic_raw.values():
            if isinstance(stats, dict):
                uplink += int(stats.get("rx", 0) or 0)
                downlink += int(stats.get("tx", 0) or 0)

    online_count: int | None = None
    try:
        online_raw = http_get_json(f"{base_url}/online", secret=secret)
        if isinstance(online_raw, dict):
            online_count = sum(int(v or 0) for v in online_raw.values())
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        online_count = None

    return {
        "uplink": uplink,
        "downlink": downlink,
        "online": online_count,
    }, errors


def collect_xray_stats(
    xray_active: bool,
    api_server: str,
    inbound_tag: str,
    user_email: str,
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    errors: list[dict[str, str]] = []
    xray_bin = shutil.which("xray")
    if not xray_active or not xray_bin:
        return None, errors

    code, stdout, stderr = run_command([xray_bin, "api", "statsquery", f"--server={api_server}"])
    if code != 0:
        errors.append({
            "source": "xray-stats-api",
            "message": f"Failed to query Xray StatsService: {stderr or stdout or 'unknown error'}",
            "severity": "warning",
        })
        return None, errors

    try:
        data = json.loads(stdout or "{}")
    except ValueError as exc:
        errors.append({
            "source": "xray-stats-api",
            "message": f"Invalid JSON from Xray statsquery: {exc}",
            "severity": "warning",
        })
        return None, errors

    uplink_key = f"inbound>>>{inbound_tag}>>>traffic>>>uplink"
    downlink_key = f"inbound>>>{inbound_tag}>>>traffic>>>downlink"
    uplink = 0
    downlink = 0

    for item in data.get("stat", []) or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        val = int(item.get("value", 0) or 0)
        if name == uplink_key:
            uplink = val
        elif name == downlink_key:
            downlink = val

    online_count: int | None = None
    if user_email:
        online_code, online_out, _ = run_command(
            [xray_bin, "api", "statsonline", f"--server={api_server}", "-name", f"user>>>{user_email}>>>online"]
        )
        if online_code == 0 and online_out:
            try:
                online_json = json.loads(online_out)
                stat = online_json.get("stat")
                if isinstance(stat, dict):
                    online_count = int(stat.get("value", 0) or 0)
                elif isinstance(online_json, dict):
                    online_count = 0
            except ValueError:
                pass

    return {
        "uplink": uplink,
        "downlink": downlink,
        "online": online_count,
    }, errors


def collect_nft_hy2_ip_stats(table_name: str = DEFAULT_NFT_TABLE) -> dict[str, dict[str, Any]]:
    nft_bin = shutil.which("nft") or ("/usr/sbin/nft" if Path("/usr/sbin/nft").exists() else None)
    if not nft_bin:
        return {}

    code, stdout, _stderr = run_command([nft_bin, "-j", "list", "table", "inet", table_name])
    if code != 0 or not stdout:
        return {}

    try:
        payload = json.loads(stdout)
    except ValueError:
        return {}

    now = now_local()
    stats: dict[str, dict[str, Any]] = {}
    for item in payload.get("nftables", []) or []:
        set_obj = item.get("set") if isinstance(item, dict) else None
        if not isinstance(set_obj, dict):
            continue
        set_name = set_obj.get("name")
        if set_name not in {"clients_rx", "clients_tx"}:
            continue
        direction = "rx" if set_name == "clients_rx" else "tx"

        for raw_elem in set_obj.get("elem", []) or []:
            elem = raw_elem.get("elem") if isinstance(raw_elem, dict) and "elem" in raw_elem else raw_elem
            if not isinstance(elem, dict):
                continue
            ip = elem.get("val")
            if not isinstance(ip, str) or ip in EXCLUDED_CLIENT_IPS:
                continue
            counter = elem.get("counter") or {}
            byte_count = int(counter.get("bytes", 0) or 0)

            seen_at: datetime | None = None
            timeout = elem.get("timeout")
            expires = elem.get("expires")
            if isinstance(timeout, int) and isinstance(expires, int):
                idle_sec = max(0, timeout - expires)
                seen_at = (now - timedelta(seconds=idle_sec)).replace(microsecond=0)

            entry = stats.setdefault(ip, {"rx": 0, "tx": 0, "lastSeen": None})
            entry[direction] = byte_count
            if seen_at is not None and (entry["lastSeen"] is None or seen_at > entry["lastSeen"]):
                entry["lastSeen"] = seen_at

    return stats


def collect_vless_nginx_clients(access_log: Path, today: date) -> tuple[dict[str, dict[str, Any]], int]:
    if not access_log.exists():
        return {}, 0

    seen: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    line_pattern = re.compile(
        r'^(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] "(?P<method>\S+) (?P<path>\S+) [^"]+" '
        r'(?P<status>\d{3}) (?P<body_bytes>\d+)'
    )

    with access_log.open(encoding="utf-8", errors="ignore") as file:
        for line in file:
            if not any(marker in line for marker, _node in PROXY_PATH_RULES):
                continue

            match = line_pattern.match(line)
            if not match:
                continue

            seen_at = parse_nginx_time(match.group("time"))
            if seen_at is None or seen_at.date() != today:
                continue

            path = match.group("path")
            node = next((node for marker, node in PROXY_PATH_RULES if path.startswith(marker)), None)
            if node is None:
                continue

            ip = match.group("ip")
            if ip in EXCLUDED_CLIENT_IPS:
                continue

            body_bytes = int(match.group("body_bytes"))
            total_bytes += body_bytes

            previous = seen.get(ip)
            if previous is None:
                seen[ip] = {
                    "lastSeen": seen_at,
                    "vlessBytes": body_bytes,
                    "vlessSessions": 1,
                }
            else:
                previous["vlessBytes"] += body_bytes
                previous["vlessSessions"] += 1
                if seen_at > previous["lastSeen"]:
                    previous["lastSeen"] = seen_at

    return seen, total_bytes


def collect_hysteria_journal_clients(hysteria_active: bool, today: date) -> dict[str, dict[str, Any]]:
    if not hysteria_active or not shutil.which("journalctl"):
        return {}

    since_str = today.strftime("%Y-%m-%d 00:00:00")
    code, stdout, _stderr = run_command(
        ["journalctl", "-u", "hysteria", "--since", since_str, "--no-pager", "-o", "cat"],
        timeout=8,
    )
    if code != 0 or not stdout:
        return {}

    seen: dict[str, dict[str, Any]] = {}
    line_pattern = re.compile(
        r'^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z))\s+\S+\s+(?P<msg>client (?:connected|disconnected))\s+(?P<payload>\{.*\})\s*$'
    )

    for line in stdout.splitlines():
        match = line_pattern.match(line.strip())
        if not match:
            continue
        try:
            seen_at = datetime.fromisoformat(match.group("ts").replace("Z", "+00:00")).astimezone()
        except ValueError:
            continue
        if seen_at.date() != today:
            continue

        try:
            payload = json.loads(match.group("payload"))
        except ValueError:
            continue
        ip = extract_ip_from_addr(str(payload.get("addr", "")))
        if not ip or ip in EXCLUDED_CLIENT_IPS:
            continue

        is_connect = match.group("msg") == "client connected"
        previous = seen.get(ip)
        if previous is None:
            seen[ip] = {
                "lastSeen": seen_at,
                "hy2Sessions": 1 if is_connect else 0,
            }
        else:
            if is_connect:
                previous["hy2Sessions"] += 1
            if seen_at > previous["lastSeen"]:
                previous["lastSeen"] = seen_at

    return seen


def load_state(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {"lastCounters": {}, "lastIpCounters": {}, "ipMeta": {}, "daily": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("lastCounters", {})
            data.setdefault("lastIpCounters", {})
            data.setdefault("ipMeta", {})
            data.setdefault("daily", {})
            return data
    except (OSError, ValueError):
        pass
    return {"lastCounters": {}, "lastIpCounters": {}, "ipMeta": {}, "daily": {}}


def save_state(path: Path | None, state: dict[str, Any]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def compute_delta(prev: int | None, curr: int) -> int:
    if prev is None:
        return max(0, curr)
    if curr >= prev:
        return curr - prev
    return max(0, curr)


def update_traffic_state(
    state: dict[str, Any],
    today: date,
    hy2_stats: dict[str, Any] | None,
    xray_stats: dict[str, Any] | None,
    nft_ip_stats: dict[str, dict[str, Any]],
    vless_clients: dict[str, dict[str, Any]],
    hy2_journal_clients: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    today_str = today.isoformat()
    month_prefix = today.strftime("%Y-%m-")
    daily: dict[str, Any] = state.setdefault("daily", {})
    last_counters: dict[str, Any] = state.setdefault("lastCounters", {})
    last_ip_counters: dict[str, Any] = state.setdefault("lastIpCounters", {})
    ip_meta: dict[str, Any] = state.setdefault("ipMeta", {})

    day_entry = daily.setdefault(
        today_str,
        {
            "hy2": {"uplink": 0, "downlink": 0},
            "vless": {"uplink": 0, "downlink": 0},
            "ips": [],
            "ipTraffic": {},
        },
    )
    day_ip_traffic: dict[str, Any] = day_entry.setdefault("ipTraffic", {})

    for key, stats in (("hy2", hy2_stats), ("vless", xray_stats)):
        if stats is None:
            continue
        prev = last_counters.get(key) or {}
        delta_up = compute_delta(prev.get("uplink"), stats["uplink"])
        delta_down = compute_delta(prev.get("downlink"), stats["downlink"])
        node_day = day_entry.setdefault(key, {"uplink": 0, "downlink": 0})
        node_day["uplink"] = int(node_day.get("uplink", 0)) + delta_up
        node_day["downlink"] = int(node_day.get("downlink", 0)) + delta_down
        last_counters[key] = {"uplink": stats["uplink"], "downlink": stats["downlink"]}

    # Per-IP Hysteria2 counters from nftables
    prev_hy2_ips: dict[str, Any] = last_ip_counters.get("hy2") or {}
    new_hy2_ips: dict[str, Any] = {}
    for ip, curr in nft_ip_stats.items():
        prev_ip = prev_hy2_ips.get(ip) or {}
        d_rx = compute_delta(prev_ip.get("rx"), curr["rx"])
        d_tx = compute_delta(prev_ip.get("tx"), curr["tx"])
        new_hy2_ips[ip] = {"rx": curr["rx"], "tx": curr["tx"]}
        if d_rx > 0 or d_tx > 0:
            rec = day_ip_traffic.setdefault(ip, {"hy2Rx": 0, "hy2Tx": 0, "vless": 0})
            rec["hy2Rx"] = int(rec.get("hy2Rx", 0)) + d_rx
            rec["hy2Tx"] = int(rec.get("hy2Tx", 0)) + d_tx
    if nft_ip_stats:
        last_ip_counters["hy2"] = new_hy2_ips

    # Per-IP VLESS counters from nginx access.log (handle daily logrotate cleanly)
    prev_vless_log = last_ip_counters.get("vlessLog") or {}
    prev_vless_bytes = prev_vless_log.get("bytes", {}) if prev_vless_log.get("date") == today_str else {}
    new_vless_bytes: dict[str, int] = {}
    for ip, v_info in vless_clients.items():
        curr_b = int(v_info["vlessBytes"])
        new_vless_bytes[ip] = curr_b
        d_v = compute_delta(prev_vless_bytes.get(ip), curr_b)
        if d_v > 0:
            rec = day_ip_traffic.setdefault(ip, {"hy2Rx": 0, "hy2Tx": 0, "vless": 0})
            rec["vless"] = int(rec.get("vless", 0)) + d_v
    last_ip_counters["vlessLog"] = {"date": today_str, "bytes": new_vless_bytes}

    # Collect today's active IPs and refresh metadata
    active_today_ips = set(vless_clients) | set(hy2_journal_clients) | set(nft_ip_stats) | set(day_ip_traffic)
    existing_ips = set(day_entry.get("ips") or [])
    day_entry["ips"] = sorted(existing_ips | active_today_ips)

    for ip in active_today_ips:
        candidates: list[datetime] = []
        if ip in vless_clients:
            candidates.append(vless_clients[ip]["lastSeen"])
        if ip in hy2_journal_clients:
            candidates.append(hy2_journal_clients[ip]["lastSeen"])
        if ip in nft_ip_stats and nft_ip_stats[ip]["lastSeen"] is not None:
            candidates.append(nft_ip_stats[ip]["lastSeen"])
        prev_meta = ip_meta.get(ip) or {}
        prev_ts = parse_iso_dt(prev_meta.get("lastSeen"))
        if prev_ts is not None:
            candidates.append(prev_ts)
        best_ts = max(candidates) if candidates else now_local().replace(microsecond=0)

        t_rec = day_ip_traffic.get(ip) or {}
        used_hy2 = ip in hy2_journal_clients or ip in nft_ip_stats or (int(t_rec.get("hy2Rx", 0)) + int(t_rec.get("hy2Tx", 0))) > 0
        used_vless = ip in vless_clients or int(t_rec.get("vless", 0)) > 0
        if used_hy2 and used_vless:
            node_label = "hy2 + vless"
            source_label = "nftables + nginx" if (ip in nft_ip_stats or (int(t_rec.get("hy2Rx", 0)) + int(t_rec.get("hy2Tx", 0))) > 0) else "hysteria + nginx"
        elif used_hy2:
            node_label = "hy2"
            source_label = "nftables" if (ip in nft_ip_stats or (int(t_rec.get("hy2Rx", 0)) + int(t_rec.get("hy2Tx", 0))) > 0) else "hysteria journal"
        else:
            node_label = "vless"
            source_label = "nginx access log"

        ip_meta[ip] = {
            "lastSeen": best_ts.isoformat(timespec="seconds"),
            "node": node_label,
            "source": source_label,
        }

    # Prune old daily records & stale ipMeta
    cutoff = (today - timedelta(days=STATE_RETENTION_DAYS)).isoformat()
    for day_key in list(daily.keys()):
        if day_key < cutoff:
            del daily[day_key]
    for ip_key in list(ip_meta.keys()):
        ts = parse_iso_dt((ip_meta.get(ip_key) or {}).get("lastSeen"))
        if ts is not None and ts.date().isoformat() < cutoff:
            del ip_meta[ip_key]

    node_summaries: dict[str, dict[str, Any]] = {}
    for key in ("hy2", "vless"):
        t_node = day_entry.get(key) or {}
        t_up = int(t_node.get("uplink", 0))
        t_down = int(t_node.get("downlink", 0))
        m_up = 0
        m_down = 0
        for d_key, d_val in daily.items():
            if d_key.startswith(month_prefix) and isinstance(d_val, dict):
                n_val = d_val.get(key) or {}
                m_up += int(n_val.get("uplink", 0))
                m_down += int(n_val.get("downlink", 0))
        node_summaries[key] = {
            "todayUplink": t_up,
            "todayDownlink": t_down,
            "todayBytes": t_up + t_down,
            "monthUplink": m_up,
            "monthDownlink": m_down,
            "monthBytes": m_up + m_down,
        }

    # Aggregate per-IP monthly & daily totals for current month
    ip_aggregates: dict[str, dict[str, Any]] = {}
    month_ips: set[str] = set()
    for d_key, d_val in daily.items():
        if not d_key.startswith(month_prefix) or not isinstance(d_val, dict):
            continue
        month_ips.update(d_val.get("ips") or [])
        for ip, rec in (d_val.get("ipTraffic") or {}).items():
            if not isinstance(rec, dict):
                continue
            month_ips.add(ip)
            agg = ip_aggregates.setdefault(
                ip,
                {
                    "hy2TodayBytes": 0,
                    "vlessTodayBytes": 0,
                    "hy2MonthBytes": 0,
                    "vlessMonthBytes": 0,
                },
            )
            h_bytes = int(rec.get("hy2Rx", 0)) + int(rec.get("hy2Tx", 0))
            v_bytes = int(rec.get("vless", 0))
            agg["hy2MonthBytes"] += h_bytes
            agg["vlessMonthBytes"] += v_bytes
            if d_key == today_str:
                agg["hy2TodayBytes"] += h_bytes
                agg["vlessTodayBytes"] += v_bytes

    for ip in active_today_ips:
        ip_aggregates.setdefault(
            ip,
            {
                "hy2TodayBytes": 0,
                "vlessTodayBytes": 0,
                "hy2MonthBytes": 0,
                "vlessMonthBytes": 0,
            },
        )

    seven_day: list[dict[str, Any]] = []
    for offset in range(6, -1, -1):
        d = today - timedelta(days=offset)
        d_str = d.isoformat()
        d_val = daily.get(d_str) or {}
        h_val = d_val.get("hy2") or {}
        v_val = d_val.get("vless") or {}
        h_bytes = int(h_val.get("uplink", 0)) + int(h_val.get("downlink", 0))
        v_bytes = int(v_val.get("uplink", 0)) + int(v_val.get("downlink", 0))
        seven_day.append({
            "day": d.strftime("%a"),
            "date": d_str,
            "bytes": h_bytes + v_bytes,
            "hy2Bytes": h_bytes,
            "vlessBytes": v_bytes,
        })

    traffic_summary = {
        "todayBytes": node_summaries["hy2"]["todayBytes"] + node_summaries["vless"]["todayBytes"],
        "monthBytes": node_summaries["hy2"]["monthBytes"] + node_summaries["vless"]["monthBytes"],
        "uniqueIpsToday": len(day_entry["ips"]),
        "uniqueIpsMonth": len(month_ips),
        "sevenDay": seven_day,
    }
    return traffic_summary, node_summaries, ip_aggregates


def build_clients_from_aggregates(
    ip_aggregates: dict[str, dict[str, Any]],
    ip_meta: dict[str, Any],
    vless_clients: dict[str, dict[str, Any]],
    hy2_journal_clients: dict[str, dict[str, Any]],
    known_exact: dict[str, str],
    known_networks: list[tuple[ipaddress._BaseNetwork, str]],
) -> list[dict[str, Any]]:
    rows: list[tuple[int, int, str, dict[str, Any]]] = []
    for ip, agg in ip_aggregates.items():
        meta = ip_meta.get(ip) or {}
        last_seen = meta.get("lastSeen") or now_iso()
        node = meta.get("node") or "hy2"
        source = meta.get("source") or "nftables"
        label = resolve_known_label(ip, known_exact, known_networks)
        today_total = int(agg["hy2TodayBytes"]) + int(agg["vlessTodayBytes"])
        month_total = int(agg["hy2MonthBytes"]) + int(agg["vlessMonthBytes"])

        entry = {
            "id": f"ip-{ip}",
            "label": label or ip,
            "ip": ip,
            "known": label is not None,
            "lastSeen": last_seen,
            "node": node,
            "source": source,
            "hy2Sessions": int((hy2_journal_clients.get(ip) or {}).get("hy2Sessions", 0)),
            "vlessSessions": int((vless_clients.get(ip) or {}).get("vlessSessions", 0)),
            "traffic": {
                "todayBytes": today_total,
                "monthBytes": month_total,
                "hy2TodayBytes": int(agg["hy2TodayBytes"]),
                "vlessTodayBytes": int(agg["vlessTodayBytes"]),
                "hy2MonthBytes": int(agg["hy2MonthBytes"]),
                "vlessMonthBytes": int(agg["vlessMonthBytes"]),
            },
        }
        rows.append((today_total, month_total, last_seen, entry))

    rows.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[3] for item in rows]


def build_clients_fallback(
    vless_clients: dict[str, dict[str, Any]],
    hy2_journal_clients: dict[str, dict[str, Any]],
    known_exact: dict[str, str],
    known_networks: list[tuple[ipaddress._BaseNetwork, str]],
) -> list[dict[str, Any]]:
    all_ips = set(vless_clients) | set(hy2_journal_clients)
    rows: list[tuple[datetime, dict[str, Any]]] = []
    for ip in all_ips:
        v_info = vless_clients.get(ip)
        h_info = hy2_journal_clients.get(ip)
        if h_info and v_info:
            last_seen = max(h_info["lastSeen"], v_info["lastSeen"])
            node = "hy2 + vless"
            source = "hysteria + nginx"
            today_bytes: int | None = v_info["vlessBytes"]
        elif h_info:
            last_seen = h_info["lastSeen"]
            node = "hy2"
            source = "hysteria journal"
            today_bytes = None
        else:
            assert v_info is not None
            last_seen = v_info["lastSeen"]
            node = "vless"
            source = "nginx access log"
            today_bytes = v_info["vlessBytes"]

        label = resolve_known_label(ip, known_exact, known_networks)
        rows.append((
            last_seen,
            {
                "id": f"ip-{ip}",
                "label": label or ip,
                "ip": ip,
                "known": label is not None,
                "lastSeen": last_seen.isoformat(timespec="seconds"),
                "node": node,
                "source": source,
                "hy2Sessions": int((h_info or {}).get("hy2Sessions", 0)),
                "vlessSessions": int((v_info or {}).get("vlessSessions", 0)),
                "traffic": {
                    "todayBytes": today_bytes,
                    "monthBytes": None,
                },
            },
        ))

    rows.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in rows]


def discover_subscription_yaml(subs_dir: Path = DEFAULT_SUBS_DIR) -> Path | None:
    if not subs_dir.exists():
        return None
    candidates = [path for path in subs_dir.glob("subs-*.yaml") if path.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def subscription_url_for(yaml_path: Path | None, fallback_url: str | None) -> str:
    if fallback_url:
        return fallback_url
    if yaml_path is not None:
        return f"{DEFAULT_SUBS_BASE_URL}/{yaml_path.name}"
    return f"{DEFAULT_SUBS_BASE_URL}/unknown.yaml"


def read_subscription(yaml_path: Path | None, subscription_url: str) -> tuple[dict[str, Any], list[dict[str, str]]]:
    errors: list[dict[str, str]] = []
    info: dict[str, Any] = {
        "name": "TTLINK Personal Ops",
        "url": subscription_url,
        "status": "unknown",
        "nodeCount": 0,
        "lastModified": None,
        "containsHy2": False,
        "containsVless": False,
    }

    if yaml_path is None:
        errors.append({
            "source": "subscription-yaml",
            "message": "No YAML path provided; subscription markers are unknown",
            "severity": "warning",
        })
        return info, errors

    if not yaml_path.exists():
        errors.append({
            "source": "subscription-yaml",
            "message": f"YAML file not found: {yaml_path}",
            "severity": "warning",
        })
        return info, errors

    content = yaml_path.read_text(encoding="utf-8", errors="ignore")
    contains_hy2 = ("hy2-ttlink" in content and "hy.ttlink.asia" in content) or ("hysteria2" in content)
    contains_vless = ("vless-ttlink" in content and "vless.ttlink.asia" in content) or ("type: vless" in content)
    node_count = int(contains_hy2) + int(contains_vless)
    mtime = datetime.fromtimestamp(yaml_path.stat().st_mtime, timezone.utc).astimezone().isoformat(timespec="seconds")

    info.update({
        "status": "active" if node_count > 0 else "unknown",
        "nodeCount": node_count,
        "lastModified": mtime,
        "containsHy2": contains_hy2,
        "containsVless": contains_vless,
    })
    return info, errors


def build_nodes(
    hy2_active: bool,
    xray_active: bool,
    hy2_stats: dict[str, Any] | None,
    xray_stats: dict[str, Any] | None,
    node_summaries: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    hy2_traffic = None
    if hy2_stats is not None and node_summaries is not None:
        s = node_summaries["hy2"]
        hy2_traffic = {
            "uplinkBytes": s["monthUplink"],
            "downlinkBytes": s["monthDownlink"],
            "usedBytes": s["monthBytes"],
            "todayBytes": s["todayBytes"],
            "monthBytes": s["monthBytes"],
        }

    vless_traffic = None
    if xray_stats is not None and node_summaries is not None:
        s = node_summaries["vless"]
        vless_traffic = {
            "uplinkBytes": s["monthUplink"],
            "downlinkBytes": s["monthDownlink"],
            "usedBytes": s["monthBytes"],
            "todayBytes": s["todayBytes"],
            "monthBytes": s["monthBytes"],
        }

    return [
        {
            "name": "hy2-ttlink",
            "type": "hysteria2",
            "domain": "hy.ttlink.asia",
            "status": "online" if hy2_active else "unknown",
            "source": "hysteria-traffic-api",
            "traffic": hy2_traffic,
            "online": {"clientCount": hy2_stats["online"] if hy2_stats else None},
        },
        {
            "name": "vless-ttlink",
            "type": "vless",
            "domain": "vless.ttlink.asia",
            "status": "online" if xray_active else "unknown",
            "source": "xray-stats-api",
            "traffic": vless_traffic,
            "online": {"clientCount": xray_stats["online"] if xray_stats else None},
        },
    ]


def build_status(
    yaml_path: Path | None,
    subscription_url: str,
    access_log: Path,
    known_clients_path: Path,
    hysteria_config: Path = DEFAULT_HYSTERIA_CONFIG,
    hysteria_stats_url: str | None = None,
    xray_api_server: str = DEFAULT_XRAY_API_SERVER,
    xray_inbound_tag: str = DEFAULT_XRAY_INBOUND_TAG,
    xray_user_email: str = DEFAULT_XRAY_USER_EMAIL,
    state_file: Path | None = DEFAULT_STATE_FILE,
    nft_table: str = DEFAULT_NFT_TABLE,
) -> dict[str, Any]:
    subscription, errors = read_subscription(yaml_path, subscription_url)
    services = [service_status(name) for name in ["nginx", "xray", "hysteria"]]
    service_map = {s["name"]: s["status"] for s in services}
    hy2_active = service_map.get("hysteria") == "active"
    xray_active = service_map.get("xray") == "active"

    hy2_stats, hy2_errors = collect_hysteria_stats(hy2_active, hysteria_config, hysteria_stats_url)
    xray_stats, xray_errors = collect_xray_stats(xray_active, xray_api_server, xray_inbound_tag, xray_user_email)
    errors.extend(hy2_errors)
    errors.extend(xray_errors)

    today = now_local().date()
    known_exact, known_networks = load_known_clients(known_clients_path)
    vless_clients, nginx_today_bytes = collect_vless_nginx_clients(access_log, today)
    hy2_journal_clients = collect_hysteria_journal_clients(hy2_active, today)
    nft_ip_stats = collect_nft_hy2_ip_stats(nft_table) if hy2_active else {}

    if hy2_stats is not None or xray_stats is not None or nft_ip_stats:
        state = load_state(state_file)
        traffic, node_summaries, ip_aggregates = update_traffic_state(
            state=state,
            today=today,
            hy2_stats=hy2_stats,
            xray_stats=xray_stats,
            nft_ip_stats=nft_ip_stats,
            vless_clients=vless_clients,
            hy2_journal_clients=hy2_journal_clients,
        )
        save_state(state_file, state)
        clients = build_clients_from_aggregates(
            ip_aggregates=ip_aggregates,
            ip_meta=state.get("ipMeta") or {},
            vless_clients=vless_clients,
            hy2_journal_clients=hy2_journal_clients,
            known_exact=known_exact,
            known_networks=known_networks,
        )
    else:
        node_summaries = None
        clients = build_clients_fallback(vless_clients, hy2_journal_clients, known_exact, known_networks)
        traffic = {
            "todayBytes": nginx_today_bytes if access_log.exists() else None,
            "monthBytes": None,
            "uniqueIpsToday": len(clients),
            "uniqueIpsMonth": None,
            "sevenDay": [],
        }

    return {
        "version": 1,
        "generatedAt": now_iso(),
        "subscription": subscription,
        "services": services,
        "ports": collect_ports(),
        "nodes": build_nodes(hy2_active, xray_active, hy2_stats, xray_stats, node_summaries),
        "clients": clients,
        "traffic": traffic,
        "errors": errors,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate TTLINK subscription status JSON")
    parser.add_argument(
        "--yaml",
        type=Path,
        default=None,
        help="Path to active Clash/Mihomo subscription YAML. If omitted, newest /etc/letsencrypt/subs/subs-*.yaml is used.",
    )
    parser.add_argument(
        "--subscription-url",
        default=None,
        help="Public subscription URL to expose in the generated JSON. If omitted, it is derived from the resolved YAML filename.",
    )
    parser.add_argument("--out", type=Path, default=Path("public/subscription-status.generated.json"), help="Output JSON path")
    parser.add_argument(
        "--access-log",
        type=Path,
        default=DEFAULT_ACCESS_LOG,
        help="Nginx access log path used for lightweight VLESS IP activity",
    )
    parser.add_argument(
        "--known-clients",
        type=Path,
        default=DEFAULT_KNOWN_CLIENTS,
        help="JSON file mapping display labels to known IP or CIDR lists",
    )
    parser.add_argument(
        "--hysteria-config",
        type=Path,
        default=DEFAULT_HYSTERIA_CONFIG,
        help="Path to Hysteria2 server config.yaml",
    )
    parser.add_argument(
        "--hysteria-stats-url",
        default=None,
        help="Override Hysteria2 trafficStats HTTP URL (e.g. http://127.0.0.1:9999)",
    )
    parser.add_argument(
        "--xray-api-server",
        default=DEFAULT_XRAY_API_SERVER,
        help="Xray StatsService gRPC address",
    )
    parser.add_argument(
        "--xray-inbound-tag",
        default=DEFAULT_XRAY_INBOUND_TAG,
        help="Xray inbound tag for VLESS traffic stats",
    )
    parser.add_argument(
        "--xray-user-email",
        default=DEFAULT_XRAY_USER_EMAIL,
        help="Xray client email for online user stats",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help="Persistent JSON file for daily/monthly traffic counters",
    )
    parser.add_argument(
        "--nft-table",
        default=DEFAULT_NFT_TABLE,
        help="nftables inet table name for per-IP UDP 443 byte counters",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    yaml_path = args.yaml or discover_subscription_yaml()
    subscription_url = subscription_url_for(yaml_path, args.subscription_url)
    status = build_status(
        yaml_path=yaml_path,
        subscription_url=subscription_url,
        access_log=args.access_log,
        known_clients_path=args.known_clients,
        hysteria_config=args.hysteria_config,
        hysteria_stats_url=args.hysteria_stats_url,
        xray_api_server=args.xray_api_server,
        xray_inbound_tag=args.xray_inbound_tag,
        xray_user_email=args.xray_user_email,
        state_file=args.state_file,
        nft_table=args.nft_table,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Generated {args.out}")
    print(f"yaml: {yaml_path if yaml_path is not None else 'not found'}")
    print(f"services: {len(status['services'])}")
    print(f"ports: {len(status['ports'])}")
    print(f"errors: {len(status['errors'])}")


if __name__ == "__main__":
    main()
