"""Redact database credentials before Python logging formats records."""
from __future__ import annotations

import logging
import os
import re
import traceback
from urllib.parse import unquote, urlsplit


def redact_database_credentials(value: str) -> str:
    for key, secret in os.environ.items():
        if not secret or not (key.endswith("DATABASE_URL") or key == "PGPASSWORD"):
            continue
        value = value.replace(secret, "[REDACTED]")
        if key.endswith("DATABASE_URL"):
            try:
                password = urlsplit(secret).password
            except ValueError:
                password = None
            if password:
                for candidate in (password, unquote(password)):
                    value = value.replace(candidate, "[REDACTED]")
    value = re.sub(r"(?i)\bpostgres(?:ql)?(?:\+[\w]+)?://[^\s\"'<>]+", "[REDACTED DATABASE URL]", value)
    return re.sub(r"(?i)\bpassword\s*=\s*(?:'[^']*'|\"[^\"]*\"|[^\s,;]+)", "password=[REDACTED]", value)


def install_database_log_redaction() -> None:
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_database_redaction", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        record.msg = redact_database_credentials(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = redact_database_credentials("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact_database_credentials(record.stack_info)
        return record

    factory._database_redaction = True
    logging.setLogRecordFactory(factory)
