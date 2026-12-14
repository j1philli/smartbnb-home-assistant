"""Validate SmartBNB bridge WebSocket messages against shared JSON schemas."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator

SCHEMAS_ROOT = Path(__file__).parent / "schemas"

CLOUD_TO_HA_SCHEMAS: dict[str, str] = {
    "sync_devices": "bridge/CloudToHaSyncDevices.json",
    "set_whitelist": "bridge/CloudToHaSetWhitelist.json",
    "call_service": "bridge/CloudToHaCallService.json",
    "set_stays": "bridge/CloudToHaSetStays.json",
}

HA_TO_CLOUD_SCHEMAS: dict[str, str] = {
    "devices": "bridge/HaToCloudDevices.json",
    "response": "bridge/HaToCloudResponse.json",
    "error": "bridge/HaToCloudError.json",
    "error_report": "bridge/HaToCloudErrorReport.json",
}


@cache
def validators() -> dict[str, Draft7Validator]:
    """Load the bundled draft-07 schemas once, entirely offline.

    All bridge references point to other files in the bundle. Expand those
    local documents before compiling so validation never fetches a URL or
    touches the filesystem while processing a WebSocket frame.
    """
    root = SCHEMAS_ROOT.resolve()
    docs = {
        path: json.loads(path.read_text(encoding="utf-8"))
        for path in root.rglob("*.json")
    }

    def expand(value: Any, path: Path, parents: tuple[Path, ...]) -> Any:
        if isinstance(value, list):
            return [expand(item, path, parents) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            target = (path.parent / value["$ref"]).resolve()
            if target not in docs or target in parents:
                raise ValueError(f"Invalid SmartBNB schema reference in {path.name}")
            return expand(docs[target], target, (*parents, target))
        return {key: expand(item, path, parents) for key, item in value.items()}

    return {
        path.relative_to(root).as_posix(): Draft7Validator(expand(doc, path, (path,)))
        for path, doc in docs.items()
    }


def validate_cloud_message(message: dict[str, Any]) -> None:
    """Validate a cloud -> HA bridge message."""
    msg_type = message.get("type")
    if not isinstance(msg_type, str):
        raise ValueError("Bridge message missing type")

    schema_path = CLOUD_TO_HA_SCHEMAS.get(msg_type)
    if not schema_path:
        raise ValueError(f"Unsupported cloud bridge message type: {msg_type}")

    validators()[schema_path].validate(message)


def validate_ha_message(message: dict[str, Any]) -> None:
    """Validate an HA -> cloud bridge message."""
    msg_type = message.get("type")
    if not isinstance(msg_type, str):
        raise ValueError("Bridge message missing type")

    schema_path = HA_TO_CLOUD_SCHEMAS.get(msg_type)
    if not schema_path:
        raise ValueError(f"Unsupported HA bridge message type: {msg_type}")

    validators()[schema_path].validate(message)
