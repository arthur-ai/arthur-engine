from pathlib import Path

import pytest
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)

from utils.constants import GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR
from utils.content_security_policy import (
    api_docs_content_security_policy,
    ui_content_security_policy,
)

# The example script and its hash from the Content Security Policy specification
SPEC_SCRIPT = "alert('Hello, world.');"
SPEC_SCRIPT_HASH = "'sha256-qznLcsROx4GACP2dm0UCKCzCG+HiZ1guq6ZZDob/Tng='"

MONACO_CDN = "https://cdn.jsdelivr.net/npm/monaco-editor@0.55.1/"


def parse(policy: str) -> dict[str, list[str]]:
    directives = {}
    for directive in policy.split("; "):
        name, *sources = directive.split(" ")
        assert name not in directives, f"{name} is in the policy twice"
        directives[name] = sources
    return directives


def write_ui_build(ui_dir: Path, index_html: str, bundle: str = "") -> str:
    (ui_dir / "index.html").write_text(index_html, newline="")
    (ui_dir / "assets").mkdir()
    (ui_dir / "assets" / "index-BX3k9.js").write_text(bundle)
    return str(ui_dir)


@pytest.fixture(autouse=True)
def no_extra_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR, raising=False)


@pytest.mark.unit_tests
def test_ui_policy_is_strict_about_scripts_and_framing():
    policy = ui_content_security_policy()
    directives = parse(policy)

    assert directives["default-src"] == ["'self'"]
    assert "'self'" in directives["script-src"]
    assert "'unsafe-inline'" not in directives["script-src"]
    assert "'unsafe-eval'" not in directives["script-src"]
    assert directives["object-src"] == ["'none'"]
    assert directives["base-uri"] == ["'self'"]
    assert directives["form-action"] == ["'self'"]
    assert directives["frame-ancestors"] == ["'none'"]
    assert policy.endswith("; report-uri /api/v2/csp_report")
    # reCAPTCHA needs all three: its script, its frame, and its calls from the page
    assert "https://www.google.com/recaptcha/" in directives["script-src"]
    assert "https://www.google.com/recaptcha/" in directives["frame-src"]
    assert "https://www.google.com/recaptcha/" in directives["connect-src"]
    # A source without a path would allow every file its host serves
    for source in directives["script-src"]:
        if source.startswith("https://"):
            assert source.removeprefix("https://").count("/") >= 2, source


@pytest.mark.unit_tests
def test_ui_policy_without_a_built_ui(tmp_path: Path):
    # A local run and the unit tests have no built UI to read
    assert ui_content_security_policy(str(tmp_path)) == ui_content_security_policy()
    assert ui_content_security_policy(str(tmp_path / "missing")) == (
        ui_content_security_policy()
    )


@pytest.mark.unit_tests
def test_ui_policy_allows_the_inline_scripts_of_index_html_by_hash(tmp_path: Path):
    ui_dir = write_ui_build(
        tmp_path,
        "<!doctype html><html><head>"
        f"<script>{SPEC_SCRIPT}</script>"
        '<script id="placeholder"></script>'
        '<script type="module" src="/assets/index-BX3k9.js"></script>'
        "</head><body></body></html>",
    )

    script_sources = parse(ui_content_security_policy(ui_dir))["script-src"]

    assert SPEC_SCRIPT_HASH in script_sources
    # Neither the empty script nor the one with a src has anything to hash
    assert len([s for s in script_sources if s.startswith("'sha256-")]) == 1
    assert "'unsafe-inline'" not in script_sources


@pytest.mark.unit_tests
def test_inline_script_hash_is_of_the_script_as_the_browser_parses_it(tmp_path: Path):
    # A browser turns CRLF into LF before it hashes the script
    script = "const a = 1;\nconst b = 2;\n"
    unix = tmp_path / "unix"
    windows = tmp_path / "windows"
    unix.mkdir()
    windows.mkdir()
    write_ui_build(unix, f"<script>{script}</script>")
    write_ui_build(windows, f"<script>{script}</script>".replace("\n", "\r\n"))

    assert ui_content_security_policy(str(windows)) == (
        ui_content_security_policy(str(unix))
    )


@pytest.mark.unit_tests
def test_ui_policy_allows_the_monaco_cdn_path_the_build_loads(tmp_path: Path):
    ui_dir = write_ui_build(
        tmp_path,
        "<!doctype html><title>ui</title>",
        bundle=f"const paths={{vs:`{MONACO_CDN}min/vs`}};const again='{MONACO_CDN}min/vs'",
    )

    directives = parse(ui_content_security_policy(ui_dir))

    assert directives["script-src"].count(MONACO_CDN) == 1
    assert directives["style-src"].count(MONACO_CDN) == 1
    # Only that version of that package, not everything jsDelivr serves
    assert "cdn.jsdelivr.net" not in ui_content_security_policy(ui_dir).replace(
        MONACO_CDN,
        "",
    )


