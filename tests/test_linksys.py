import asyncio
import json

import pytest

from linksys_mqtt import model
from linksys_mqtt import bridge as bridge_mod
from linksys_mqtt.bridge import Bridge, poll_wait
from linksys_mqtt.config import ConfigError, parse_config
from linksys_mqtt.jnap import JnapError

MASTER = {"deviceID": "n1", "nodeType": "Master", "friendlyName": "Linksys1", "model": {"modelNumber": "MX42"},
          "properties": [{"name": "userDeviceLocation", "value": "Ground Floor"}],
          "connections": [{"macAddress": "00:00:00:00:00:01", "ipAddress": "192.168.1.1"}]}
SAT = {"deviceID": "n2", "nodeType": "Slave", "friendlyName": "Linksys2", "properties": [{"name": "userDeviceLocation", "value": "Attic"}],
       "connections": []}
PHONE = {"deviceID": "d1", "friendlyName": "iPhone", "model": {"deviceType": "Mobile", "manufacturer": "Apple"},
         "properties": [{"name": "userDeviceName", "value": "Dana's iPhone"}],
         "knownInterfaces": [{"macAddress": "aa:bb:cc:00:00:01", "interfaceType": "Wireless", "band": "5GHz"}],
         "connections": [{"macAddress": "AA:BB:CC:00:00:01", "ipAddress": "192.168.1.57", "parentDeviceID": "n1"}]}
GUEST = {"deviceID": "d2", "friendlyName": "", "model": {"manufacturer": "Samsung"},
         "knownInterfaces": [{"macAddress": "AA:BB:CC:00:00:02", "interfaceType": "Wireless", "band": "2.4GHz"}],
         "connections": [{"macAddress": "AA:BB:CC:00:00:02", "ipAddress": "192.168.3.20", "isGuest": True, "parentDeviceID": "n1"}]}
PI = {"deviceID": "d3", "friendlyName": "homepi", "knownInterfaces": [{"macAddress": "AA:BB:CC:00:00:03", "interfaceType": "Wired"}],
      "connections": [{"macAddress": "AA:BB:CC:00:00:03", "ipAddress": "192.168.1.72", "parentDeviceID": "n1"}]}
OLD = {"deviceID": "d4", "friendlyName": "Old Laptop", "knownInterfaces": [{"macAddress": "AA:BB:CC:00:00:04", "interfaceType": "Wireless"}],
       "connections": []}
LAN = {"ipAddress": "192.168.1.1", "networkPrefixLength": 24, "hostName": "Linksys", "isDHCPEnabled": True,
       "dhcpSettings": {"reservations": [{"macAddress": "AA:BB:CC:00:00:03", "ipAddress": "192.168.1.72", "description": "homepi"},
                                          {"macAddress": "AA:BB:CC:00:00:99", "ipAddress": "192.168.1.101", "description": "KNX"}]}}
LEASES = [{"macAddress": "AA:BB:CC:00:00:02", "hostName": "Galaxy-A73", "ipAddress": "192.168.3.20"},
          {"macAddress": "AA:BB:CC:00:00:04", "hostName": "old-laptop", "ipAddress": "192.168.1.90"}]


def test_clients_mapping():
    c = model.clients([MASTER, SAT, PHONE, GUEST, PI, OLD], LAN, LEASES, "Experience", "Friends", {}, 1000)
    assert set(c) == {"AA:BB:CC:00:00:01", "AA:BB:CC:00:00:02", "AA:BB:CC:00:00:03", "AA:BB:CC:00:00:04"}   # nodes aren't clients
    phone = c["AA:BB:CC:00:00:01"]
    assert phone["ssid"] == "Experience" and phone["online"]
    cfg = phone["config"]
    assert cfg["name"] == "Dana's iPhone" and cfg["original"] == "iPhone" and cfg["user_name"] == "Dana's iPhone"
    assert cfg["ip"] == "192.168.1.57" and cfg["node"] == "Ground Floor" and cfg["band"] == "5GHz" and cfg["connection"] == "wireless"
    assert cfg["reserved"] is False and cfg["since"] == 1000 and cfg["manufacturer"] == "Apple" and cfg["type"] == "Mobile"
    g = c["AA:BB:CC:00:00:02"]
    assert g["ssid"] == "Friends" and g["config"]["network"] == "guest" and g["config"]["name"] == "Galaxy-A73"   # DHCP hostname
    pi = c["AA:BB:CC:00:00:03"]
    assert pi["ssid"] == "Experience" and pi["config"]["connection"] == "wired"
    assert pi["config"]["reserved"] and pi["config"]["reserved_ip"] == "192.168.1.72"
    old = c["AA:BB:CC:00:00:04"]
    assert not old["online"] and old["ssid"] == "Experience" and old["config"]["ip"] == "192.168.1.90" and old["config"]["node"] == ""


