from __future__ import annotations

from pathlib import Path

import pytest

from canfar_lab.agent import install as install_mod
from canfar_lab.errors import LabError


def test_gh_release_uses_public_curl_when_gh_not_authed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(install_mod, "_gh_auth_ok", lambda: False)
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: tmp_path / "bin")
    (tmp_path / "bin").mkdir()
    seen: list[tuple[str, str, Path]] = []

    def fake_curl(repo: str, asset: str, dest: Path) -> None:
        seen.append((repo, asset, dest))
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Minimal tar.gz with a codex binary inside.
        import tarfile

        bin_path = tmp_path / "codex"
        bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
        bin_path.chmod(0o755)
        with tarfile.open(dest, "w:gz") as tf:
            tf.add(bin_path, arcname="codex")

    monkeypatch.setattr(install_mod, "_download_public_gh_release", fake_curl)
    install_mod._gh_release_bin("openai/codex", "codex-x86_64-unknown-linux-musl.tar.gz", "codex")
    assert seen
    assert (tmp_path / "bin" / "codex").is_file()


def test_gh_release_lands_codex_package_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Package archives land share/codex + sibling host + bwrap on PATH."""
    import tarfile

    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setattr(install_mod, "_gh_auth_ok", lambda: False)
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: bin_dir)

    def fake_curl(repo: str, asset: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        pkg = tmp_path / "pkg"
        (pkg / "bin").mkdir(parents=True)
        (pkg / "codex-resources").mkdir()
        (pkg / "codex-path").mkdir()
        (pkg / "codex-package.json").write_text('{"layoutVersion":1}\n', encoding="utf-8")
        for name in ("codex", "codex-code-mode-host"):
            p = pkg / "bin" / name
            p.write_text(f"#!/bin/sh\necho {name}\n", encoding="utf-8")
            p.chmod(0o755)
        bwrap = pkg / "codex-resources" / "bwrap"
        bwrap.write_text("#!/bin/sh\n", encoding="utf-8")
        bwrap.chmod(0o755)
        (pkg / "codex-path" / "rg").write_text("#!/bin/sh\n", encoding="utf-8")
        with tarfile.open(dest, "w:gz") as tf:
            for path in pkg.rglob("*"):
                if path.is_file():
                    tf.add(path, arcname=str(path.relative_to(pkg)))

    monkeypatch.setattr(install_mod, "_download_public_gh_release", fake_curl)
    install_mod._gh_release_bin(
        "openai/codex",
        "codex-package-x86_64-unknown-linux-musl.tar.gz",
        "codex",
    )

    assert (bin_dir / "codex").is_symlink()
    assert (bin_dir / "codex-code-mode-host").is_symlink()
    assert (bin_dir / "bwrap").is_symlink()
    share = tmp_path / "share" / "codex" / "current"
    assert (share / "codex-package.json").is_file()
    assert (bin_dir / "codex").resolve() == (share / "bin" / "codex").resolve()


def test_gh_release_requires_auth_when_flag_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install_mod, "_gh_auth_ok", lambda: False)
    with pytest.raises(LabError, match="requires GitHub CLI authentication"):
        install_mod._gh_release_bin(
            "private/org",
            "tool.tar.gz",
            "tool",
            requires_gh_auth=True,
        )


def test_gh_release_retry_after_an_interrupted_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leftover archive from a failed run must not block the next install.

    ``gh release download`` refuses to overwrite an existing file.
    """
    import tarfile

    from canfar_lab.agent import install_fetch

    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    asset = "codex-x86_64-unknown-linux-musl.tar.gz"
    (tmp / asset).write_bytes(b"partial")  # left by an interrupted install
    monkeypatch.setattr(install_mod, "_gh_auth_ok", lambda: True)
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: bin_dir)
    monkeypatch.setattr(install_fetch, "_require", lambda _name: None)

    def fake_gh(cmd: list[str], **_kw: object) -> None:
        target = Path(cmd[cmd.index("-D") + 1]) / asset
        if target.exists():
            raise LabError(f"{target} already exists (use `--clobber` to overwrite)")
        binary = tmp_path / "codex"
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        with tarfile.open(target, "w:gz") as tf:
            tf.add(binary, arcname="codex")

    monkeypatch.setattr(install_fetch, "run", fake_gh)
    install_mod._gh_release_bin("openai/codex", asset, "codex")
    assert (bin_dir / "codex").is_file()
    leftovers = [p.name for p in tmp.iterdir() if p.name != asset]
    assert leftovers == []
