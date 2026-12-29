"""Bridges a Linksys router and MQTT. Under the configured prefix (default `linksys`):

    linksys/<ssid>/<MAC>                 "online" / "offline"                          (retained)
    linksys/<ssid>/<MAC>/$config         JSON: names, address, reservation, where…     (retained)
    linksys/$mesh                        JSON: the mesh nodes (online, uplink)         (retained)
    linksys/$networks                    JSON: the SSIDs (main / guest), the LAN       (retained)
    linksys/$status                      "online" / "offline" (also the last-will)     (retained)

    linksys/<ssid>/<MAC>/name/set        the name in the Linksys app ("" removes it)
    linksys/<ssid>/<MAC>/type/set        the type (icon) in the Linksys app, e.g. "smartphone" ("" = the router's guess)
    linksys/<ssid>/<MAC>/reserve/set     reserve this IP for it in DHCP ("" removes the reservation)
    linksys/<ssid>/<MAC>/forget/set      make the router forget it (only while it's not connected)
    linksys/$reboot/set                  restart the whole Wi‑Fi system
    linksys/$refresh/set                 read everything from the router now
    linksys/$result                      each command's outcome: {"request", "topic", "ok", "error"}  (not retained)

A command's payload is the value, or JSON {"value": …, "request": "<id>", "description": …}; the
request id comes back in $result. The <ssid> level of a command is ignored (the MAC says which).

The router doesn't push changes: every `poll` seconds the bridge asks for what changed since the last
revision (a tiny answer when nothing did), and every `full_every` seconds it reads everything (device
list, DHCP leases and reservations, SSIDs). It publishes only what differs from what the broker has,
and clears the retained topics of clients the router no longer lists (or that moved to another
network) – also ones left from before it started, which it learns from the broker's retained messages.
Nothing is cleared while the router doesn't answer.

The router often loses sight of a device for a few seconds (a phone moving between mesh nodes, a sleeping
Apple TV) and then lists it again. So a device that disappears stays "online", with its last details, for
`offline_grace` seconds (default 60). If it's back within that time nothing says it was away: no message
at all if it's back where it was, only its new `$config` (node, band, address) if it moved. If it isn't,
it goes "offline" then, with `since` saying when the router first missed it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import aiomqtt

from . import model
from .config import Config
from .jnap import Jnap, JnapError

log = logging.getLogger("bridge")

FAILS_BEFORE_OFFLINE = 3
MAX_RETRY_WAIT = 60   # seconds between tries, at most, while the router keeps failing
ACTIONS = ("name", "type", "reserve", "forget")


def poll_wait(poll: float, fails: int) -> float:
    """Seconds until the next read: `poll`, doubling with every failed read in a row up to MAX_RETRY_WAIT, so a
    struggling router isn't asked at full speed; the first good read brings it back to `poll`."""
    if fails < 2:
        return poll
    return max(poll, min(poll * 2 ** min(fails - 1, 10), MAX_RETRY_WAIT))


