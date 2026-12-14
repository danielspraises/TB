"""Switching on private remote access (phone, other laptops) for the dashboard.

The dashboard itself keeps listening on this computer only. A private tunnel
(Tailscale Serve) forwards your other devices to it, and the tunnel's address is
listed in config.toml under [dashboard] allowed_hosts so the dashboard accepts it.
A password is mandatory before any address is allowed.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Optional

from .. import settings_edit
from ..config import ConfigError, load_settings
from . import auth

HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
DEFAULT_PORT = 8765


def normalize_host(text: str, tailscale_only: bool = True) -> str:
    """'https://My-PC.tail1234.ts.net:443/' -> 'my-pc.tail1234.ts.net'.

    The setup wizard only accepts Tailscale addresses (always *.ts.net), so a typo or a
    bad paste can never allow an arbitrary domain. Someone who knows what they are doing
    can still list another tunnel's address by hand in config.toml."""
    host = text.strip().lower()
    host = re.sub(r"^[a-z]+://", "", host)
    host = host.split("/", 1)[0].split("?", 1)[0]
    host = host.rsplit(":", 1)[0] if re.search(r":\d+$", host) else host
    host = host.rstrip(".")
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise ValueError("That is this computer's own address. Use the address Tailscale shows, "
                         "like my-pc.tail1234.ts.net.")
    if not HOST_RE.match(host):
        raise ValueError("That does not look like a Tailscale address. It should look like "
                         "my-pc.tail1234.ts.net (letters, digits, dashes and dots).")
    if tailscale_only and not host.endswith(".ts.net"):
        raise ValueError("Tailscale addresses end in .ts.net, for example my-pc.tail1234.ts.net.")
    return host


def read_dashboard_section(config_path: str | Path) -> dict:
    """Never raises: the dashboard must open even when config.toml is broken."""
    defaults = {"allowed_hosts": [], "port": DEFAULT_PORT}
    try:
        data = tomllib.loads(Path(config_path).read_text(encoding="utf-8"))
        section = data.get("dashboard", {})
        hosts = [normalize_host(h, tailscale_only=False) for h in section.get("allowed_hosts", [])
                 if isinstance(h, str)]
        port = int(section.get("port", DEFAULT_PORT))
        return {"allowed_hosts": hosts, "port": port if 1024 <= port <= 65535 else DEFAULT_PORT}
    except (OSError, ValueError, tomllib.TOMLDecodeError, TypeError):
        return defaults


def _write_config(config_path: Path, data: dict) -> None:
    candidate = config_path.with_name(config_path.name + ".new")
    try:
        candidate.write_text(settings_edit.dump_toml(data), encoding="utf-8")
        try:
            load_settings(candidate)
        except ConfigError as exc:
            raise ValueError(f"config.toml has a problem that must be fixed first: {exc}") from exc
        config_path.with_name(config_path.name + ".bak").write_bytes(config_path.read_bytes())
        os.replace(candidate, config_path)
    finally:
        candidate.unlink(missing_ok=True)


def enable_remote(config_path: str | Path, hostname: str, password_file: str | Path,
                  password: Optional[str] = None) -> dict:
    """Allow `hostname`. Sets the password when one is given; refuses if none exists."""
    config_path = Path(config_path)
    host = normalize_host(hostname)
    if not config_path.exists():
        raise ValueError("There is no config.toml yet. Run setup.bat first.")
    if password is not None:
        auth.save_record(password_file, password)
    elif auth.load_record(password_file) is None:
        raise ValueError("Set a dashboard password first. Remote access is never allowed without one.")
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    section = data.setdefault("dashboard", {})
    hosts = list(dict.fromkeys([*section.get("allowed_hosts", []), host]))
    section["allowed_hosts"] = hosts
    _write_config(config_path, data)
    return {"host": host, "hosts": hosts}


def disable_remote(config_path: str | Path) -> None:
    config_path = Path(config_path)
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    if "dashboard" in data:
        data["dashboard"]["allowed_hosts"] = []
        _write_config(config_path, data)
