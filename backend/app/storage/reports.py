"""Generated report storage: Amazon S3 in the cloud, local folder in development."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from ..config import Settings

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class ReportStore(Protocol):
    def save(self, report_id: str, data: bytes) -> str: ...
    def load(self, report_id: str) -> bytes | None: ...


class LocalReportStore:
    def __init__(self, directory: str | Path) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)

    def save(self, report_id: str, data: bytes) -> str:
        path = self._dir / f"{report_id}.docx"
        path.write_bytes(data)
        return str(path)

    def load(self, report_id: str) -> bytes | None:
        path = self._dir / f"{report_id}.docx"
        return path.read_bytes() if path.exists() else None


class S3ReportStore:
    def __init__(self, bucket: str, region: str, endpoint: str = "") -> None:
        import boto3

        if not bucket:
            raise ValueError("S3_BUCKET must be set when REPORTS_BACKEND=s3")
        self._s3 = boto3.client("s3", region_name=region, endpoint_url=endpoint or None)
        self._bucket = bucket

    @staticmethod
    def _key(report_id: str) -> str:
        return f"reports/{report_id}.docx"

    def save(self, report_id: str, data: bytes) -> str:
        self._s3.put_object(Bucket=self._bucket, Key=self._key(report_id), Body=data, ContentType=DOCX_MIME)
        return f"s3://{self._bucket}/{self._key(report_id)}"

    def load(self, report_id: str) -> bytes | None:
        try:
            obj = self._s3.get_object(Bucket=self._bucket, Key=self._key(report_id))
        except self._s3.exceptions.NoSuchKey:
            return None
        return obj["Body"].read()


def make_report_store(settings: Settings) -> ReportStore:
    if settings.reports_backend == "s3":
        return S3ReportStore(settings.s3_bucket, settings.aws_region, settings.s3_endpoint)
    return LocalReportStore(settings.reports_dir)
