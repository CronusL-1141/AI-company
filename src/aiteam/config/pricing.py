"""Sources of local price catalogs, also usable by the standard-library transcript reader."""

from pathlib import Path

from aiteam.paths import os_data_dir

LITELLM_TABLE_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"


def pricing_directory(root: Path | None = None) -> Path:
    return (root or os_data_dir()) / "pricing"
