"""Structured (JSON) logging with secret redaction."""
import json
import logging
import re
import sys
import time

_TOKENS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bdckr_pat_[A-Za-z0-9_-]{10,}\b"),
]
_KV = re.compile(r"(?i)(bearer|token|password|passwd|secret|authorization)([\"'=:\s]+)[^\s\"',}]+")


def redact(text):
    for p in _TOKENS:
        text = p.sub("[REDACTED]", text)
    return _KV.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)


class JsonFormatter(logging.Formatter):
    def format(self, record):
        data = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + "Z",
            "level": record.levelname,
            "logger": record.name,
            "event": redact(record.getMessage()),
        }
        for k, v in (getattr(record, "fields", None) or {}).items():
            data[k] = redact(v) if isinstance(v, str) else v
        if record.exc_info:
            data["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(data, ensure_ascii=False, default=str)


def setup(level="INFO"):
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(level)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("aiogram").setLevel(logging.INFO)


def ev(log, event, level=logging.INFO, **fields):
    log.log(level, event, extra={"fields": fields})
