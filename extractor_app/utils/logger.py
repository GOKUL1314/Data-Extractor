"""Application-wide logging configuration with automatic secret redaction."""

from __future__ import annotations

import logging
import sys

from app import config


class _SecretRedactingFilter(logging.Filter):
    """Prevents database passwords from ever appearing in log output."""

    def filter(self, record: logging.LogRecord) -> bool:
        secret = config.DB_PASSWORD
        if secret and isinstance(record.msg, str) and secret in record.msg:
            record.msg = record.msg.replace(secret, "***")
        if secret and record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    a.replace(secret, "***") if isinstance(a, str) and secret in a else a
                    for a in record.args
                )
        return True


def setup_logger(name: str = "unified_event_app") -> logging.Logger:
    """Creates and configures the shared application logger."""
    log = logging.getLogger(name)
    if log.handlers:
        return log

    log.setLevel(logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    log.addHandler(console_handler)
    log.addFilter(_SecretRedactingFilter())
    return log


logger = setup_logger()