@pytest.mark.unit_tests
def test_ui_policy_names_no_cdn_when_the_build_loads_none(tmp_path: Path):
    ui_dir = write_ui_build(tmp_path, "<!doctype html><title>ui</title>", "let a=1")

    assert "jsdelivr" not in ui_content_security_policy(ui_dir)


@pytest.mark.unit_tests
def test_extra_sources_are_added_to_the_policy(monkeypatch: pytest.MonkeyPatch):
    default = parse(ui_content_security_policy())
    monkeypatch.setenv(
        GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR,
        "script-src https://cdn.example.com/app/ 'self';"
        " CONNECT-SRC https://api.example.com wss://api.example.com ;"
        " object-src https://plugins.example.com;"
        " media-src https://media.example.com;",
    )

    policy = ui_content_security_policy()
    directives = parse(policy)

    # Added after what the policy already has, without repeating a source
    assert directives["script-src"] == [
        *default["script-src"],
        "https://cdn.example.com/app/",
    ]
    assert directives["connect-src"] == [
        *default["connect-src"],
        "https://api.example.com",
        "wss://api.example.com",
    ]
    # 'none' cannot stand next to another source
    assert directives["object-src"] == ["https://plugins.example.com"]
    # A directive the policy does not have is added as given
    assert directives["media-src"] == ["https://media.example.com"]
    assert policy.endswith("; report-uri /api/v2/csp_report")
    assert {**directives, **default} == {
        **default,
        "media-src": directives["media-src"],
    }


@pytest.mark.unit_tests
@pytest.mark.parametrize("value", ["", "   ", ";", " ; ; "])
def test_empty_extra_sources_change_nothing(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
):
    default = ui_content_security_policy()
    monkeypatch.setenv(GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR, value)

    assert ui_content_security_policy() == default


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "value",
    [
        # A directive with no source
        "script-src",
        "script-src https://cdn.example.com; connect-src",
        # A comma would start a second policy in the header
        "script-src https://a.example.com, https://b.example.com",
        # Not a directive name
        "https://cdn.example.com",
        "script_src https://cdn.example.com",
        # Header values are ASCII
        "script-src https://exämple.com",
        "script-src https://cdn.example.com\x7f",
    ],
)
def test_extra_sources_that_cannot_be_read_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
):
    monkeypatch.setenv(GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR, value)

    with pytest.raises(ValueError, match=GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR):
        ui_content_security_policy()


@pytest.mark.unit_tests
def test_api_docs_policy_for_swagger_ui():
    html = get_swagger_ui_html(openapi_url="/openapi.json", title="docs").body.decode()

    directives = parse(api_docs_content_security_policy(html))

    script_sources = directives["script-src"]
    assert script_sources[0] == "'self'"
    # The one script file the page names, and its one inline script
    assert [s for s in script_sources if s.startswith("https://")] == [
        "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js",
    ]
    assert len([s for s in script_sources if s.startswith("'sha256-")]) == 1
    assert "'unsafe-inline'" not in script_sources
    assert "'unsafe-eval'" not in script_sources
    assert (
        "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"
        in directives["style-src"]
    )
    assert directives["object-src"] == ["'none'"]
    assert directives["base-uri"] == ["'self'"]
    assert directives["frame-ancestors"] == ["'none'"]


@pytest.mark.unit_tests
def test_api_docs_policy_for_redoc():
    html = get_redoc_html(openapi_url="/openapi.json", title="docs").body.decode()

    directives = parse(api_docs_content_security_policy(html))

    assert directives["script-src"] == [
        "'self'",
        "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js",
    ]
    # The stylesheet URL without its query string, which a source cannot carry
    assert "https://fonts.googleapis.com/css" in directives["style-src"]
    assert directives["worker-src"] == ["blob:"]
    assert directives["frame-ancestors"] == ["'none'"]


@pytest.mark.unit_tests
def test_api_docs_policy_for_the_oauth2_redirect_page():
    html = get_swagger_ui_oauth2_redirect_html().body.decode()

    script_sources = parse(api_docs_content_security_policy(html))["script-src"]

    assert len(script_sources) == 2
    assert script_sources[0] == "'self'"
    assert script_sources[1].startswith("'sha256-")
