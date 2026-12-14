from pathlib import Path

import pytest

from qfill.config import Settings


def test_defaults():
    s = Settings.from_env({})
    assert s.anthropic_api_key is None
    assert s.model == "claude-sonnet-5-5"
    assert s.confidence_threshold == 0.75
    assert s.llm_concurrency == 5
    assert s.max_upload_mb == 10
    assert s.max_upload_bytes == 10 * 1024 * 1024
    assert s.data_dir == Path("runs")


def test_env_override():
    s = Settings.from_env(
        {
            "ANTHROPIC_API_KEY": "sk-test",
            "QFILL_MODEL": "claude-opus-5-5",
            "QFILL_CONFIDENCE_THRESHOLD": "0.9",
            "QFILL_LLM_CONCURRENCY": "2",
            "QFILL_MAX_UPLOAD_MB": "1",
            "QFILL_DATA_DIR": "/tmp/qfill",
        }
    )
    assert s.anthropic_api_key == "sk-test"
    assert s.model == "claude-opus-5-5"
    assert s.confidence_threshold == 0.9
    assert s.llm_concurrency == 2
    assert s.max_upload_bytes == 1024 * 1024
    assert s.data_dir == Path("/tmp/qfill")


@pytest.mark.parametrize(
    "env",
    [
        {"QFILL_CONFIDENCE_THRESHOLD": "1.5"},
        {"QFILL_LLM_CONCURRENCY": "0"},
        {"QFILL_MAX_UPLOAD_MB": "0"},
    ],
)
def test_invalid_values_rejected(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)
