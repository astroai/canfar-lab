"""canfar_lab.local_model: stage, copy/verify, a fake llama-server, the dsh route."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import stat
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from canfar_lab import local_model as lm
from canfar_lab.errors import LabError
from canfar_lab.web import onboarding

WEIGHTS = b"GGUF" + bytes(range(256)) * 40
SHA = hashlib.sha256(WEIGHTS).hexdigest()

FAKE_SERVER = """\
import http.server, json, sys, time
args = sys.argv[1:]
if "--help" in args:
    print("--load-mode MODE\\n-rea, --reasoning [on|off|auto]\\n--api-key-file FNAME")
    sys.exit(0)
port = int(args[args.index("--port") + 1])
with open(%(record)r, "w") as fh:
    json.dump(args, fh)
began = time.monotonic()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ready = time.monotonic() - began > 0.3
        self.send_response(200 if ready else 503)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}' if ready else b'{"status":"loading"}')
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Path]]:
    """Small fake weights, a scratch dir, enough resources, a fake llama-server."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("SCRATCH", str(scratch))
    monkeypatch.setattr(lm, "MODEL_SIZE", len(WEIGHTS))
    monkeypatch.setattr(lm, "MODEL_SHA256", SHA)
    monkeypatch.setattr(lm, "PREFERRED_PORT", 0)
    monkeypatch.setattr(lm, "memory_bytes", lambda: 16 * 1024**3)
    monkeypatch.setattr(lm, "cpu_cores", lambda: 4)
    record = tmp_path / "argv.json"
    binary = tmp_path / "llama-server"
    binary.write_text(f"#!{sys.executable}\n" + FAKE_SERVER % {"record": str(record)})
    binary.chmod(0o755)
    monkeypatch.setenv(lm.SERVER_ENV, str(binary))
    source = tmp_path / "src.gguf"
    source.write_bytes(WEIGHTS)
    paths = {"scratch": scratch, "record": record, "source": source, "home": Path.home()}
    yield paths
    lm.stop_server()


@pytest.fixture
def hf(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A stub Hugging Face that serves the fake weights (or garbage)."""
    served = {"body": WEIGHTS, "hits": 0}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            served["hits"] += 1
            body = served["body"]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(lm, "MODEL_URL", f"http://127.0.0.1:{srv.server_address[1]}/m.gguf")
    yield served
    srv.shutdown()
    srv.server_close()


def _settings(home: Path) -> dict[str, Any]:
    return yaml.safe_load((home / ".dsh" / "settings.yaml").read_text()) or {}


# -- stage / copy / verify ---------------------------------------------------------


def test_stage_from_file_writes_manifest(env: dict[str, Path], tmp_path: Path) -> None:
    out = lm.stage(tmp_path / "arc", source=env["source"], say=lambda _m: None)
    manifest = json.loads((tmp_path / "arc" / lm.MANIFEST).read_text())
    assert manifest["sha256"] == SHA and manifest["size"] == len(WEIGHTS)
    assert manifest["license"] == "Apache-2.0" and manifest["file"] == lm.MODEL_FILE
    assert "huggingface.co/ggml-org" in manifest["source"]
    staged = tmp_path / "arc" / lm.MODEL_FILE
    assert staged.read_bytes() == WEIGHTS
    assert stat.S_IMODE(staged.stat().st_mode) == 0o644
    assert out["ok"] and out["dir"] == str((tmp_path / "arc").resolve())


def test_stage_downloads_and_rejects_bad_checksum(
    env: dict[str, Path], hf: dict[str, Any], tmp_path: Path
) -> None:
    lines: list[str] = []
    lm.stage(tmp_path / "arc", say=lines.append)
    assert (tmp_path / "arc" / lm.MODEL_FILE).read_bytes() == WEIGHTS
    assert any("downloading 100%" in line for line in lines)
    hf["body"] = b"X" * len(WEIGHTS)
    with pytest.raises(LabError, match="Checksum mismatch"):
        lm.stage(tmp_path / "bad", say=lambda _m: None)
    assert not list((tmp_path / "bad").iterdir())  # no .part left behind


