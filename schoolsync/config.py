"""Settings come from the environment (see .env.example). Nothing secret is stored in the repository."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    database_url: str
    tenants_file: Path
    pool_min: int = 2
    pool_max: int = 16
    build_workers: int = 2
    log_level: str = "INFO"


def load_settings(env: dict | None = None) -> Settings:
    env = os.environ if env is None else env
    url = env.get("DATABASE_URL")
    if not url:
        raise RuntimeError("Set DATABASE_URL, for example postgresql://localhost:5432/schoolsync")
    return Settings(
        database_url=url,
        tenants_file=Path(env.get("TENANTS_FILE", ROOT / "seed" / "tenants.json")),
        pool_min=int(env.get("DB_POOL_MIN", 2)),
        pool_max=int(env.get("DB_POOL_MAX", 16)),
        build_workers=int(env.get("BUILD_WORKERS", 2)),
        log_level=env.get("LOG_LEVEL", "INFO").upper(),
    )


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def load_tenant_keys(path: Path) -> dict[str, str]:
    """Map sha256(api key) to tenant. Keys are kept only as hashes in memory."""
    raw = json.loads(Path(path).read_text())
    return {hash_key(key): tenant for key, tenant in raw.items()}
