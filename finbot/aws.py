"""AWS clients, each with a deadline.

boto3's defaults wait 60 seconds to connect and 60 to read, and retry on top of that. A turn has
90 seconds in all (Settings.turn_deadline_s) and a queue message is hidden for 150, so one slow
dependency on the defaults can use up a turn, or hold a message until it is delivered to a
second worker. Every client finbot makes is made here, with a connect and a read timeout and a
bounded number of attempts chosen for what the call is:

    service               connect  read  attempts
    dynamodb, kms, sts       2 s    5 s     3       small calls on the path of every turn
    s3                       2 s   10 s     3
    sqs                      2 s   25 s     3       a long poll waits 20 s by design
    bedrock-runtime          3 s   60 s     1       the model: retry and failover are the
                                                    orchestrator's, inside the turn deadline
    anything else            3 s   10 s     2

A caller may pass its own numbers (an embedding call is shorter than a model call).
"""
from __future__ import annotations

from typing import Any

DEADLINES: dict[str, tuple[float, float, int]] = {
    "dynamodb": (2, 5, 3), "kms": (2, 5, 3), "sts": (2, 5, 3), "s3": (2, 10, 3), "sqs": (2, 25, 3),
    "bedrock-runtime": (3, 60, 1),
}
DEFAULT = (3, 10, 2)


def client(service: str, region: str | None = None, *, connect_s: float | None = None,
           read_s: float | None = None, attempts: int | None = None, mode: str = "standard", **kw: Any) -> Any:
    """`boto3.client(service)` that cannot wait without limit. `attempts` counts the first try."""
    import boto3  # lazy: an optional dependency
    from botocore.config import Config
    connect, read, tries = DEADLINES.get(service, DEFAULT)
    config = Config(connect_timeout=connect if connect_s is None else connect_s,
                    read_timeout=read if read_s is None else read_s,
                    retries={"mode": mode, "total_max_attempts": tries if attempts is None else attempts})
    return boto3.client(service, region_name=region or None, config=config, **kw)
