from collections.abc import Mapping
from hashlib import sha256
from json import dumps
from math import isfinite

type JSONValue = bool | int | float | str | list[JSONValue] | dict[str, JSONValue] | None

SCIENTIFIC_FIELDS = (
    "question", "contrast", "covariates", "method_version", "q_threshold",
    "effect_threshold", "gene_set_version",
)
SCOPE_FIELDS = ("task_id", "snapshot_sha", "arm", "seed", "plan_sha256")


class CanonicalJSONError(ValueError):
    pass


class DigestMismatchError(ValueError):
    def __init__(self, supplied: str, expected: str) -> None:
        self.supplied = supplied
        self.expected = expected
        super().__init__(f"digest-mismatch: supplied {supplied}, expected {expected}")


def _json_value(value: object) -> JSONValue:
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise CanonicalJSONError("non-finite-json")
        return value
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, Mapping):
        result: dict[str, JSONValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalJSONError("json-object-key-must-be-string")
            result[key] = _json_value(item)
        return result
    raise CanonicalJSONError(f"unsupported-json-type: {type(value).__name__}")


def canonical_json(value: object) -> bytes:
    try:
        return dumps(_json_value(value), sort_keys=True, ensure_ascii=False,
                     allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise CanonicalJSONError(str(error)) from error


def _selected_digest(payload: Mapping[str, object], fields: tuple[str, ...]) -> str:
    try:
        content = {field: payload[field] for field in fields}
    except KeyError as error:
        raise CanonicalJSONError(f"missing-digest-field: {error.args[0]}") from error
    return sha256(canonical_json(content)).hexdigest()


def scientific_digest(payload: Mapping[str, object]) -> str:
    return _selected_digest(payload, SCIENTIFIC_FIELDS)


def scope_digest(payload: Mapping[str, object]) -> str:
    return _selected_digest(payload, SCOPE_FIELDS)


def artifact_digest(payload: Mapping[str, object], digest_field: str) -> str:
    return sha256(canonical_json({key: value for key, value in payload.items()
                                 if key != digest_field})).hexdigest()


def validate_digest(supplied: str, expected: str) -> str:
    if supplied and supplied != expected:
        raise DigestMismatchError(supplied, expected)
    return expected
