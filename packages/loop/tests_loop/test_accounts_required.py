from types import SimpleNamespace

import pytest

from agentflow_loop import accounts_required
from agentflow_loop.accounts import AccountCheck
from agentflow_loop.config import ConfigError


def test_required_defaults_to_both_accounts():
    assert accounts_required.required(SimpleNamespace()) == ("claude", "devin")


def test_required_returns_the_declared_set():
    assert accounts_required.required(
        SimpleNamespace(accounts_required=("devin",))) == ("devin",)


def test_filter_checks_drops_tools_the_install_did_not_declare():
    checks = [AccountCheck(False, "claude", "logged out"),
              AccountCheck(True, "devin", "team-1")]
    settings = SimpleNamespace(accounts_required=("devin",))
    assert accounts_required.filter_checks(settings, checks) == [checks[1]]
    assert accounts_required.filter_checks(SimpleNamespace(), checks) == checks


def test_parse_required_defaults_to_both_and_reads_the_accounts_table():
    assert accounts_required.parse_required({}) == ("claude", "devin")
    assert accounts_required.parse_required(
        {"accounts": {"required": ["devin"]}}) == ("devin",)


def test_parse_required_rejects_an_unknown_account_naming_it():
    with pytest.raises(ConfigError, match="tobor"):
        accounts_required.parse_required({"accounts": {"required": ["tobor"]}})


def test_parse_required_rejects_a_non_list_and_an_empty_list():
    with pytest.raises(ConfigError, match="accounts.required"):
        accounts_required.parse_required({"accounts": {"required": "devin"}})
    with pytest.raises(ConfigError, match="accounts.required"):
        accounts_required.parse_required({"accounts": {"required": []}})
