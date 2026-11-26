import pytest

from release_ledger.__main__ import main
from release_ledger.settings import ConfigError, load_settings


def test_env_file_and_process_overrides(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("# file values\nLEDGER_MODE=ollama\nLEDGER_MODEL='file-model'\n", encoding="utf-8-sig")
    monkeypatch.setenv("LEDGER_MODEL", "process-model")
    settings = load_settings(env_file)

    assert (settings.sdk_provider, settings.url, settings.model) == ("ollama", "http://127.0.0.1:11434", "process-model")
    assert settings.api_key == ""


def test_explicit_replay_ignores_live_configuration(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("LEDGER_API_KEY='unterminated\n", encoding="utf-8")
    monkeypatch.setenv("LEDGER_MODE", "portal")
    settings = load_settings(env_file, "local")

    assert (settings.mode, settings.model) == ("local", "ledger-replay")


@pytest.mark.parametrize(("contents", "message"), [
    ("LEDGER_MODE=unknown\n", "LEDGER_MODE"),
    ("LEDGER_MODE=ollama\n", "LEDGER_MODEL"),
    ("LEDGER_MODE=ollama\nLEDGER_MODEL=x\nLEDGER_TIMEOUT_SECONDS=NaN\n", "must be an integer"),
    ("LEDGER_MODE=ollama\nLEDGER_MODEL=x\nLEDGER_BASE_URL=http://127.0.0.1:11434/api/chat\n", "server root"),
    ("LEDGER_MODE=portal\nLEDGER_MODEL=x\n", "Portal API key"),
    ("LEDGER_MODE=portal\nLEDGER_MODEL=x\nLEDGER_BASE_URL=https://hidden@example.invalid/v1\n", "plain http"),
    ("LEDGER_MODE=portal\nLEDGER_MODEL=x\nLEDGER_BASE_URL=http://example.invalid/v1\nLEDGER_API_KEY=x\n", "HTTPS"),
    ("LEDGER_MODE=portal\nLEDGER_MODEL=x\nLEDGER_BASE_URL=https://example.invalid/v1/chat/completions\n", "API base"),
    ("LEDGER_MODE=cortensor\nLEDGER_MODEL=x\nLEDGER_BASE_URL=https://example.invalid/v1\n", "direct /api"),
    ("LEDGER_MODE=cortensor\nLEDGER_MODEL=x\nLEDGER_BASE_URL=https://example.invalid/api/v3/completions\n", "SESSION_ID"),
    ("LEDGER_MODE=cortensor\nLEDGER_MODEL=x\nLEDGER_BASE_URL=https://example.invalid/api/v3/completions\n"
     "LEDGER_ROUTER_SESSION_ID=1\nLEDGER_TIMEOUT_SECONDS=100\n", "at least 60 seconds"),
])
def test_invalid_provider_options_fail_before_runtime(tmp_path, contents, message):
    env_file = tmp_path / ".env"
    env_file.write_text(contents, encoding="utf-8")
    with pytest.raises(ConfigError, match=message) as info:
        load_settings(env_file)
    assert "hidden@example.invalid" not in str(info.value)


def test_portal_defaults_and_key_is_private_in_repr(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("LEDGER_MODE=portal\nLEDGER_MODEL=alias\nLEDGER_API_KEY=fixture-key\n", encoding="utf-8")
    settings = load_settings(env_file)

    assert settings.url == "https://api.cortensor.app/v1"
    assert settings.sdk_provider == "cortensor"
    assert "fixture-key" not in repr(settings)
    assert settings.profile("")["provider_config_overrides"]["api_mode"] == "openai_chat"


def test_cli_rejects_retry_injection_for_live_provider(tmp_path, capsys):
    env_file = tmp_path / ".env"
    env_file.write_text("LEDGER_MODE=ollama\nLEDGER_MODEL=x\n", encoding="utf-8")
    assert main(["demo", "--env-file", str(env_file), "--exercise-retry"]) == 3
    assert "Use --exercise-retry with --mode local" in capsys.readouterr().err


def test_cli_refuses_a_missing_explicit_env_file(tmp_path, capsys):
    assert main(["demo", "--env-file", str(tmp_path / "missing.env")]) == 3
    assert "does not exist" in capsys.readouterr().err


def test_malformed_cli_input_has_inconclusive_exit_code(capsys):
    with pytest.raises(SystemExit) as info:
        main(["audit", "--invalid-option"])
    assert info.value.code == 3
    assert "--base" in capsys.readouterr().err