def test_ensure_weights_copies_staged_then_reuses(
    env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lm.stage(tmp_path / "arc", source=env["source"], say=lambda _m: None)
    monkeypatch.setenv(lm.MODEL_DIR_ENV, str(tmp_path / "arc"))
    lines: list[str] = []
    dest = lm.ensure_weights(say=lines.append)
    assert dest == env["scratch"] / ".canfar-lab" / "models" / lm.MODEL_FILE
    assert dest.read_bytes() == WEIGHTS and any("Copying" in line for line in lines)

    def boom(*_a: Any) -> None:
        raise AssertionError("must reuse the verified copy")

    monkeypatch.setattr(lm, "_copy", boom)
    assert lm.ensure_weights(say=lambda _m: None) == dest
    # A copy that changed since it was verified is checked again (and kept if good).
    os.utime(dest, ns=(1, 1))
    assert lm.ensure_weights(say=lambda _m: None) == dest


def test_ensure_weights_downloads_without_staged_copy(
    env: dict[str, Path], hf: dict[str, Any]
) -> None:
    lines: list[str] = []
    dest = lm.ensure_weights(say=lines.append)
    assert dest.read_bytes() == WEIGHTS and hf["hits"] == 1
    assert any("CANFAR_LAB_MODEL_DIR" in line for line in lines)


def test_staged_copy_with_other_sha_is_ignored(
    env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lm.stage(tmp_path / "arc", source=env["source"], say=lambda _m: None)
    manifest = tmp_path / "arc" / lm.MANIFEST
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "sha256": "0" * 64}))
    monkeypatch.setenv(lm.MODEL_DIR_ENV, str(tmp_path / "arc"))
    assert lm.staged_weights() is None


def test_no_scratch_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "canfar_lab.config.settings.LabSettings.resolve_scratch_dir", lambda _self: None
    )
    with pytest.raises(LabError, match="SCRATCH"):
        lm.cache_dir()


# -- resources ---------------------------------------------------------------------------


def test_low_resources_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lm, "cpu_cores", lambda: 4)
    monkeypatch.setattr(lm, "memory_bytes", lambda: 4 * 1024**3)
    with pytest.raises(LabError, match="4.0 GB of RAM"):
        lm.check_resources()
    with pytest.raises(LabError, match="RAM"):
        lm.use_local(say=lambda _m: None)
    monkeypatch.setattr(lm, "memory_bytes", lambda: 8 * 1024**3)
    monkeypatch.setattr(lm, "cpu_cores", lambda: 1)
    with pytest.raises(LabError, match="1 CPU core"):
        lm.check_resources()


def test_cgroup_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "/proc/meminfo": "MemTotal:       65536000 kB\nMemFree: 1 kB",
        "/sys/fs/cgroup/memory.max": str(8 * 1024**3),
        "/sys/fs/cgroup/cpu.max": "300000 100000",
    }
    monkeypatch.setattr(lm, "_read", files.get)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(16)))
    assert lm.memory_bytes() == 8 * 1024**3
    assert lm.cpu_cores() == 3
    files["/sys/fs/cgroup/memory.max"] = "max"
    files["/sys/fs/cgroup/cpu.max"] = "max 100000"
    assert lm.memory_bytes() == 65536000 * 1024
    assert lm.cpu_cores() == 16


def test_server_argv_follows_the_build(tmp_path: Path) -> None:
    old = tmp_path / "old-server"
    old.write_text(f"#!{sys.executable}\nprint('--no-mmap  do not memory-map')\n")
    old.chmod(0o755)
    argv = lm.server_argv(str(old), Path("/m.gguf"), 1234, 4)
    assert "--no-mmap" in argv and "--reasoning" not in argv
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    assert argv[argv.index("--ctx-size") + 1] == str(lm.CONTEXT)


