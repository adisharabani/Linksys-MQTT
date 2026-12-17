"""The Linksys router's local JNAP API (Velop and other Linksys Smart Wi‑Fi routers).

    POST http://<router>/JNAP/
    X-JNAP-Action: http://linksys.com/jnap/<action>
    X-JNAP-Authorization: Basic base64(admin:<password>)
    body: JSON (often {})

Read: devicelist/GetDevices3 (with {"sinceRevision": n}: only what changed since), router/GetLANSettings
(DHCP reservations), router/GetDHCPClientLeases (hostnames), wirelessap/GetRadioInfo (SSID),
guestnetwork/GetGuestRadioSettings (guest SSID).
Write: devicelist/SetDeviceProperties (the name and type in the Linksys app), devicelist/DeleteDevice (forget an
offline device), router/SetLANSettings (DHCP reservations; everything else sent back as it was),
core/Reboot (restart the whole mesh, like "Restart Network" in the app).
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import re
import urllib.request

from .model import mac_of


def reservation_description(name: str, limit: int = 63) -> str:
    """A device name as a DHCP reservation description the router accepts: letters, digits and dashes
    only (it answers ErrorReservationDescriptionInvalid to spaces), e.g. "Nuki - Entrance" → "Nuki-Entrance"."""
    desc = re.sub(r"['’`]", "", name or "")
    desc = re.sub(r"[^A-Za-z0-9]+", "-", desc).strip("-")
    return desc[:limit].rstrip("-")


class JnapError(Exception):
    pass


class Jnap:
    def __init__(self, host: str, user: str, password: str, timeout: float = 15):
        self.host, self.timeout = host, timeout
        self._auth = base64.b64encode(f"{user}:{password}".encode()).decode()

    def post_sync(self, action: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(f"http://{self.host}/JNAP/", data=json.dumps(body or {}).encode(), method="POST", headers={
            "Content-Type": "application/json", "X-JNAP-Authorization": f"Basic {self._auth}",
            "X-JNAP-Action": f"http://linksys.com/jnap/{action}"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            out = json.load(r)
        if out.get("result") != "OK":
            raise JnapError(f"{action}: {out.get('result')}")
        return out.get("output") or {}

    async def post(self, action: str, body: dict | None = None) -> dict:
        return await asyncio.to_thread(self.post_sync, action, body)

    # ------------------------------------------------------------------ reads
    async def devices(self, since: int | None = None) -> dict:
        return await self.post("devicelist/GetDevices3", {"sinceRevision": since} if since is not None else None)

    async def optional(self, action: str) -> dict | None:
        """A read that only adds detail: None if it fails."""
        try:
            return await self.post(action)
        except (JnapError, OSError, ValueError):
            return None

    # ------------------------------------------------------------------ writes
    async def rename(self, device_id: str, name: str) -> None:
        name = " ".join(name.split())
        if len(name) > 60:
            raise JnapError("A name has at most 60 characters")
        body = ({"deviceID": device_id, "propertiesToModify": [{"name": "userDeviceName", "value": name}]} if name
                else {"deviceID": device_id, "propertiesToRemove": ["userDeviceName"]})
        await self.post("devicelist/SetDeviceProperties", body)

    async def set_type(self, device_id: str, kind: str) -> None:
        """The device type the Linksys app shows (its icon): one of the app's own values, like "smartphone",
        "laptop-mac" or "net-camera"; "" removes it, so the router's own guess shows again."""
        kind = kind.strip()
        if kind and not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", kind) or len(kind) > 40:
            raise JnapError("Not a Linksys device type")
        body = ({"deviceID": device_id, "propertiesToModify": [{"name": "userDeviceType", "value": kind}]} if kind
                else {"deviceID": device_id, "propertiesToRemove": ["userDeviceType"]})
        await self.post("devicelist/SetDeviceProperties", body)

    async def forget(self, device_id: str) -> None:
        await self.post("devicelist/DeleteDevice", {"deviceID": device_id})

    async def reserve(self, mac: str, ip: str | None, description: str = "") -> None:
        """Reserve `ip` for `mac` in the household network's DHCP (ip None/"": remove its reservation)."""
        mac = mac_of(mac)
        if not mac:
            raise JnapError("Not a MAC address")
        lan = await self.post("router/GetLANSettings")
        dhcp = dict(lan["dhcpSettings"])
        others = [r for r in dhcp.get("reservations") or [] if mac_of(r.get("macAddress")) != mac]
        if ip:
            net = ipaddress.ip_network(f"{lan['ipAddress']}/{lan['networkPrefixLength']}", strict=False)
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                raise JnapError("Not an IP address") from None
            if addr not in net or str(addr) == lan["ipAddress"]:
                raise JnapError(f"Only addresses on the household network ({net}) can be reserved")
            if any(r.get("ipAddress") == ip for r in others):
                raise JnapError(f"{ip} is already reserved for another device")
            desc = reservation_description(description, lan.get("maxDHCPReservationDescriptionLength", 63)) or mac.replace(":", "")
            others.append({"macAddress": mac, "ipAddress": ip, "description": desc})
        dhcp["reservations"] = others
        payload = {k: lan[k] for k in ("ipAddress", "networkPrefixLength", "hostName", "isDHCPEnabled")}
        await self.post("router/SetLANSettings", {**payload, "dhcpSettings": dhcp})

    async def reboot(self) -> None:
        """Restart the Wi‑Fi system. The router may drop the connection as it goes down: that counts as done."""
        await self.post("core/GetDeviceInfo")   # it answers: so a lost answer below means it's restarting
        try:
            await self.post("core/Reboot")
        except (OSError, ValueError):
            pass
