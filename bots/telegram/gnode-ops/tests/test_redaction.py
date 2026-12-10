from __future__ import annotations

import json
import logging

from app.core.redaction import REDACTED, JsonFormatter, redact, redact_obj, safe_exc

TG = "123456789:AAH" + "x" * 32


def test_telegram_token_redacted() -> None:
    assert TG not in redact(f"calling https://api.telegram.org/bot{TG}/sendMessage failed")


def test_url_credentials_redacted() -> None:
    out = redact("mysql://root:hunter2hunter2@db:3306/x")
    assert "hunter2" not in out and "root" in out


def test_kv_and_headers_redacted() -> None:
    for s in ["MYSQL_PWD=abc12345", "password: s3cr3tvalue", 'authorization="Bearer abcdefgh12345"', "NEXTCLOUD_DB_PASSWORD=zzz999"]:
        out = redact(s)
        assert REDACTED in out, s
        assert not any(x in out for x in ("abc12345", "s3cr3tvalue", "abcdefgh12345", "zzz999")), out


def test_mysql_dash_p_redacted() -> None:
    assert "topsecret" not in redact("mysqldump -h db -u root -ptopsecret mydb")


def test_private_key_block_redacted() -> None:
    pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\ndef\n-----END OPENSSH PRIVATE KEY-----"
    assert "abc" not in redact(f"key={pem}")


def test_redact_is_idempotent_and_keeps_plain_text() -> None:
    s = "container nextcloud restarted 3 times"
    assert redact(s) == s
    t = redact(f"token={TG}")
    assert redact(t) == t


def test_redact_obj_masks_sensitive_keys_and_nested() -> None:
    out = redact_obj({"user": "a", "password": "plain", "nested": [{"api_key": "k"}, f"x {TG}"]})
    dumped = json.dumps(out)
    assert "plain" not in dumped and TG not in dumped and '"user": "a"' in dumped


def test_json_formatter_redacts_message_fields_and_exceptions() -> None:
    logger = logging.getLogger("t")
    try:
        raise RuntimeError(f"boom {TG}")
    except RuntimeError:
        import sys
        rec = logger.makeRecord("t", logging.ERROR, __file__, 1, f"hello {TG}", (), sys.exc_info(),
                                extra={"fields": {"password": "pw1", "note": f"t={TG}"}})
    line = JsonFormatter().format(rec)
    assert TG not in line and "pw1" not in line
    assert json.loads(line)["level"] == "ERROR"


def test_safe_exc_single_line_and_bounded() -> None:
    msg = safe_exc(RuntimeError("a\nb " + "x" * 1000 + TG))
    assert "\n" not in msg and len(msg) <= 300 and TG not in msg