# -- runtime + dsh route -----------------------------------------------------------------


def test_use_local_then_provider_round_trip(
    env: dict[str, Path], hf: dict[str, Any], tmp_path: Path
) -> None:
    home = env["home"]
    (home / ".dsh").mkdir()
    previous = {"provider": "deepseek", "model": "deepseek-v4-flash"}
    (home / ".dsh" / "settings.yaml").write_text(yaml.safe_dump({"agent-default-model": previous}))

    out = lm.use_local(say=lambda _m: None)
    assert out["enabled"] and out["port"]
    argv = json.loads(env["record"].read_text())
    assert argv[argv.index("--alias") + 1] == lm.MODEL_ID
    assert argv[argv.index("--threads") + 1] == "4"
    assert argv[argv.index("--load-mode") + 1] == "none"
    assert argv[argv.index("--reasoning") + 1] == "off"
    key_file = Path(argv[argv.index("--api-key-file") + 1])
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    doc = _settings(home)
    route = doc["llm-pi-ai"]["providers"][lm.PROVIDER_ID]
    assert route["api"] == "openai-completions"
    assert route["baseURL"] == f"http://127.0.0.1:{out['port']}/v1"
    assert route["apiKeyEnv"] == lm.KEY_ENV
    assert route["models"][0]["id"] == lm.MODEL_ID
    assert route["models"][0]["contextWindow"] == lm.CONTEXT
    assert doc["agent-default-model"] == {"provider": "local", "model": lm.MODEL_ID}
    creds = yaml.safe_load((home / ".dsh" / ".credentials.yaml").read_text())
    assert key_file.read_text().strip() == creds["refs"][lm.KEY_ENV]
    assert lm.read_choice()["previous_default"] == previous
    assert lm.running() is not None
    assert lm.status()["running"] and lm.summary()["enabled"]

    # Again (e.g. a second click): same server, previous default not overwritten.
    assert lm.use_local(say=lambda _m: None)["port"] == out["port"]
    assert lm.read_choice()["previous_default"] == previous

    pid = json.loads((env["scratch"] / ".canfar-lab" / "models" / "server.json").read_text())["pid"]
    back = lm.use_provider(say=lambda _m: None)
    assert back["stopped"] and back["restored"] == previous
    doc = _settings(home)
    assert doc["agent-default-model"] == previous
    assert lm.PROVIDER_ID not in doc["llm-pi-ai"]["providers"]
    creds = yaml.safe_load((home / ".dsh" / ".credentials.yaml").read_text())
    assert lm.KEY_ENV not in (creds.get("refs") or {})
    assert not lm.enabled() and lm.running() is None
    for _ in range(50):
        if not lm._alive(pid):
            break
        time.sleep(0.05)
    assert not lm._alive(pid)


def test_route_goes_to_the_studio_patch_once_imported(env: dict[str, Path]) -> None:
    from canfar_lab.studio_layer import LAYER_MARK, config_row, studio_patch_path

    patch = studio_patch_path(env["home"])
    patch.parent.mkdir(parents=True)
    patch.write_text(f"{LAYER_MARK}\n- id: other\n  config: {{}}\n")
    lm.write_route(4321)
    assert config_row(patch, "agent-default-model") == {"provider": "local", "model": lm.MODEL_ID}
    providers = config_row(patch, "llm-pi-ai")["providers"]  # type: ignore[index]
    assert providers["local"]["baseURL"] == "http://127.0.0.1:4321/v1"
    assert lm.remove_route() is None
    assert config_row(patch, "agent-default-model") is None
    assert config_row(patch, "llm-pi-ai") == {"providers": {}}


