import pytest

from memory_hub.integrations.collaboration_policy import build_execution_env, rules_digest, safe_path
from memory_hub.config import HubConfig


def test_env_is_explicit():
    parent = {"ANTHROPIC_AUTH_TOKEN": "wrong", "GIT_DIR": "other", "OPENAI_API_KEY": "other", "PATH": "path"}
    parent["HTTPS_PROXY"] = "http://localhost:1234"
    env = build_execution_env(
        "local",
        parent,
        {
            "local": {
                "ANTHROPIC_AUTH_TOKEN": "selected",
                "ANTHROPIC_MODEL": "model",
                "ANTHROPIC_BASE_URL": "https://provider.invalid",
            }
        },
        "model",
    )
    assert env["HTTPS_PROXY"] == parent["HTTPS_PROXY"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == "selected" and "GIT_DIR" not in env and "OPENAI_API_KEY" not in env
    with pytest.raises(ValueError):
        build_execution_env("missing", parent, {}, "model")


@pytest.mark.parametrize(
    "value", ["../outside", "src/../x", "C:secret", "/foo", "src\\..\\bar", "a:b", "a/./b", ".git/config"]
)
def test_path(tmp_path, value):
    with pytest.raises(ValueError):
        safe_path(tmp_path, value)


def test_rules(tmp_path):
    (tmp_path / "src").mkdir()
    before = rules_digest(tmp_path, ("src/a",))
    (tmp_path / "src/AGENTS.md").write_text("changed")
    assert before != rules_digest(tmp_path, ("src/a",))


def test_defaults_are_safe(tmp_path):
    cfg = HubConfig.initialize(tmp_path)
    assert cfg.collaboration_defaults["raw_bytes"] == 50 * 1024**2
    cfg.collaboration_defaults["token"] = "not-exported"
    with pytest.raises(ValueError):
        cfg.public()
