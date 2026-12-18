from opentelemetry.semconv._incubating.attributes.cloud_attributes import (
    CLOUD_RESOURCE_ID,
)

# Google's cross-cloud collector spells the resource id with a dot
RESOURCE_ID_LABELS = (CLOUD_RESOURCE_ID, "cloud.resource.id")
RESOURCE_ID_PREFIX = "//aiplatform.googleapis.com/"


def agent_engine_key(project_id: str, region: str, engine_id: str) -> str:
    """The key an Agent Runtime agent is known by in its traces and in Vertex AI discovery."""
    return f"{project_id}/{region}/{engine_id}"


def parse_agent_engine_key(value: str) -> tuple[str, str, str] | None:
    """(project id, region, engine id) from an agent engine key, or None for any other value."""
    parts = value.split("/")
    if len(parts) != 3 or not all(parts) or not parts[2].isdigit():
        return None
    return parts[0], parts[1], parts[2]


def resource_id_of(project_id: str, region: str, engine_id: str) -> str:
    """The cloud.resource_id Agent Runtime puts on the agent's spans."""
    return (
        f"{RESOURCE_ID_PREFIX}projects/{project_id}/locations/{region}"
        f"/reasoningEngines/{engine_id}"
    )


def agent_engine_key_of(resource_id: str) -> str | None:
    """The agent engine key from a span's cloud.resource_id, or None if it names no engine."""
    if not resource_id.startswith(RESOURCE_ID_PREFIX):
        return None
    parts = resource_id.removeprefix(RESOURCE_ID_PREFIX).split("/")
    if (
        len(parts) != 6
        or parts[0] != "projects"
        or parts[2] != "locations"
        or parts[4] != "reasoningEngines"
        or not all(parts)
    ):
        return None
    return agent_engine_key(parts[1], parts[3], parts[5])
