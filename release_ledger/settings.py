"""Turn one explicit provider selection into OpenMinion agent profiles."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

MODES = ("local", "ollama", "openai", "portal", "cortensor")
LOCAL_MODEL = "ledger-replay"


class ConfigError(ValueError):
    """A provider option needs correction."""


def _file_values(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values = {}
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            raise ConfigError(f"Expected NAME=value on configuration line {number}.")
        value = value.strip()
        if value[:1] in {"'", '"'}:
            if len(value) < 2 or value[-1] != value[0]:
                raise ConfigError(f"Unclosed quote on configuration line {number}.")
            value = value[1:-1]
        if key.strip().startswith("LEDGER_"):
            values[key.strip()] = value
    return values


def _integer(value: str, name: str, lower: int, upper: int) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 12:
        raise ConfigError(f"{name} must be an integer between {lower} and {upper}.")
    number = int(value)
    if not lower <= number <= upper:
        raise ConfigError(f"{name} must be between {lower} and {upper}.")
    return number


@dataclass(frozen=True)
class Settings:
    mode: str
    model: str
    url: str = ""
    api_key: str = field(default="", repr=False)
    timeout: int = 90
    router_session: int | None = None
    router_precommit: int = 60

    @property
    def is_replay(self) -> bool:
        return self.mode == "local"

    @property
    def sdk_provider(self) -> str:
        return "cortensor" if self.mode in {"portal", "cortensor"} else self.mode

    def profile(self, local_url: str) -> dict:
        if self.is_replay:
            return replay_profile(local_url)
        overrides = {
            "model": self.model,
            "base_url": self.url,
            "api_key": self.api_key or ("local-endpoint" if self.mode == "openai" else ""),
            "api_key_env": "LEDGER_API_KEY_UNUSED",
            "timeout_seconds": self.timeout,
            "temperature": 0.0,
        }
        if self.mode != "ollama":
            overrides["max_tokens"] = 768
        if self.mode in {"portal", "cortensor"}:
            overrides["api_mode"] = "openai_chat" if self.mode == "portal" else "cortensor_completion"
            overrides["stream"] = False
        if self.mode == "cortensor":
            overrides.update(
                session_id=self.router_session,
                precommit_timeout_seconds=self.router_precommit,
                result_wait_attempts=1,
                session_retry_rounds=1,
            )
        return {"provider": self.sdk_provider, "provider_config_overrides": overrides}


def replay_profile(url: str) -> dict:
    return {
        "provider": "openai",
        "provider_config_overrides": {
            "model": LOCAL_MODEL,
            "base_url": url,
            "api_key": "loopback-replay",
            "api_key_env": "LEDGER_API_KEY_UNUSED",
            "temperature": 0.0,
            "tool_call_strategy": "native",
            "timeout_seconds": 5,
            "max_tokens": 768,
        },
    }


def load_settings(env_file: Path, mode_override: str | None = None) -> Settings:
    if mode_override == "local":
        return Settings("local", LOCAL_MODEL, timeout=10)
    values = _file_values(env_file)
    values.update({name: value for name, value in os.environ.items() if name.startswith("LEDGER_")})
    mode = mode_override or values.get("LEDGER_MODE", "local").strip().lower()
    if mode not in MODES:
        raise ConfigError("LEDGER_MODE must be local, ollama, openai, portal, or cortensor.")
    if mode == "local":
        return Settings("local", LOCAL_MODEL, timeout=10)

    default_urls = {"ollama": "http://127.0.0.1:11434", "portal": "https://api.cortensor.app/v1"}
    url = (values.get("LEDGER_BASE_URL") or default_urls.get(mode, "")).strip().rstrip("/")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ConfigError("LEDGER_BASE_URL is not a valid endpoint.") from exc
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
        or parsed.query or parsed.fragment or port == 0 or any(c.isspace() for c in url)
    ):
        raise ConfigError("Set LEDGER_BASE_URL to a plain http(s) endpoint without credentials or a query.")
    if mode in {"openai", "portal"} and parsed.path.endswith("/completions"):
        raise ConfigError("Set LEDGER_BASE_URL to the API base (usually /v1).")
    if mode == "ollama" and parsed.path.endswith(("/v1", "/api", "/api/chat")):
        raise ConfigError("Set LEDGER_BASE_URL to the Ollama server root.")
    if mode == "cortensor" and not parsed.path.endswith(("/api/v2/completions", "/api/v3/completions")):
        raise ConfigError("Set LEDGER_BASE_URL to the direct /api/v2/completions or /api/v3/completions URL.")

    model = (values.get("LEDGER_MODEL") or "").strip()
    if not model or len(model) > 160 or any(ord(c) < 32 or ord(c) == 127 for c in model):
        raise ConfigError("Set LEDGER_MODEL to the model name reported by the provider.")
    api_key = (values.get("LEDGER_API_KEY") or "").strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in api_key):
        raise ConfigError("LEDGER_API_KEY contains a control character.")
    if mode == "portal" and not api_key:
        raise ConfigError("Set LEDGER_API_KEY to your Portal API key.")
    if api_key and parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ConfigError("Use HTTPS when sending a key to a remote endpoint.")
    default_timeout = "240" if mode == "cortensor" else "90"
    timeout = _integer(
        values.get("LEDGER_TIMEOUT_SECONDS") or default_timeout, "LEDGER_TIMEOUT_SECONDS", 5, 600
    )
    if mode == "cortensor":
        session = _integer(values.get("LEDGER_ROUTER_SESSION_ID") or "", "LEDGER_ROUTER_SESSION_ID", 1, 2**32 - 1)
        precommit = _integer(
            values.get("LEDGER_ROUTER_PRECOMMIT_SECONDS") or "60", "LEDGER_ROUTER_PRECOMMIT_SECONDS", 1, 540
        )
        if timeout < precommit + 60:
            raise ConfigError("Allow at least 60 seconds beyond Router precommit for the turn timeout.")
        return Settings(mode, model, url, api_key, timeout, session, precommit)
    return Settings(mode, model, url, api_key, timeout)
