import hashlib
import json
import re
from copy import deepcopy
from typing import Any

from dms_runtime.downstream_commit_adapter import (
    DownstreamCommitAdapter,
    DownstreamCommitConflict,
)
from dms_runtime.downstream_context import validate_request_context
from ingestion_registry.references import S3ObjectReference


_REQUEST_FIELDS = {
    "ingestion_id",
    "deployment",
    "contract",
    "history_location",
    "history_commit_id",
    "history_commit",
    "execution_context",
}
_REQUEST_LIMIT = 128 * 1024
_EVENT_LIMIT = 256 * 1024


def _encode(value: Any, *, limit: int = _REQUEST_LIMIT) -> bytes:
    try:
        raw = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError("Publication requires valid JSON values") from error

    if len(raw) > limit:
        raise ValueError("Publication request exceeds its size limit")

    return raw


def _digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"{field} must be a lowercase SHA-256 digest")
    return value


class PublicationHandler:
    def __init__(self, *, table, resolve_target, check_scope):
        if not callable(resolve_target) or not callable(check_scope):
            raise ValueError("Publication requires a target resolver and scope checker")

        self._table = table
        self._resolve_target = resolve_target
        self._check_scope = check_scope

    def handle(self, event: Any) -> dict[str, Any]:
        if (
            not isinstance(event, dict)
            or type(event.get("request_version")) is not int
            or event["request_version"] != 1
        ):
            raise ValueError("Expected a Publication request with request_version 1")

        operation_id = _digest(event.get("operation_id"), "operation_id")
        fields = {"request_version", "action", "operation_id"}
        action = event.get("action")

        if action == "submit_publication":
            fields |= {"request", "request_fingerprint"}
        elif action != "lookup_publication":
            raise ValueError("Unsupported Publication action")

        if set(event) != fields:
            raise ValueError("Unexpected Publication request fields")

        _encode(event, limit=_EVENT_LIMIT)

        if action == "lookup_publication":
            return self._lookup(operation_id)

        fingerprint = _digest(event["request_fingerprint"], "request_fingerprint")
        request = self._validate_request(operation_id, fingerprint, event["request"])
        completion = self._adapter(request).submit(
            operation_id=operation_id,
            request_fingerprint=fingerprint,
            request=request,
        )
        return self._response(operation_id, fingerprint, request, completion)

    def _lookup(self, operation_id: str) -> dict[str, Any]:
        intent = self._table.get_item(
            Key={"operation_id": operation_id},
            ConsistentRead=True,
        ).get("Item")

        if intent is None:
            return {
                "response_version": 1,
                "operation_id": operation_id,
                "status": "NOT_FOUND",
            }

        if intent.get("component") != "publication":
            raise DownstreamCommitConflict("Operation belongs to another component")

        raw = intent.get("request_json")
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > _REQUEST_LIMIT:
            raise DownstreamCommitConflict("Invalid stored Publication request")

        try:
            fingerprint = _digest(
                intent.get("request_fingerprint"), "request_fingerprint"
            )
            request = self._validate_request(
                operation_id, fingerprint, json.loads(raw)
            )
            if _encode(request).decode("utf-8") != raw:
                raise ValueError("Stored Publication request is not canonical")
        except (TypeError, ValueError, RecursionError) as error:
            raise DownstreamCommitConflict(
                "Invalid stored Publication request"
            ) from error

        completion = self._adapter(request).lookup(operation_id=operation_id)
        return self._response(operation_id, fingerprint, request, completion)

    def _adapter(self, request):
        self._check_scope(deepcopy(request))
        return DownstreamCommitAdapter(
            table=self._table,
            target=self._resolve_target(deepcopy(request)),
            component="publication",
        )

    @staticmethod
    def _validate_request(operation_id, fingerprint, request):
        if not isinstance(request, dict) or set(request) != _REQUEST_FIELDS:
            raise ValueError("Publication requires pinned inputs and execution context")

        encoded = _encode(request)
        validate_request_context(request)

        try:
            history = S3ObjectReference(**request["history_commit"])
        except (TypeError, ValueError) as error:
            raise ValueError("Publication requires a versioned History commit") from error

        if history.sha256 != request["history_commit_id"]:
            raise ValueError("Publication History commit ID differs from its checksum")

        expected_id = hashlib.sha256(
            _encode({"ingestion_id": request["ingestion_id"], "stage": "PUBLICATION"})
        ).hexdigest()
        if operation_id != expected_id:
            raise ValueError("operation_id does not match PUBLICATION")

        if hashlib.sha256(encoded).hexdigest() != fingerprint:
            raise ValueError("request_fingerprint does not match the request")

        return json.loads(encoded)

    @staticmethod
    def _response(operation_id, fingerprint, request, completion):
        response = {
            "response_version": 1,
            "operation_id": operation_id,
            "ingestion_id": request["ingestion_id"],
            "request_fingerprint": fingerprint,
            "status": "ACCEPTED",
        }
        if completion is None:
            return response

        reference = dict(completion.result_reference)
        if (
            completion.operation_id != operation_id
            or completion.ingestion_id != request["ingestion_id"]
            or completion.request_fingerprint != fingerprint
            or reference.get("kind") != "publication-result"
            or reference.get("history_commit_id") != request["history_commit_id"]
            or reference.get("history_location") != request["history_location"]
            or any(
                not isinstance(reference.get(field), str)
                or not reference[field].strip()
                for field in ("glue_database", "glue_table")
            )
        ):
            raise DownstreamCommitConflict(
                "Publication completion differs from the pinned request"
            )

        return {**response, "status": "SUCCEEDED", "result_reference": reference}