"""Studio tabs come from the image's tabs.json when it is there."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canfar_lab.cli.main import app
from canfar_lab.studio_tabs import DEFAULT_TABS, load_tabs

CONTAINERS_TABS = Path("/data/src/canfar-containers/config/studio-tabs.json")


def test_missing_or_bad_file_falls_back_to_defaults(tmp_path: Path) -> None:
    assert load_tabs(tmp_path / "nope.json") == DEFAULT_TABS
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_tabs(bad) == DEFAULT_TABS
    bad.write_text(json.dumps({"tabs": [{"id": "x", "port": "80"}]}), encoding="utf-8")
    assert load_tabs(bad) == DEFAULT_TABS


def test_reads_tabs_and_skips_broken_rows(tmp_path: Path) -> None:
    path = tmp_path / "tabs.json"
    rows = [
        {"id": "agent", "label": "Chat", "prefix": "/", "port": 3080},
        {"id": "rstudio", "label": "RStudio", "prefix": "/rstudio", "port": 8787},
        {"id": "broken", "prefix": "/b", "port": True},
    ]
    path.write_text(json.dumps({"tabs": rows}), encoding="utf-8")
    tabs = load_tabs(path)
    assert [t.id for t in tabs] == ["agent", "rstudio"]
    assert tabs[1].path == "/rstudio/"
    assert tabs[0].path == "/"


def test_port_env_overrides_the_listed_port(monkeypatch: pytest.MonkeyPatch) -> None:
    jupyter = next(t for t in DEFAULT_TABS if t.id == "jupyter")
    monkeypatch.setenv("ASTROAI_JUPYTER_PORT", "9999")
    assert jupyter.live_port() == 9999
    monkeypatch.setenv("ASTROAI_JUPYTER_PORT", "junk")
    assert jupyter.live_port() == 8888


@pytest.mark.skipif(not CONTAINERS_TABS.is_file(), reason="canfar-containers not checked out")
def test_defaults_match_the_shipped_containers_file() -> None:
    shipped = load_tabs(CONTAINERS_TABS)
    assert [(t.id, t.label, t.prefix, t.port, t.port_env) for t in shipped] == [
        (t.id, t.label, t.prefix, t.port, t.port_env) for t in DEFAULT_TABS
    ]


def test_studio_status_lists_the_image_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tabs.json"
    rows = [
        {"id": "agent", "label": "Chat", "prefix": "/", "port": 3080},
        {"id": "rstudio", "label": "RStudio", "prefix": "/rstudio", "port": 8787},
    ]
    path.write_text(json.dumps({"tabs": rows}), encoding="utf-8")
    monkeypatch.setenv("ASTROAI_STUDIO_TABS", str(path))

    def _down(*_args: object, **_kwargs: object) -> None:
        raise OSError("proxy down")

    monkeypatch.setattr("canfar_lab.cli.studio.httpx.get", _down)
    monkeypatch.setattr("canfar_lab.cli.studio._check_port_open", lambda host, port: port == 8787)
    res = CliRunner().invoke(app, ["--json", "studio", "status"])
    assert res.exit_code == 0, res.output
    services = json.loads(res.output)["services"]
    assert list(services) == ["agent", "rstudio"]
    assert services["rstudio"] == {
        "name": "RStudio",
        "port": 8787,
        "path": "/rstudio/",
        "up": True,
        **({"session_only": True} if "session_only" in services["rstudio"] else {}),
    }
