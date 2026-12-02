"""Studio tab strip: ids, labels, loopback ports and URL paths.

The CANFAR Studio image ships the tab list as ``/opt/astroai/studio/tabs.json``
(``canfar-containers/config/studio-tabs.json``); its proxy routes from it.
Read that file when present so ``studio status`` and ``open`` match the image,
and fall back to the same defaults on a laptop or an older image.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

#: Installed by the CANFAR Studio image. ``ASTROAI_STUDIO_TABS`` overrides it.
TABS_FILE = Path("/opt/astroai/studio/tabs.json")
TABS_FILE_ENV = "ASTROAI_STUDIO_TABS"

#: Chat (dsh) and Settings ports: the defaults behind ``studio --port`` and
#: ``web --port``.
CHAT_PORT = 3080
SETTINGS_PORT = 4792


@dataclass(frozen=True)
class StudioTab:
    id: str
    label: str
    prefix: str
    port: int
    port_env: str = ""

    @property
    def path(self) -> str:
        """URL path below the session prefix, always ending in ``/``."""
        return self.prefix if self.prefix.endswith("/") else self.prefix + "/"

    def live_port(self) -> int:
        """The port this tab listens on, honouring its ``port_env`` override."""
        raw = os.environ.get(self.port_env, "").strip() if self.port_env else ""
        return int(raw) if raw.isdigit() else self.port


DEFAULT_TABS: tuple[StudioTab, ...] = (
    StudioTab("agent", "Chat", "/", CHAT_PORT, "DSH_PORT"),
    StudioTab("terminal", "Terminal", "/terminal", 4793, "ASTROAI_TERMINAL_PORT"),
    StudioTab("jupyter", "JupyterLab", "/jupyter", 8888, "ASTROAI_JUPYTER_PORT"),
    StudioTab("marimo", "marimo", "/marimo", 2718, "ASTROAI_MARIMO_PORT"),
    StudioTab("vscode", "VS Code", "/vscode", 8080, "ASTROAI_VSCODE_PORT"),
    StudioTab("lab", "Settings", "/lab", SETTINGS_PORT, "CANFAR_LAB_WEB_PORT"),
)


def _tabs_path() -> Path:
    raw = os.environ.get(TABS_FILE_ENV, "").strip()
    return Path(raw) if raw else TABS_FILE


def _parse(row: object) -> StudioTab | None:
    if not isinstance(row, dict):
        return None
    tab_id, label, prefix, port = (row.get(k) for k in ("id", "label", "prefix", "port"))
    if not (isinstance(tab_id, str) and tab_id and isinstance(prefix, str)):
        return None
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        return None
    port_env = row.get("port_env")
    return StudioTab(
        id=tab_id,
        label=label if isinstance(label, str) and label else tab_id,
        prefix=prefix,
        port=port,
        port_env=port_env if isinstance(port_env, str) else "",
    )


def load_tabs(path: Path | None = None) -> tuple[StudioTab, ...]:
    """Tabs from the image's ``tabs.json``, else :data:`DEFAULT_TABS`.

    A missing, unreadable or malformed file falls back to the defaults; rows
    that do not parse are skipped.
    """
    path = path or _tabs_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return DEFAULT_TABS
    rows = data.get("tabs") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return DEFAULT_TABS
    tabs = tuple(tab for tab in (_parse(row) for row in rows) if tab is not None)
    return tabs or DEFAULT_TABS
