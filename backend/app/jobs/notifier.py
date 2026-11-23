"""Alert delivery: Amazon SNS (email/SMS/Slack via subscriptions) or just a log line."""

from __future__ import annotations

import logging
from typing import Protocol

from ..config import Settings

log = logging.getLogger(__name__)


class Notifier(Protocol):
    def notify(self, subject: str, message: str) -> None: ...


class LogNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def notify(self, subject: str, message: str) -> None:
        self.sent.append((subject, message))
        log.warning("ALERT: %s\n%s", subject, message)


class SnsNotifier:
    def __init__(self, topic_arn: str, region: str) -> None:
        import boto3

        self._sns = boto3.client("sns", region_name=region)
        self._topic_arn = topic_arn

    def notify(self, subject: str, message: str) -> None:
        self._sns.publish(TopicArn=self._topic_arn, Subject=subject[:100], Message=message)


def make_notifier(settings: Settings) -> Notifier:
    if settings.sns_topic_arn:
        return SnsNotifier(settings.sns_topic_arn, settings.aws_region)
    return LogNotifier()