def test_offline_keeps_last_network_and_since():
    prev = {"AA:BB:CC:00:00:04": {"ssid": "Friends", "online": False, "config": {"since": 500, "network": "guest", "ip": "192.168.3.9"}},
            "AA:BB:CC:00:00:01": {"ssid": "Experience", "online": False, "config": {"since": 400}}}
    c = model.clients([PHONE, OLD], LAN, [], "Experience", "Friends", prev, 1000)
    assert c["AA:BB:CC:00:00:04"]["ssid"] == "Friends" and c["AA:BB:CC:00:00:04"]["config"]["since"] == 500
    assert c["AA:BB:CC:00:00:04"]["config"]["ip"] == "192.168.3.9"
    assert c["AA:BB:CC:00:00:01"]["config"]["since"] == 1000          # it just came online


def test_ssids_and_mesh_and_networks():
    radios = {"radios": [{"radioID": "RADIO_2.4GHz", "settings": {"ssid": "Experience"}}]}
    guest = {"isGuestNetworkEnabled": True, "radios": [{"guestSSID": "Friends/Guests"}]}
    assert model.ssids(radios, guest) == ("Experience", "Friends_Guests")
    assert model.ssids(None, None) == ("main", "guest")
    m = model.mesh([MASTER, SAT, PHONE])
    assert [(n["location"], n["online"], n["role"]) for n in m] == [("Ground Floor", True, "Master"), ("Attic", False, "Slave")]
    assert model.networks(LAN, "Experience", "Friends", True) == {
        "Experience": {"guest": False, "subnet": "192.168.1.0/24", "router": "192.168.1.1"}, "Friends": {"guest": True, "enabled": True}}


def test_reservations_skips_known_clients():
    state = model.clients([PI], LAN, [], "Experience", "Friends", {}, 1000)
    r = model.reservations(LAN, state)
    assert r == [{"mac": "AA:BB:CC:00:00:99", "ip": "192.168.1.101", "name": "KNX"}]   # homepi is already a known client
    assert model.reservations(None, {}) == []


def test_topics_and_stale():
    assert model.client_topic("linksys", "linksys/Experience/AA:BB:CC:00:00:01") == ("Experience", "AA:BB:CC:00:00:01", False)
    assert model.client_topic("linksys", "linksys/Experience/AA:BB:CC:00:00:01/$config") == ("Experience", "AA:BB:CC:00:00:01", True)
    assert model.client_topic("linksys", "linksys/$status") is None
    assert model.client_topic("linksys", "linksys/Experience/aa:bb:cc:00:00:01") is None
    seen = {"linksys/Experience/AA:BB:CC:00:00:09": "offline", "linksys/Experience/AA:BB:CC:00:00:09/$config": "{}",
            "linksys/$status": "online", "linksys/Experience/AA:BB:CC:00:00:01": "online"}
    want = {"linksys/Experience/AA:BB:CC:00:00:01": "online"}
    assert model.stale("linksys", seen, want) == ["linksys/Experience/AA:BB:CC:00:00:09", "linksys/Experience/AA:BB:CC:00:00:09/$config"]


class FakeJnap:
    def __init__(self):
        self.devs = [MASTER, PHONE, GUEST, OLD]
        self.revision = 10
        self.changes: dict = {"devices": [], "deletedDeviceIDs": []}
        self.calls = []
        self.fail = False

    async def devices(self, since=None):
        if self.fail:
            raise OSError("no route to host")
        self.calls.append(("devices", since))
        if since is None:
            return {"revision": self.revision, "devices": [dict(d) for d in self.devs]}
        return {"revision": self.revision, **self.changes}

    async def optional(self, action):
        return {"router/GetLANSettings": LAN, "router/GetDHCPClientLeases": {"leases": LEASES},
                "wirelessap/GetRadioInfo": {"radios": [{"settings": {"ssid": "Experience"}}]},
                "guestnetwork/GetGuestRadioSettings": {"isGuestNetworkEnabled": True, "radios": [{"guestSSID": "Friends"}]}}.get(action)

    async def rename(self, device_id, name):
        self.calls.append(("rename", device_id, name))

    async def set_type(self, device_id, kind):
        self.calls.append(("type", device_id, kind))

    async def reserve(self, mac, ip, description=""):
        self.calls.append(("reserve", mac, ip, description))

    async def forget(self, device_id):
        self.calls.append(("forget", device_id))

    async def reboot(self):
        self.calls.append(("reboot",))


