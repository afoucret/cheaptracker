from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs

from query.auth import AuthError, TokenService
from query.search import (
    EmbeddingError,
    get_tv_episode,
    get_tv_episode_torrents,
    get_tv_season,
    list_tv_episodes,
    list_tv_seasons,
    search,
    validate_params,
)

MAX_BODY_BYTES = 4096
_auth_service: TokenService | None = None


def get_auth_service() -> TokenService:
    global _auth_service
    if _auth_service is None:
        _auth_service = TokenService.from_env()
    return _auth_service


def _response(
    status: int,
    payload: Mapping[str, Any] | None,
    *,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    response_headers = {
        "Content-Type": "application/json",
        "Cache-Control": "no-store",
    }
    response_headers.update(headers or {})
    if status == 401:
        response_headers["WWW-Authenticate"] = 'Bearer realm="cheaptracker"'
    return {
        "statusCode": status,
        "headers": response_headers,
        "body": "" if payload is None else json.dumps(payload, allow_nan=False, separators=(",", ":")),
    }


def _parameters(event: Mapping[str, Any]) -> Mapping[str, Any]:
    parameters = event.get("queryStringParameters")
    if parameters is not None:
        return parameters
    raw_query = event.get("rawQueryString", "")
    if raw_query:
        return {key: values[-1] for key, values in parse_qs(raw_query, keep_blank_values=True).items()}
    return {}


def _method_and_path(event: Mapping[str, Any]) -> tuple[str, str]:
    request_context = event.get("requestContext") or {}
    http_context = request_context.get("http") or {}
    method = event.get("httpMethod") or http_context.get("method", "GET")
    path = event.get("rawPath") or http_context.get("path") or event.get("path") or "/"
    if not isinstance(path, str) or not path.startswith("/"):
        raise AuthError(400, "Invalid request path")
    normalized_path = path.rstrip("/") or "/"
    return str(method).upper(), normalized_path


def _bearer_credential(event: Mapping[str, Any]) -> str:
    headers = event.get("headers") or {}
    if not isinstance(headers, Mapping):
        raise AuthError(401, "Bearer credential required")
    normalized = {str(key).lower(): value for key, value in headers.items()}
    authorization = normalized.get("authorization")
    if not isinstance(authorization, str):
        raise AuthError(401, "Bearer credential required")
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthError(401, "Bearer credential required")
    return parts[1]


def _json_body(event: Mapping[str, Any], *, allowed_fields: set[str]) -> Mapping[str, Any]:
    body = event.get("body") or ""
    try:
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(body, validate=True)
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raise AuthError(400, "Invalid JSON body")
    except (binascii.Error, ValueError, TypeError):
        raise AuthError(400, "Invalid JSON body") from None
    if len(raw) > MAX_BODY_BYTES:
        raise AuthError(400, "Request body is too large")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise AuthError(400, "Invalid JSON body") from None
    if not isinstance(value, Mapping):
        raise AuthError(400, "JSON body must be an object")
    if set(value) - allowed_fields:
        raise AuthError(400, "Request contains unsupported fields")
    return value


def _media_results(
    media_type: str,
    raw_tmdb_id: str,
    parameters: Mapping[str, Any],
    *,
    allowed_fields: set[str],
) -> list[dict[str, Any]]:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", raw_tmdb_id):
        raise AuthError(400, "tmdb_id must be a positive integer")
    if set(parameters) - allowed_fields:
        raise AuthError(400, "Request contains unsupported query parameters")
    query = {
        "type": media_type,
        "tmdb_id": raw_tmdb_id,
        "limit": "1",
    }
    if "lang" in allowed_fields and "lang" in parameters:
        query["lang"] = parameters["lang"]
    try:
        return search(query)
    except ValueError as exc:
        raise AuthError(400, str(exc)) from exc


def _tv_path_parameters(
    raw_tmdb_id: str,
    raw_season: str | None = None,
    raw_episode: str | None = None,
) -> Any:
    values = {"tmdb_id": raw_tmdb_id}
    if raw_season is not None:
        values["season"] = raw_season
    if raw_episode is not None:
        values["episode"] = raw_episode
    try:
        return validate_params(values)
    except ValueError as exc:
        raise AuthError(400, str(exc)) from exc


def _pagination(parameters: Mapping[str, Any]) -> tuple[int, int]:
    if set(parameters) - {"limit", "offset"}:
        raise AuthError(400, "Torrents routes accept only limit and offset")

    def integer(name: str, default: int, minimum: int, maximum: int) -> int:
        raw = parameters.get(name)
        if raw is None:
            return default
        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            raise AuthError(400, f"{name} must be an integer")
        if isinstance(raw, str) and not re.fullmatch(r"[0-9]+", raw):
            raise AuthError(400, f"{name} must be an integer")
        value = int(raw)
        if not minimum <= value <= maximum:
            raise AuthError(400, f"{name} is out of range")
        return value

    return (
        integer("limit", 100, 1, 100),
        integer("offset", 0, 0, 2_147_483_647),
    )


def _tv_identity(tmdb_id: int) -> dict[str, Any]:
    return {
        "media_key": f"tv:{tmdb_id}",
        "media_type": "tv",
        "tmdb_id": tmdb_id,
    }


def _reject_query_parameters(event: Mapping[str, Any]) -> None:
    if _parameters(event):
        raise AuthError(400, "This route does not accept query parameters")


def _tv_hierarchy_response(
    event: Mapping[str, Any],
    method: str,
    path: str,
    principal: Any,
) -> dict[str, Any] | None:
    episode_torrents_match = re.fullmatch(
        r"/tv/([^/]+)/seasons/([^/]+)/episodes/([^/]+)/torrents", path
    )
    episode_match = re.fullmatch(
        r"/tv/([^/]+)/seasons/([^/]+)/episodes/([^/]+)", path
    )
    episodes_match = re.fullmatch(r"/tv/([^/]+)/seasons/([^/]+)/episodes", path)
    season_match = re.fullmatch(r"/tv/([^/]+)/seasons/([^/]+)", path)
    seasons_match = re.fullmatch(r"/tv/([^/]+)/seasons", path)
    if not any((episode_torrents_match, episode_match, episodes_match, season_match, seasons_match)):
        return None
    if method != "GET":
        return _response(405, {"error": "Method not allowed"})
    if not principal.has_action("info"):
        raise AuthError(403, "Info action required")

    if episode_torrents_match:
        raw_tmdb_id, raw_season, raw_episode = episode_torrents_match.groups()
        parameters = _tv_path_parameters(raw_tmdb_id, raw_season, raw_episode)
        limit, offset = _pagination(_parameters(event))
        result = get_tv_episode_torrents(
            parameters.tmdb_id,
            parameters.season,
            parameters.episode,
            limit=limit,
            offset=offset,
        )
        if result is None:
            return _response(404, {"error": "Episode not found"})
        return _response(200, {
            **_tv_identity(parameters.tmdb_id),
            "season": parameters.season,
            "episode": parameters.episode,
            **result,
        })

    if episode_match:
        _reject_query_parameters(event)
        raw_tmdb_id, raw_season, raw_episode = episode_match.groups()
        parameters = _tv_path_parameters(raw_tmdb_id, raw_season, raw_episode)
        result = get_tv_episode(parameters.tmdb_id, parameters.season, parameters.episode)
        if result is None:
            return _response(404, {"error": "Episode not found"})
        return _response(200, {**_tv_identity(parameters.tmdb_id), **result})

    if episodes_match:
        _reject_query_parameters(event)
        raw_tmdb_id, raw_season = episodes_match.groups()
        parameters = _tv_path_parameters(raw_tmdb_id, raw_season)
        result = list_tv_episodes(parameters.tmdb_id, parameters.season)
        if result is None:
            return _response(404, {"error": "Season not found"})
        return _response(200, {
            **_tv_identity(parameters.tmdb_id),
            "season": parameters.season,
            "count": len(result),
            "episodes": result,
        })

    if season_match:
        _reject_query_parameters(event)
        raw_tmdb_id, raw_season = season_match.groups()
        parameters = _tv_path_parameters(raw_tmdb_id, raw_season)
        result = get_tv_season(parameters.tmdb_id, parameters.season)
        if result is None:
            return _response(404, {"error": "Season not found"})
        return _response(200, {**_tv_identity(parameters.tmdb_id), **result})

    _reject_query_parameters(event)
    parameters = _tv_path_parameters(seasons_match.group(1))
    result = list_tv_seasons(parameters.tmdb_id)
    if result is None:
        return _response(404, {"error": "TV show not found"})
    return _response(200, {
        **_tv_identity(parameters.tmdb_id),
        "count": len(result),
        "seasons": result,
    })


def handler(event: Mapping[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    event = event or {}
    try:
        method, path = _method_and_path(event)
        if method == "OPTIONS":
            return _response(204, None)
        service = get_auth_service()
        principal = service.authenticate(_bearer_credential(event))

        if path == "/admin/tokens":
            if method != "POST":
                return _response(405, {"error": "Method not allowed"})
            body = _json_body(event, allowed_fields={"role", "ttl_sec"})
            credential, token = service.create_token(
                principal,
                role=body.get("role"),
                ttl_sec=body.get("ttl_sec"),
            )
            return _response(201, {"token": credential, **token.public_dict()})

        if path == "/auth/renew":
            if method != "POST":
                return _response(405, {"error": "Method not allowed"})
            body = _json_body(event, allowed_fields={"ttl_sec"})
            credential, token = service.renew_token(principal, ttl_sec=body.get("ttl_sec"))
            return _response(200, {"token": credential, **token.public_dict()})

        tv_hierarchy = _tv_hierarchy_response(event, method, path, principal)
        if tv_hierarchy is not None:
            return tv_hierarchy

        torrents_match = re.fullmatch(r"/(movie|tv)/([^/]+)/torrents", path)
        if torrents_match:
            if method != "GET":
                return _response(405, {"error": "Method not allowed"})
            if not principal.has_action("info"):
                raise AuthError(403, "Info action required")
            media_type, raw_tmdb_id = torrents_match.groups()
            results = _media_results(
                media_type,
                raw_tmdb_id,
                _parameters(event),
                allowed_fields=set(),
            )
            if not results:
                return _response(404, {"error": "Media not found"})
            result = results[0]
            torrents = result["torrents"]
            return _response(200, {
                "media_key": result["media_key"],
                "media_type": result["media_type"],
                "tmdb_id": result["tmdb_id"],
                "imdb_id": result["imdb_id"],
                "count": len(torrents),
                "torrents": torrents,
            })

        detail_match = re.fullmatch(r"/(movie|tv)/([^/]+)", path)
        if detail_match:
            if method != "GET":
                return _response(405, {"error": "Method not allowed"})
            if not principal.has_action("info"):
                raise AuthError(403, "Info action required")
            media_type, raw_tmdb_id = detail_match.groups()
            results = _media_results(
                media_type,
                raw_tmdb_id,
                _parameters(event),
                allowed_fields={"lang"},
            )
            if not results:
                return _response(404, {"error": "Media not found"})
            detail = {
                key: value
                for key, value in results[0].items()
                if key not in {"base_score", "score", "relevance", "torrents"}
            }
            return _response(200, detail)

        if path == "/":
            if method != "GET":
                return _response(405, {"error": "Method not allowed"})
            if not principal.has_action("search"):
                raise AuthError(403, "Search action required")
            try:
                results = search(_parameters(event))
            except ValueError as exc:
                return _response(400, {"error": str(exc)})
            except EmbeddingError:
                return _response(502, {"error": "Embedding provider unavailable"})
            public_results = [
                {key: value for key, value in result.items() if key != "torrents"}
                for result in results
            ]
            return _response(200, {"count": len(public_results), "results": public_results})

        return _response(404, {"error": "Not found"})
    except AuthError as exc:
        return _response(exc.status, {"error": str(exc)})
    except Exception:
        return _response(500, {"error": "Request failed"})


def lambda_handler(event: Mapping[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    return handler(event, context)
