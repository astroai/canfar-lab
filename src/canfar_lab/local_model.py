"""An opt-in local model for Chat: Gemma 4 E2B served by llama.cpp on loopback.

For someone with no provider key yet. The weights are staged once on ``/arc``
by an operator (``canfar lab model stage --to DIR``; sessions find them through
``CANFAR_LAB_MODEL_DIR``) and copied to ``$SCRATCH/.canfar-lab/models`` the
first time a user picks the local model. With nothing staged they come from
Hugging Face, straight to ``$SCRATCH``. Never to ``$HOME`` (quota).

``llama-server`` listens on ``127.0.0.1`` only. Chat (dsh) reaches it through
a hand-declared ``local`` route, which is the default model only while the
local model is chosen; switching back restores the previous default.

The choice is kept in ``~/.canfar/lab/local-model.json`` so it survives a
session restart; ``canfar lab model ensure`` (the image's startup hook) brings
the server back. Runtime state (pid, port) lives next to the weights on
``$SCRATCH``, which dies with the session like the process does.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from canfar_lab.errors import LabError

# -- the model ----------------------------------------------------------------

MODEL_NAME = "Gemma 4 E2B"
MODEL_REPO = "ggml-org/gemma-4-E2B-it-GGUF"
MODEL_FILE = "gemma-4-E2B-it-Q4_0.gguf"
MODEL_SIZE = 2_841_481_184
MODEL_SHA256 = "8e30dff3ac4c8434c49a7036fa15564bdbb6044e42bf04550bf1a096ad7e6a52"
MODEL_LICENSE = "Apache-2.0"
MODEL_URL = f"https://huggingface.co/{MODEL_REPO}/resolve/main/{MODEL_FILE}"
MANIFEST = "manifest.json"

#: dsh route and model id (``--alias`` on llama-server).
PROVIDER_ID = "local"
#: dsh refuses a route without a credential, so the server gets a per-user key
#: (in dsh credentials, 0600); it also keeps other local processes off it.
KEY_ENV = "CANFAR_LAB_LOCAL_MODEL_KEY"
MODEL_ID = "gemma-4-e2b"
#: Chat's system prompt and tool list alone are ~5.7k tokens; dsh budgets the
#: reply from what is left, so 8k leaves it almost nothing.
CONTEXT = 16384
MAX_OUTPUT = 2048

#: Refuse below these: the model needs ~3.5 GB resident and leaves room for work.
MIN_RAM_BYTES = 6 * 1024**3
MIN_CORES = 2

SERVER_PATH = Path("/opt/astroai/bin/llama-server")
SERVER_ENV = "CANFAR_LAB_LLAMA_SERVER"
MODEL_DIR_ENV = "CANFAR_LAB_MODEL_DIR"
#: Preferred port, so the dsh route stays the same across restarts.
PREFERRED_PORT = 11435
HEALTH_TIMEOUT_SEC = 600.0

LIMITS = (
    f"{MODEL_NAME} runs on this session's CPU: private and free, but slower "
    "(the first reply takes about a minute, then 5-15 words a second) and weaker "
    "than a provider model. It uses about 3.5 GB of RAM."
)

Say = Callable[[str], None]


def _print(msg: str) -> None:
    print(msg, flush=True)


# -- paths and state ------------------------------------------------------------


def choice_file(home: Path | None = None) -> Path:
    from canfar_lab.core.state_home import lab_home

    return lab_home(home) / "local-model.json"


def read_choice(home: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads(choice_file(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_choice(home: Path | None, data: dict[str, Any]) -> None:
    path = choice_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def enabled(home: Path | None = None) -> bool:
    return bool(read_choice(home).get("enabled"))


def cache_dir() -> Path:
    """``$SCRATCH/.canfar-lab/models``: the session's copy of the weights."""
    from canfar_lab.config.settings import get_settings

    scratch = get_settings().resolve_scratch_dir()
    if scratch is None:
        raise LabError(
            "No writable $SCRATCH for the model (2.8 GB).",
            hint="The weights never go to your home (quota). Set SCRATCH to a local disk.",
        )
    return scratch / ".canfar-lab" / "models"


