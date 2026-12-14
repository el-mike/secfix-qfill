"""Runtime settings, read from environment variables."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str | None = None
    model: str = "claude-sonnet-5-5"
    confidence_threshold: float = 0.75
    llm_concurrency: int = 5
    max_upload_mb: int = 10
    data_dir: Path = Path("runs")

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        default = cls()
        threshold = float(
            env.get("QFILL_CONFIDENCE_THRESHOLD", default.confidence_threshold)
        )
        if not 0.0 <= threshold <= 1.0:
            raise ValueError(
                f"QFILL_CONFIDENCE_THRESHOLD must be in [0, 1], got {threshold}"
            )
        concurrency = int(env.get("QFILL_LLM_CONCURRENCY", default.llm_concurrency))
        max_upload_mb = int(env.get("QFILL_MAX_UPLOAD_MB", default.max_upload_mb))
        if concurrency < 1 or max_upload_mb < 1:
            raise ValueError(
                "QFILL_LLM_CONCURRENCY and QFILL_MAX_UPLOAD_MB must be >= 1"
            )
        return cls(
            anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
            model=env.get("QFILL_MODEL", default.model),
            confidence_threshold=threshold,
            llm_concurrency=concurrency,
            max_upload_mb=max_upload_mb,
            data_dir=Path(env.get("QFILL_DATA_DIR", str(default.data_dir))),
        )