def test_ensure_is_a_no_op_until_chosen_then_restarts(
    env: dict[str, Path], hf: dict[str, Any]
) -> None:
    assert lm.ensure(say=lambda _m: None)["action"] == "none"
    assert not env["record"].exists()
    first = lm.use_local(say=lambda _m: None)
    lm.stop_server()  # the session restarted: the process is gone
    again = lm.ensure(say=lambda _m: None)
    assert again["action"] == "running" and lm.running() is not None
    assert hf["hits"] == 1  # weights on $SCRATCH reused
    assert _settings(env["home"])["llm-pi-ai"]["providers"]["local"]["baseURL"].endswith(
        f":{again['port']}/v1"
    )
    assert first["enabled"]


def test_missing_binary_is_explained(env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lm.SERVER_ENV, "/nope/llama-server")
    with pytest.raises(LabError, match="llama-server is not installed"):
        lm.use_local(say=lambda _m: None)
    assert lm.summary()["available"] is False


def test_server_that_dies_reports_its_log(
    env: dict[str, Path], hf: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad-server"
    bad.write_text(f"#!{sys.executable}\nimport sys\nprint('model load failed')\nsys.exit(3)\n")
    bad.chmod(0o755)
    monkeypatch.setenv(lm.SERVER_ENV, str(bad))
    with pytest.raises(LabError, match="exited"):
        lm.use_local(say=lambda _m: None)
    assert not lm.enabled()


# -- onboarding, Settings endpoint, CLI ---------------------------------------------------

KEYS = [{"key": "DEEPSEEK_API_KEY", "label": "DeepSeek", "present": False, "studio": True}]


def test_onboarding_offers_the_local_model() -> None:
    base = onboarding._studio_step(KEYS)
    offer = onboarding._with_local_model(base, {"available": True, "model": "Gemma 4 E2B"}, "")
    assert offer["more"] == {"label": "Use a free local model", "op": "local_model"}
    assert "No key?" in offer["detail"] and offer["status"] == "todo"
    assert onboarding._with_local_model(base, {"available": False}, "") == base
    assert onboarding._with_local_model(base, None, "") == base
    busy = onboarding._with_local_model(base, {"available": True}, "local_model")
    assert busy["status"] == "running"
    on = onboarding._with_local_model(base, {"enabled": True, "model": "Gemma 4 E2B"}, "")
    assert on["status"] == "done" and on["more"]["op"] == "local_model_off"
    keyed = onboarding._studio_step([{**KEYS[0], "present": True}])
    assert onboarding._with_local_model(keyed, {"available": True}, "") == keyed


def test_settings_endpoint_starts_the_job(
    env: dict[str, Path], hf: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.web import server as server_mod
    from tests.unit.test_web_server import TOKEN, _req

    srv = server_mod.make_server(port=0, token=TOKEN, capture=False)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    try:
        assert _req(srv, "POST", "/api/model/local", write_header=False)[0] == 403
        status, body, _ = _req(srv, "POST", "/api/model/local")
        assert status == 202 and body["job"]["kind"] == "local_model"
        job = srv.runner.get(body["job"]["id"])
        assert job is not None and srv.runner.wait(job, timeout=30)
        assert job.to_dict()["state"] == "ok", job.to_dict(tail=20)
        steps = srv.state(with_repos=False)["onboarding"]["steps"]
        assert steps[0]["more"]["op"] == "local_model_off"
        status, body, _ = _req(srv, "POST", "/api/model/provider")
        assert status == 202
        job = srv.runner.get(body["job"]["id"])
        assert job is not None and srv.runner.wait(job, timeout=30)
        assert not lm.enabled()
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_status_and_bad_choice(env: dict[str, Path], tmp_path: Path) -> None:
    from canfar_lab.cli.main import app

    runner = CliRunner()
    out = runner.invoke(app, ["--json", "model", "status"])
    assert out.exit_code == 0, out.output
    row = json.loads(out.output)
    assert row["enabled"] is False and row["model"] == lm.MODEL_NAME
    assert runner.invoke(app, ["model"]).exit_code == 0
    bad = runner.invoke(app, ["--json", "model", "use", "cloud"])
    assert bad.exit_code == 1 and "Unknown choice" in bad.output
    assert runner.invoke(app, ["--json", "model", "ensure"]).exit_code == 0
    staged = runner.invoke(
        app, ["model", "stage", "--to", str(tmp_path / "arc"), "--from", str(env["source"])]
    )
    assert staged.exit_code == 0, staged.output
    assert "CANFAR_LAB_MODEL_DIR" in staged.output


# -- review fixes: stale route, leaked or wrong server --------------------------------


def test_ensure_that_cannot_start_gives_chat_its_default_back(
    env: dict[str, Path], hf: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = env["home"]
    (home / ".dsh").mkdir()
    previous = {"provider": "deepseek", "model": "deepseek-v4-flash"}
    (home / ".dsh" / "settings.yaml").write_text(yaml.safe_dump({"agent-default-model": previous}))
    lm.use_local(say=lambda _m: None)
    lm.stop_server()  # the session ended; the next one is too small for the model
    monkeypatch.setattr(lm, "memory_bytes", lambda: 2 * 1024**3)
    with pytest.raises(LabError, match="previous default"):
        lm.ensure(say=lambda _m: None)
    doc = _settings(home)
    assert doc["agent-default-model"] == previous  # no default pointing at a dead port
    assert lm.PROVIDER_ID not in doc["llm-pi-ai"]["providers"]
    assert lm.enabled()  # still chosen: a bigger session brings it back
    monkeypatch.setattr(lm, "memory_bytes", lambda: 16 * 1024**3)
    assert lm.ensure(say=lambda _m: None)["action"] == "running"
    assert _settings(home)["agent-default-model"]["provider"] == lm.PROVIDER_ID
    assert lm.read_choice()["previous_default"] == previous


def test_interrupted_start_stops_the_server(
    env: dict[str, Path], hf: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, int] = {}

    def interrupted(_port: int, timeout: float = 2.0) -> bool:
        info = json.loads(lm._runtime_file().read_text())
        seen["pid"] = int(info["pid"])
        raise KeyboardInterrupt

    model = lm.ensure_weights(say=lambda _m: None)
    monkeypatch.setattr(lm, "healthy", interrupted)
    with pytest.raises(KeyboardInterrupt):
        lm.start(model, say=lambda _m: None)
    for _ in range(50):
        if not lm._alive(seen["pid"]):
            break
        time.sleep(0.05)
    assert not lm._alive(seen["pid"])
    assert not lm._runtime_file().exists()


def test_stop_server_leaves_a_recycled_pid_alone(env: dict[str, Path]) -> None:
    import subprocess

    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        lm.cache_dir().mkdir(parents=True, exist_ok=True)
        lm._runtime_file().write_text(json.dumps({"pid": other.pid, "port": 1}))
        assert lm.stop_server() is False
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_ensure_without_network_gives_chat_its_default_back(
    env: dict[str, Path], hf: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new session re-downloads the weights; a connect error is a LabError, not a crash."""
    import shutil

    home = env["home"]
    (home / ".dsh").mkdir()
    previous = {"provider": "deepseek", "model": "deepseek-v4-flash"}
    (home / ".dsh" / "settings.yaml").write_text(yaml.safe_dump({"agent-default-model": previous}))
    lm.use_local(say=lambda _m: None)
    lm.stop_server()
    shutil.rmtree(env["scratch"] / ".canfar-lab")  # $SCRATCH is wiped between sessions
    monkeypatch.setattr(lm, "MODEL_URL", "http://127.0.0.1:9/m.gguf")  # nothing listens
    with pytest.raises(LabError, match="previous default"):
        lm.ensure(say=lambda _m: None)
    assert _settings(home)["agent-default-model"] == previous


def test_loopback_health_probe_ignores_http_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_a: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        assert lm.healthy(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
