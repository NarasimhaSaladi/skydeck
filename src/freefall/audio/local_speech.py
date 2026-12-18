import os
from pathlib import Path


def models_root() -> Path:
    root = os.environ.get("FREEFALL_MODELS_DIR")
    if root:
        return Path(root).expanduser()
    return Path.home() / ".freefall/models"
