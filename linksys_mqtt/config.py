"""The service's configuration (YAML):

    router: 192.168.1.1        # the main Linksys node
    username: admin            # optional (always "admin" on Linksys Smart Wi‑Fi)
    password: ...              # the router's admin password
    poll: 5                    # seconds between checks for changes (cheap: only what changed)
    full_every: 60             # seconds between full reads (device list, DHCP leases and reservations, SSIDs)
    offline_grace: 60          # seconds a device that disappeared stays "online" before it's published offline (0: none)
    signal_step: 3             # dBm: a device's Wi-Fi signal is republished only when it moved by more than this
    mqtt:
      host: 127.0.0.1
      port: 1883
      prefix: linksys
      username: ...            # optional
      password: ...            # optional
      client_id: linksys-mqtt
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


class ConfigError(ValueError):
    pass


@dataclass
class MqttConfig:
    host: str = "127.0.0.1"
    port: int = 1883
    prefix: str = "linksys"
    username: str | None = None
    password: str | None = None
    client_id: str = "linksys-mqtt"


@dataclass
class Config:
    router: str
    password: str
    mqtt: MqttConfig
    username: str = "admin"
    poll: float = 5.0
    full_every: float = 60.0
    offline_grace: float = 60.0
    signal_step: float = 3.0


def _str(v) -> str:
    return str(v).strip()


def parse_config(data: dict) -> Config:
    for key in ("router", "password"):
        if not data.get(key):
            raise ConfigError(f"missing required setting: {key}")
    m = data.get("mqtt") or {}
    prefix = _str(m.get("prefix", "linksys")).strip("/") or "linksys"
    if any(ch in prefix for ch in "+#"):
        raise ConfigError("mqtt.prefix can't contain + or #")
    mqtt = MqttConfig(host=_str(m.get("host", "127.0.0.1")), port=int(m.get("port", 1883)), prefix=prefix,
                      username=_str(m["username"]) if m.get("username") else None,
                      password=str(m["password"]) if m.get("password") else None,
                      client_id=_str(m.get("client_id", "linksys-mqtt")))
    poll, full = float(data.get("poll", 5)), float(data.get("full_every", 60))
    if poll < 1:
        raise ConfigError("poll must be at least 1 second")
    if full < poll:
        raise ConfigError("full_every must be at least poll")
    grace = float(data.get("offline_grace", 60))
    if grace < 0:
        raise ConfigError("offline_grace can't be negative")
    step = float(data.get("signal_step", 3))
    if step < 0:
        raise ConfigError("signal_step can't be negative")
    return Config(router=_str(data["router"]), password=str(data["password"]), username=_str(data.get("username", "admin")),
                  poll=poll, full_every=full, offline_grace=grace, signal_step=step, mqtt=mqtt)


def load_config(path: str | Path) -> Config:
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict):
        raise ConfigError("the config file must be a YAML mapping")
    return parse_config(data)
