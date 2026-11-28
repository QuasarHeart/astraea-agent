"""Shared structured-output parsing, schemas, and validation errors."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from jsonschema import ValidationError, validate  # type: ignore[import-untyped]


class StructuredOutputError(ValueError):
    """A model response is not valid JSON or does not match its schema."""

    def __init__(self, category: str, message: str, path: str = "") -> None:
        super().__init__(message)
        self.category = category
        self.path = path


SKILL_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "tool": {"type": "string"},
                    "when_to_use": {"type": "string"},
                    "technique": {"type": "string"},
                    "evidence": {"type": "string"},
                    "confidence": {
                        "type": "string",
                        "enum": ["explicit", "inferred", "unknown"],
                    },
                },
                "required": [
                    "title",
                    "tool",
                    "when_to_use",
                    "technique",
                    "evidence",
                    "confidence",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["skills"],
    "additionalProperties": False,
}

VERIFIER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["PASS", "FAIL", "NEEDS_REPAIR", "APPROVED", "REJECTED"],
        },
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["verified", "inferred", "unresolved", "violated"],
                    },
                    "path": {"type": "string"},
                    "requirement_id": {"type": "string"},
                    "detail": {"type": "string"},
                },
                "required": ["severity", "path", "detail"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "summary", "findings"],
    "additionalProperties": False,
}

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def extract_json_values(text: str) -> list[Any]:
    """Return JSON candidates in appearance order without regex validation."""
    if not isinstance(text, str) or not text.strip():
        return []
    stripped = text.strip()
    candidates = [stripped, *[match.strip() for match in _FENCED_JSON_RE.findall(stripped)]]
    decoder = json.JSONDecoder()
    values: list[Any] = []
    for candidate in candidates:
        try:
            values.append(json.loads(candidate))
            continue
        except json.JSONDecodeError:
            pass
        for match in re.finditer(r"[\[{]", candidate):
            try:
                value, _ = decoder.raw_decode(candidate[match.start() :])
            except json.JSONDecodeError:
                continue
            values.append(value)
    return values


def extract_json(text: str) -> Any:
    """Extract the first JSON value without using regex as a JSON validator."""
    values = extract_json_values(text)
    if not values:
        raise StructuredOutputError("INVALID_JSON", "Model response did not contain valid JSON")
    return values[0]


def strictify_tool_schema(schema: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a safe tool schema to the common strict JSON Schema subset.

    Optional object properties become required but nullable. Schemas using
    open-ended objects, type arrays, oneOf, or references are left to local
    validation instead of being silently weakened.
    """
    strict = copy.deepcopy(schema)

    def walk(node: Any) -> bool:
        if not isinstance(node, dict):
            return True
        if (
            "$ref" in node
            or "oneOf" in node
            or "allOf" in node
            or isinstance(node.get("type"), list)
        ):
            return False
        if "additionalProperties" in node and node["additionalProperties"] is not False:
            return False
        if node.get("type") == "object" or "properties" in node:
            properties = node.get("properties", {})
            if not isinstance(properties, dict):
                return False
            required = set(node.get("required", []))
            for name, child in list(properties.items()):
                if name not in required:
                    properties[name] = {"anyOf": [child, {"type": "null"}]}
                if not walk(properties[name]):
                    return False
            node["properties"] = properties
            node["required"] = list(properties)
            node["additionalProperties"] = False
        if "items" in node and not walk(node["items"]):
            return False
        for keyword in ("anyOf", "allOf"):
            for child in node.get(keyword, []):
                if not walk(child):
                    return False
        return True

    return strict if walk(strict) else None


def normalize_optional_nulls(
    value: Any, schema: dict[str, Any], path: str = ""
) -> tuple[Any, list[str]]:
    """Drop explicit nulls for optional fields before local schema validation.

    Strict tool calling makes every property required and allows optional values
    to be null. The canonical local schema keeps those properties optional but
    non-nullable, so a provider-valid ``field: null`` must be normalized back to
    an omitted field. Required nulls are preserved and rejected by validation.
    """
    if not isinstance(schema, dict):
        return value, []

    omitted: list[str] = []
    normalized = value
    if isinstance(value, dict):
        normalized = dict(value)
        properties = schema.get("properties")
        required_raw = schema.get("required", [])
        required = set(required_raw) if isinstance(required_raw, list) else set()
        if isinstance(properties, dict):
            for key, item in value.items():
                child_schema = properties.get(key)
                child_path = f"{path}.{key}" if path else key
                if item is None and key not in required:
                    normalized.pop(key, None)
                    omitted.append(child_path)
                    continue
                if isinstance(child_schema, dict):
                    normalized[key], child_omitted = normalize_optional_nulls(
                        item, child_schema, child_path
                    )
                    omitted.extend(child_omitted)
        additional = schema.get("additionalProperties")
        if isinstance(additional, dict):
            known = set(properties) if isinstance(properties, dict) else set()
            for key, item in value.items():
                if key in known:
                    continue
                child_path = f"{path}.{key}" if path else key
                normalized[key], child_omitted = normalize_optional_nulls(
                    item, additional, child_path
                )
                omitted.extend(child_omitted)
        for child in schema.get("allOf", []):
            if isinstance(child, dict):
                normalized, child_omitted = normalize_optional_nulls(normalized, child, path)
                omitted.extend(child_omitted)
        for keyword in ("anyOf", "oneOf"):
            for child in schema.get(keyword, []):
                if not isinstance(child, dict) or not _schema_matches_shape(normalized, child):
                    continue
                normalized, child_omitted = normalize_optional_nulls(normalized, child, path)
                omitted.extend(child_omitted)
                break
    elif isinstance(value, list):
        normalized = list(value)
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                normalized[index], child_omitted = normalize_optional_nulls(
                    item, items, f"{path}[{index}]"
                )
                omitted.extend(child_omitted)
    return normalized, omitted


def _schema_matches_shape(value: Any, schema: dict[str, Any]) -> bool:
    expected = schema.get("type")
    if isinstance(expected, list):
        expected_types = {
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "string": isinstance(value, str),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "null": value is None,
        }
        return any(expected_types.get(item, False) for item in expected)
    if expected == "object" or "properties" in schema:
        return isinstance(value, dict)
    if expected == "array" or "items" in schema:
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


def validate_structured(value: Any, schema: dict[str, Any]) -> None:
    """Validate a parsed value and expose a concise field path on failure."""
    try:
        validate(value, schema)
    except ValidationError as exc:
        path = ".".join(str(part) for part in exc.absolute_path)
        raise StructuredOutputError(
            "SCHEMA_VALIDATION",
            f"{exc.message} (path={path or '<root>'})",
            path,
        ) from exc


def schema_error_details(exc: ValidationError) -> dict[str, Any]:
    """Build model-visible metadata for a tool argument validation failure."""
    path = ".".join(str(part) for part in exc.absolute_path)
    expected = exc.validator_value
    received = exc.instance
    return {
        "error_category": "SCHEMA_VALIDATION",
        "schema_path": path or "<root>",
        "validator": str(exc.validator),
        "expected": expected,
        "received": received if len(str(received)) <= 500 else str(received)[:500],
        "retryable": True,
    }
