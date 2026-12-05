"""Ray token auth for AstroAI clusters (Ray >= 2.52 ``RAY_AUTH_MODE=token``).

One cluster per user, one token per user: the head, every worker and every
client read the same file, by default ``~/.ray/auth_token`` on ``/arc/home``
(override with ``RAY_AUTH_TOKEN_PATH``, or pass the value in ``RAY_AUTH_TOKEN``).
The file must stay owner-only (0600): it is the only thing protecting the Jobs
API, which runs arbitrary code as the user.

Clients send it as ``Authorization: Bearer <token>`` (what the Ray Dashboard
checks first) and also as ``X-Ray-Authorization`` (Ray's documented fallback
for proxies). When ``CANFAR_TOKEN`` is set, ``Authorization`` carries that
platform token instead and the manager's dashboard proxy forwards the
``X-Ray-Authorization`` value to Ray.
"""

from __future__ import annotations

import contextlib
import hmac
import os
import stat
from pathlib import Path

AUTH_MODE_ENV = "RAY_AUTH_MODE"
TOKEN_ENV = "RAY_AUTH_TOKEN"
TOKEN_PATH_ENV = "RAY_AUTH_TOKEN_PATH"
RAY_AUTH_HEADER = "X-Ray-Authorization"


class RayAuthError(PermissionError):
    """The cluster (or the platform in front of it) refused our credentials.

    A ``PermissionError`` (so an ``OSError``): callers that already handle
    "unreachable" still catch it, but the message says what to fix.
    """


def token_refused_message(url: str, detail: str = "", *, what: str = "Ray cluster") -> str:
    """What to say when the Ray head or the manager rejects the Ray token.

    With no token on this client the cluster refused nothing: say it is missing.
    """
    where = os.environ.get(TOKEN_ENV, "").strip() and f"${TOKEN_ENV}" or str(default_token_path())
    extra = f" ({detail.strip()[:200]})" if detail.strip() else ""
    if read_ray_token() is None:
        return (
            f"The {what} at {url} needs a Ray token, and this client has no Ray token: "
            f"{where} is missing or empty and ${TOKEN_ENV} is not set{extra}. The "
            "manager creates ~/.ray/auth_token on /arc when it starts; from another "
            f"home, copy it there or set ${TOKEN_PATH_ENV}."
        )
    return (
        f"The {what} at {url} refused your Ray token{extra}. This client sent the "
        f"token from {where}; it must be the one the cluster started with "
        "(~/.ray/auth_token on /arc). If the token was changed after the cluster "
        "started, restart it: `canfar lab cluster stop -y && canfar lab cluster start`."
    )


def platform_refused_message(url: str, status: int) -> str:
    return (
        f"CANFAR refused the request to {url} (HTTP {status}): your CANFAR login is "
        "missing or expired. Run `canfar login`, then retry."
    )


def is_auth_failure(exc: BaseException) -> bool:
    """True when *exc* (or what caused it) is an authentication refusal."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, RayAuthError) or type(current).__name__ == "AuthenticationError":
            return True
        response = getattr(current, "response", None)
        if getattr(response, "status_code", None) in (401, 403):
            return True
        current = current.__cause__ or current.__context__
    return False


def default_token_path() -> Path:
    """The token file every node and client reads (``RAY_AUTH_TOKEN_PATH`` wins)."""
    explicit = os.environ.get(TOKEN_PATH_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".ray" / "auth_token"


def read_ray_token(path: Path | None = None) -> str | None:
    """Return the Ray auth token, or ``None`` when there is none.

    ``RAY_AUTH_TOKEN`` wins over the file (Ray's own precedence).
    """
    value = os.environ.get(TOKEN_ENV, "").strip()
    if value:
        return value
    token_path = path or default_token_path()
    try:
        text = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def secure_token_file(path: Path | None = None) -> bool:
    """Make the token file 0600 and its directory 0700. Returns True when it exists.

    ``/arc/home`` files are created 0604 by some tools; Ray only sets 0600 on
    files it creates itself.
    """
    token_path = path or default_token_path()
    if not token_path.is_file():
        return False
    with contextlib.suppress(OSError):
        if stat.S_IMODE(token_path.stat().st_mode) != 0o600:
            token_path.chmod(0o600)
    with contextlib.suppress(OSError):
        parent = token_path.parent
        if parent.name == ".ray" and stat.S_IMODE(parent.stat().st_mode) != 0o700:
            parent.chmod(0o700)
    return True


def token_file_mode(path: Path | None = None) -> int | None:
    token_path = path or default_token_path()
    try:
        return stat.S_IMODE(token_path.stat().st_mode)
    except OSError:
        return None


def ray_auth_headers(token: str | None = None, *, url: str | None = None) -> dict[str, str]:
    """Headers for the Ray Dashboard / Jobs API and the manager API.

    Always ``X-Ray-Authorization``; also ``Authorization`` unless a CANFAR
    platform token owns that header. The CANFAR token is only for the HTTPS
    session ingress: for a plain-HTTP *url* (the head itself, or a headless
    manager's pod IP) ``Authorization`` carries the Ray token, which Ray's
    dashboard reads first, and the platform token is not sent in clear text.
    """
    token = token if token is not None else read_ray_token()
    headers: dict[str, str] = {}
    canfar_token = os.environ.get("CANFAR_TOKEN", "").strip()
    if url is not None and not url.strip().lower().startswith("https://"):
        canfar_token = ""
    if canfar_token:
        headers["Authorization"] = f"Bearer {canfar_token}"
    if token:
        headers[RAY_AUTH_HEADER] = f"Bearer {token}"
        headers.setdefault("Authorization", f"Bearer {token}")
    return headers


def worker_auth_env() -> dict[str, str]:
    """Env that makes a worker raylet join a token-mode head.

    Workers read the same file on ``/arc/home``; the token value itself never
    goes into the session env.
    """
    return {
        AUTH_MODE_ENV: "token",
        TOKEN_PATH_ENV: str(default_token_path()),
    }


def bearer_matches(header_value: str | None, expected: str | None) -> bool:
    """Constant-time check of ``Bearer <token>`` against *expected*."""
    if not header_value or not expected:
        return False
    value = header_value.strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return hmac.compare_digest(value.encode("utf-8"), expected.encode("utf-8"))
