"""HTTP API and OAuth-protected MCP endpoint in one application."""

import asyncio
import json
import logging
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import PurePosixPath
from urllib.parse import urlsplit

import httpx2 as httpx
import uvicorn
from fastmcp.server.auth import RemoteAuthProvider
from pydantic import AnyHttpUrl, ConfigDict, TypeAdapter
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route

from . import __version__
from .auth import WIKI_SCOPE, GatewayVerifier, PrincipalVerifier, create_verifier, principal_subject
from .build_identity import IDENTITY
from .config import Settings
from .dav import WikiDav
from .drive import DriveError, DriveUnavailable
from .drive_setup import windows_launcher, windows_script
from .forgejo import ForgejoError
from .gitstore import ContentError, GitError
from .log_identity import configure_logging, uvicorn_log_config
from .mcp import create_mcp
from .service import Busy, Denied, InvalidUploadLink, Service
from .state import AccessConflict
from .web import BrowserWeb
from .web_identity import IdentityUnavailable
from .workspace_protocol import BODY_LIMIT, ControlError, decode

log = logging.getLogger(__name__)


def line_number(request, name):
    value = request.query_params.get(name)
    if value is None:
        return None
    if not value.isdigit():
        raise ContentError(f"{name} must be a whole line number.")
    return int(value)


def mcp_http_app(mcp, request_limit, **options):
    app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True, **options)
    transport = next(route.endpoint.app for route in app.routes if route.path == "/mcp")
    original_lifespan = app.lifespan

    @asynccontextmanager
    async def lifespan(application):
        async with original_lifespan(application):
            # FastMCP 4.1.2 does not forward the SDK's request-body limit option.
            # Configure this lifespan's manager before either endpoint can serve requests.
            manager = transport.session_manager
            manager.max_request_body_size = request_limit
            manager.asgi_app.max_body_size = request_limit
            yield

    app.router.lifespan_context = lifespan
    return app


