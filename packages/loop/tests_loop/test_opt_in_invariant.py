"""The opt-in invariant: a minimal agentflow.toml turns every optional feature OFF.

Budget and pulse are the designed exceptions - they default ON (the point of the
[budget] flip: an absent section still gates unattended runs, and the flow level
still pulses). The test names them explicitly instead of putting them in the
"must be off" set.
"""

from agentflow_loop import config, doctor, spend
from tests_loop.test_config import GOOD, write

OPTIONAL = ("collective", "chat.telegram", "chat.slack", "audit", "kill",
            "review", "cheap lane", "specialists")


def minimal(tmp_path):
    return config.load(write(tmp_path, GOOD))


def test_every_optional_feature_reports_off(tmp_path):
    settings = minimal(tmp_path)
    features = doctor.opt_in_features(settings)
    assert [name for name, _, _ in features] == list(OPTIONAL)
    assert all(on is False for _, on, _ in features)


def test_the_raw_settings_are_all_defaults(tmp_path):
    settings = minimal(tmp_path)
    assert settings.collective == {}
    assert settings.chat == {}
    assert settings.audit.enabled is False
    assert settings.kill.enabled is False
    assert settings.review == {}
    assert settings.dispatch == {}
    assert settings.specialists == {}


def test_budget_and_pulse_are_the_named_exceptions(tmp_path):
    settings = minimal(tmp_path)
    assert settings.pulse.levels == ("flow",)
    assert spend.cfg(settings)["devin_ceilings"] == {
        "max_runs_per_day": 50, "max_minutes_per_day": 1500,
        "max_runs_per_week": None, "max_minutes_per_week": None,
        "max_credits_per_day": None, "max_credits_per_week": None}


def test_budget_disabled_restores_the_old_absent_shape(tmp_path):
    settings = config.load(write(tmp_path, GOOD + "\n[budget]\nenabled = false\n"))
    c = spend.cfg(settings)
    assert c["devin_ceilings"] == {"max_runs_per_day": None, "max_minutes_per_day": None,
                                  "max_runs_per_week": None, "max_minutes_per_week": None,
                                  "max_credits_per_day": None, "max_credits_per_week": None}
    assert c["claude_reserve"] == 1.0


def test_every_off_feature_names_a_turn_on_line(tmp_path):
    for _, on, line in doctor.opt_in_features(minimal(tmp_path)):
        assert on is False and line.strip()