class FakeClient:
    def __init__(self, bridge):
        self.bridge, self.sent = bridge, []

    async def publish(self, topic, payload, qos=1, retain=False):
        p = payload.decode() if isinstance(payload, bytes) else payload
        self.sent.append((topic, p, retain))
        self.bridge.on_message(topic, p)   # the broker echoes it back (we're subscribed to linksys/#)


def make(grace=0):
    cfg = parse_config({"router": "192.168.1.1", "password": "x", "offline_grace": grace})
    b = Bridge(cfg, jnap=FakeJnap())
    return b, FakeClient(b)


def test_publish_only_changes_and_clean_up():
    b, client = make()
    run = asyncio.run
    # left from an earlier run: a device the router no longer lists, and the phone under the wrong network
    b.on_message("linksys/Experience/AA:BB:CC:00:00:99", "offline")
    b.on_message("linksys/Experience/AA:BB:CC:00:00:99/$config", '{"name":"gone"}')
    b.on_message("linksys/Friends/AA:BB:CC:00:00:01", "offline")
    run(b.read_full())
    run(b.publish_state(client))
    topics = {t: p for t, p, _ in client.sent}
    assert topics["linksys/Experience/AA:BB:CC:00:00:01"] == "online"
    assert json.loads(topics["linksys/Experience/AA:BB:CC:00:00:01/$config"])["name"] == "Dana's iPhone"
    assert topics["linksys/Friends/AA:BB:CC:00:00:02"] == "online"
    assert topics["linksys/Experience/AA:BB:CC:00:00:04"] == "offline"
    assert topics["linksys/Experience/AA:BB:CC:00:00:99"] == "" and topics["linksys/Experience/AA:BB:CC:00:00:99/$config"] == ""
    assert topics["linksys/Friends/AA:BB:CC:00:00:01"] == ""
    assert all(r for t, p, r in client.sent)                                   # all retained
    assert json.loads(topics["linksys/$networks"])["Friends"]["guest"] is True
    # nothing changed: nothing published
    client.sent.clear()
    assert run(b.publish_state(client)) == 0 and client.sent == []
    # the phone leaves, the old laptop is forgotten by the router: only those change
    b.jnap.revision = 11
    phone_off = {**PHONE, "connections": []}
    b.jnap.changes = {"devices": [phone_off], "deletedDeviceIDs": ["d4"]}
    assert run(b.read_changes()) is True
    run(b.publish_state(client))
    changed = {t: p for t, p, _ in client.sent}
    assert changed["linksys/Experience/AA:BB:CC:00:00:01"] == "offline"
    assert changed["linksys/Experience/AA:BB:CC:00:00:04"] == "" and changed["linksys/Experience/AA:BB:CC:00:00:04/$config"] == ""
    assert "linksys/Friends/AA:BB:CC:00:00:02" not in changed
    # no change since the last revision
    b.jnap.changes = {"devices": [], "deletedDeviceIDs": []}
    assert run(b.read_changes()) is False


