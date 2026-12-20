"""Validated application settings."""

import ipaddress
import re
import unicodedata
from pathlib import Path
from typing import Self
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PAPER_DISCOVERY_MIN_SCORE = 0.60
PAPER_DISCOVERY_RELAXED_SCORE = 0.44


class Settings(BaseSettings):
    """Configuration loaded from defaults, environment variables, and ``.env``."""

    model_config = SettingsConfigDict(
        env_prefix="RAG_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    data_dir: Path = Path(".rag-data")
    paper_discovery_semantic: bool = True
    paper_discovery_min_score: float = Field(default=PAPER_DISCOVERY_MIN_SCORE, ge=0, le=1, allow_inf_nan=False)
    paper_discovery_relaxed_score: float = Field(default=PAPER_DISCOVERY_RELAXED_SCORE, ge=0, le=1, allow_inf_nan=False)
    paper_directory_limit: int = Field(default=20, ge=0)
    chunk_size: int = Field(default=1200, gt=0)
    chunk_overlap: int = Field(default=200, ge=0)
    embedding_batch_size: int = Field(default=64, gt=0, le=2048)
    top_k: int = Field(default=8, ge=1, le=50)
    min_score: float = Field(default=0.35, ge=0, le=1, allow_inf_nan=False)
    context_expansion_enabled: bool = False
    context_expansion_strategy: Literal['same_page','body_section'] = 'same_page'
    context_neighbor_radius: int = Field(default=1,ge=0,le=2)
    context_max_evidence_chars: int = Field(default=8000,ge=256,le=100000)
    context_max_total_chars: int = Field(default=24000,ge=256,le=100000)
    table_retrieval_enabled: bool = False
    visual_retrieval_enabled: bool = False
    visual_max_images: int = Field(default=4,ge=1,le=12)
    visual_max_total_bytes: int = Field(default=12*1024*1024,ge=1024,le=24*1024*1024)
    answer_guidance_enabled: bool = False
    evidence_review_enabled: bool = False
    corrective_review_enabled: bool = False
    corrective_review_version: Literal['unified', 'basic'] = 'unified'
    corrective_review_prioritize_supplement: bool = True
    corrective_review_numeric_crosscheck: bool = True
    corrective_review_check_relation: bool = True
    corrective_review_check_comparison: bool = True
    corrective_review_check_measurement: bool = True
    corrective_review_check_ranking: bool = True
    corrective_review_complete_comparisons: bool = True
    evidence_review_timeout_seconds: float = Field(default=120, gt=0, le=360, allow_inf_nan=False)
    evidence_review_max_output_tokens: int = Field(default=32768, ge=1024, le=65536)
    query_rewrite_enabled: bool = False
    query_rewrite_mode: Literal['dual', 'rewrite_only'] = 'dual'
    query_rewrite_timeout_seconds: float = Field(default=30, gt=0, le=60, allow_inf_nan=False)
    query_rewrite_model: str | None = None
    query_rewrite_api_key: SecretStr | None = None
    query_rewrite_base_url: str | None = None
    rerank_enabled: bool = False
    rerank_provider: Literal['siliconflow', 'dashscope'] = 'siliconflow'
    rerank_model: str = 'BAAI/bge-reranker-v2-m3'
    rerank_base_url: str | None = None
    rerank_api_key: SecretStr | None = None
    rerank_timeout_seconds: float = Field(default=60,gt=0,le=120,allow_inf_nan=False)

    embedding_provider: str = "openai"
    embedding_model: str | None = None
    embedding_dimensions: int | None = Field(default=None, gt=0)
    embedding_api_key: SecretStr | None = None
    embedding_base_url: str | None = None

    llm_provider: str = "openai"
    llm_model: str | None = None
    llm_thinking_enabled: bool | None = None
    llm_reasoning_effort: Literal['low', 'high', 'max'] | None = None
    llm_api_key: SecretStr | None = None
    llm_base_url: str | None = None
    llm_actor_authorization: SecretStr | None = None
    llm_timeout_seconds: float = Field(default=60, gt=0, le=300, allow_inf_nan=False)
    llm_proxy_url: str | None = None

    @field_validator("embedding_base_url", "llm_base_url", "rerank_base_url", "query_rewrite_base_url", "llm_proxy_url", mode="before")
    @classmethod
    def validate_base_url(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip()
        if not normalized:
            return None
        if any(
            character.isspace() or unicodedata.category(character) in {"Cc", "Cf"}
            for character in normalized
        ):
            raise ValueError("base URL must not contain whitespace or control characters")
        try:
            parsed = urlsplit(normalized)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as error:
            raise ValueError("base URL is malformed") from error
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not hostname:
            raise ValueError("base URL must be an absolute HTTP(S) URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("base URL must not contain user information")
        if parsed.query or parsed.fragment:
            raise ValueError("base URL must not contain a query or fragment")
        if port is not None and port == 0:
            raise ValueError("base URL port must be between 1 and 65535")
        cls._validate_hostname(hostname)
        return normalized

    @staticmethod
    def _validate_hostname(hostname: str) -> None:
        try:
            ipaddress.ip_address(hostname)
            return
        except ValueError:
            pass
        if re.fullmatch(r"[0-9.]+", hostname):
            raise ValueError("base URL host is malformed")
        try:
            ascii_hostname = hostname.encode("idna").decode("ascii").removesuffix(".")
        except UnicodeError as error:
            raise ValueError("base URL host is malformed") from error
        labels = ascii_hostname.split(".")
        if (
            not ascii_hostname
            or len(ascii_hostname) > 253
            or any(
                not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in labels
            )
        ):
            raise ValueError("base URL host is malformed")

    @model_validator(mode="after")
    def validate_chunk_overlap(self) -> Self:
        """Ensure adjacent chunks do not completely overlap."""
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        if self.corrective_review_enabled and not (self.evidence_review_enabled and self.rerank_enabled):
            raise ValueError('corrective review requires evidence review and reranking')
        if self.evidence_review_enabled and (self.llm_provider!='deepseek' or self.llm_model not in {'deepseek-flash', 'deepseek-v4-pro'}
                or not self.llm_api_key or not self.llm_api_key.get_secret_value().strip()):
            raise ValueError('evidence review requires DeepSeek Flash or Pro and configured credentials')
        if self.embedding_provider == 'dashscope':
            if self.embedding_model != 'qwen3-vl-embedding' or self.embedding_dimensions not in {256,512,768,1024,1536,2048,2560}:
                raise ValueError('DashScope requires qwen3-vl-embedding with a supported dimension')
            if self.embedding_base_url and not self.embedding_base_url.rstrip('/').endswith('/api/v1'):
                raise ValueError('DashScope requires its native /api/v1 base URL')
        if self.visual_retrieval_enabled:
            if self.embedding_provider!='dashscope' or self.embedding_model!='qwen3-vl-embedding':
                raise ValueError('visual retrieval requires matching Qwen3-VL text and image embeddings')
            if not ((self.llm_provider=='deepseek' and self.llm_model=='deepseek-flash') or
                    (self.llm_provider=='openai' and self.llm_model=='gpt-6-astra')):
                raise ValueError('visual evidence requires a supported DeepSeek Flash or GPT-6 Astra vision model')
            if self.context_expansion_strategy!='body_section':
                raise ValueError('visual retrieval requires classified MinerU source parents')
        if self.table_retrieval_enabled and not self.context_expansion_enabled:
            raise ValueError('table retrieval requires bounded context expansion')
        if self.context_expansion_strategy=='body_section':
            if not self.context_expansion_enabled:
                raise ValueError('body-section context requires enabled expansion')
        if self.rerank_enabled:
            if not self.rerank_model.strip() or not self.rerank_base_url or not self.rerank_api_key or not self.rerank_api_key.get_secret_value().strip():
                raise ValueError('enabled reranking requires model, base URL and API key')
            if self.rerank_provider == 'dashscope' and not self.rerank_base_url.rstrip('/').endswith('/api/v1'):
                raise ValueError('DashScope reranking requires its native /api/v1 base URL')
        if self.query_rewrite_enabled:
            if not self.rerank_enabled:
                raise ValueError('query rewrite requires configured reranking')
            explicit = any((self.query_rewrite_model, self.query_rewrite_api_key, self.query_rewrite_base_url))
            if explicit and not all((self.query_rewrite_model, self.query_rewrite_api_key,
                                     self.query_rewrite_base_url)):
                raise ValueError('independent query rewrite requires model, API key and base URL')
            if explicit and (not self.query_rewrite_model.strip() or not self.query_rewrite_api_key.get_secret_value().strip()):
                raise ValueError('independent query rewrite credentials must not be blank')
            if not explicit and (self.llm_provider != 'deepseek' or not self.llm_model or not self.llm_api_key or not self.llm_api_key.get_secret_value().strip()):
                raise ValueError('query rewrite requires configured DeepSeek credentials')
        return self

    def diagnosis_policy(self):
        from .application.review_diagnosis import DiagnosisPolicy
        if self.corrective_review_version == 'basic':
            return DiagnosisPolicy.from_version(
                'basic',
                prioritize_supplement=self.corrective_review_prioritize_supplement,
                numeric_crosscheck=self.corrective_review_numeric_crosscheck,
            )
        return DiagnosisPolicy.from_version(
            'unified',
            prioritize_supplement=self.corrective_review_prioritize_supplement,
            numeric_crosscheck=self.corrective_review_numeric_crosscheck,
            check_relation=self.corrective_review_check_relation,
            check_comparison=self.corrective_review_check_comparison,
            check_measurement=self.corrective_review_check_measurement,
            check_ranking=self.corrective_review_check_ranking,
            complete_comparisons=self.corrective_review_complete_comparisons,
        )
