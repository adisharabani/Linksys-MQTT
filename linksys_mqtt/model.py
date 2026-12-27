"""The router's data → what the bridge publishes. Pure functions, so they're tested on their own.

A *client* is one MAC address the router knows (a device with a wired and a Wi‑Fi interface is two
clients sharing a `device_id`). Each is published under the network it's on – its SSID:

    linksys/<ssid>/<MAC>            "online" / "offline"                                   (retained)
    linksys/<ssid>/<MAC>/$config    JSON: names, address, DHCP reservation, where it is…   (retained)

Wired devices on the household LAN are under the main network's SSID ("connection": "wired"). A client
that isn't connected stays under the network it was last seen on (the main one if it never was).
"""

from __future__ import annotations

import ipaddress
import json
import re

MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def prop(device: dict, name: str) -> str | None:
    return next((p.get("value") for p in device.get("properties") or [] if p.get("name") == name), None)


def device_name(d: dict, hostname: str = "", user: bool = True) -> str:
    """The name set in the Linksys app, else the device's own, else the hostname it gave when asking for an
    address (DHCP); devices that give none get "Unnamed" plus whatever model the router recognised.
    user=False: the device's own name, ignoring the one set in the app."""
    name = (prop(d, "userDeviceName") if user else None) or d.get("friendlyName") or hostname
    if name:
        return name
    m = d.get("model") or {}
    what = " ".join(x for x in (m.get("manufacturer"), m.get("modelNumber") or m.get("deviceType")) if x)
    return f"Unnamed ({what})" if what else "Unnamed"


def is_node(d: dict) -> bool:
    """A Velop mesh node (the router itself or a satellite)."""
    return d.get("nodeType") in ("Master", "Slave")


def mac_of(v) -> str:
    m = str(v or "").strip().upper().replace("-", ":")
    return m if MAC_RE.match(m) else ""


def ssids(radio_info: dict | None, guest_info: dict | None) -> tuple[str, str]:
    """(main SSID, guest SSID) from wirelessap/GetRadioInfo and guestnetwork/GetGuestRadioSettings."""
    main = next(((r.get("settings") or {}).get("ssid") for r in (radio_info or {}).get("radios") or []
                 if (r.get("settings") or {}).get("ssid")), "") or "main"
    guest = next((r.get("guestSSID") for r in (guest_info or {}).get("radios") or [] if r.get("guestSSID")), "") or "guest"
    return safe_level(main), safe_level(guest)


def safe_level(name: str) -> str:
    """An SSID as one topic level: no '/', '+' or '#'."""
    return re.sub(r"[/+#]", "_", name).strip() or "_"


def mesh(devices: list[dict]) -> list[dict]:
    nodes = {d["deviceID"]: d for d in devices if is_node(d)}

    def label(node_id):
        n = nodes.get(node_id)
        return (prop(n, "userDeviceLocation") or device_name(n)) if n else ""

    out = [{"id": n["deviceID"], "name": device_name(n), "location": prop(n, "userDeviceLocation") or "",
            "role": n.get("nodeType") or "", "model": (n.get("model") or {}).get("modelNumber") or "",
            "ip": next((c.get("ipAddress") for c in n.get("connections") or [] if c.get("ipAddress")), ""),
            "online": any(c.get("ipAddress") for c in n.get("connections") or []),   # an offline node has no connection left
            "uplink": next((label(c.get("parentDeviceID")) for c in n.get("connections") or [] if c.get("parentDeviceID")), "")}
           for n in nodes.values()]
    out.sort(key=lambda m: (m["role"] != "Master", m["location"] or m["name"]))
    return out


