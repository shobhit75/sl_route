"""Tiny JSON-Schema subset validator (type, properties, required, additionalProperties, enum,
min/max, minLength/maxLength, pattern, items). Enough for strict tool contracts without extra deps."""
from __future__ import annotations

import re

_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


def validate(schema: dict, data, path: str = "$") -> list[str]:
    errors: list[str] = []
    t = schema.get("type")
    if t and not _TYPES[t](data):
        return [f"{path}: expected {t}"]
    if "enum" in schema and data not in schema["enum"]:
        errors.append(f"{path}: not in enum")
    if isinstance(data, (int, float)) and not isinstance(data, bool):
        if "minimum" in schema and data < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and data > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    if isinstance(data, str):
        if "minLength" in schema and len(data) < schema["minLength"]:
            errors.append(f"{path}: too short")
        if "maxLength" in schema and len(data) > schema["maxLength"]:
            errors.append(f"{path}: too long")
        if "pattern" in schema and not re.search(schema["pattern"], data):
            errors.append(f"{path}: pattern mismatch")
    if isinstance(data, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in data:
                errors.append(f"{path}.{req}: required")
        if schema.get("additionalProperties") is False:
            for k in data:
                if k not in props:
                    errors.append(f"{path}.{k}: unexpected property")
        for k, sub in props.items():
            if k in data:
                errors += validate(sub, data[k], f"{path}.{k}")
    if isinstance(data, list) and "items" in schema:
        for i, item in enumerate(data):
            errors += validate(schema["items"], item, f"{path}[{i}]")
    return errors
