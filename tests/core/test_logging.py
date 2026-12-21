import json
import logging
import re
import sys

import pytest
from starlette.types import Receive, Scope, Send

from asgi_support import call
from cloud.core.logging import (
    JsonFormatter,
    RequestLogMiddleware,
    configure_logging,
    current_request_id,
)

REQUEST_ID = re.compile(r"[0-9a-f]{32}")


def make_record(message: str, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        "cloud.test", logging.INFO, __file__, 1, message, (), None
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def as_json(record: logging.LogRecord) -> dict[str, object]:
    line = JsonFormatter().format(record)
    assert "\n" not in line
    parsed = json.loads(line)
    assert isinstance(parsed, dict)
    return parsed


# --- JsonFormatter ----------------------------------------------------------


def test_formats_one_json_object_per_line() -> None:
    entry = as_json(make_record("hello"))

    assert entry["message"] == "hello"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "cloud.test"
    assert isinstance(entry["time"], str)


def test_newlines_cannot_forge_extra_log_lines() -> None:
    # Log injection: user input with a newline must not start a fake entry.
    entry = as_json(make_record('x\n{"level": "INFO", "message": "forged"}'))

    assert entry["message"] == 'x\n{"level": "INFO", "message": "forged"}'


def test_only_known_extra_fields_are_written() -> None:
    # A careless `extra={"password": ...}` must not reach the log.
    entry = as_json(make_record("x", status=200, password="hunter2"))

    assert entry["status"] == 200
    assert "password" not in entry
    assert "hunter2" not in json.dumps(entry)


def test_includes_the_exception_traceback() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        record = make_record("failed")
        record.exc_info = sys.exc_info()

    entry = as_json(record)

    assert "ValueError: boom" in str(entry["exception"])


def test_includes_the_current_request_id() -> None:
    token = current_request_id.set("abc123")
    try:
        entry = as_json(make_record("x"))
    finally:
        current_request_id.reset(token)

    assert entry["request_id"] == "abc123"


def test_omits_request_id_outside_a_request() -> None:
    assert "request_id" not in as_json(make_record("x"))


# --- configure_logging ------------------------------------------------------


@pytest.mark.usefixtures("restore_logging")
def test_configure_logging_is_idempotent() -> None:
    configure_logging(debug=False)
    configure_logging(debug=False)

    ours = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h.formatter, JsonFormatter)
    ]
    assert len(ours) == 1


@pytest.mark.usefixtures("restore_logging")
def test_configure_logging_silences_uvicorns_access_log() -> None:
    # uvicorn's access log includes the query string, where OAuth codes live.
    configure_logging(debug=False)

    assert logging.getLogger("uvicorn.access").disabled
    assert logging.getLogger("uvicorn.error").handlers == []
    assert logging.getLogger("uvicorn.error").propagate


@pytest.mark.usefixtures("restore_logging")
def test_debug_lowers_the_level() -> None:
    configure_logging(debug=True)
    assert logging.getLogger().level == logging.DEBUG

    configure_logging(debug=False)
    assert logging.getLogger().level == logging.INFO


@pytest.mark.usefixtures("restore_logging")
@pytest.mark.parametrize("debug", [True, False])
def test_authlib_never_logs_its_debug_lines(
    caplog: pytest.LogCaptureFixture, debug: bool
) -> None:
    # Authlib logs whole tokens at DEBUG ("Issue token %r to %r").
    configure_logging(debug=debug)
    caplog.set_level(logging.DEBUG)
    grant_logger = logging.getLogger("authlib.oauth2.rfc6749.grants.authorization_code")

    grant_logger.debug("Issue token %r", {"access_token": "secret-token-value"})
    grant_logger.info("an info line")
    grant_logger.warning("a warning")

    assert "secret-token-value" not in caplog.text
    assert "an info line" not in caplog.text
    assert "a warning" in caplog.text


@pytest.mark.usefixtures("restore_logging")
@pytest.mark.parametrize("name", ["botocore.endpoint", "s3transfer", "urllib3"])
def test_the_storage_client_never_logs_its_debug_lines(
    caplog: pytest.LogCaptureFixture, name: str
) -> None:
    # botocore logs request headers at DEBUG, the signature included.
    configure_logging(debug=True)
    caplog.set_level(logging.DEBUG)

    logging.getLogger(name).debug("Authorization: AWS4-HMAC-SHA256 signature")

    assert "signature" not in caplog.text


# --- RequestLogMiddleware ---------------------------------------------------


async def ok_app(scope: Scope, receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def failing_app(scope: Scope, receive: Receive, send: Send) -> None:
    raise RuntimeError("boom")


def access_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "cloud.access"]


@pytest.mark.asyncio
async def test_each_response_gets_a_fresh_request_id() -> None:
    app = RequestLogMiddleware(ok_app)

    first = await call(app, "GET", "/x")
    second = await call(app, "GET", "/x")

    assert REQUEST_ID.fullmatch(first.headers["x-request-id"])
    assert first.headers["x-request-id"] != second.headers["x-request-id"]


@pytest.mark.asyncio
async def test_ignores_a_request_id_sent_by_the_client() -> None:
    # Untrusted input: a client could otherwise plant ids to confuse the logs.
    headers = [(b"x-request-id", b"forged\nvalue")]

    response = await call(RequestLogMiddleware(ok_app), "GET", "/x", headers=headers)

    assert REQUEST_ID.fullmatch(response.headers["x-request-id"])


@pytest.mark.asyncio
async def test_logs_the_request_without_its_query_string(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="cloud.access")

    response = await call(
        RequestLogMiddleware(ok_app), "GET", "/callback", query=b"code=s3cr3t-code"
    )

    [record] = access_records(caplog)
    entry = as_json(record)
    assert entry["method"] == "GET"
    assert entry["path"] == "/callback"
    assert entry["status"] == 204
    assert isinstance(entry["duration_ms"], float)
    assert entry["request_id"] == response.headers["x-request-id"]
    assert "s3cr3t-code" not in json.dumps(entry)


@pytest.mark.asyncio
async def test_truncates_very_long_paths(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="cloud.access")

    await call(RequestLogMiddleware(ok_app), "GET", "/" + "a" * 5000)

    [record] = access_records(caplog)
    assert len(str(as_json(record)["path"])) <= 200


@pytest.mark.asyncio
async def test_logs_a_crash_as_500_and_lets_it_propagate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="cloud.access")

    with pytest.raises(RuntimeError):
        await call(RequestLogMiddleware(failing_app), "GET", "/x")

    [record] = access_records(caplog)
    assert as_json(record)["status"] == 500


@pytest.mark.asyncio
async def test_passes_non_http_scopes_through() -> None:
    seen: list[str] = []

    async def lifespan_app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def receive() -> dict[str, str]:
        return {"type": "lifespan.startup"}

    async def send(message: object) -> None:
        pass

    await RequestLogMiddleware(lifespan_app)({"type": "lifespan"}, receive, send)

    assert seen == ["lifespan"]
