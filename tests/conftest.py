from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from canfar_lab.config.settings import get_settings

CANFAR_SKILLS_SRC = (
    Path("/data/src/canfar-skills")
    if Path("/data/src/canfar-skills").is_dir()
    else Path(__file__).resolve().parent / "fixtures" / "canfar-skills"
)


def mock_canfar_skills_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use local canfar-skills tree or test fixtures instead of GitHub."""
    import shutil

    from canfar_lab.agent import addons as addons_mod

    def _fake_refresh(cache_root: Path, repo: str, paths):  # noqa: ANN001
        if repo != "astroai/canfar-skills":
            return "failed", f"unexpected repo {repo}"
        path_list = [paths] if isinstance(paths, str) else list(paths)
        cache_root.mkdir(parents=True, exist_ok=True)
        for rel in path_list:
            src = CANFAR_SKILLS_SRC / rel
            dst = cache_root / rel
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
            else:
                dst.mkdir(parents=True, exist_ok=True)
                name = Path(rel).name
                (dst / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
        return "cloned", repo

    monkeypatch.setattr(addons_mod, "_refresh_upstream_repo", _fake_refresh)


@pytest.fixture(autouse=True)
def clean_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    saved = dict(os.environ)
    # Code under test symlinks agent runtime dirs under $HOME and exports
    # session variables (XDG_*, SCRATCH, ...) into os.environ. A test that
    # forgets to isolate HOME must not relocate the host's ~/.cursor or
    # ~/.claude into a pytest temp dir that is later deleted.
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    # Clear any host environment variables that might pollute tests
    keys_to_remove = []
    for key in os.environ:
        if key.startswith(("CANFAR_LAB_", "XDG_")) or key in (
            "UV_CACHE_DIR",
            "PIP_CACHE_DIR",
            "PIXI_CACHE_DIR",
            "RATTLER_CACHE_DIR",
            "MAMBA_PKGS_DIRS",
            "WORK",
            "SRCDIR",
            "SCRATCH",
            "PROJECT",
        ):
            keys_to_remove.append(key)

    for key in keys_to_remove:
        monkeypatch.delenv(key, raising=False)

    # Version probes can hang on some installed CLIs; keep unit tests offline.
    monkeypatch.setenv("CANFAR_LAB_PROBE_VERSION", "0")
    # No provider calls from unit tests: a saved key is not checked online.
    monkeypatch.setenv("CANFAR_LAB_KEY_CHECK", "0")
    # Per-session state (open tabs, the resume answer) lives on $SCRATCH, or
    # the shared temp dir without one: keep each test's to itself.
    monkeypatch.setenv("CANFAR_LAB_SESSION_DIR", str(tmp_path_factory.mktemp("session")))

    # get_settings() caches a pydantic model that snapshots env vars at first
    # call; clear it so a previous test's monkeypatched WORK/SCRATCH cannot
    # leak into later tests through the cached object.
    get_settings.cache_clear()
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture(autouse=True)
def offline_npm_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never ask npm for dsh's newest release; they get the offline fallback.

    A test that needs dist-tags passes ``fetcher=`` to ``dsh_release.resolve``.
    """

    def _offline(*_args: object, **_kwargs: object) -> dict[str, str]:
        raise OSError("tests are offline")

    monkeypatch.setattr("canfar_lab.dsh_release.fetch_dist_tags", _offline)


@pytest.fixture(autouse=True)
def offline_model_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never fetch live provider model lists; routes use their yaml seed.

    A test that needs a catalog patches ``fetch_openai_compat_model_ids`` itself.
    """
    monkeypatch.setattr(
        "canfar_lab.agent.support.fetch_openai_compat_model_ids", lambda *_a, **_k: ()
    )
