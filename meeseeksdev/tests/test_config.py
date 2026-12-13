"""Loading the configuration from environment variables."""

import base64

import pytest

from .. import load_config_from_env

ENV_VARS = [
    "GITHUB_INTEGRATION_ID",
    "GITHUB_BOT_NAME",
    "B64KEY",
    "TESTING",
    "WEBHOOK_SECRET",
    "PORT",
    "FORWARD_STAGING_URL",
    "PERSONAL_ACCOUNT_NAME",
    "PERSONAL_ACCOUNT_TOKEN",
    "SUPERUSERS",
    "USAGE_REPORT_ISSUE",
    "FORK_JANITOR_INTERVAL",
    "UNINSTALL_ACCOUNTS",
    "UNINSTALL_DELETE_FORKS",
]


@pytest.fixture
def env(monkeypatch):
    """A minimal valid environment, as on Heroku but with TESTING instead of a key."""
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    values = {
        "GITHUB_INTEGRATION_ID": "812",
        "GITHUB_BOT_NAME": "meeseeksdev-test",
        "WEBHOOK_SECRET": "foo",
        "PERSONAL_ACCOUNT_NAME": "snuffy",
        "PERSONAL_ACCOUNT_TOKEN": "token",
        "TESTING": "true",
    }
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    return monkeypatch


def test_minimal(env):
    config = load_config_from_env()
    assert config.integration_id == 812
    assert config.botname == "meeseeksdev-test"
    assert config.at_botname == "@meeseeksdev-test"
    assert config.webhook_secret == "foo"
    assert config.port == 5000
    assert config.forward_staging_url == ""
    assert config.superusers == []
    assert config.usage_report_issue == ""
    assert config.fork_janitor_interval == 60
    assert config.key is None
    assert config.uninstall_accounts == []
    assert config.uninstall_delete_forks is False


def test_port(env):
    env.setenv("PORT", "1234")
    assert load_config_from_env().port == 1234


def test_key_is_base64_decoded(env):
    env.delenv("TESTING")
    env.setenv("B64KEY", base64.b64encode(b"-----BEGIN KEY-----").decode())
    assert load_config_from_env().key == b"-----BEGIN KEY-----"


def test_missing_key_outside_testing(env):
    env.delenv("TESTING")
    with pytest.raises(ValueError, match="B64KEY"):
        load_config_from_env()


def test_missing_integration_id(env):
    env.delenv("GITHUB_INTEGRATION_ID")
    with pytest.raises(ValueError, match="GITHUB_INTEGRATION_ID"):
        load_config_from_env()


def test_missing_botname(env):
    env.delenv("GITHUB_BOT_NAME")
    with pytest.raises(ValueError, match="botname"):
        load_config_from_env()


def test_at_in_botname_is_stripped(env):
    env.setenv("GITHUB_BOT_NAME", "@meeseeksdev")
    config = load_config_from_env()
    assert config.botname == "meeseeksdev"
    assert config.at_botname == "@meeseeksdev"


@pytest.mark.parametrize("missing", ["WEBHOOK_SECRET", "PERSONAL_ACCOUNT_NAME"])
def test_missing_required_values(env, missing):
    env.delenv(missing)
    with pytest.raises(ValueError, match=missing.lower()):
        load_config_from_env()


def test_superusers_parsing(env):
    env.setenv("SUPERUSERS", " @Carreau, someone ,,@")
    assert load_config_from_env().superusers == ["Carreau", "someone"]


def test_forward_staging_url(env):
    env.setenv("FORWARD_STAGING_URL", "https://example.invalid/webhook")
    assert load_config_from_env().forward_staging_url == "https://example.invalid/webhook"


def test_usage_report_issue(env):
    env.setenv("USAGE_REPORT_ISSUE", "MeeseeksBox/logs#1")
    assert load_config_from_env().usage_report_issue == "MeeseeksBox/logs#1"


def test_fork_janitor_interval(env):
    env.setenv("FORK_JANITOR_INTERVAL", "0")
    assert load_config_from_env().fork_janitor_interval == 0


def test_uninstall_accounts_parsing(env):
    env.setenv("UNINSTALL_ACCOUNTS", " aragilar, @LukaPitamic,,12345 ")
    assert load_config_from_env().uninstall_accounts == ["aragilar", "LukaPitamic", "12345"]


def test_uninstall_delete_forks(env):
    env.setenv("UNINSTALL_DELETE_FORKS", "1")
    assert load_config_from_env().uninstall_delete_forks is True