def staged_dir() -> Path | None:
    """The operator's shared copy: ``$CANFAR_LAB_MODEL_DIR`` or ``model_dir`` in config."""
    raw = os.environ.get(MODEL_DIR_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    from canfar_lab.config.settings import get_settings

    return get_settings().model_dir


def server_binary() -> str | None:
    """``$CANFAR_LAB_LLAMA_SERVER``, then the image's copy, then ``PATH``."""
    raw = os.environ.get(SERVER_ENV, "").strip()
    if raw:
        return raw if os.access(raw, os.X_OK) else None
    if os.access(SERVER_PATH, os.X_OK):
        return str(SERVER_PATH)
    return shutil.which("llama-server")


# -- resources -------------------------------------------------------------------


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def memory_bytes() -> int:
    """RAM this session may use: the cgroup limit, else MemTotal."""
    total = 0
    meminfo = _read("/proc/meminfo") or ""
    for line in meminfo.splitlines():
        if line.startswith("MemTotal:"):
            total = int(line.split()[1]) * 1024
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        raw = _read(path)
        if raw and raw.isdigit():
            limit = int(raw)
            if 0 < limit < (total or limit + 1):
                total = limit
            break
    return total


def cpu_cores() -> int:
    """Cores this session may use: affinity, capped by the cgroup CPU quota."""
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cores = os.cpu_count() or 1
    raw = _read("/sys/fs/cgroup/cpu.max")
    if raw:
        quota, _, period = raw.partition(" ")
        if quota.isdigit() and period.isdigit() and int(period) > 0:
            cores = min(cores, max(1, math.floor(int(quota) / int(period))))
    else:
        quota_v1 = _read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        period_v1 = _read("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if quota_v1 and period_v1 and quota_v1.isdigit() and int(period_v1 or 0) > 0:
            cores = min(cores, max(1, int(quota_v1) // int(period_v1)))
    return max(1, cores)


def check_resources() -> tuple[int, int]:
    """(RAM bytes, cores), or a LabError saying why this session is too small."""
    ram, cores = memory_bytes(), cpu_cores()
    if ram and ram < MIN_RAM_BYTES:
        raise LabError(
            f"This session has {ram / 1024**3:.1f} GB of RAM; the local model needs at least "
            f"{MIN_RAM_BYTES // 1024**3} GB.",
            hint="Start a session with more memory, or add a provider key instead.",
        )
    if cores < MIN_CORES:
        raise LabError(
            f"This session has {cores} CPU core; the local model needs at least {MIN_CORES}.",
            hint="Start a session with more cores, or add a provider key instead.",
        )
    return ram, cores


# -- weights ---------------------------------------------------------------------


def sha256_file(path: Path, *, say: Say | None = None) -> str:
    digest = hashlib.sha256()
    size = path.stat().st_size
    done, shown = 0, -1
    with path.open("rb") as fh:
        while chunk := fh.read(8 * 1024 * 1024):
            digest.update(chunk)
            done += len(chunk)
            if say and size:
                pct = done * 100 // size // 25 * 25
                if pct != shown:
                    shown = pct
                    say(f"  checking {pct}%")
    return digest.hexdigest()


def _progress(say: Say, verb: str, total: int) -> Callable[[int], None]:
    state = {"shown": -1, "start": time.monotonic()}

    def tick(done: int) -> None:
        pct = done * 100 // total // 10 * 10 if total else 0
        if pct == state["shown"]:
            return
        state["shown"] = pct
        rate = done / max(time.monotonic() - state["start"], 1e-3) / 1e6
        say(f"  {verb} {pct}% ({done / 1e9:.1f} of {total / 1e9:.1f} GB, {rate:.0f} MB/s)")

    return tick


def _check_space(directory: Path, need: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(directory).free
    if free < need:
        raise LabError(
            f"Not enough space in {directory}: {free / 1e9:.1f} GB free, "
            f"{need / 1e9:.1f} GB needed."
        )


def _copy(src: Path, dest: Path, say: Say) -> None:
    tick = _progress(say, "copying", src.stat().st_size)
    done = 0
    with src.open("rb") as fin, dest.open("wb") as fout:
        while chunk := fin.read(16 * 1024 * 1024):
            fout.write(chunk)
            done += len(chunk)
            tick(done)


def _download(url: str, dest: Path, say: Say) -> None:
    import httpx

    try:
        with (
            httpx.stream("GET", url, follow_redirects=True, timeout=60.0) as reply,
            dest.open("wb") as fout,
        ):
            if reply.status_code != 200:
                raise LabError(f"Download failed: HTTP {reply.status_code} from {url}")
            total = int(reply.headers.get("content-length") or MODEL_SIZE)
            tick = _progress(say, "downloading", total)
            done = 0
            for chunk in reply.iter_bytes(16 * 1024 * 1024):
                fout.write(chunk)
                done += len(chunk)
                tick(done)
    except httpx.HTTPError as exc:
        # Connect errors and timeouts are not OSError: say what failed, so
        # callers that restore Chat's default on LabError still do.
        raise LabError(
            f"Download failed: {type(exc).__name__}: {exc}",
            hint=f"Check the network, or stage a copy: canfar lab model stage --to DIR "
            f"(then set ${MODEL_DIR_ENV}).",
        ) from exc


def _fetch_verified(dest: Path, fill: Callable[[Path], None], say: Say) -> None:
    """Write *dest* through a ``.part`` file and keep it only if the sha256 matches."""
    part = dest.with_name(dest.name + ".part")
    part.unlink(missing_ok=True)
    try:
        fill(part)
        if part.stat().st_size != MODEL_SIZE:
            raise LabError(
                f"Wrong size: {part.stat().st_size} bytes, expected {MODEL_SIZE}.",
            )
        say("Checking the file (sha256)…")
        got = sha256_file(part)
        if got != MODEL_SHA256:
            raise LabError(f"Checksum mismatch: {got}, expected {MODEL_SHA256}.")
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)


def _stamp_of(path: Path) -> dict[str, Any]:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": MODEL_SHA256}


def _verified(path: Path) -> bool:
    """True when *path* was checked before and has not changed since."""
    marker = path.with_name(path.name + ".verified")
    try:
        return path.is_file() and json.loads(marker.read_text()) == _stamp_of(path)
    except (OSError, ValueError):
        return False


def _mark_verified(path: Path) -> None:
    path.with_name(path.name + ".verified").write_text(json.dumps(_stamp_of(path)))


def staged_weights() -> Path | None:
    """The staged file when its manifest names this model and the size is right."""
    root = staged_dir()
    if root is None:
        return None
    try:
        manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("sha256") != MODEL_SHA256:
        return None
    path = root / str(manifest.get("file") or MODEL_FILE)
    try:
        return path if path.stat().st_size == MODEL_SIZE else None
    except OSError:
        return None


def ensure_weights(*, say: Say = _print) -> Path:
    """The verified copy on $SCRATCH: reuse, else copy the staged one, else download."""
    dest = cache_dir() / MODEL_FILE
    if _verified(dest):
        return dest
    if dest.is_file() and dest.stat().st_size == MODEL_SIZE:
        say("Checking the model already on $SCRATCH…")
        if sha256_file(dest) == MODEL_SHA256:
            _mark_verified(dest)
            return dest
        dest.unlink()
    _check_space(dest.parent, MODEL_SIZE + 256 * 1024**2)
    staged = staged_weights()
    if staged is not None:
        say(f"Copying {MODEL_NAME} ({MODEL_SIZE / 1e9:.1f} GB) from {staged.parent} to $SCRATCH…")
        _fetch_verified(dest, lambda part: _copy(staged, part, say), say)
    else:
        why = (
            f"No staged copy in {staged_dir()}"
            if staged_dir()
            else f"No staged copy (${MODEL_DIR_ENV} is not set)"
        )
        say(f"{why}; downloading {MODEL_NAME} ({MODEL_SIZE / 1e9:.1f} GB) from Hugging Face…")
        _fetch_verified(dest, lambda part: _download(MODEL_URL, part, say), say)
    _mark_verified(dest)
    say("Model ready on $SCRATCH.")
    return dest


def stage(to: Path, *, source: Path | None = None, say: Say = _print) -> dict[str, Any]:
    """Operator: put a verified copy and ``manifest.json`` in a shared directory."""
    to = to.expanduser().resolve()
    dest = to / MODEL_FILE
    to.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        say(f"Checking the copy already in {to}…")
        if dest.stat().st_size != MODEL_SIZE or sha256_file(dest) != MODEL_SHA256:
            dest.unlink()
    if not dest.is_file():
        _check_space(to, MODEL_SIZE + 256 * 1024**2)
        if source is not None:
            say(f"Copying {source} to {to}…")
            _fetch_verified(dest, lambda part: _copy(source, part, say), say)
        else:
            say(f"Downloading {MODEL_NAME} ({MODEL_SIZE / 1e9:.1f} GB) to {to}…")
            _fetch_verified(dest, lambda part: _download(MODEL_URL, part, say), say)
    manifest = {
        "model": MODEL_NAME,
        "file": MODEL_FILE,
        "size": MODEL_SIZE,
        "sha256": MODEL_SHA256,
        "license": MODEL_LICENSE,
        "source": f"https://huggingface.co/{MODEL_REPO}",
        "staged_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    (to / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):  # shared read-only for every user
        dest.chmod(0o644)
        (to / MANIFEST).chmod(0o644)
    return {"ok": True, "dir": str(to), **manifest}


# -- the server -------------------------------------------------------------------


def _runtime_file() -> Path:
    return cache_dir() / "server.json"


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    with contextlib.suppress(OSError):  # a zombie still answers kill(0)
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[-1].split()[0] != "Z"
    return True


def healthy(port: int, timeout: float = 2.0) -> bool:
    import httpx

    try:
        # trust_env=False: a loopback probe must never go through $HTTP_PROXY.
        url = f"http://127.0.0.1:{port}/health"
        return httpx.get(url, timeout=timeout, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


def running() -> dict[str, Any] | None:
    """``{pid, port, ...}`` of our llama-server when it is up and healthy."""
    try:
        info = json.loads(_runtime_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, LabError):
        return None
    if not isinstance(info, dict):
        return None
    pid, port = int(info.get("pid") or 0), int(info.get("port") or 0)
    if pid and port and _alive(pid) and healthy(port):
        return info
    return None


def _free_port() -> int:
    for port in (PREFERRED_PORT, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # TIME_WAIT is fine
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return int(sock.getsockname()[1])
    raise LabError("No free loopback port for the local model.")


def api_key(home: Path | None = None) -> str:
    """The server's key, kept in dsh credentials; made on first use."""
    import secrets

    from canfar_lab.agent import keys

    home = home or Path.home()
    value = keys._credential_refs(home).get(KEY_ENV)
    if not value:
        value = secrets.token_urlsafe(24)
        keys._write_credential_ref(home, KEY_ENV, value)
    return value


def _drop_api_key(home: Path | None = None) -> None:
    from canfar_lab.agent import keys

    with contextlib.suppress(LabError):
        keys._write_credential_ref(home or Path.home(), KEY_ENV, None)


def server_argv(
    binary: str, model: Path, port: int, threads: int, key_file: Path | None = None
) -> list[str]:
    """llama-server flags: loopback, one slot, 8k context, weights read into RAM.

    Reading the weights into RAM (no mmap) keeps a network or overlay
    ``/scratch`` out of the token loop. Older builds spell it ``--no-mmap``.
    """
    argv = [
        binary,
        "--model",
        str(model),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--alias",
        MODEL_ID,
        "--ctx-size",
        str(CONTEXT),
        "--threads",
        str(threads),
        "--parallel",
        "1",
        "--no-webui",
    ]
    if key_file is not None:
        argv += ["--api-key-file", str(key_file)]
    try:
        flags = subprocess.run(
            [binary, "--help"], capture_output=True, text=True, timeout=20, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        flags = ""
    if "--reasoning " in flags or "--reasoning," in flags:
        # Gemma 4 thinks by default; on a CPU that doubles the wait for little gain.
        argv += ["--reasoning", "off"]
    if "--load-mode" in flags:
        argv += ["--load-mode", "none"]
    elif "--no-mmap" in flags:
        argv.append("--no-mmap")
    return argv


def start(
    model: Path,
    *,
    home: Path | None = None,
    say: Say = _print,
    timeout: float = HEALTH_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Start llama-server on loopback and wait for ``/health``."""
    found = running()
    if found:
        return found
    binary = server_binary()
    if binary is None:
        raise LabError(
            "llama-server is not installed in this image.",
            hint=f"Set ${SERVER_ENV} to a llama.cpp llama-server binary.",
        )
    _, cores = check_resources()
    port = _free_port()
    log = cache_dir() / "llama-server.log"
    key_file = cache_dir() / "api-key"
    key_file.touch(mode=0o600)
    key_file.chmod(0o600)
    key_file.write_text(api_key(home) + "\n", encoding="utf-8")
    argv = server_argv(binary, model, port, cores, key_file)
    say(f"Starting {MODEL_NAME} on {cores} cores (loading takes about a minute)…")
    began = time.monotonic()
    with log.open("ab") as out:
        proc = subprocess.Popen(  # noqa: S603 — fixed argv, our binary
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # outlives this command and the Settings job
            close_fds=True,
        )
    info = {"pid": proc.pid, "port": port, "model": str(model), "log": str(log)}
    _runtime_file().write_text(json.dumps(info), encoding="utf-8")
    deadline = began + timeout
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = log.read_text(errors="replace").strip().splitlines()[-3:]
                raise LabError(
                    f"llama-server exited ({proc.returncode}): " + " / ".join(tail),
                    hint=f"Full log: {log}",
                )
            if healthy(port, timeout=1.0):
                info["load_sec"] = round(time.monotonic() - began, 1)
                _runtime_file().write_text(json.dumps(info), encoding="utf-8")
                say(f"Ready in {info['load_sec']:.0f} s on 127.0.0.1:{port}.")
                return info
            time.sleep(0.5)
    except BaseException:
        # Ctrl-C or SIGTERM while loading: the server runs in its own session
        # and would otherwise hold ~3.5 GB of RAM with no route pointing at it.
        stop_server()
        raise
    stop_server()
    raise LabError(f"llama-server did not answer within {timeout:.0f} s.", hint=f"Log: {log}")


def _ours(pid: int) -> bool:
    """Is *pid* still the llama-server we started (not a recycled pid)?"""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return True  # no /proc to ask: trust the pid file
    return b"--alias" in argv and MODEL_ID.encode() in argv


def stop_server() -> bool:
    """Stop our llama-server, if one is recorded. True when one was stopped."""
    try:
        path = _runtime_file()
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, LabError):
        return False
    pid = int(info.get("pid") or 0)
    stopped = False
    if pid and _alive(pid) and _ours(pid):
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGTERM)
        for _ in range(50):
            if not _alive(pid):
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
        stopped = True
    path.unlink(missing_ok=True)
    return stopped


# -- the dsh route ------------------------------------------------------------------

DEFAULT_ROW = "agent-default-model"


def route_entry(port: int) -> dict[str, Any]:
    """The ``llm-pi-ai.providers.local`` entry for dsh (a hand-declared route)."""
    return {
        "apiKeyEnv": KEY_ENV,
        "displayName": f"Local ({MODEL_NAME})",
        "api": "openai-completions",
        "baseURL": f"http://127.0.0.1:{port}/v1",
        "models": [
            {
                "id": MODEL_ID,
                "name": f"{MODEL_NAME} (local)",
                "contextWindow": CONTEXT,
                "maxTokens": MAX_OUTPUT,
                "input": ["text"],
            }
        ],
    }


class _Store:
    """Where dsh keeps Models: ``settings.yaml`` until imported, then the profile patch."""

    def __init__(self, home: Path) -> None:
        from canfar_lab.studio_layer import dsh_home, studio_patch_path
        from canfar_lab.studio_paths import is_studio_owned

        self.settings = dsh_home(home) / "settings.yaml"
        self.patch = studio_patch_path(home)
        patch_owned = False
        with contextlib.suppress(OSError):
            patch_owned = is_studio_owned(self.patch.read_text(encoding="utf-8"))
        self.use_patch = patch_owned and not self.settings.is_file()

    def _doc(self) -> dict[str, Any]:
        try:
            doc = yaml.safe_load(self.settings.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def _save(self, doc: dict[str, Any]) -> None:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(yaml.safe_dump(doc, sort_keys=True), encoding="utf-8")

    def set_provider(self, entry: dict[str, Any] | None) -> None:
        if self.use_patch:
            from canfar_lab.studio_layer import merge_llm_provider

            merge_llm_provider(self.patch, PROVIDER_ID, entry)
            return
        doc = self._doc()
        providers = doc.setdefault("llm-pi-ai", {}).setdefault("providers", {})
        if entry is None:
            if PROVIDER_ID not in providers:
                return
            del providers[PROVIDER_ID]
        else:
            providers[PROVIDER_ID] = entry
        self._save(doc)

    def default(self) -> dict[str, Any] | None:
        if self.use_patch:
            from canfar_lab.studio_layer import config_row

            row = config_row(self.patch, DEFAULT_ROW)
        else:
            row = self._doc().get(DEFAULT_ROW)
        return dict(row) if isinstance(row, dict) and row else None

    def set_default(self, row: dict[str, Any] | None) -> None:
        if self.use_patch:
            from canfar_lab.studio_layer import merge_patch_field, remove_patch_row

            if row is None:
                remove_patch_row(self.patch, DEFAULT_ROW)
                return
            remove_patch_row(self.patch, DEFAULT_ROW)
            for field, value in row.items():
                merge_patch_field(self.patch, DEFAULT_ROW, field, value)
            return
        doc = self._doc()
        if row is None:
            if DEFAULT_ROW not in doc:
                return
            del doc[DEFAULT_ROW]
        else:
            doc[DEFAULT_ROW] = row
        self._save(doc)


def _is_local(row: dict[str, Any] | None) -> bool:
    return bool(row) and (row or {}).get("provider") == PROVIDER_ID


def write_route(port: int, home: Path | None = None) -> None:
    """Declare the ``local`` route and make it the default, remembering the old one."""
    home = home or Path.home()
    store = _Store(home)
    store.set_provider(route_entry(port))
    current = store.default()
    choice = read_choice(home)
    if not _is_local(current):
        choice["previous_default"] = current
    choice["enabled"] = True
    _write_choice(home, choice)
    store.set_default({"provider": PROVIDER_ID, "model": MODEL_ID})


def remove_route(home: Path | None = None) -> dict[str, Any] | None:
    """Drop the ``local`` route and give back the default it replaced."""
    home = home or Path.home()
    store = _Store(home)
    previous = read_choice(home).get("previous_default")
    if _is_local(store.default()):
        store.set_default(previous if isinstance(previous, dict) else None)
    store.set_provider(None)
    return previous if isinstance(previous, dict) else None


# -- the verbs -------------------------------------------------------------------------


@contextlib.contextmanager
def _lock() -> Generator[None]:
    """One ensure at a time (the startup hook and a Settings click can race)."""
    import fcntl

    path = cache_dir()
    path.mkdir(parents=True, exist_ok=True)
    with (path / ".lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _bring_up(home: Path | None, say: Say) -> dict[str, Any]:
    with _lock():
        found = running()
        if found is None:
            model = ensure_weights(say=say)
            found = start(model, home=home, say=say)
        write_route(int(found["port"]), home)
    return found


def use_local(home: Path | None = None, *, say: Say = _print) -> dict[str, Any]:
    """Opt in: weights to $SCRATCH, start the server, make it Chat's default."""
    check_resources()
    if server_binary() is None:
        raise LabError(
            "llama-server is not installed in this image.",
            hint=f"Set ${SERVER_ENV} to a llama.cpp llama-server binary.",
        )
    say(LIMITS)
    info = _bring_up(home, say)
    say(f"Chat now uses {MODEL_NAME}. Add a provider key any time for a stronger model.")
    return {"ok": True, "enabled": True, "port": info["port"], "load_sec": info.get("load_sec")}


def use_provider(home: Path | None = None, *, say: Say = _print) -> dict[str, Any]:
    """Opt out: stop the server, drop the route, restore the previous default."""
    previous = remove_route(home)
    stopped = False
    with contextlib.suppress(LabError):
        stopped = stop_server()
    _drop_api_key(home)
    _write_choice(home, {"enabled": False})
    if previous:
        say(f"Chat's default is back to {previous.get('provider')}/{previous.get('model')}.")
    else:
        say("The local model is off. Chat uses the model you pick in its model menu.")
    return {"ok": True, "enabled": False, "stopped": stopped, "restored": previous}


def ensure(home: Path | None = None, *, say: Say = _print) -> dict[str, Any]:
    """Startup hook: bring the local model back if the user chose it; else do nothing."""
    if not enabled(home):
        return {"ok": True, "enabled": False, "action": "none"}
    try:
        info = _bring_up(home, say)
    except (LabError, OSError) as exc:
        # The route from the last session points at a server that is gone:
        # give Chat its previous default back for this session. The choice
        # stays on, so a session that can run the model brings it back.
        remove_route(home)
        why = exc.message if isinstance(exc, LabError) else str(exc)
        raise LabError(
            f"{why} Chat uses your previous default model in this session.",
            hint=exc.hint if isinstance(exc, LabError) else None,
        ) from exc
    return {"ok": True, "enabled": True, "port": info["port"], "action": "running"}


def status(home: Path | None = None) -> dict[str, Any]:
    staged = staged_dir()
    try:
        cached = cache_dir() / MODEL_FILE
        cached_ok: bool | None = _verified(cached)
        cache: str | None = str(cached)
    except LabError:
        cached_ok, cache = None, None
    info = running()
    return {
        "ok": True,
        "model": MODEL_NAME,
        "enabled": enabled(home),
        "running": info is not None,
        "port": info["port"] if info else None,
        "server": server_binary(),
        "staged_dir": str(staged) if staged else None,
        "staged": staged_weights() is not None,
        "cache": cache,
        "cached": bool(cached_ok),
        "ram_gb": round(memory_bytes() / 1024**3, 1),
        "cores": cpu_cores(),
    }


def summary(home: Path | None = None) -> dict[str, Any]:
    """Cheap state for the Settings page (no health probe beyond the pid file).

    ``available`` means this image has llama-server and the session is big
    enough; only then does onboarding offer the local model.
    """
    try:
        info = json.loads(_runtime_file().read_text(encoding="utf-8"))
        up = isinstance(info, dict) and _alive(int(info.get("pid") or 0))
    except (OSError, ValueError, LabError):
        up = False
    try:
        check_resources()
        fits = True
    except LabError:
        fits = False
    return {
        "enabled": enabled(home),
        "running": up,
        "available": fits and server_binary() is not None,
        "model": MODEL_NAME,
    }
