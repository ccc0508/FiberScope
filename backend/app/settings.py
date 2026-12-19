"""Shared configuration for the HTTP app and standalone read-only SQL tools."""
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[1] / '.env', extra='ignore')
    pghost: str = '127.0.0.1'
    pgport: int = 5432
    pgdatabase: str = 'plant_fiber_db'
    pguser: Literal['fiber_app','fiber_reader'] = 'fiber_app'
    pgpassword: str = Field(default='', repr=False)
    cors_origins: list[str] = ['http://localhost:5173','http://127.0.0.1:5173']
    metadata_cache_seconds: float = Field(60, ge=0, le=3600)

    @field_validator('cors_origins')
    @classmethod
    def reject_wildcard_origins(cls, value: list[str]):
        # allow_credentials=True plus '*' would make Starlette reflect any Origin.
        for origin in value:
            if '*' in origin:
                raise ValueError('CORS_ORIGINS 不允许使用通配符 *，请列出明确的来源')
            if not origin.strip():
                raise ValueError('CORS_ORIGINS 不允许空来源')
        return value
