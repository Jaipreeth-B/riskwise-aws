"""Runtime configuration, read from environment variables (and a local .env file).

Every AWS integration has a local fallback so the whole system runs offline:
    LLM_PROVIDER         mock | bedrock
    EMBEDDINGS_PROVIDER  hashing | bedrock
    NEWS_PROVIDER        fixture | gdelt
    SESSIONS_BACKEND     memory | dynamodb
    REPORTS_BACKEND      local | s3
    DATABASE_URL         sqlite:///... (dev) | postgresql+psycopg://... (Amazon RDS)
                         or DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME (as injected by ECS from Secrets Manager)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import quote_plus

from dotenv import load_dotenv

load_dotenv()


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def _database_url() -> str:
    if url := _env("DATABASE_URL"):
        return url
    if host := _env("DB_HOST"):
        user = quote_plus(_env("DB_USER", "riskwise"))
        password = quote_plus(_env("DB_PASSWORD"))
        return f"postgresql+psycopg://{user}:{password}@{host}:{_env('DB_PORT', '5432')}/{_env('DB_NAME', 'riskwise')}"
    return "sqlite:///var/riskwise.db"


@dataclass(frozen=True)
class Settings:
    # LLM (Amazon Bedrock Converse API)
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "mock"))
    bedrock_model_id: str = field(default_factory=lambda: _env("BEDROCK_MODEL_ID", "us.amazon.nova-pro-v1:0"))
    aws_region: str = field(default_factory=lambda: _env("AWS_REGION", "us-east-1"))

    # Embeddings for long-term memory (Amazon Titan Text Embeddings V2)
    embeddings_provider: str = field(default_factory=lambda: _env("EMBEDDINGS_PROVIDER", "hashing"))
    embedding_model_id: str = field(default_factory=lambda: _env("EMBEDDING_MODEL_ID", "amazon.titan-embed-text-v2:0"))

    # News grounding for POLITICAL_RISK_AGENT
    news_provider: str = field(default_factory=lambda: _env("NEWS_PROVIDER", "fixture"))
    max_countries: int = field(default_factory=lambda: int(_env("MAX_COUNTRIES", "5")))

    # Transactional store (Amazon RDS PostgreSQL + pgvector in the cloud)
    database_url: str = field(default_factory=_database_url)

    # Chat session cache (Amazon DynamoDB)
    sessions_backend: str = field(default_factory=lambda: _env("SESSIONS_BACKEND", "memory"))
    dynamodb_table: str = field(default_factory=lambda: _env("DYNAMODB_TABLE", "riskwise-sessions"))
    dynamodb_endpoint: str = field(default_factory=lambda: _env("DYNAMODB_ENDPOINT"))

    # Generated DOCX reports (Amazon S3)
    reports_backend: str = field(default_factory=lambda: _env("REPORTS_BACKEND", "local"))
    s3_bucket: str = field(default_factory=lambda: _env("S3_BUCKET"))
    s3_endpoint: str = field(default_factory=lambda: _env("S3_ENDPOINT"))
    reports_dir: str = field(default_factory=lambda: _env("REPORTS_DIR", "var/reports"))

    # Alerts from the scheduled re-scan (Amazon SNS); empty = log only
    sns_topic_arn: str = field(default_factory=lambda: _env("SNS_TOPIC_ARN"))

    # Observability
    log_format: str = field(default_factory=lambda: _env("LOG_FORMAT", "text"))  # text | json
    metrics_enabled: bool = field(default_factory=lambda: _env("METRICS_ENABLED", "false").lower() == "true")

    cors_origins: str = field(default_factory=lambda: _env("CORS_ORIGINS", "http://localhost:3000"))
