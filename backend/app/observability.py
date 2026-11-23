"""Structured logging and CloudWatch metrics.

* LOG_FORMAT=json gives one JSON object per log line (CloudWatch Logs Insights can query fields).
* METRICS_ENABLED=true prints CloudWatch Embedded Metric Format (EMF) records to
  stdout. On ECS with the awslogs driver, CloudWatch turns them into metrics
  automatically, with no SDK calls and no extra IAM permissions:
      RiskWise / AgentLatencyMs  [Agent]
      RiskWise / RunLatencyMs    [Intent]
      RiskWise / Runs            [Intent, Outcome]
      RiskWise / SevereItems     (per full report)
"""

from __future__ import annotations

import json
import logging
import sys
import time

from .config import Settings

NAMESPACE = "RiskWise"
run_log = logging.getLogger("riskwise.run")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if isinstance(getattr(record, "data", None), dict):
            payload.update(record.data)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(settings: Settings) -> None:
    handler = logging.StreamHandler(sys.stdout)
    if settings.log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


def _emf(dimensions: dict[str, str], metrics: dict[str, tuple[float, str]]) -> str:
    return json.dumps(
        {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": NAMESPACE,
                        "Dimensions": [list(dimensions)] if dimensions else [[]],
                        "Metrics": [{"Name": name, "Unit": unit} for name, (_, unit) in metrics.items()],
                    }
                ],
            },
            **dimensions,
            **{name: value for name, (value, _) in metrics.items()},
        }
    )


def record_run(settings: Settings, final: dict, *, channel: str, total_ms: float, ok: bool = True) -> None:
    """Log one agent-graph run and (optionally) emit its metrics."""
    trace = final.get("trace", [])
    intent = final.get("intent", "unknown")
    report = final.get("report") or {}
    run_log.info(
        "agent run",
        extra={
            "data": {
                "event": "agent_run",
                "channel": channel,
                "session_id": final.get("session_id"),
                "intent": intent,
                "ok": ok,
                "total_ms": round(total_ms, 1),
                "report_id": report.get("report_id"),
                "trace": trace,
            }
        },
    )
    if not settings.metrics_enabled:
        return
    lines = [_emf({"Agent": t["agent"]}, {"AgentLatencyMs": (t["ms"], "Milliseconds")}) for t in trace]
    lines.append(_emf({"Intent": intent}, {"RunLatencyMs": (round(total_ms, 1), "Milliseconds")}))
    lines.append(_emf({"Intent": intent, "Outcome": "ok" if ok else "error"}, {"Runs": (1, "Count")}))
    if report.get("kind") == "full":
        severe = report["counts"].get("Critical", 0) + report["counts"].get("High", 0)
        lines.append(_emf({}, {"SevereItems": (severe, "Count")}))
    for line in lines:
        print(line, flush=True)