def test_commands():
    b, client = make()
    run = asyncio.run
    run(b.read_full())
    p = b.parse_command
    assert p("linksys/Experience/AA:BB:CC:00:00:01/name/set", "Dana") == {
        "action": "name", "mac": "AA:BB:CC:00:00:01", "value": "Dana", "request": "", "description": "",
        "topic": "linksys/Experience/AA:BB:CC:00:00:01/name/set"}
    c = p("linksys/x/aa:bb:cc:00:00:01/reserve/set", '{"value": "192.168.1.57", "request": "r1", "description": "Dana"}')
    assert c["mac"] == "AA:BB:CC:00:00:01" and c["value"] == "192.168.1.57" and c["request"] == "r1" and c["description"] == "Dana"
    assert p("linksys/$reboot/set", "")["action"] == "reboot"
    assert p("linksys/Experience/AA:BB:CC:00:00:01/colour/set", "x") is None
    assert p("linksys/Experience/AA:BB:CC:00:00:01", "online") is None
    run(b.run_command(p("linksys/Experience/AA:BB:CC:00:00:01/name/set", "")))
    assert b.jnap.calls[-1] == ("rename", "d1", "")
    run(b.run_command(p("linksys/Experience/AA:BB:CC:00:00:01/type/set", '{"value": "smartphone", "request": "r2"}')))
    assert b.jnap.calls[-1] == ("type", "d1", "smartphone")
    run(b.run_command(p("linksys/Experience/AA:BB:CC:00:00:04/reserve/set", "192.168.1.90")))
    assert b.jnap.calls[-1] == ("reserve", "AA:BB:CC:00:00:04", "192.168.1.90", "Old Laptop")
    with pytest.raises(JnapError, match="connected"):
        run(b.run_command(p("linksys/Experience/AA:BB:CC:00:00:01/forget/set", "")))
    run(b.run_command(p("linksys/Experience/AA:BB:CC:00:00:04/forget/set", "")))
    assert b.jnap.calls[-1] == ("forget", "d4")
    with pytest.raises(JnapError, match="doesn't list"):
        run(b.run_command(p("linksys/Experience/AA:BB:CC:00:00:77/name/set", "x")))

    async def worker_once():
        b._commands.put_nowait(p("linksys/Experience/AA:BB:CC:00:00:77/name/set", '{"value": "x", "request": "r9"}'))
        task = asyncio.create_task(b._worker(client))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if any(t == "linksys/$result" for t, _, _ in client.sent):
                break
        task.cancel()
    run(worker_once())
    result = next(json.loads(pl) for t, pl, r in client.sent if t == "linksys/$result")
    assert result["request"] == "r9" and result["ok"] is False and "doesn't list" in result["error"]
    assert not next(r for t, pl, r in client.sent if t == "linksys/$result")   # not retained


def test_grace_time():
    run = asyncio.run
    b, client = make(grace=60)
    topic = "linksys/Experience/AA:BB:CC:00:00:01"

    def router_says(phone, rev):
        b.jnap.revision, b.jnap.changes = rev, {"devices": [phone], "deletedDeviceIDs": []}
        assert run(b.read_changes()) is True

    run(b.read_full())
    run(b.publish_state(client, now=1000))
    since = json.loads(b.seen[topic + "/$config"])["since"]
    client.sent.clear()
    away = {**PHONE, "connections": []}
    # gone and back where it was within the grace time: not a single message
    router_says(away, 11)
    assert run(b.publish_state(client, now=1010)) == 0 and not b.grace_due(1050)
    router_says(PHONE, 12)
    assert run(b.publish_state(client, now=1030)) == 0 and client.sent == [] and b.missing == {}
    # gone and back on another node: only the new $config, still online since the same time
    router_says(away, 13)
    assert run(b.publish_state(client, now=1100)) == 0
    b.devices["n2"] = {**SAT, "connections": [{"macAddress": "00:00:00:00:00:02", "ipAddress": "192.168.1.2"}]}
    router_says({**PHONE, "connections": [{**PHONE["connections"][0], "parentDeviceID": "n2"}]}, 14)
    run(b.publish_state(client, now=1120))
    assert sorted(t for t, p, r in client.sent) == ["linksys/$mesh", topic + "/$config"]   # ($mesh: the test's satellite came up)
    cfg = json.loads(dict((t, p) for t, p, r in client.sent)[topic + "/$config"])
    assert cfg["node"] == "Attic" and cfg["since"] == since and b.seen[topic] == "online"
    # really gone: offline once the grace time is over, since when the router first missed it
    client.sent.clear()
    router_says(away, 15)
    assert run(b.publish_state(client, now=1200)) == 0
    assert run(b.publish_state(client, now=1259)) == 0 and not b.grace_due(1259) and b.grace_due(1260)
    run(b.publish_state(client, now=1261))
    sent = {t: p for t, p, r in client.sent}
    assert sent[topic] == "offline" and json.loads(sent[topic + "/$config"])["since"] == 1200 and b.missing == {}
    client.sent.clear()
    assert run(b.publish_state(client, now=1300)) == 0
    # a device that was already offline isn't held; one the router forgets while held is cleared at once
    router_says(PHONE, 16)
    run(b.publish_state(client, now=1400))
    router_says(away, 17)
    run(b.publish_state(client, now=1410))
    assert "AA:BB:CC:00:00:01" in b.missing
    b.jnap.revision, b.jnap.changes = 18, {"devices": [], "deletedDeviceIDs": ["d1"]}
    run(b.read_changes())
    client.sent.clear()
    run(b.publish_state(client, now=1415))
    assert (topic, "", True) in client.sent and b.missing == {}


