"""User-facing text names commands one way: ``canfar lab <command>``.

``canfar-lab`` is the package (PyPI, ``--version``) and the standalone entry
point that image scripts and MCP configs call; ``astroai`` is the GitHub org,
Harbor project and MCP server name, not a command. Docs, help text, agent
instructions and notebooks must not tell people to run ``canfar-lab <cmd>`` or
``astroai <cmd>``.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUBCOMMANDS = (
    "init|clone|save|resume|status|clean|open|run|config|agent|studio|sync|cluster|jobs"
    "|help|model|env|kernel|web|desk|panel|workspace"
)
WRONG = re.compile(rf"\b(?:canfar-lab|astroai) (?:{SUBCOMMANDS})\b")
SCANNED = ("README.md", "docs", "skills", "rules", "templates", "src/canfar_lab")
SUFFIXES = {".md", ".mdc", ".py", ".ipynb", ".yaml", ".yml", ".toml", ".html", ".txt", ""}
#: Places that run the standalone entry point on purpose (scripts, not prose).
ALLOWED = {
    "src/canfar_lab/data/shell/profile.sh",
    "src/canfar_lab/data/agent/cli/agent-tools.sh",
    "templates/canfar-workspace/update-repos.sh",
}


def test_commands_are_spelled_canfar_lab() -> None:
    bad: list[str] = []
    for top in SCANNED:
        base = ROOT / top
        files = [base] if base.is_file() else base.rglob("*")
        for path in files:
            rel = path.relative_to(ROOT).as_posix()
            if not path.is_file() or path.suffix not in SUFFIXES or rel in ALLOWED:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if "canfar-lab sync watch" in line:  # docs quoting the image startup script
                    continue
                if WRONG.search(line):
                    bad.append(f"{rel}:{n}: {line.strip()[:120]}")
    assert not bad, "Use `canfar lab <command>` in user-facing text:\n" + "\n".join(bad)
