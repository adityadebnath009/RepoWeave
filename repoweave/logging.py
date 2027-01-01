import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any


def get_logger(service_name: str) -> logging.Logger:

    logger = logging.getLogger(service_name)

    logger.setLevel(logging.INFO)

    if not logger.handlers:

        handler = logging.StreamHandler(sys.stderr)

        handler.setFormatter(logging.Formatter("%(message)s"))

        logger.addHandler(handler)

    logger.propagate = False

    return logger


def log_event(
    logger: logging.Logger,
    event: str,
    level: int = logging.INFO,
    **fields: Any
) -> None:

    payload = {
        **fields,
        "timestamp": datetime.now(UTC).isoformat(),
        "level": logging.getLevelName(level),
        "service": logger.name,
        "event": event,
    }

    logger.log(
        level,
        json.dumps(payload, default=str)
    )