def test_nothing_cleared_while_the_router_is_down():
    b, client = make()
    b.on_message("linksys/Experience/AA:BB:CC:00:00:01", "online")
    b.jnap.fail = True
    with pytest.raises(OSError):
        asyncio.run(b.read_full())
    assert client.sent == []


def test_waits_longer_while_the_router_keeps_failing():
    assert [poll_wait(5, n) for n in (0, 1, 2, 3, 4, 5, 5000)] == [5, 5, 10, 20, 40, 60, 60]
    assert poll_wait(90, 4) == 90   # never sooner than the normal pace


def test_poller_eases_off_and_returns_to_normal(monkeypatch):
    """Failed reads space out; the first good read is back to the normal pace (and says online again)."""
    b, client = make()
    waits = []

    async def no_sleep(_):
        pass

    async def fake_wait_for(aw, timeout):
        aw.close()
        waits.append(timeout)
        b.jnap.fail = len(waits) < 4
        if len(waits) == 5:
            raise asyncio.CancelledError
        raise asyncio.TimeoutError

    b.jnap.fail = True
    monkeypatch.setattr(bridge_mod.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(bridge_mod.asyncio, "wait_for", fake_wait_for)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(b._poller(client))
    assert waits == [5, 10, 20, 40, 5]
    assert [p for t, p, _ in client.sent if t == "linksys/$status"] == ["offline", "online"]


def test_reboot_works_while_the_device_list_fails():
    b, _ = make()
    b.jnap.fail = True
    asyncio.run(b.run_command(b.parse_command("linksys/$reboot/set", '{"request": "r1"}')))
    assert b.jnap.calls == [("reboot",)]


def test_config():
    with pytest.raises(ConfigError):
        parse_config({"router": "192.168.1.1"})
    c = parse_config({"router": "192.168.1.1", "password": "p", "mqtt": {"prefix": "/net/linksys/", "username": "u"}})
    assert c.mqtt.prefix == "net/linksys" and c.poll == 5 and c.full_every == 60 and c.offline_grace == 60 and c.username == "admin"
    with pytest.raises(ConfigError):
        parse_config({"router": "r", "password": "p", "poll": 0.5})


def test_reservation_description():
    from linksys_mqtt.jnap import reservation_description as rd
    assert rd("Nuki - Entrance") == "Nuki-Entrance"
    assert rd("Adi's iPhone") == "Adis-iPhone"
    assert rd("Old_Laptop (2)") == "Old-Laptop-2"
    assert rd("espresense-doorman") == "espresense-doorman"
    assert rd("  ") == "" and rd("") == ""
    assert rd("a b c", limit=3) == "a-b"


def test_grace_time_of_its_own_for_one_device():
    """`offline_grace_for`: a device that drops out for minutes at a time (a sleeping wired TV) gets a longer wait."""
    run = asyncio.run
    cfg = parse_config({"router": "192.168.1.1", "password": "x", "offline_grace": 60,
                        "offline_grace_for": {"aa:bb:cc:00:00:01": 360}})
    assert cfg.offline_grace_for == {"AA:BB:CC:00:00:01": 360.0}
    b, client = make(grace=60)
    b.cfg = cfg
    topic = "linksys/Experience/AA:BB:CC:00:00:01"
    run(b.read_full())
    run(b.publish_state(client, now=1000))
    client.sent.clear()
    b.jnap.revision, b.jnap.changes = 11, {"devices": [{**PHONE, "connections": []}], "deletedDeviceIDs": []}
    run(b.read_changes())
    assert run(b.publish_state(client, now=1010)) == 0
    assert run(b.publish_state(client, now=1300)) == 0 and not b.grace_due(1300)      # long past the usual 60 s
    assert b.grace_due(1370)
    run(b.publish_state(client, now=1371))
    sent = {t: p for t, p, r in client.sent}
    assert sent[topic] == "offline" and json.loads(sent[topic + "/$config"])["since"] == 1010
    for bad in ({"TV": 300}, {"AA:BB:CC:00:00:01": -1}, ["x"]):
        with pytest.raises(ConfigError):
            parse_config({"router": "r", "password": "x", "offline_grace_for": bad})
