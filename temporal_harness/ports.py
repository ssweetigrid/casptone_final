"""
ports.py — single source of truth for ForgeCAD Temporal addresses.

UI, worker, and forgecad CLI MUST resolve the same host:port.
Default uses dedicated ports 7234/8234 so we never fight foreign stacks on :7233
(e.g. Docker GAH). Override with:

  FORGECAD_TEMPORAL_PORT / TEMPORAL_ADDRESS
  FORGECAD_TEMPORAL_UI_PORT / TEMPORAL_UI_URL
"""
from __future__ import annotations

import os
from typing import Tuple


DEFAULT_GRPC_PORT = 7234
DEFAULT_UI_PORT = 8234
DEFAULT_HOST = "127.0.0.1"


def grpc_port() -> int:
    if os.environ.get("TEMPORAL_ADDRESS"):
        _, _, p = os.environ["TEMPORAL_ADDRESS"].partition(":")
        if p.isdigit():
            return int(p)
    try:
        return int(os.environ.get("FORGECAD_TEMPORAL_PORT")
                   or os.environ.get("TEMPORAL_PORT")
                   or DEFAULT_GRPC_PORT)
    except Exception:
        return DEFAULT_GRPC_PORT


def ui_port() -> int:
    if os.environ.get("TEMPORAL_UI_URL"):
        try:
            from urllib.parse import urlparse
            p = urlparse(os.environ["TEMPORAL_UI_URL"]).port
            if p:
                return int(p)
        except Exception:
            pass
    try:
        return int(os.environ.get("FORGECAD_TEMPORAL_UI_PORT") or DEFAULT_UI_PORT)
    except Exception:
        return DEFAULT_UI_PORT


def grpc_addr() -> str:
    """Canonical TEMPORAL_ADDRESS string used by client + worker."""
    if os.environ.get("TEMPORAL_ADDRESS"):
        return os.environ["TEMPORAL_ADDRESS"].strip()
    return f"{DEFAULT_HOST}:{grpc_port()}"


def grpc_host_port_addr() -> Tuple[str, int, str]:
    addr = grpc_addr()
    host, _, port_s = addr.partition(":")
    host = host or DEFAULT_HOST
    try:
        port = int(port_s or grpc_port())
    except Exception:
        port = grpc_port()
    return host, port, f"{host}:{port}"


def ui_url() -> str:
    if os.environ.get("TEMPORAL_UI_URL"):
        return os.environ["TEMPORAL_UI_URL"].rstrip("/")
    return f"http://{DEFAULT_HOST}:{ui_port()}"


def apply_env(env: dict | None = None) -> dict:
    """Mutate/return env with TEMPORAL_* aligned to ForgeCAD defaults."""
    e = dict(env or os.environ)
    host, port, addr = grpc_host_port_addr()
    # If caller already set TEMPORAL_ADDRESS, respect it but sync FORGECAD_* mirrors
    if not e.get("TEMPORAL_ADDRESS"):
        e["TEMPORAL_ADDRESS"] = addr
    else:
        addr = e["TEMPORAL_ADDRESS"]
        host, _, port_s = addr.partition(":")
        try:
            port = int(port_s or port)
        except Exception:
            pass
    e.setdefault("TEMPORAL_NAMESPACE", "default")
    e.setdefault("TEMPORAL_TASK_QUEUE", "forgecad")
    e["FORGECAD_TEMPORAL_PORT"] = str(port)
    e["FORGECAD_TEMPORAL_UI_PORT"] = str(ui_port())
    if not e.get("TEMPORAL_UI_URL"):
        e["TEMPORAL_UI_URL"] = ui_url()
    return e
