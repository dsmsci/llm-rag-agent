"""Hydra composition for the API, isolated experiments and the CLI."""

import os
from functools import cache
from pathlib import Path

from hydra import compose, initialize_config_dir
from omegaconf import OmegaConf

ROOT = Path(__file__).resolve().parents[1]
CONFIG = os.getenv("CONFIG", "baseline")


@cache
def settings(preset: str) -> dict:
    """Compose once per preset without changing the server's working directory."""
    if preset not in {"baseline", "candidate"}:
        raise ValueError(f"Unknown preset: {preset}")
    with initialize_config_dir(version_base="1.3", config_dir=str(ROOT / "conf")):
        cfg = compose(config_name="config", overrides=[f"preset={preset}"])
        return OmegaConf.to_container(cfg, resolve=True, throw_on_missing=True)


CFG = settings(CONFIG)
DATA = {key: ROOT / path for key, path in CFG["data"].items()}
PROVIDER = os.getenv("PROVIDER", "vllm")
if PROVIDER not in {"vllm", "mock"}:
    raise ValueError("Invalid PROVIDER")
MODEL = os.getenv("LLM_MODEL", CFG["model"]["id"])
BASE_URL = os.getenv("LLM_BASE_URL", CFG["model"]["base_url"]).rstrip("/")


def domain_url() -> str:
    return os.getenv("DOMAIN_URL", CFG["runtime"]["domain_url"]).rstrip("/")
