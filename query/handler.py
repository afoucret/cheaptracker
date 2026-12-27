from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs

from query.search import EmbeddingError, search


def _response(status: int, payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(payload, allow_nan=False, separators=(",", ":")),
    }


def _parameters(event: Mapping[str, Any]) -> Mapping[str, Any]:
    parameters = event.get("queryStringParameters")
    if parameters is not None:
        return parameters
    raw_query = event.get("rawQueryString", "")
    if raw_query:
        return {key: values[-1] for key, values in parse_qs(raw_query, keep_blank_values=True).items()}
    return {}


def handler(event: Mapping[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    event = event or {}
    method = event.get("httpMethod")
    if not method:
        request_context = event.get("requestContext") or {}
        http_context = request_context.get("http") or {}
        method = http_context.get("method", "GET")
    if str(method).upper() != "GET":
        return _response(405, {"error": "Method not allowed"})
    try:
        results = search(_parameters(event))
        return _response(200, {"count": len(results), "results": results})
    except ValueError as exc:
        return _response(400, {"error": str(exc)})
    except EmbeddingError:
        return _response(502, {"error": "Embedding provider unavailable"})
    except Exception:
        return _response(500, {"error": "Search failed"})


def lambda_handler(event: Mapping[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    return handler(event, context)
