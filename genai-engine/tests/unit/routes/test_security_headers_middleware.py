from pathlib import Path
from typing import Callable

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.SPAStaticFiles import SPAStaticFiles
from monitoring.audit_log_middleware import AUDIT_LOGGER
from server import UI_STATIC_DIR, SecurityHeadersMiddleware, get_app, get_test_app
from tests.clients.base_test_client import app
from utils.constants import GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR
from utils.content_security_policy import (
    api_docs_content_security_policy,
    ui_content_security_policy,
)

EXPECTED_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "strict-transport-security": "max-age=31536000; includeSubDomains",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "permissions-policy": "geolocation=(), microphone=(), camera=()",
    "referrer-policy": "strict-origin-when-cross-origin",
}

# What the 500 handler sends: its plain-text body runs and loads nothing
ERROR_PAGE_POLICY = "default-src 'none'; frame-ancestors 'none'"

INLINE_SCRIPT_HASH = "'sha256-qznLcsROx4GACP2dm0UCKCzCG+HiZ1guq6ZZDob/Tng='"
INDEX_HTML = "<!doctype html><title>ui</title><script>alert('Hello, world.');</script>"


# tests.clients.base_test_client builds its app when it is imported, with whatever
# GENAI_ENGINE_CSP_EXTRA_SOURCES the test run started with. The policy that app sends
# is read here, on import as well, so that both come from the same value.
SHARED_APP_POLICY = ui_content_security_policy()


def assert_security_headers(
    headers: httpx.Headers,
    content_security_policy: str,
) -> None:
    for name, value in EXPECTED_HEADERS.items():
        assert headers.get(name) == value
    assert headers.get("content-security-policy") == content_security_policy
    # It would block frames from sites that do not send it as well
    assert "cross-origin-embedder-policy" not in headers


def script_sources(headers: httpx.Headers) -> list[str]:
    for directive in headers["content-security-policy"].split("; "):
        if directive.startswith("script-src "):
            return directive.split(" ")[1:]
    return []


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


@pytest.fixture(autouse=True)
def no_extra_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR, raising=False)


@pytest.fixture(scope="module")
def test_client() -> TestClient:
    return TestClient(app)


def spa_client(ui_dir: Path) -> TestClient:
    (ui_dir / "index.html").write_text(INDEX_HTML)
    spa_app = FastAPI()
    spa_app.add_middleware(
        SecurityHeadersMiddleware,
        ui_policy=ui_content_security_policy(str(ui_dir)),
    )
    spa_app.mount("/", SPAStaticFiles(directory=ui_dir, html=True), name="static")
    return TestClient(spa_app)


@pytest.mark.unit_tests
def test_security_headers_on_200(test_client: TestClient):
    resp = test_client.get("/health")
    assert resp.status_code == 200
    assert_security_headers(resp.headers, SHARED_APP_POLICY)


@pytest.mark.unit_tests
def test_security_headers_on_error_response(test_client: TestClient):
    resp = test_client.get("/api/v1/traces", params={"task_ids": "some-task"})
    assert resp.status_code in (401, 403)
    assert_security_headers(resp.headers, SHARED_APP_POLICY)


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
    assert_security_headers(resp.headers, SHARED_APP_POLICY)


@pytest.mark.unit_tests
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("path", ["/", "/tasks/some-task/traces"])
def test_security_headers_on_spa_static_files(tmp_path: Path, method: str, path: str):
    # The UI is a static mount rather than a route, and "/" is what header scanners request.
    # Any other path the UI routes on the client side gets the same index.html.
    resp = spa_client(tmp_path).request(method, path)
    assert resp.status_code == 200
    assert_security_headers(resp.headers, ui_content_security_policy(str(tmp_path)))
    # The page's inline script is allowed by its hash, and by nothing wider
    assert INLINE_SCRIPT_HASH in script_sources(resp.headers)
    assert "'unsafe-inline'" not in script_sources(resp.headers)


@pytest.mark.unit_tests
def test_content_security_policy_on_not_modified(tmp_path: Path):
    # A browser replaces the headers of its cached page with those of a 304, so a 304
    # with another policy would change what the cached page may do.
    client = spa_client(tmp_path)
    etag = client.get("/").headers["etag"]

    resp = client.get("/", headers={"If-None-Match": etag})
    assert resp.status_code == 304
    assert_security_headers(resp.headers, ui_content_security_policy(str(tmp_path)))


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "base_url,forwarded_proto,upgrades",
    [
        ("http://testserver", None, False),
        ("http://testserver", "http", False),
        # TLS ended at a load balancer
        ("http://testserver", "https", True),
        ("http://testserver", "HTTPS, http", True),
        ("https://testserver", None, True),
    ],
)
def test_upgrade_insecure_requests_only_over_https(
    base_url: str,
    forwarded_proto: str | None,
    upgrades: bool,
):
    headers = {"X-Forwarded-Proto": forwarded_proto} if forwarded_proto else {}
    client = TestClient(app, base_url=base_url)

    for path in ("/health", "/docs"):
        policy = client.get(path, headers=headers).headers["content-security-policy"]
        assert policy.endswith("; upgrade-insecure-requests") == upgrades


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "path,marker",
    [
        ("/docs", "swagger-ui"),
        ("/redoc", "redoc"),
        ("/docs/oauth2-redirect", "oauth2"),
    ],
)
def test_api_docs_pages_get_the_policy_of_their_own_html(
    test_client: TestClient,
    path: str,
    marker: str,
):
    resp = test_client.get(path)
    assert resp.status_code == 200
    # Reading the page to build its policy must not change the page
    assert marker in resp.text
    assert resp.text.rstrip().endswith("</html>")
    assert resp.headers["content-type"].startswith("text/html")
    assert_security_headers(resp.headers, api_docs_content_security_policy(resp.text))
    assert "'unsafe-inline'" not in script_sources(resp.headers)


@pytest.mark.unit_tests
def test_extra_sources_from_the_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(
        GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR,
        "connect-src https://collector.example.com",
    )
    resp = TestClient(get_app()).get("/health")
    assert resp.status_code == 200
    assert "https://collector.example.com; " in resp.headers["content-security-policy"]
    # get_app() hashes the scripts of the UI installed in the image, when there is one
    assert_security_headers(resp.headers, ui_content_security_policy(UI_STATIC_DIR))


@pytest.mark.unit_tests
def test_extra_sources_that_cannot_be_read_stop_the_engine_from_starting(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv(GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR, "connect-src")
    with pytest.raises(ValueError, match=GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR):
        get_app()


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "app_factory,ui_dir",
    [(get_app, UI_STATIC_DIR), (get_test_app, None)],
    ids=["get_app", "get_test_app"],
)
def test_security_headers_on_each_app_factory(
    app_factory: Callable[[], FastAPI],
    ui_dir: str | None,
):
    # get_app() is what production serves. The tests above only reach get_test_app().
    factory_app = app_factory()

    @factory_app.get("/unhandled-exception")
    async def unhandled_exception() -> None:
        raise RuntimeError("not an HTTPException")

    # Ahead of the UI, which get_app() mounts at / when it is installed
    factory_app.router.routes.insert(0, factory_app.router.routes.pop())

    client = TestClient(factory_app, raise_server_exceptions=False)

    resp = client.get("/health")
    assert resp.status_code == 200
    # Built in this test, after no_extra_sources cleared the variable
    assert_security_headers(resp.headers, ui_content_security_policy(ui_dir))

    # Starlette answers this one outside the middleware stack.
    resp = client.get("/unhandled-exception")
    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    assert_security_headers(resp.headers, ERROR_PAGE_POLICY)
