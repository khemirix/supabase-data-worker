import json
import logging

from worker.config import mask_secret, redact_text, redact_url
from worker.logging_utils import JsonFormatter


def test_mask_secret_never_reveals_value():
    assert mask_secret("sb_secret_abcdef") == "***"
    assert mask_secret("") == "(unset)"


def test_redact_url_hides_api_key():
    url = "https://api.themoviedb.org/3/search/movie?api_key=SECRET123&query=Dune"
    redacted = redact_url(url)
    assert "SECRET123" not in redacted
    assert "api_key=***" in redacted
    assert "query=Dune" in redacted


def test_redact_text_hides_supabase_secret():
    text = "failed with sb_secret_abcdefghijklmnop and more"
    assert "sb_secret_" not in redact_text(text)


def test_redact_text_hides_jwt():
    text = "Bearer eyJhbGciOiJIUzI1NiJ9.eyJpc3MiOiJzdXBhYmFzZSJ9.signaturepart"
    assert "eyJhbGciOiJIUzI1NiJ9" not in redact_text(text)


def test_redact_text_hides_api_key_assignments():
    assert "SECRET" not in redact_text("api_key=SECRET")
    assert "SECRET" not in redact_text("apikey: SECRET")


def test_json_formatter_redacts_extra_fields():
    record = logging.LogRecord(
        name="worker",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello sb_secret_abcdef",
        args=(),
        exc_info=None,
    )
    record.event = "test"
    record.detail = "api_key=SECRET"
    output = JsonFormatter().format(record)
    parsed = json.loads(output)
    assert "sb_secret_" not in output
    assert "SECRET" not in output
    assert parsed["event"] == "test"
