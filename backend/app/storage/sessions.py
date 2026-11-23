"""Chat session history: Amazon DynamoDB in the cloud, in-memory locally.

DynamoDB table layout:
    PK session_id (S), SK ts (S, ISO timestamp + random suffix)
    attributes: role, content, expires_at (epoch seconds, for a TTL policy)
"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Protocol

from ..config import Settings

SESSION_TTL_SECONDS = 7 * 24 * 3600


class SessionStore(Protocol):
    def append(self, session_id: str, role: str, content: str) -> None: ...
    def history(self, session_id: str, limit: int = 10) -> list[dict]: ...


class MemorySessionStore:
    def __init__(self) -> None:
        self._data: dict[str, list[dict]] = defaultdict(list)

    def append(self, session_id: str, role: str, content: str) -> None:
        self._data[session_id].append({"role": role, "content": content})

    def history(self, session_id: str, limit: int = 10) -> list[dict]:
        return list(self._data.get(session_id, [])[-limit:])


class DynamoSessionStore:
    def __init__(self, table_name: str, region: str, endpoint: str = "") -> None:
        import boto3
        from botocore.exceptions import ClientError

        ddb = boto3.resource("dynamodb", region_name=region, endpoint_url=endpoint or None)
        self._table = ddb.Table(table_name)
        try:
            self._table.load()
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            # Convenient for DynamoDB Local. In AWS, create the table with IaC instead.
            self._table = ddb.create_table(
                TableName=table_name,
                KeySchema=[
                    {"AttributeName": "session_id", "KeyType": "HASH"},
                    {"AttributeName": "ts", "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "session_id", "AttributeType": "S"},
                    {"AttributeName": "ts", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            self._table.wait_until_exists()

    def append(self, session_id: str, role: str, content: str) -> None:
        ts = f"{datetime.now(timezone.utc).isoformat()}#{uuid.uuid4().hex[:6]}"
        self._table.put_item(
            Item={
                "session_id": session_id,
                "ts": ts,
                "role": role,
                "content": content,
                "expires_at": int(time.time()) + SESSION_TTL_SECONDS,
            }
        )

    def history(self, session_id: str, limit: int = 10) -> list[dict]:
        from boto3.dynamodb.conditions import Key

        resp = self._table.query(
            KeyConditionExpression=Key("session_id").eq(session_id),
            ScanIndexForward=False,  # newest first...
            Limit=limit,
        )
        items = reversed(resp.get("Items", []))  # ...then back to chronological order
        return [{"role": i["role"], "content": i["content"]} for i in items]


def make_session_store(settings: Settings) -> SessionStore:
    if settings.sessions_backend == "dynamodb":
        return DynamoSessionStore(settings.dynamodb_table, settings.aws_region, settings.dynamodb_endpoint)
    return MemorySessionStore()
