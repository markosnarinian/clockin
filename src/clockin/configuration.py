import json
from copy import deepcopy
from typing import Any

import jsonschema
import platformdirs

from clockin import APP_NAME, AUTHOR
from clockin.exceptions import InvalidConfigurationError

CONFIGURATION = "config.json"
DEFAULT_CONFIGURATION: dict[str, Any] = {}
INITIAL_CONFIGURATION: dict[str, Any] = {}
CONFIGURATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
}

configuration_path = (
    platformdirs.user_config_path(
        appauthor=AUTHOR,
        appname=APP_NAME,
        ensure_exists=True,
    )
    / CONFIGURATION
)


def validate(configuration: Any) -> None:
    try:
        jsonschema.validate(instance=configuration, schema=CONFIGURATION_SCHEMA)
    except jsonschema.ValidationError as error:
        raise InvalidConfigurationError(error.message) from error


def write(configuration: dict[str, Any]) -> None:
    validate(configuration)
    configuration_path.write_text(
        json.dumps(configuration, indent=2),
        encoding="utf-8",
    )


def initialize() -> None:
    write(INITIAL_CONFIGURATION)


def load_user() -> dict[str, Any]:
    configuration = json.loads(configuration_path.read_text(encoding="utf-8"))
    validate(configuration)
    return configuration


def load() -> dict[str, Any]:
    if not configuration_path.exists() or not configuration_path.is_file():
        initialize()
    configuration = deepcopy(DEFAULT_CONFIGURATION)
    configuration.update(load_user())
    return configuration


def reset() -> None:
    initialize()