def clients(devices: list[dict], lan: dict | None, leases: list[dict] | None, main: str, guest: str,
            previous: dict[str, dict], now: float, signals: dict[str, int] | None = None, signal_step: float = 3.0) -> dict[str, dict]:
    """MAC → {"ssid", "online", "config"} for every client the router lists. `previous` is what's published
    now (MAC → {"ssid", "online", "config"}): where an offline client was last seen, its last address, and
    since when it's been online/offline."""
    lan = lan or {}
    nodes = {d["deviceID"]: d for d in devices if is_node(d)}
    try:
        household = ipaddress.ip_network(f"{lan['ipAddress']}/{lan['networkPrefixLength']}", strict=False)
    except (KeyError, ValueError):
        household = None
    reserved = {mac_of(r.get("macAddress")): r.get("ipAddress") or "" for r in (lan.get("dhcpSettings") or {}).get("reservations") or []}
    lease = {mac_of(x.get("macAddress")): x for x in leases or []}

    def node_label(node_id):
        n = nodes.get(node_id)
        return (prop(n, "userDeviceLocation") or device_name(n)) if n else ""

    out: dict[str, dict] = {}
    for d in devices:
        if is_node(d):
            continue
        ifaces = {mac_of(i.get("macAddress")): i for i in d.get("knownInterfaces") or [] if mac_of(i.get("macAddress"))}
        conns = {mac_of(c.get("macAddress")): c for c in d.get("connections") or [] if mac_of(c.get("macAddress"))}
        model = {k: v for k, v in (d.get("model") or {}).items() if v}
        unit = {k: v for k, v in (d.get("unit") or {}).items() if v and k != "serialNumber"}
        user_props = {p.get("name"): p.get("value") for p in d.get("properties") or [] if p.get("name") and p.get("value")}
        for mac in list(ifaces) + [m for m in conns if m not in ifaces]:
            c, i, prev = conns.get(mac) or {}, ifaces.get(mac) or {}, previous.get(mac) or {}
            pc = prev.get("config") or {}
            ip = c.get("ipAddress") or ""
            online = bool(ip)
            on_guest = online and (bool(c.get("isGuest")) or (household is not None and _addr(ip) not in household))
            ssid = (guest if on_guest else main) if online else (prev.get("ssid") or main)
            hostname = (lease.get(mac) or {}).get("hostName") or ""
            kind = (i.get("interfaceType") or "").lower()
            config = {
                "device_id": d["deviceID"],
                "name": device_name(d, hostname),
                "original": device_name(d, hostname, user=False),
                "user_name": prop(d, "userDeviceName") or "",
                "hostname": hostname,
                "ip": ip or (lease.get(mac) or {}).get("ipAddress") or pc.get("ip") or "",
                "reserved": mac in reserved,
                "reserved_ip": reserved.get(mac, ""),
                "network": ("guest" if on_guest else "main") if online else (pc.get("network") or "main"),
                "connection": "wired" if kind == "wired" else "wireless" if kind else "",
                "band": i.get("band") or "",
                "node": node_label(c.get("parentDeviceID")) if online else "",
                "signal": _signal((signals or {}).get(mac), pc.get("signal"), signal_step) if online and kind != "wired" else None,
                "manufacturer": prop(d, "userDeviceManufacturer") or model.get("manufacturer") or "",
                "model": prop(d, "userDeviceModelNumber") or model.get("modelNumber") or "",
                "type": prop(d, "userDeviceType") or model.get("deviceType") or "",
                "os": prop(d, "userDeviceOS") or model.get("operatingSystem") or "",
                "router_model": model,
                "unit": unit,
                "properties": {k: v for k, v in user_props.items() if k != "userDeviceName"},
                "since": pc.get("since") if prev and prev.get("online") == online and pc.get("since") else round(now),
            }
            out[mac] = {"ssid": ssid, "online": online, "config": config}
    return out


def _signal(v, published=None, step: float = 3.0):
    """Wi-Fi signal in dBm as the router reports it. The value already published stays until the signal moved by
    more than `step` dBm, so the retained topic doesn't change with every flutter (None: wired / unknown)."""
    if not isinstance(v, (int, float)) or v >= 0:
        return None
    if isinstance(published, (int, float)) and abs(v - published) <= step:
        return published
    return int(round(v))


