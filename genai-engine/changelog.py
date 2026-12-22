import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime

from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, ConfigDict

from server import get_app_with_routes

logger = logging.getLogger()


OASDIFF_LEVELS = ("error", "warning", "info")
BLOCK_HEADER_PATTERN = re.compile(r"^(?P<level>\w+)\t\[(?P<rule_id>[^\]]+)\]")
API_LOCATION_PATTERN = re.compile(
    r"^in API (?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|TRACE) (?P<url>/.*)$",
)


class OasdiffChange(BaseModel):
    """One change block from `oasdiff changelog` text output.

    A block is a `<level>\\t[<rule-id>] at <file>` header line, a location
    line (`\\tin API <METHOD> <path>` or `\\tin components/schemas`), a
    `\\t\\t<message>` line and, for some rules (mostly warnings), one or
    more `\\t\\t<advice>` lines. The advice lines are not written to the
    changelog.
    """

    model_config = ConfigDict(frozen=True)

    level: str
    rule_id: str
    location: str
    message: str
    advice: tuple[str, ...] = ()


def find_url(location: str) -> str | None:
    if result := API_LOCATION_PATTERN.match(location):
        return result.group("url")
    return None


def parse_oasdiff_changelog(raw_output: str) -> list[OasdiffChange]:
    """Parses `oasdiff changelog` text output block by block.

    The first non-empty line is a summary ("N changes: ..."), followed by
    blank-line-separated blocks of a header line, a location line, a message
    line and optional advice lines.
    """
    lines = raw_output.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return []

    logger.info(f"OpenAPI schema was updated. Summary: {lines[0].strip()}")
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines[1:]:
        if line.strip():
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)

    changes = []
    for block in blocks:
        header = BLOCK_HEADER_PATTERN.match(block[0])
        if not header or header.group("level") not in OASDIFF_LEVELS or len(block) < 3:
            raise ValueError(
                "Unexpected oasdiff changelog block, refusing to write a garbled changelog:\n"
                + "\n".join(block),
            )
        changes.append(
            OasdiffChange(
                level=header.group("level"),
                rule_id=header.group("rule_id"),
                location=block[1].strip(),
                message=block[2].strip(),
                advice=tuple(line.strip() for line in block[3:]),
            ),
        )
    return changes


def analyze_openapi_diff(change: OasdiffChange) -> str:
    if change.level == "error":
        changelog_message = "- **BREAKING CHANGE**"
    else:
        changelog_message = "- **CHANGE**"

    url = find_url(change.location)
    if url:
        changelog_message += f" for **URL**: {url}"
    elif change.rule_id == "api-schema-removed":
        changelog_message += " for Component/Schema:"
    changelog_message += f"  {change.message}\n"
    return changelog_message


def build_changelog_entries(raw_output: str) -> list[str]:
    """Returns the markdown lines for the changes in `oasdiff changelog` output.

    The URL in an entry carries no HTTP method, so changes that differ only by
    method render the same line: those are written once.
    """
    entries: list[str] = []
    for change in parse_oasdiff_changelog(raw_output):
        entry = analyze_openapi_diff(change)
        if entry not in entries:
            entries.append(entry)
    return entries


def get_output_of_openapi_diff(current_openapi_path: str, new_openapi_path: str) -> str:
    logger.info(f"Current openapi path: {current_openapi_path}")
    logger.info(f"New openapi path: {new_openapi_path}")
    output = subprocess.run(
        ["oasdiff", "changelog", current_openapi_path, new_openapi_path],
        capture_output=True,
    )
    logger.info(f"Return code of the command: {output.returncode}")
    stdout_text = output.stdout.decode("utf-8")
    if output.returncode != 0:
        stderr_text = output.stderr.decode("utf-8")
        raise ValueError(
            f"Something wrong happened during diff generation. Return code: {output.returncode}\nSTDOUT: {stdout_text}\nSTDERR: {stderr_text}",
        )
    if not stdout_text.strip():
        logger.info("No changes in OpenAPI schema.")
    return stdout_text


def generate_new_openapi(path: str, version: str) -> None:
    logger.info("Getting current version of OpenAPI schema.")
    app = get_app_with_routes()
    with open(path, "w+") as f:
        json.dump(
            get_openapi(
                title=app.title,
                version=version,
                openapi_version=app.openapi_version,
                description=app.description,
                routes=app.routes,
            ),
            f,
            indent=4,
        )


def main():
    path_directory = os.path.dirname(os.path.abspath(__name__))
    if path_directory.endswith("genai-engine"):
        path_directory = os.path.dirname(path_directory)
    old_openapi_path = os.path.join(path_directory, "genai-engine/staging.openapi.json")
    new_openapi_path = os.path.join(path_directory, "genai-engine/new.openapi.json")
    changelog_md_path = os.path.join(
        path_directory,
        "genai-engine/src/api_changelog.md",
    )
    with open(old_openapi_path) as f:
        existing_version = json.load(f)["info"]["version"]
    generate_new_openapi(new_openapi_path, existing_version)
    changelog_md: list[str] = ["\n", f"# {datetime.today().strftime('%m/%d/%Y')}\n"]
    starting_length_of_changelog: int = len(changelog_md)
    index_of_new_changelog: int = 3
    changelog_md.extend(
        build_changelog_entries(
            get_output_of_openapi_diff(old_openapi_path, new_openapi_path),
        ),
    )

    if len(changelog_md) != starting_length_of_changelog:
        with open(changelog_md_path, "r+") as f:
            changelog_md_content = f.readlines()
            new_content = (
                changelog_md_content[:index_of_new_changelog]
                + changelog_md
                + changelog_md_content[index_of_new_changelog:]
            )
            f.seek(0)
            f.writelines(new_content)
            f.truncate()
        subprocess.run(["cp", new_openapi_path, old_openapi_path])
        sys.exit(1)


if __name__ == "__main__":
    main()
