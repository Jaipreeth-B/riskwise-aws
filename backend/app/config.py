"""Runtime configuration, read from environment variables (and a local .env file).

Every AWS integration has a local fallback so the whole system runs offline:
    LLM_PROVIDER         mock | bedrock
    EMBEDDINGS_PROVIDER  hashing | bedrock
    NEWS_PROVIDER        fixture | gdelt
    SESSIONS_BACKEND     memory | dynamodb
    REPORTS_BACKEND      local | s3
    AUTH_PROVIDER        none (local only) | cognito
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
        url = f"postgresql+psycopg://{user}:{password}@{host}:{_env('DB_PORT', '5432')}/{_env('DB_NAME', 'riskwise')}"
        # verify-full checks the server certificate and host name against the RDS CA bundle in the image.
        if sslmode := _env("DB_SSLMODE"):
            url += f"?sslmode={quote_plus(sslmode)}&sslrootcert={quote_plus(_env('DB_SSLROOTCERT', 'system'))}"
        return url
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
    # In the cloud the schema belongs to the migrate job; the API's own database user can't change it.
    db_manage_schema: bool = field(default_factory=lambda: _env("DB_MANAGE_SCHEMA", "true").lower() == "true")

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

    # Sign-in (Amazon Cognito user pool)
    auth_provider: str = field(default_factory=lambda: _env("AUTH_PROVIDER", "none"))
    cognito_user_pool_id: str = field(default_factory=lambda: _env("COGNITO_USER_POOL_ID"))
    cognito_client_id: str = field(default_factory=lambda: _env("COGNITO_CLIENT_ID"))
    cognito_domain: str = field(default_factory=lambda: _env("COGNITO_DOMAIN"))  # https://<prefix>.auth.<region>.amazoncognito.com
    # The origin users see: used for the OAuth redirect and the Origin check.
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL", "http://localhost:8080"))
    api_docs: bool = field(default_factory=lambda: _env("API_DOCS", "true").lower() == "true")

    # Per-user limits on calls that reach the LLM
    chat_per_minute: int = field(default_factory=lambda: int(_env("CHAT_PER_MINUTE", "10")))
    chat_per_day: int = field(default_factory=lambda: int(_env("CHAT_PER_DAY", "200")))
    scans_per_hour: int = field(default_factory=lambda: int(_env("SCANS_PER_HOUR", "6")))

    cors_origins: str = field(default_factory=lambda: _env("CORS_ORIGINS", "http://localhost:3000"))

    @property
    def allowed_cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]
