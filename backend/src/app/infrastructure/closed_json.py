"""Strict JSON decoding shared by local structured-output adapters."""

import json


def closed_json(value: str | bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, item in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = item
        return result

    def invalid_constant(_: str) -> object:
        raise ValueError("Nonfinite JSON value")

    return json.loads(value, object_pairs_hook=pairs, parse_constant=invalid_constant)
