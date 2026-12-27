# linksys-mqtt

A small, standalone service that publishes a **Linksys** router's devices (Velop mesh and other Linksys
Smart Wi‑Fi routers) to **MQTT**: who's connected to which network, as retained messages, with the
names, address and DHCP reservation of each. It also takes a few commands over MQTT – rename a device,
reserve its address, forget it, restart the Wi‑Fi – so nothing else needs the router's password.

It talks to the router's local JNAP API (the one the Linksys app and the router's web page use). The
router doesn't push changes, so the service asks it every few seconds what changed since last time (a
tiny request when nothing did) and reads everything once a minute.

## Topics

Under the configured prefix (default `linksys`). `<ssid>` is the network's name (e.g. `Experience`,
or the guest network's, e.g. `Friends`); `<MAC>` is upper-case with colons, e.g. `A4:83:E7:12:34:56`.

| Topic | Meaning | Retained |
|---|---|---|
| `linksys/<ssid>/<MAC>` | `online` while it's connected, `offline` while the router only remembers it | yes |
| `linksys/<ssid>/<MAC>/$config` | JSON about it (below) | yes |
| `linksys/$mesh` | JSON list of the mesh nodes: `name`, `location`, `role` (`Master`/`Slave`), `model`, `ip`, `online`, `uplink` | yes |
| `linksys/$networks` | JSON: `{"<main ssid>": {"guest": false, "subnet", "router"}, "<guest ssid>": {"guest": true, "enabled"}}` | yes |
| `linksys/$status` | `online` / `offline` – whether the service reaches the router (also its MQTT last-will) | yes |
| `linksys/$result` | the outcome of each command (below) | no |

A device is under the network it's connected to. Wired devices on the household LAN are under the main
network's SSID (`"connection": "wired"`). One that isn't connected stays under the network it was last
seen on. When a device moves to the other network, or the router stops listing it (forgotten, or
dropped by the router), its old retained topics are cleared – also ones left from an earlier run, which
the service learns from the broker when it starts. Nothing is cleared while the router doesn't answer.

**Grace time.** The router often loses sight of a device for a few seconds – a phone moving between mesh
nodes, a sleeping Apple TV – and then lists it again. So a device that disappears stays `online`, with
its last details, for `offline_grace` seconds (default 60). If it's back within that time, nothing says
it was away: no message at all if it's back where it was, only its new `$config` (node, band, address) if
it moved. If it isn't back, it's published `offline` then, and `since` says when the router first missed
it – not when the grace time ended. So a device that really leaves shows as offline up to a minute late.

### `$config`

```json
{
  "name": "Dana's iPhone",          // as the Linksys app shows it: the name set there, else the device's own, else its DHCP hostname
  "original": "iPhone",             // the device's own name (ignoring the one set in the app)
  "user_name": "Dana's iPhone",     // the name set in the Linksys app ("" if none)
  "hostname": "Danas-iPhone",       // the hostname it gave when it asked for an address (DHCP)
  "ip": "192.168.1.57",             // its address (the last one it had, while offline)
  "reserved": true,                 // DHCP reserves an address for it…
  "reserved_ip": "192.168.1.57",    // …this one
  "network": "main",                // "main" or "guest"
  "connection": "wireless",         // "wireless" / "wired"
  "band": "5GHz",
  "node": "Living Room",            // the mesh node it's connected through (while online)
  "manufacturer": "Apple", "model": "iPhone", "type": "Mobile", "os": "iOS",
  "device_id": "…",                 // the router's device id (several MACs can share one)
  "since": 1767600000,              // when it last went online / offline (Unix time)
  "router_model": {…}, "unit": {…}, "properties": {…}   // the router's raw guesses, for the curious
}
```

### Commands

Publish to a client's topic plus the action and `/set`:

| Topic | Payload | Does |
|---|---|---|
| `linksys/<ssid>/<MAC>/name/set` | a name, or empty | sets (or removes) the name in the Linksys app |
| `linksys/<ssid>/<MAC>/type/set` | a Linksys app type, e.g. `smartphone`, `laptop-mac`, `net-camera`, or empty | sets the device type (icon) in the Linksys app; empty goes back to the router's guess |
| `linksys/<ssid>/<MAC>/reserve/set` | an IP, or empty | reserves that address for it in DHCP (or removes its reservation) |
| `linksys/<ssid>/<MAC>/forget/set` | anything | makes the router forget it – only while it isn't connected |
| `linksys/$reboot/set` | anything | restarts the whole Wi‑Fi system (everything is offline for 3–5 minutes) |
| `linksys/$refresh/set` | anything | reads everything from the router now |

The payload may also be JSON – `{"value": "192.168.1.57", "request": "r42", "description": "Dana"}` – and
the outcome comes back on `linksys/$result` as `{"request": "r42", "topic": "…", "ok": true}` or with
`"ok": false, "error": "192.168.1.57 is already reserved for another device"`. After a command the
service re-reads the router, so its topics already show the change when the result arrives.

## Configure

Copy `config.example.yaml`. `router` (the main node's address) and `password` (the router's admin
password) are required. Optional: `poll`, `full_every`, and `offline_grace` (seconds a device that
disappeared stays `online` before it's published `offline`; 0 publishes at once), and `offline_grace_for`
(a grace time of its own for single devices, `"MAC": seconds` – for one that drops off the network for
minutes at a time, like a wired TV in standby).

## Run

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
./venv/bin/python -m linksys_mqtt -c config.yaml        # -v for debug logging
```

To run it as a service, `infra/install.sh` sets up a `linksys-mqtt` system user, a venv in
`/opt/linksys-mqtt`, `/etc/linksys-mqtt.yaml` (from the example the first time – fill it in), and the
systemd unit (`systemd/linksys-mqtt.service`), then enables and starts it. Safe to re-run.

## Develop / test

```bash
pip install -r requirements.txt pytest
pytest -q
```

The mapping from the router's data to topics, the clean-up of stale topics, change detection and the
commands are unit-tested without a router or a broker.