def create_app(settings=None, service=None, verifier=None, *, web_transport=None):
    settings = settings or Settings.from_env()
    service = service or Service(settings)
    verifier = PrincipalVerifier(verifier or create_verifier(settings), service.state)
    web = BrowserWeb(settings, service, verifier, web_transport)
    dav = WikiDav(settings, service, verifier)
    metadata_url = settings.public_url + "/.well-known/oauth-protected-resource/mcp"
    challenge = {"WWW-Authenticate": f'Bearer resource_metadata="{metadata_url}", scope="{WIKI_SCOPE}"'}
    # OAuth issuer identifiers are exact strings. Preserve a root issuer's
    # empty path instead of adding a slash that its discovery document lacks.
    issuer = TypeAdapter(AnyHttpUrl, config=ConfigDict(url_preserve_empty_path=True)).validate_python(
        settings.oidc_issuer
    )
    auth = RemoteAuthProvider(
        token_verifier=verifier, authorization_servers=[issuer],
        base_url=settings.public_url, scopes_supported=[WIKI_SCOPE],
    )
    mcp = create_mcp(service, auth=auth)
    mcp_app = mcp_http_app(mcp, settings.upload_request_limit, host_origin_protection=False)
    gateway_app = None
    if settings.gateway_bearer_tokens:
        gateway = create_mcp(service, auth=GatewayVerifier(settings.gateway_bearer_tokens), tool_prefix="")
        gateway_app = mcp_http_app(gateway, settings.upload_request_limit, host_origin_protection=True,
                                   allowed_hosts=[urlsplit(settings.public_url).hostname,
                                                  *settings.gateway_allowed_hosts],
                                   allowed_origins=[settings.public_url])

    @asynccontextmanager
    async def lifespan(app):
        # Existing archives may still have credentials and Drive views from a
        # readable-archive version. Seal them before accepting any requests.
        await service.reconcile_archive_seals()
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(mcp_app.lifespan(app))
            if gateway_app is not None:
                await stack.enter_async_context(gateway_app.lifespan(app))
            service.start()
            yield
        await service.shutdown()

    async def health(_request):
        return JSONResponse({"status": "healthy", "version": __version__, "service": IDENTITY.service,
                             "source_revision": IDENTITY.source_revision})

    async def config(_request):
        return JSONResponse({"issuer": settings.oidc_issuer, "client_id": settings.oidc_client_id,
                             "resource": settings.oidc_audience,
                             "scope": "openid offline_access " + WIKI_SCOPE,
                             "upload_limit": settings.upload_limit})

    async def drive_windows(request):
        # Browser navigation gets instructions; existing irm commands keep receiving PowerShell.
        if not settings.drive_enabled:
            return PlainTextResponse("This server does not offer a network drive.", status_code=404)
        action = request.query_params.get("action", "connect")
        if action not in ("connect", "disconnect"):
            return PlainTextResponse("action must be connect or disconnect.", status_code=400)
        format_ = request.query_params.get("format")
        if format_ not in (None, "page", "script", "launcher"):
            return PlainTextResponse("format must be page, script or launcher.", status_code=400)
        headers = {"Cache-Control": "no-store", "Vary": "Accept", "X-Content-Type-Options": "nosniff"}
        if format_ == "page" or (format_ is None and "text/html" in request.headers.get("accept", "")):
            response = web.render("drive_windows", action=action, server=settings.public_url,
                                  command="irm '" + settings.public_url.replace("'", "''")
                                  + "/drive/windows?format=script&action=" + action + "' | iex")
            response.headers["Vary"] = "Accept"
            return response
        script = windows_script(settings.public_url, action)
        if format_ == "launcher":
            try:
                launcher = windows_launcher(settings.public_url, action, script)
            except ValueError as exc:
                return PlainTextResponse(str(exc), status_code=400, headers=headers)
            headers["Content-Disposition"] = f'attachment; filename="Wiki-{action.title()}.cmd"'
            return PlainTextResponse(launcher, media_type="application/octet-stream", headers=headers)
        return PlainTextResponse(script, headers=headers)

    async def subject(request):
        raw = request.headers.get("authorization", "")
        kind, _, bearer = raw.partition(" ")
        if kind.lower() != "bearer" or not bearer:
            return None
        token = await verifier.verify_token(bearer)
        request.state.access = token
        request.state.client_id = token.client_id if token else None
        return principal_subject(token) if token else None

    async def body(request):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > settings.upload_request_limit:
                raise ContentError("Request exceeds the configured upload limit.")
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError):
            raise ContentError("Provide a JSON object.") from None
        if not isinstance(result, dict):
            raise ContentError("Provide a JSON object.")
        return result

    async def upload(request):
        headers = {"Cache-Control": "no-store"}
        token = request.path_params["token"]
        try:
            grant = service.open_upload(token)
            async with asyncio.timeout(max(0, grant.expires - time.time())):
                async with service.upload_slot:
                    service.open_upload(token)
                    length = request.headers.get("content-length")
                    if length is not None:
                        if not length.isascii() or not length.isdigit():
                            raise ContentError("Content-Length must be a nonnegative integer.")
                        if int(length) > settings.upload_limit:
                            return JSONResponse({"error": "Source exceeds the configured upload limit."},
                                                status_code=413, headers=headers)
                    data = bytearray()
                    async for chunk in request.stream():
                        if len(data) + len(chunk) > settings.upload_limit:
                            return JSONResponse({"error": "Source exceeds the configured upload limit."},
                                                status_code=413, headers=headers)
                        data.extend(chunk)
                    job = await service.ingest_upload(token, bytes(data))
                    return JSONResponse(job, status_code=202, headers=headers)
        except TimeoutError:
            return JSONResponse({"error": "The upload link expired. Request a new link."},
                                status_code=404, headers=headers)
        except InvalidUploadLink as exc:
            return JSONResponse({"error": str(exc)}, status_code=404, headers=headers)
        except Denied as exc:
            return JSONResponse({"error": str(exc)}, status_code=403, headers=headers)
        except Busy as exc:
            return JSONResponse({"error": str(exc)}, status_code=429, headers={**headers, "Retry-After": "30"})
        except (ContentError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=headers)
        except (GitError, ForgejoError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502, headers=headers)

    async def workspace_sessions(request, caller, path):
        cleanup = request.method == "POST" and len(path) == 2 and path[1] in ("stop", "cancel")
        owner = service.workspaces.owner(caller, request.state.access, cleanup=cleanup)
        headers = {"Cache-Control": "no-store"}
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > BODY_LIMIT:
                raise ContentError("Conversation request is too large.")
        data = decode(raw) if raw else {}
        if not isinstance(data, dict):
            raise ContentError("Provide a JSON object.")
        return JSONResponse(await service.workspaces.dispatch(owner, path, request.method, data), headers=headers)

    async def api(request: Request):
        try:
            caller = await subject(request)
        except Exception:
            return JSONResponse({"error": "Sign-in verification is temporarily unavailable."}, status_code=503)
        if caller is None:
            return JSONResponse({"error": "Sign in to use wiki-hub."}, status_code=401, headers=challenge)
        path = request.path_params["path"].strip("/").split("/")
        try:
            if path[0] == "workspace-sessions":
                return await workspace_sessions(request, caller, path[1:])
            service.require_active(caller)
            service.observe_access(request.state.access)
            if path[0] == 'creation-attempts':
                allowed = 'GET' if len(path) in (1, 2) else 'POST' if len(path) == 3 and path[2] == 'retire' else None
                if allowed is None or request.method != allowed:
                    return JSONResponse({'error': 'Method not allowed.'}, status_code=405,
                                        headers={'Allow': allowed or 'GET', 'Cache-Control': 'no-store'})
                result = (await service.creation_attempts(caller) if len(path) == 1 else
                          await service.inspect_creation(caller, path[1]) if len(path) == 2 else
                          await service.retire_creation(caller, path[1]))
                return JSONResponse(result, headers={'Cache-Control': 'no-store'})
            if len(path) == 3 and path[0] == "wikis" and path[2] == "short-name":
                if request.method == "GET":
                    result = await service.short_name(caller, path[1])
                elif request.method == "PATCH":
                    data = await body(request)
                    if set(data) != {"short_name", "expected_short_name", "expected_name_version"}:
                        raise ContentError("Provide short_name, expected_short_name and expected_name_version.")
                    result = await service.short_name(caller, path[1], **data)
                else:
                    return JSONResponse({"error": "Method not allowed."}, status_code=405,
                                        headers={"Allow": "GET, PATCH", "Cache-Control": "no-store"})
                return JSONResponse(result, headers={"Cache-Control": "no-store"})
            if request.method == "DELETE":
                if len(path) != 2 or path[0] != "wikis":
                    return JSONResponse({"error": "Method not allowed."}, status_code=405,
                                        headers={"Allow": "GET, POST", "Cache-Control": "no-store"})
                data = await body(request)
                result = await service.purge(caller, path[1], data.get("confirm"))
                return JSONResponse(result, status_code=202 if result.get("pending") else 200,
                                    headers={"Cache-Control": "no-store"})
            if request.method == "PATCH":
                if len(path) != 2 or path[0] != "wikis":
                    return JSONResponse({"error": "Method not allowed."}, status_code=405,
                                        headers={"Allow": "GET, POST", "Cache-Control": "no-store"})
                data = await body(request)
                return JSONResponse(await service.rename(caller, path[1], data["title"], data["expected_title"],
                                                         update_index=data.get("update_index", True)),
                                    headers={"Cache-Control": "no-store"})
            if path == ["me"] and request.method == "GET":
                return JSONResponse({"subject": caller, "owner": caller == settings.owner_subject,
                                     "wikis": await service.list_wikis(caller, include_archived=True)},
                                    headers={"Cache-Control": "no-store"})
            if path == ["me", "inbox"] and request.method == "GET":
                return JSONResponse(await service.inbox(caller), headers={"Cache-Control": "no-store"})
            if path == ["me", "access"] and request.method == "GET":
                return JSONResponse(await service.effective_access(caller), headers={"Cache-Control": "no-store"})
            if path == ["users", "status"]:
                if request.method == "GET":
                    return JSONResponse(await service.user_status(caller, request.query_params["subject"]),
                                        headers={"Cache-Control": "no-store"})
                data = await body(request)
                if type(data.get("suspended")) is not bool:
                    raise ContentError("suspended must be true or false.")
                return JSONResponse(await service.user_status(caller, data["subject"], data["suspended"]),
                                    headers={"Cache-Control": "no-store"})
            if path == ["users", "settings"]:
                if request.method == "GET":
                    return JSONResponse(await service.user_settings(caller, request.query_params["subject"]))
                data = await body(request)
                if type(data.get("local_copies")) is not bool:
                    raise ContentError("local_copies must be true or false.")
                return JSONResponse(await service.user_settings(caller, data["subject"], data["local_copies"]))
            if path == ["agents"]:
                if request.method == "GET":
                    return JSONResponse(await service.agents(caller))
                if request.method == "POST":
                    data = await body(request)
                    return JSONResponse(await service.add_agent(caller, data["name"]), status_code=201,
                                        headers={"Cache-Control": "no-store"})
            if path == ["agents", "workloads"] and request.method == "POST":
                data = await body(request)
                return JSONResponse(await service.add_workload_agent(
                    caller, data["name"], data["client_id"], data.get("owner"),
                ), status_code=201, headers={"Cache-Control": "no-store"})
            if path == ["me", "apps"] and request.method == "GET":
                return JSONResponse(await service.apps(caller), headers={"Cache-Control": "no-store"})
            if len(path) == 2 and path[0] == "agents" and request.method == "POST":
                data = await body(request)
                return JSONResponse(await service.update_agent(caller, path[1], data["name"], data.get("purpose", "")),
                                    headers={"Cache-Control": "no-store"})
            if path == ["drive"] and request.method == "GET":
                return JSONResponse(await service.drive_status(caller), headers={"Cache-Control": "no-store"})
            if path == ["drive", "ingest-now"] and request.method == "POST":
                data = await body(request)
                return JSONResponse(await service.drive_ingest_now(caller, data.get("path")),
                                    headers={"Cache-Control": "no-store"})
            if path == ["drive", "devices"]:
                if request.method == "GET":
                    return JSONResponse(await service.drive_devices(caller, request.query_params.get("subject")),
                                        headers={"Cache-Control": "no-store"})
                data = await body(request)
                return JSONResponse(await service.add_drive_device(caller, data["name"]), status_code=201,
                                    headers={"Cache-Control": "no-store"})
            if len(path) == 4 and path[:2] == ["drive", "devices"] and path[3] == "revoke" and request.method == "POST":
                return JSONResponse(await service.revoke_drive_device(caller, path[2]),
                                    headers={"Cache-Control": "no-store"})
            if len(path) == 3 and path[0] == "agents" and path[2] == "revoke" and request.method == "POST":
                return JSONResponse(await service.revoke_agent(caller, path[1]))
            if path == ["wikis"]:
                if request.method == "GET":
                    trash = request.query_params.get("trash", "false")
                    if trash not in {"true", "false"}:
                        raise ContentError("trash must be true or false.")
                    if trash == "true":
                        return JSONResponse(await service.list_trash(caller), headers={"Cache-Control": "no-store"})
                    include = request.query_params.get("include_archived", "false")
                    if include not in {"true", "false"}:
                        raise ContentError("include_archived must be true or false.")
                    descriptions = request.query_params.get("include_descriptions", "true")
                    if descriptions not in {"true", "false"}:
                        raise ContentError("include_descriptions must be true or false.")
                    return JSONResponse(await service.list_wikis(
                        caller, include_archived=include == "true", include_descriptions=descriptions == "true"))
                if request.method == "POST":
                    data = await body(request)
                    result = await service.create(caller, data["slug"], data["title"], data.get("purpose", ""),
                                                  owner=data.get("owner"))
                    return JSONResponse(result, status_code=201)
            if path == ["search"] and request.method == "GET":
                return JSONResponse(await service.search(
                    caller, None, request.query_params["q"], int(request.query_params.get("limit", "10")),
                ))
            if len(path) == 3 and path[0] == "jobs" and path[2] == "undo" and request.method == "POST":
                return JSONResponse(await service.undo_ingest(caller, path[1], client_id=request.state.client_id),
                                    headers={"Cache-Control": "no-store"})
            if len(path) == 2 and path[0] == "jobs" and request.method == "GET":
                return JSONResponse(await service.job(caller, path[1]))
            if len(path) == 4 and path[0] == "wikis" and path[2] == "submissions" and request.method == "GET":
                return JSONResponse(
                    {"job": await service.submission(caller, path[1], path[3])}, headers={"Cache-Control": "no-store"}
                )
            if len(path) == 3 and path[0] == "wikis":
                wiki, operation = path[1:]
                if operation in {"trash", "restore"} and request.method == "POST":
                    result = await getattr(service, operation)(caller, wiki)
                    return JSONResponse(result, status_code=202 if result.get("pending") else 200,
                                        headers={"Cache-Control": "no-store"})
                if operation == "ownership":
                    if request.method == "GET":
                        result = await service.ownership_status(caller, wiki, request.query_params["operation_id"])
                    else:
                        data = await body(request)
                        result = await service.transfer_ownership(
                            caller, wiki, data["owner"], operation_id=data["operation_id"],
                            expected_owner=data["expected_owner"], expected_version=data["expected_version"])
                    return JSONResponse(result, headers={"Cache-Control": "no-store"})
                if request.method == "GET":
                    if operation == "pages":
                        return JSONResponse(await service.pages(caller, wiki))
                    if operation == "tree":
                        return JSONResponse(await service.tree(caller, wiki),
                                            headers={"Cache-Control": "no-store"})
                    if operation == "page":
                        return JSONResponse(await service.read_page(
                            caller, wiki, request.query_params["path"], request.query_params.get("revision"),
                            line_number(request, "start_line"), line_number(request, "end_line"),
                        ), headers={"Cache-Control": "no-store"})
                    if operation == "jobs":
                        return JSONResponse(await service.jobs(
                            caller, wiki, request.query_params.get("status"),
                            int(request.query_params.get("limit", "50")), request.query_params.get("before"),
                        ), headers={"Cache-Control": "no-store"})
                    if operation == "search":
                        return JSONResponse(await service.search(
                            caller, wiki, request.query_params["q"], int(request.query_params.get("limit", "10")),
                        ))
                    if operation == "history":
                        return JSONResponse(await service.history(caller, wiki))
                    if operation == "access":
                        return JSONResponse(await service.access(caller, wiki))
                    if operation == "archive":
                        return JSONResponse(await service.archive(caller, wiki), headers={"Cache-Control": "no-store"})
                    if operation == "copy-access":
                        return JSONResponse(await service.copy_access(caller, wiki),
                                            headers={"Cache-Control": "no-store"})
                    if operation == "settings":
                        return JSONResponse(await service.wiki_settings(caller, wiki))
                    if operation == "document":
                        wiki = service.resolve_wiki(wiki)
                        service.allowed(caller, wiki)
                        async with service.lock(wiki):
                            row = service.allowed(caller, wiki)
                            file = await service._thread(service.git.original, row, request.query_params["path"],
                                                           request.query_params.get("revision"))
                            service.allowed(caller, wiki)
                        headers = {"Cache-Control": "no-store"}
                        if request.query_params.get("revision") is not None:
                            # original() has validated this exact accepted commit.
                            headers["X-Wiki-Revision"] = request.query_params["revision"]
                        return FileResponse(file, filename=PurePosixPath(request.query_params["path"]).name,
                                            headers=headers)
                if request.method == "POST":
                    data = await body(request)
                    if operation == "upload-links":
                        fields = {"filename", "instructions", "submission_id", "folder"}
                        if "filename" not in data or set(data) - fields:
                            raise ContentError("Provide filename and optional instructions, submission_id and folder.")
                        return JSONResponse(await service.upload_link(
                            caller, wiki, data["filename"], data.get("instructions", ""), data.get("submission_id"),
                            client_id=request.state.client_id, folder=data.get("folder"),
                        ), status_code=201, headers={"Cache-Control": "no-store"})
                    if operation == "extract":
                        return JSONResponse(await service.extract_preview(
                            caller, wiki, data["filename"], data["content_base64"],
                        ), headers={"Cache-Control": "no-store"})
                    if operation == "maintenance":
                        if (not {"instructions", "submission_id"} <= set(data)
                                or set(data) - {"instructions", "submission_id", "backfill_references"}):
                            raise ContentError("Maintenance requires instructions, a retained submission_id "
                                               "and optional backfill_references.")
                        return JSONResponse(await service.maintain(
                            caller, wiki, data["instructions"], data["submission_id"],
                            data.get("backfill_references", False),
                            client_id=request.state.client_id,
                        ), status_code=202, headers={"Cache-Control": "no-store"})
                    if operation == "refile":
                        if set(data) != {"source", "destination"}:
                            raise ContentError("Provide source and destination paths below raw/.")
                        return JSONResponse(await service.refile(
                            caller, wiki, data["source"], data["destination"], client_id=request.state.client_id,
                        ), status_code=202, headers={"Cache-Control": "no-store"})
                    if operation in ("ingest", "submissions"):
                        if operation == "submissions" and not isinstance(data.get("submission_id"), str):
                            raise ContentError("A retained submission_id is required for this endpoint.")
                        return JSONResponse(await service.ingest(
                            caller, wiki, data["filename"], data["content_base64"], data.get("instructions", ""),
                            data.get("submission_id"), data.get("attachments"),
                            client_id=request.state.client_id, placement=data.get("placement"),
                            bundle_name=data.get("bundle_name"),
                            on_unsupported=data.get("on_unsupported", "fail"),
                        ), status_code=202)
                    if operation == "archive":
                        if type(data.get("archived")) is not bool:
                            raise ContentError("archived must be true or false.")
                        return JSONResponse(await service.archive(caller, wiki, data["archived"]),
                                            headers={"Cache-Control": "no-store"})
                    if operation == "settings":
                        if set(data) == {"description"}:
                            return JSONResponse(await service.describe_wiki(caller, wiki, data["description"]))
                        if type(data.get("local_copies")) is not bool:
                            raise ContentError("local_copies must be true or false.")
                        return JSONResponse(await service.wiki_settings(caller, wiki, data["local_copies"]))
                    if operation == "rollback":
                        return JSONResponse(await service.rollback(caller, wiki, data["revision"]))
                    if operation == "share":
                        role = data["role"]
                        recipient = data["subject"]
                        if (web.directory.configured and role in ("read", "contribute", "write", "admin")
                                and isinstance(recipient, str) and not recipient.startswith(("agent:", "client-"))):
                            resolved_wiki = service.allowed(caller, service.resolve_wiki(wiki), "admin", metadata=True)
                            if recipient != resolved_wiki["owner"]:
                                try:
                                    await web.resolve_person(recipient)
                                except httpx.HTTPError as exc:
                                    raise IdentityUnavailable("Identity directory is temporarily unavailable.") from exc
                        return JSONResponse(await service.share(caller, wiki, recipient, role))
                    if operation == "unshare":
                        return JSONResponse(await service.share(caller, wiki, data["subject"], "none"))
                    if operation == "clone":
                        if not isinstance(data.get("write", True), bool):
                            raise ContentError("write must be true or false.")
                        return JSONResponse(await service.clone(caller, wiki, data.get("write", True)),
                                            headers={"Cache-Control": "no-store"})
            return JSONResponse({"error": "No such operation."}, status_code=404)
        except Denied as exc:
            if path[0] == 'creation-attempts':
                return JSONResponse({'error': 'No access to this creation attempt.'}, status_code=403,
                                    headers={'Cache-Control': 'no-store'})
            return JSONResponse({"error": str(exc)}, status_code=403)
        except Busy as exc:
            return JSONResponse({"error": str(exc)}, status_code=429, headers={"Retry-After": "30"})
        except ControlError as exc:
            return JSONResponse({"error": str(exc), "code": exc.code, "retryable": exc.retryable},
                                status_code=exc.status, headers={"Cache-Control": "no-store"})
        except ContentError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except AccessConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (ValueError, KeyError):
            return JSONResponse({"error": "Invalid request or content path."}, status_code=400)
        except IdentityUnavailable:
            return JSONResponse({"error": "Identity directory is temporarily unavailable. Try again shortly."},
                                status_code=503, headers={"Retry-After": "30"})
        except DriveUnavailable as exc:
            return JSONResponse({"error": str(exc)}, status_code=503, headers={"Retry-After": "30"})
        except (GitError, ForgejoError, DriveError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    gateway_routes = [Mount("/gateway", app=gateway_app)] if gateway_app is not None else []
    app = Starlette(
        routes=[*dav.routes(), *web.routes(), Route("/health", health), Route("/api/config", config),
                Route("/drive/windows", drive_windows),
                Route("/upload/{token}", upload, methods=["PUT"]),
                Route("/api/{path:path}", api, methods=["GET", "POST", "PATCH", "DELETE"]),
                *gateway_routes, Mount("/", app=mcp_app)],
        lifespan=lifespan,
    )
    app.state.service = service
    app.state.mcp = mcp
    app.state.web = web
    app.state.dav = dav
    return app


def main():
    configure_logging(level=logging.INFO)
    uvicorn.run(
        create_app(),
        host=os.environ.get("WIKI_HOST", "0.0.0.0"),
        port=int(os.environ.get("WIKI_PORT", "8000")),
        access_log=False,
        log_config=uvicorn_log_config(),
        timeout_keep_alive=65,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
