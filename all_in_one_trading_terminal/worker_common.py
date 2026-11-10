"""
worker_common.py — Shared helpers and constants for the trading worker and its mixins.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

log = logging.getLogger("worker")

UTC = timezone.utc
FINAL_SIGNAL_STATUSES = frozenset({"EXECUTED", "BROADCAST", "REJECTED", "EXPIRED"})
RUNTIME_KEY = "runtime_config_v1"
NOISY_LOGGERS = ("tornado", "watchdog", "asyncio", "httpx", "httpcore", "urllib3", "PIL", "matplotlib", "fsevents")


def utc_now() -> datetime:
    return datetime.now(UTC)
