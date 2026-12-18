import base64
import glob
import hashlib
import os
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from utils import constants
from utils.utils import get_env_var

# The sources Google lists for reCAPTCHA on a page that has a policy
RECAPTCHA_SCRIPT_SOURCES = [
    "https://www.google.com/recaptcha/",
    "https://www.gstatic.com/recaptcha/",
]
RECAPTCHA_FRAME_SOURCES = [
    "https://www.google.com/recaptcha/",
    "https://recaptcha.google.com/recaptcha/",
]
RECAPTCHA_CONNECT_SOURCE = "https://www.google.com/recaptcha/"
GOOGLE_FONTS_STYLESHEETS = "https://fonts.googleapis.com"
GOOGLE_FONTS_FILES = "https://fonts.gstatic.com"

# The UI's code editors use @monaco-editor/loader, which downloads the Monaco editor
# from jsDelivr at a version that package pins. A source expression allows a path
# prefix but no wildcard in it, and allowing all of cdn.jsdelivr.net/npm/ would allow
# every package on npm, so the version has to be named. The built UI is the only place
# it is written down.
MONACO_CDN_PATTERN = re.compile(
    rb"https://cdn\.jsdelivr\.net/npm/monaco-editor@[0-9A-Za-z.\-]+/",
)

# What the bundled UI loads and from where. A resource type without a directive of its
# own falls back to default-src.
UI_DIRECTIVES: dict[str, list[str]] = {
    "default-src": ["'self'"],
    # No 'unsafe-inline' and no 'unsafe-eval'. The inline scripts of the UI's index.html
    # are allowed by hash, see ui_content_security_policy(). reCAPTCHA guards the
    # demo-mode signup form.
    "script-src": ["'self'", *RECAPTCHA_SCRIPT_SOURCES],
    # MUI (Emotion), notistack and the Monaco editor add <style> elements at runtime,
    # and Monaco has no way to put a nonce on its own.
    "style-src": ["'self'", "'unsafe-inline'", GOOGLE_FONTS_STYLESHEETS],
    # Monaco carries its icon font as a data: URL
    "font-src": ["'self'", "data:", GOOGLE_FONTS_FILES],
    # Prompts and traces hold images as data: URLs or as links to any host
    "img-src": ["'self'", "data:", "blob:", "https:"],
    # Product analytics, when the UI is built with an Amplitude key. reCAPTCHA's script
    # calls Google from the page. The task tour draws its certificate to an image with
    # the fonts embedded, which fetches the Google Fonts stylesheet and font files.
    "connect-src": [
        "'self'",
        "https://*.amplitude.com",
        RECAPTCHA_CONNECT_SOURCE,
        GOOGLE_FONTS_STYLESHEETS,
        GOOGLE_FONTS_FILES,
    ],
    "frame-src": RECAPTCHA_FRAME_SOURCES,
    # Amplitude compresses session replays in a worker it starts from a blob: URL
    "worker-src": ["'self'", "blob:"],
    "object-src": ["'none'"],
    "base-uri": ["'self'"],
    "form-action": ["'self'"],
    "frame-ancestors": ["'none'"],
    "report-uri": ["/api/v2/csp_report"],
}


class _PageScanner(HTMLParser):
    """Collects what an HTML page runs and loads: inline scripts, and the URLs of its
    external scripts, stylesheets and icons."""

    def __init__(self) -> None:
        super().__init__()
        self.inline_scripts: list[str] = []
        self.script_urls: list[str] = []
        self.stylesheet_urls: list[str] = []
        self.icon_urls: list[str] = []
        self._inline_script: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "script":
            if src := attributes.get("src"):
                self.script_urls.append(src)
            else:
                self._inline_script = []
        elif tag == "link" and (href := attributes.get("href")):
            rel = (attributes.get("rel") or "").lower().split()
            if "stylesheet" in rel:
                self.stylesheet_urls.append(href)
            elif "icon" in rel:
                self.icon_urls.append(href)

    def handle_data(self, data: str) -> None:
        if self._inline_script is not None:
            self._inline_script.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._inline_script is not None:
            self.inline_scripts.append("".join(self._inline_script))
            self._inline_script = None


def _scan_page(html: str) -> _PageScanner:
    scanner = _PageScanner()
    scanner.feed(html)
    scanner.close()
    return scanner


def _inline_script_hashes(page: _PageScanner) -> list[str]:
    hashes = []
    for script in page.inline_scripts:
        if not script.strip():
            continue
        # Browsers hash the script as parsed, and the HTML parser turns every newline into LF
        script = script.replace("\r\n", "\n").replace("\r", "\n")
        digest = hashlib.sha256(script.encode("utf-8")).digest()
        hashes.append(f"'sha256-{base64.b64encode(digest).decode('ascii')}'")
    return hashes