class Bridge:
    def __init__(self, cfg: Config, jnap: Jnap | None = None):
        self.cfg = cfg
        self.p = cfg.mqtt.prefix
        self.jnap = jnap or Jnap(cfg.router, cfg.username, cfg.password)
        self.seen: dict[str, str] = {}          # what the broker has under the prefix (retained), as we last heard
        self.devices: dict[str, dict] = {}      # deviceID -> the router's record
        self.revision: int | None = None
        self.lan: dict | None = None
        self.leases: list[dict] = []
        self.signals: dict[str, int] = {}       # MAC -> Wi-Fi signal (dBm), from the full read
        self.main, self.guest, self.guest_enabled = "main", "guest", False
        self.full_at = 0.0
        self.missing: dict[str, float] = {}     # MAC -> when the router first stopped listing it as connected (still published online)
        self.lock = asyncio.Lock()
        self._commands: asyncio.Queue = asyncio.Queue()
        self._poll_now = asyncio.Event()

    # ------------------------------------------------------------------ reading the router
    async def read_full(self) -> None:
        out = await self.jnap.devices()
        self.devices = {d["deviceID"]: d for d in out.get("devices") or [] if d.get("deviceID")}
        self.revision = out.get("revision")
        lan = await self.jnap.optional("router/GetLANSettings")
        if lan is not None:
            self.lan = lan
        leases = await self.jnap.optional("router/GetDHCPClientLeases")
        if leases is not None:
            self.leases = leases.get("leases") or []
        wireless = await self.jnap.optional("nodes/networkconnections/GetNodesWirelessNetworkConnections")
        if wireless is not None:
            self.signals = model.wifi_signals(wireless)
        radios = await self.jnap.optional("wirelessap/GetRadioInfo")
        guest = await self.jnap.optional("guestnetwork/GetGuestRadioSettings")
        if radios is not None or guest is not None:
            main, g = model.ssids(radios, guest)
            self.main = main if radios is not None else self.main
            self.guest = g if guest is not None else self.guest
            if guest is not None:
                self.guest_enabled = bool(guest.get("isGuestNetworkEnabled"))
        self.full_at = time.monotonic()

    async def read_changes(self) -> bool:
        """What changed since the last revision. True if anything did."""
        out = await self.jnap.devices(since=self.revision)
        changed = out.get("devices") or []
        gone = out.get("deletedDeviceIDs") or []
        for d in changed:
            if d.get("deviceID"):
                self.devices[d["deviceID"]] = d
        for i in gone:
            self.devices.pop(i, None)
        rev = out.get("revision")
        moved = rev != self.revision or bool(changed) or bool(gone)
        self.revision = rev
        return moved

    def wanted(self, now: float | None = None) -> tuple[dict[str, str], dict[str, dict]]:
        devs = list(self.devices.values())
        now = now if now is not None else time.time()
        previous = model.previous_from(self.p, self.seen)
        state = model.clients(devs, self.lan, self.leases, self.main, self.guest, previous, now, self.signals, self.cfg.signal_step)
        self._hold_missing(state, previous, now)
        nets = model.networks(self.lan, self.main, self.guest, self.guest_enabled)
        return model.desired(self.p, state, model.mesh(devs), nets, self.lan), state

    def _hold_missing(self, state: dict[str, dict], previous: dict[str, dict], now: float) -> None:
        """The grace time: a client published as online that the router no longer lists as connected stays as
        it's published until `offline_grace` seconds have passed (`offline_grace_for` gives single devices their
        own time); then it goes offline, since when it was first missed."""
        for mac in list(self.missing):
            c = state.get(mac)
            if c is None or c["online"]:   # forgotten by the router, or back
                missed = self.missing.pop(mac)
                if c:
                    log.info("back after %ds, never published as offline: %s (%s)", now - missed, c["config"]["name"], mac)
        for mac, c in state.items():
            prev = previous.get(mac) or {}
            grace = self._grace(mac)
            if grace <= 0 or c["online"] or prev.get("online") is not True or "config" not in prev:
                continue
            missed = self.missing.setdefault(mac, now)
            if now - missed < grace:
                state[mac] = {"ssid": prev["ssid"], "online": True, "config": prev["config"]}
            else:
                del self.missing[mac]
                c["config"]["since"] = round(missed)

    def grace_due(self, now: float | None = None) -> bool:
        """Some client's grace time is over: publish, even though the router reports nothing new."""
        now = now if now is not None else time.time()
        return any(now - t >= self._grace(mac) for mac, t in self.missing.items())

    def _grace(self, mac: str) -> float:
        return self.cfg.offline_grace_for.get(mac.upper(), self.cfg.offline_grace)

    async def publish_state(self, client: aiomqtt.Client, now: float | None = None) -> int:
        """Publish what differs from the broker; clear clients that are gone. Returns how many messages."""
        before = model.previous_from(self.p, self.seen)
        want, state = self.wanted(now)
        n = 0
        for topic, payload in want.items():
            if self.seen.get(topic) != payload:
                await client.publish(topic, payload, qos=1, retain=True)
                self.seen[topic] = payload
                n += 1
        for topic in model.stale(self.p, self.seen, want):
            await client.publish(topic, b"", qos=1, retain=True)
            self.seen.pop(topic, None)
            n += 1
        self._log_changes(before, state)
        return n

    @staticmethod
    def _log_changes(before: dict[str, dict], after: dict[str, dict]) -> None:
        for mac, c in after.items():
            b, name = before.get(mac), c["config"]["name"]
            if not b:
                log.info("new: %s (%s) on %s, %s", name, mac, c["ssid"], "online" if c["online"] else "offline")
            elif b.get("online") != c["online"]:
                log.info("%s: %s (%s) on %s", "joined" if c["online"] else "left", name, mac, c["ssid"])
            elif (b.get("config") or {}).get("name") not in (None, name):
                log.info("renamed: %s → %s (%s)", b["config"]["name"], name, mac)
        for mac in before.keys() - after.keys():
            log.info("gone from the router's list: %s (%s)", (before[mac].get("config") or {}).get("name", "?"), mac)

    # ------------------------------------------------------------------ commands
    def parse_command(self, topic: str, payload: str) -> dict | None:
        """A `…/set` message → {"action", "mac"?, "value", "request", "description"}; None if it isn't one."""
        head = self.p + "/"
        if not topic.startswith(head) or not topic.endswith("/set"):
            return None
        parts = topic[len(head):-len("/set")].split("/")
        try:
            body = json.loads(payload) if payload.strip().startswith("{") else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = None
        value = payload if body is None else ("" if body.get("value") is None else str(body["value"]))
        cmd = {"value": value.strip(), "request": str((body or {}).get("request") or ""), "topic": topic,
               "description": str((body or {}).get("description") or "")}
        if parts in (["$reboot"], ["$refresh"]):
            return {**cmd, "action": parts[0][1:]}
        if len(parts) == 3 and parts[2] in ACTIONS and model.mac_of(parts[1]):
            return {**cmd, "action": parts[2], "mac": model.mac_of(parts[1])}
        return None

    def device_for(self, mac: str) -> dict | None:
        for d in self.devices.values():
            if model.is_node(d):
                continue
            if any(model.mac_of(x.get("macAddress")) == mac for x in (d.get("knownInterfaces") or []) + (d.get("connections") or [])):
                return d
        return None

    async def run_command(self, cmd: dict) -> None:
        """Carry out a command on the router (raises JnapError with a reason people can read)."""
        a = cmd["action"]
        if a == "reboot":
            await self.jnap.reboot()
            return
        if a == "refresh":
            return
        d = self.device_for(cmd["mac"])
        if not d:
            raise JnapError("The router doesn't list that device")
        if a == "name":
            await self.jnap.rename(d["deviceID"], cmd["value"])
        elif a == "type":
            await self.jnap.set_type(d["deviceID"], cmd["value"])
        elif a == "reserve":
            await self.jnap.reserve(cmd["mac"], cmd["value"] or None, cmd["description"] or model.device_name(d))
        elif a == "forget":
            if any(c.get("ipAddress") for c in d.get("connections") or []):
                raise JnapError("That device is connected: only devices that aren't can be forgotten")
            await self.jnap.forget(d["deviceID"])

    async def _worker(self, client: aiomqtt.Client) -> None:
        while True:
            cmd = await self._commands.get()
            result = {"request": cmd["request"], "topic": cmd["topic"], "ok": True}
            async with self.lock:
                try:
                    await self.run_command(cmd)
                    log.info("%s %s %r: done", cmd["action"], cmd.get("mac", ""), cmd["value"])
                    if cmd["action"] != "reboot":   # show the result at once (a rebooting router can't answer)
                        await self.read_full()
                        await self.publish_state(client)
                except (JnapError, OSError, ValueError, KeyError) as e:
                    result.update(ok=False, error=str(e) or e.__class__.__name__)
                    log.warning("%s %s %r failed: %s", cmd["action"], cmd.get("mac", ""), cmd["value"], e)
            try:
                await client.publish(f"{self.p}/$result", model.dumps(result), qos=1)
            except Exception as e:
                log.warning("couldn't publish the result: %s", e)

    # ------------------------------------------------------------------ run
    async def run(self) -> None:
        delay = 1
        loop = asyncio.get_running_loop()
        while True:
            began = loop.time()
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # a session always ends with an error (the broker went away), so the wait starts over when
                # it had been up for a while: back within a second or two of a broker restart, not 30 s later
                if loop.time() - began > 60:
                    delay = 1
                log.warning("broker connection: %s; retrying in %ss", e, delay)
            else:
                delay = 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    def on_message(self, topic: str, payload: str) -> None:
        cmd = self.parse_command(topic, payload)
        if cmd:
            self._commands.put_nowait(cmd)
        elif topic.endswith("/set"):
            log.warning("ignored %s = %r", topic, payload)
        elif topic != f"{self.p}/$result":
            if payload == "":
                self.seen.pop(topic, None)
            else:
                self.seen[topic] = payload

    async def _session(self) -> None:
        m = self.cfg.mqtt
        will = aiomqtt.Will(f"{self.p}/$status", "offline", qos=1, retain=True)
        async with aiomqtt.Client(m.host, m.port, username=m.username, password=m.password,
                                  identifier=m.client_id, will=will) as client:
            log.info("connected to broker %s:%d (prefix %s)", m.host, m.port, self.p)
            self.seen = {}
            await client.subscribe(f"{self.p}/#", qos=1)   # our retained topics (to clean up) and the commands
            tasks = [asyncio.create_task(self._poller(client)), asyncio.create_task(self._worker(client))]
            try:
                async for msg in client.messages:
                    payload = msg.payload.decode(errors="replace") if isinstance(msg.payload, (bytes, bytearray)) else str(msg.payload or "")
                    self.on_message(str(msg.topic), payload)
            finally:
                for t in tasks:
                    t.cancel()

    async def _poller(self, client: aiomqtt.Client) -> None:
        await asyncio.sleep(2)   # let the broker's retained messages arrive first
        fails, online = 0, None
        while True:
            try:
                async with self.lock:
                    full = self.revision is None or time.monotonic() - self.full_at >= self.cfg.full_every or self._poll_now.is_set()
                    if full:
                        await self.read_full()
                        changed = True
                    else:
                        changed = await self.read_changes()
                    if changed or self.grace_due():
                        n = await self.publish_state(client)
                        if n:
                            log.debug("published %d message(s)", n)
                fails = 0
                if online is not True:
                    online = True
                    await client.publish(f"{self.p}/$status", "online", qos=1, retain=True)
                    log.info("router %s: %d device record(s), SSIDs %s / %s", self.cfg.router, len(self.devices), self.main, self.guest)
            except (JnapError, OSError, ValueError, asyncio.TimeoutError) as e:
                fails += 1
                log.warning("router read failed (%d): %s", fails, e)
                if fails >= FAILS_BEFORE_OFFLINE and online is not False:
                    online = False
                    await client.publish(f"{self.p}/$status", "offline", qos=1, retain=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                fails += 1
                log.exception("poll cycle failed")
            self._poll_now.clear()
            try:
                await asyncio.wait_for(self._poll_now.wait(), poll_wait(self.cfg.poll, fails))
            except asyncio.TimeoutError:
                pass
