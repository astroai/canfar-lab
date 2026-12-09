"""Provider key checks: the provider's own answer, never the key itself."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from canfar_lab.agent import key_check

SECRET = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"


class _Resp(io.BytesIO):
    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _http_error(code: int, body: dict[str, Any] | str) -> urllib.error.HTTPError:
    raw = body if isinstance(body, str) else json.dumps(body)
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(raw.encode()))  # type: ignore[arg-type]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    def fake(req: Any, timeout: float = 0) -> _Resp:
        calls.append(req)
        outcome = fake.outcome  # type: ignore[attr-defined]
        if isinstance(outcome, BaseException):
            raise outcome
        return _Resp(b"{}")

    fake.outcome = None  # type: ignore[attr-defined]
    monkeypatch.setattr(key_check.urllib.request, "urlopen", fake)
    calls.append(fake)  # calls[0] is the fake, to set its outcome
    return calls


def test_accepted_key_is_ok_and_sent_the_provider_way(sent: list[Any]) -> None:
    result = key_check.check("ANTHROPIC_API_KEY", SECRET)
    assert result == {"status": "ok", "provider": "Anthropic", "message": "Anthropic accepted it."}
    req = sent[1]
    assert req.get_header("X-api-key") == SECRET
    assert req.get_header("Anthropic-version") == "2023-06-01"
    assert req.full_url.startswith("https://api.anthropic.com/")


def test_rejection_carries_provider_message_with_key_masked(sent: list[Any]) -> None:
    sent[0].outcome = _http_error(
        401, {"error": {"message": f"Incorrect API key provided: {SECRET}."}}
    )
    result = key_check.check("OPENAI_API_KEY", SECRET)
    assert result["status"] == "invalid"
    assert result["provider"] == "OpenAI"
    assert result["code"] == 401
    assert SECRET not in result["message"]
    assert result["message"] == "Incorrect API key provided: …6789."
    assert sent[1].get_header("Authorization") == f"Bearer {SECRET}"


def test_google_400_about_the_key_is_a_rejection(sent: list[Any]) -> None:
    sent[0].outcome = _http_error(
        400, {"error": {"message": "API key not valid. Please pass a valid API key."}}
    )
    result = key_check.check("GEMINI_API_KEY", "AIzaFAKE")
    assert result["status"] == "invalid"
    assert sent[1].get_header("X-goog-api-key") == "AIzaFAKE"


@pytest.mark.parametrize(
    ("outcome", "fragment"),
    [
        (_http_error(429, {"error": "slow down"}), "busy"),
        (_http_error(500, "<html>oops</html>"), "HTTP 500"),
        (_http_error(400, {"error": {"message": "bad model"}}), "HTTP 400"),
        (urllib.error.URLError("no route"), "Could not reach"),
        (TimeoutError("timed out"), "Could not reach"),
    ],
)
def test_no_clear_answer_is_unknown(sent: list[Any], outcome: BaseException, fragment: str) -> None:
    sent[0].outcome = outcome
    result = key_check.check("DEEPSEEK_API_KEY", "sk-x")
    assert result["status"] == "unknown"
    assert fragment in result["message"]


def test_cursor_uses_basic_auth(sent: list[Any]) -> None:
    key_check.check("CURSOR_API_KEY", "key_abc")
    assert sent[1].get_header("Authorization") == "Basic a2V5X2FiYzo="  # base64("key_abc:")


def test_classic_github_token_is_refused_without_network(sent: list[Any]) -> None:
    result = key_check.check("COPILOT_GITHUB_TOKEN", "ghp_abcdef")
    assert result["status"] == "invalid"
    assert "fine-grained" in result["message"]
    assert len(sent) == 1  # no request


def test_unknown_key_name_is_not_checked(sent: list[Any]) -> None:
    assert key_check.check("XAI_API_KEY", "x")["status"] == "unknown"
    assert len(sent) == 1


def test_provider_message_shapes() -> None:
    assert key_check._provider_message(b'{"error": "nope"}', "sk-secret-value") == "nope"
    assert key_check._provider_message(b'{"message": "bad   key"}', "sk-secret-value") == "bad key"
    assert key_check._provider_message(b'{"detail": "no"}', "sk-secret-value") == "no"
    assert key_check._provider_message(b"<html><body>x</body></html>", "sk-secret-value") == ""
    assert key_check._provider_message(b"plain text", "sk-secret-value") == "plain text"
    assert len(key_check._provider_message(b"x" * 1000, "sk-secret-value")) == 300


def _dotenv(home: Path, text: str) -> None:
    path = home / ".canfar" / "lab" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_remembered_result_only_for_the_saved_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    _dotenv(tmp_path, "OPENAI_API_KEY=one\n")
    key_check.remember(
        tmp_path,
        "OPENAI_API_KEY",
        "one",
        {"status": "invalid", "provider": "OpenAI", "message": "no"},
    )
    record = (tmp_path / ".canfar" / "lab" / "key-checks.json").read_text()
    assert "one" not in json.loads(record)["OPENAI_API_KEY"].values()
    assert key_check.last_results(tmp_path)["OPENAI_API_KEY"]["status"] == "invalid"
    _dotenv(tmp_path, "OPENAI_API_KEY=two\n")
    assert key_check.last_results(tmp_path) == {}
    key_check.remember(tmp_path, "OPENAI_API_KEY", None, None)
    assert json.loads((tmp_path / ".canfar" / "lab" / "key-checks.json").read_text()) == {}
    assert key_check.saved_value(tmp_path, "OPENAI_API_KEY") == "two"
