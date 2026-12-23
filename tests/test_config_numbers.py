"""Numbers in the environment (audit 2026-12-23, B-12): an empty value means the default, anything
unusable ends the start with a sentence that names the variable — never a bare ValueError."""

from __future__ import annotations

import pytest

from dmbot import config as config_mod
from dmbot.config import Config

_DEFAULTS = {
    "OLLAMA_NUM_CTX": ("ollama_num_ctx", 24576),
    "DM_REPEAT_PENALTY": ("ollama_repeat_penalty", 1.1),
    "DM_REPEAT_LAST_N": ("ollama_repeat_last_n", 256),
    "DM_BRIDGE_PORT": ("bridge_port", 8765),
    "DM_NUM_PREDICT": ("dm_num_predict", 220),
    "DM_INTRO_NUM_PREDICT": ("dm_intro_num_predict", 800),
    "DM_INTRO_TEMPERATURE": ("dm_intro_temperature", 0.7),
    "DM_MAX_LINES": ("dm_max_lines", 8),
    "DM_FATE_WAIT_SECONDS": ("fate_wait_seconds", 20.0),
    "DM_ROLL_BATCH_WAIT_SECONDS": ("roll_batch_wait_seconds", 30.0),
}


@pytest.fixture
def load(monkeypatch):
    def _load(**env: str) -> Config:
        monkeypatch.setattr(config_mod, "load_dotenv", lambda *a, **k: False)
        for name in _DEFAULTS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("DISCORD_TOKEN_DMBOT", "x")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Config.load()

    return _load


@pytest.mark.parametrize("raw", ["", "  "])
def test_a_set_but_empty_number_is_the_default(load, raw) -> None:
    cfg = load(**dict.fromkeys(_DEFAULTS, raw))
    assert {name: getattr(cfg, field) for name, (field, _) in _DEFAULTS.items()} == {
        name: default for name, (_, default) in _DEFAULTS.items()}


@pytest.mark.parametrize("name", sorted(_DEFAULTS))
def test_a_value_that_is_no_number_names_its_variable(load, name) -> None:
    with pytest.raises(RuntimeError, match=name):
        load(**{name: "viel"})


@pytest.mark.parametrize("name", ["DM_FATE_WAIT_SECONDS", "DM_ROLL_BATCH_WAIT_SECONDS"])
def test_a_wait_time_cannot_be_negative_but_zero_is_a_setting(load, name) -> None:
    with pytest.raises(RuntimeError, match=name):
        load(**{name: "-1"})
    assert getattr(load(**{name: "0"}), _DEFAULTS[name][0]) == 0
