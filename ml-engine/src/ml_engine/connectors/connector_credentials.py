import json
from typing import Any

from arthur_common.models.connectors import GOOGLE_CONNECTOR_CREDENTIALS_FIELD
from google.auth import load_credentials_from_dict
from google.auth.credentials import Credentials


def load_google_credentials(connector_fields: dict[str, Any]) -> Credentials | None:
    """Loads the credentials of a Google connector, or None to use the data plane's
    runtime environment."""
    creds_json = connector_fields.get(GOOGLE_CONNECTOR_CREDENTIALS_FIELD)
    if not creds_json:
        return None
    return load_credentials_from_dict(json.loads(creds_json))[0]  # type: ignore
