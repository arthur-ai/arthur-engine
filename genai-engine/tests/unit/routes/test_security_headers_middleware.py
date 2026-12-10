from pathlib import Path
from typing import Callable

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.SPAStaticFiles import SPAStaticFiles
from monitoring.audit_log_middleware import AUDIT_LOGGER
from server import SecurityHeadersMiddleware, get_app, get_test_app
from tests.clients.base_test_client import app

EXPECTED_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "content-security-policy": "frame-ancestors 'none'",
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "permissions-policy": "geolocation=(), microphone=(), camera=()",
    "referrer-policy": "strict-origin-when-cross-origin",
}


def assert_security_headers(headers: httpx.Headers) -> None:
    for name, value in EXPECTED_HEADERS.items():
        assert headers.get(name) == value


@pytest.fixture(autouse=True)
def remove_added_audit_handlers():
    # get_app() and get_test_app() attach another audit file handler every time they
    # run, so without this every later request in the process is logged more than once.
    handlers = list(AUDIT_LOGGER.handlers)
    yield
    for handler in AUDIT_LOGGER.handlers[:]:
        if handler not in handlers:
            AUDIT_LOGGER.removeHandler(handler)
            handler.close()


@pytest.fixture(scope="module")
def test_client() -> TestClient:
    return TestClient(app)


@pytest.mark.unit_tests
def test_security_headers_on_200(test_client: TestClient):
    resp = test_client.get("/health")
    assert resp.status_code == 200
    assert_security_headers(resp.headers)


@pytest.mark.unit_tests
def test_security_headers_on_error_response(test_client: TestClient):
    resp = test_client.get("/api/v1/traces", params={"task_ids": "some-task"})
    assert resp.status_code in (401, 403)
    assert_security_headers(resp.headers)


@pytest.mark.unit_tests
def test_security_headers_on_cors_preflight(test_client: TestClient):
    # The CORS middleware answers preflights itself, without reaching a route.
    origin = "http://localhost:3000"
    resp = test_client.options(
        "/health",
        headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == origin
    assert_security_headers(resp.headers)


@pytest.mark.unit_tests
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_security_headers_on_spa_static_files(tmp_path: Path, method: str):
    # The UI is a static mount rather than a route, and "/" is what header scanners request.
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>")
    spa_app = FastAPI()
    spa_app.add_middleware(SecurityHeadersMiddleware)
    spa_app.mount("/", SPAStaticFiles(directory=tmp_path, html=True), name="static")

    resp = TestClient(spa_app).request(method, "/")
    assert resp.status_code == 200
    assert_security_headers(resp.headers)


@pytest.mark.unit_tests
@pytest.mark.parametrize("app_factory", [get_app, get_test_app])
def test_security_headers_on_each_app_factory(app_factory: Callable[[], FastAPI]):
    # get_app() is what production serves. The tests above only reach get_test_app().
    factory_app = app_factory()

    @factory_app.get("/unhandled-exception")
    async def unhandled_exception() -> None:
        raise RuntimeError("not an HTTPException")

    client = TestClient(factory_app, raise_server_exceptions=False)

    resp = client.get("/health")
    assert resp.status_code == 200
    assert_security_headers(resp.headers)

    # Starlette answers this one outside the middleware stack.
    resp = client.get("/unhandled-exception")
    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    assert_security_headers(resp.headers)