def wifi_signals(out: dict | None) -> dict[str, int]:
    """MAC → signalDecibels from nodes/networkconnections/GetNodesWirelessNetworkConnections."""
    sig = {}
    for n in (out or {}).get("nodeWirelessConnections") or []:
        for c in n.get("connections") or []:
            v = (c.get("wireless") or {}).get("signalDecibels")
            if mac_of(c.get("macAddress")) and v is not None:
                sig[mac_of(c["macAddress"])] = v
    return sig


def _addr(ip: str):
    try:
        return ipaddress.ip_address(ip)
    except ValueError:
        return None


def networks(lan: dict | None, main: str, guest: str, guest_enabled: bool) -> dict:
    lan = lan or {}
    out = {main: {"guest": False}, guest: {"guest": True, "enabled": guest_enabled}}
    try:
        out[main]["subnet"] = str(ipaddress.ip_network(f"{lan['ipAddress']}/{lan['networkPrefixLength']}", strict=False))
        out[main]["router"] = lan["ipAddress"]
    except (KeyError, ValueError):
        pass
    return out


def reservations(lan: dict | None, state: dict[str, dict]) -> list[dict]:
    """DHCP reservations for a MAC the router never lists as a client (a device with a static IP set on
    itself, like a KNX gateway, or something only sometimes bridged onto the network): [{"mac", "ip",
    "name"}], by address. A MAC the router does list has its reservation under its own $config already."""
    lan = lan or {}
    known = set(state)
    out = [{"mac": mac_of(r.get("macAddress")), "ip": r.get("ipAddress") or "", "name": (r.get("description") or "").strip()}
           for r in (lan.get("dhcpSettings") or {}).get("reservations") or []]
    return sorted((r for r in out if r["mac"] and r["mac"] not in known), key=lambda r: _addr(r["ip"]) or ipaddress.ip_address(0))


def desired(prefix: str, state: dict[str, dict], mesh_nodes: list[dict], nets: dict, lan: dict | None = None) -> dict[str, str]:
    """Topic → payload for everything the bridge publishes (retained)."""
    out = {f"{prefix}/$mesh": dumps(mesh_nodes), f"{prefix}/$networks": dumps(nets), f"{prefix}/$reservations": dumps(reservations(lan, state))}
    for mac, c in state.items():
        out[f"{prefix}/{c['ssid']}/{mac}"] = "online" if c["online"] else "offline"
        out[f"{prefix}/{c['ssid']}/{mac}/$config"] = dumps(c["config"])
    return out


def dumps(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def client_topic(prefix: str, topic: str) -> tuple[str, str, bool] | None:
    """`<prefix>/<ssid>/<MAC>` or `…/$config` → (ssid, MAC, is_config); None for anything else."""
    head = prefix + "/"
    if not topic.startswith(head):
        return None
    parts = topic[len(head):].split("/")
    if len(parts) == 2 and mac_of(parts[1]) == parts[1]:
        return parts[0], parts[1], False
    if len(parts) == 3 and parts[2] == "$config" and mac_of(parts[1]) == parts[1]:
        return parts[0], parts[1], True
    return None


def previous_from(prefix: str, seen: dict[str, str]) -> dict[str, dict]:
    """What the broker has (retained) → MAC → {"ssid", "online", "config"}, for `clients(previous=…)`."""
    out: dict[str, dict] = {}
    for topic, payload in seen.items():
        t = client_topic(prefix, topic)
        if not t:
            continue
        ssid, mac, is_config = t
        entry = out.setdefault(mac, {"ssid": ssid})
        if is_config:
            try:
                entry["config"] = json.loads(payload)
            except ValueError:
                pass
        else:
            entry["ssid"] = ssid
            entry["online"] = payload == "online"
    return out


def stale(prefix: str, seen: dict[str, str], want: dict[str, str]) -> list[str]:
    """Client topics on the broker that the router no longer lists (or that moved network): to clear."""
    return sorted(t for t in seen if client_topic(prefix, t) and t not in want)