def _external_sources(urls: list[str]) -> list[str]:
    """Source expressions that allow exactly these URLs. Same-origin URLs need none."""
    sources = []
    for url in urls:
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            continue
        # A source expression cannot carry a query string, nor a path with ; or , in it
        path = parts.path if not {";", ","} & set(parts.path) else ""
        sources.append(f"{parts.scheme}://{parts.netloc}{path}")
    return sources


def _monaco_cdn_sources(ui_dir: str) -> list[str]:
    sources: set[str] = set()
    for script_path in glob.glob(os.path.join(ui_dir, "assets", "*.js")):
        with open(script_path, "rb") as script:
            for source in MONACO_CDN_PATTERN.findall(script.read()):
                sources.add(source.decode("ascii"))
    return sorted(sources)


def _parse_extra_sources(value: str) -> dict[str, list[str]]:
    extra: dict[str, list[str]] = {}
    for directive in value.split(";"):
        tokens = directive.split()
        if not tokens:
            continue
        name, sources = tokens[0].lower(), tokens[1:]
        valid_name = name.replace("-", "").isalpha() and name.isascii()
        # A comma would start a second policy in the header
        valid_sources = sources and all(
            source.isascii() and source.isprintable() and "," not in source
            for source in sources
        )
        if not valid_name or not valid_sources:
            raise ValueError(
                f"{constants.GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR} must be "
                "Content-Security-Policy directives separated by semicolons, each a "
                "directive name followed by one or more sources, for example "
                '"script-src https://cdn.example.com; connect-src https://api.example.com". '
                f"Could not read: {directive.strip()!r}",
            )
        extra.setdefault(name, []).extend(sources)
    return extra


def _serialize(directives: dict[str, list[str]]) -> str:
    return "; ".join(" ".join([name, *sources]) for name, sources in directives.items())


def ui_content_security_policy(ui_dir: str | None = None) -> str:
    """The policy for the bundled UI, which every response except the API docs pages
    carries.

    ui_dir is the directory the built UI is served from. The inline scripts of its
    index.html are part of the build, so they are allowed by hash instead of opening
    script-src to 'unsafe-inline'. The Monaco editor is allowed from the CDN path the
    build loads it from.

    GENAI_ENGINE_CSP_EXTRA_SOURCES adds sources for a deployment that loads something
    the bundled UI does not. A directive the policy already has gets the sources
    appended; any other directive is added as given.
    """
    directives = {name: list(sources) for name, sources in UI_DIRECTIVES.items()}
    if ui_dir and os.path.isfile(os.path.join(ui_dir, "index.html")):
        with open(os.path.join(ui_dir, "index.html"), encoding="utf-8") as index_html:
            page = _scan_page(index_html.read())
        directives["script-src"].extend(_inline_script_hashes(page))
        # Monaco's loader, its stylesheet, and the language workers, which a worker
        # started from a blob: URL imports under this same policy
        monaco_cdn_sources = _monaco_cdn_sources(ui_dir)
        directives["script-src"].extend(monaco_cdn_sources)
        directives["style-src"].extend(monaco_cdn_sources)

    extra_sources = get_env_var(
        constants.GENAI_ENGINE_CSP_EXTRA_SOURCES_ENV_VAR,
        none_on_missing=True,
    )
    for name, sources in _parse_extra_sources(extra_sources or "").items():
        current = [s for s in directives.get(name, []) if s != "'none'"]
        directives[name] = current + [s for s in sources if s not in current]

    # report-uri reads best last
    directives["report-uri"] = directives.pop("report-uri")
    return _serialize(directives)


def api_docs_content_security_policy(html: str) -> str:
    """The policy for one of FastAPI's docs pages (Swagger UI, ReDoc, the OAuth2
    redirect), derived from the page itself.

    FastAPI generates these pages. They load Swagger UI or ReDoc from a CDN and start
    it from an inline script, so the policy allows exactly the files the page names
    and that one script by hash.
    """
    page = _scan_page(html)
    return _serialize(
        {
            "default-src": ["'self'"],
            "script-src": [
                "'self'",
                *_external_sources(page.script_urls),
                *_inline_script_hashes(page),
            ],
            # Swagger UI and ReDoc both style themselves with inline styles
            "style-src": [
                "'self'",
                "'unsafe-inline'",
                *_external_sources(page.stylesheet_urls),
            ],
            # ReDoc shows its logo from its own CDN
            "img-src": [
                "'self'",
                "data:",
                "https://cdn.redoc.ly",
                *_external_sources(page.icon_urls),
            ],
            # ReDoc's stylesheet is from Google Fonts
            "font-src": ["'self'", GOOGLE_FONTS_FILES],
            # ReDoc builds its search index in a worker it starts from a blob: URL
            "worker-src": ["blob:"],
            "object-src": ["'none'"],
            "base-uri": ["'self'"],
            "form-action": ["'self'"],
            "frame-ancestors": ["'none'"],
        },
    )
