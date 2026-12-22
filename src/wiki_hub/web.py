"""Same-origin browser client. Cookie authentication never reaches bearer APIs."""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import time
import unicodedata
from collections import defaultdict, deque
from datetime import UTC, datetime
from importlib.resources import files
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from weakref import WeakValueDictionary

from authlib.integrations.base_client.errors import OAuthError
from jinja2 import Environment, FileSystemLoader, select_autoescape
from joserfc.errors import JoseError
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from .build_identity import IDENTITY
from .drive import DriveError
from .forgejo import ForgejoError
from .gitstore import ContentError, GitError
from .service import ARCHIVE_STATES, MAX_DRIVE_DEVICES, ROLES, Busy, Denied
from .state import AccessConflict
from .web_identity import (
    BrowserIdentity,
    DirectoryPersonNotFound,
    DirectoryPersonRejected,
    IdentityUnavailable,
    PocketDirectory,
    parse_display_groups,
)
from .web_markdown import render_markdown
from .web_state import LOGIN_TTL, BrowserState
from .workspace_protocol import BODY_LIMIT, ControlError, decode

log = logging.getLogger(__name__)
LABELS = {"read": "Viewer", "contribute": "Contributor", "write": "Editor", "admin": "Manager", "none": "No access"}
DESCRIPTIONS = {
    "read": "Read pages, sources and history.",
    "contribute": "Also submit sources. Accepted ingests save automatically.",
    "write": "Also edit through Git or drive and restore content history.",
    "admin": "Also share this wiki with other people and manage its settings.",
}
HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
TRASH_STATES = {"trashing", "trashed", "restoring", "purging"}
LOGIN_STATE = re.compile(r"[A-Za-z0-9_-]{43}")
TOKEN_REFRESH_WINDOW = 30


def trash_deadline(value):
    """Display the retained backend deadline without rounding it to a date."""
    if value is None:
        return {"purge_time": None, "days_remaining": None}
    deadline = (datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str)
                else datetime.fromtimestamp(value, UTC))
    deadline = deadline.replace(tzinfo=UTC) if deadline.tzinfo is None else deadline.astimezone(UTC)
    return {"purge_time": deadline.isoformat(),
            "days_remaining": max(0, math.ceil((deadline.timestamp() - time.time()) / 86400))}


class LoginRequired(Exception):
    pass


def local_return(value):
    # Only routes owned by this UI. Preserve validated query selectors on drive, search and reader links.
    if isinstance(value, str) and len(value) <= 16_384:
        for page, field in (("/drive/status", "path"), ("/drive/job", "id")):
            if value == page:
                return page
            if value.startswith(page + "?"):
                try:
                    fields = parse_qs(value[len(page) + 1:], strict_parsing=True, max_num_fields=1)
                except ValueError:
                    return page
                if len(fields.get(field, [])) == 1:
                    return page + "?" + urlencode({field: fields[field][0]})
                return page
        if value.startswith("/wikis/") and "/view?" in value:
            prefix, query_str = value.split("?", 1)
            parts = prefix.strip("/").split("/")
            if (len(parts) == 3 and parts[0] == "wikis" and parts[2] == "view"
                    and len(prefix) < 250 and all(c.isalnum() or c in "/-_" for c in prefix)):
                try:
                    fields = parse_qs(query_str, strict_parsing=True, max_num_fields=1)
                except ValueError:
                    return f"/wikis/{parts[1]}"
                vals = fields.get("path", [])
                if len(vals) == 1 and 0 < len(vals[0]) <= 1024:
                    return prefix + "?" + urlencode({"path": vals[0]})
                return f"/wikis/{parts[1]}"
    if value in ("/", "/trash", "/creation-attempts", "/connections", "/desktop", "/agents", "/administration"):
        return value
    if (isinstance(value, str) and len(value) < 250 and value.startswith("/wikis/")
            and all(c.isalnum() or c in "/-_" for c in value)):
        return value
    return "/"


class BrowserWeb:
    def __init__(self, settings, service, verifier, transport=None):
        self.settings, self.service = settings, service
        self.enabled = bool(settings.web_client_id and settings.web_session_key)
        if self.enabled:
            parsed = urlsplit(settings.public_url)
            if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in
                                                  ("localhost", "127.0.0.1", "::1")):
                raise ValueError("Browser login requires HTTPS (or a loopback development origin).")
        self.secure = settings.public_url.startswith("https://")
        self.cookie = "__Host-wiki_session" if self.secure else "wiki_session"
        self.login_cookie_prefix = "__Host-wiki_login_" if self.secure else "wiki_login_"
        self.signed_out_cookie_prefix = "__Host-wiki_signed_out_" if self.secure else "wiki_signed_out_"
        self.store = BrowserState(service.state, settings.web_session_key) if self.enabled else None
        self.identity = BrowserIdentity(settings, verifier, transport)
        self.directory = PocketDirectory(settings, self.identity)
        self.refresh_locks = WeakValueDictionary()
        self.searches = defaultdict(deque)
        self.templates = Environment(loader=FileSystemLoader(str(files("wiki_hub").joinpath("web/templates"))),
                                     autoescape=select_autoescape(["html"]))
        self.templates.globals.update(labels=LABELS, descriptions=DESCRIPTIONS, version=__version__,
                                      source_revision=IDENTITY.source_revision, short_revision=IDENTITY.short_revision,
                                      hosted_sessions=service.workspaces.enabled)

    def routes(self):
        return [Route("/", self.page), Route("/trash", self.page),
                Route("/creation-attempts", self.page), Route("/wikis/{slug}", self.page),
                Route("/wikis/{slug}/view", self.page),
                Route("/wikis/{slug}/access", self.page), Route("/wikis/{slug}/settings", self.page),
                Route("/drive/status", self.page, methods=["GET", "POST"]), Route("/drive/job", self.page),
                Route("/connections", self.page), Route("/desktop", self.page), Route("/agents", self.page),
                Route("/administration", self.page),
                Route("/auth/backchannel-logout", self.provider_logout, methods=["POST"]),
                Route("/auth/login", self.login),
                Route("/auth/callback", self.callback), Route("/auth/logout", self.logout, methods=["POST"]),
                Route("/auth/signed-out", self.signed_out),
                Route("/ui/assets/{name}", self.asset),
                Route("/ui/api/{path:path}", self.api, methods=["GET", "POST", "PATCH", "DELETE"])]

    def render(self, template, *, status=200, **values):
        if template in ("signin", "error") or status >= 400:
            values.pop("suite", None)
            values.pop("suite_sections", None)
        return HTMLResponse(self.templates.get_template(template + ".html").render(**values),
                            status_code=status, headers=HEADERS)

    def _suite_context(self, session, person):
        # Display filtering only: session group names must NEVER be used for any
        # authorization, admission, grant, role, or access decision in Wiki Hub.
        directory = self.settings.suite_directory
        if directory is None or session is None:
            return None, None
        raw_groups = session.get("token", {}).get("_groups")
        groups = parse_display_groups(raw_groups) or ()
        suite = directory.suite(
            groups=groups,
            current=self.settings.public_url,
            account=(person or {}).get("name", ""),
        )
        if not any(not link.current for link in suite.links):
            return suite, None
        sections = {}
        for link in suite.links:
            text = link.label.strip() or "?"
            hue = sum(text.lower().encode()) % 9
            mark_class = f"suite-mark h{hue} sm" if hue else "suite-mark sm"
            sections.setdefault(link.section, []).append({
                "label": link.label,
                "url": link.url,
                "description": link.description,
                "current": link.current,
                "initial": text[0],
                "mark_class": mark_class,
            })
        return suite, list(sections.items())

    def set_cookie(self, response, name, value, age):
        response.set_cookie(name, value, max_age=age, httponly=True, secure=self.secure, samesite="lax", path="/")

    def clear_cookie(self, response, name):
        response.delete_cookie(name, path="/", secure=self.secure, httponly=True, samesite="lax")

    def login_cookie(self, state):
        return self.login_cookie_prefix + state

    def browser_logins(self, request):
        return [(name.removeprefix(self.login_cookie_prefix), binding)
                for name, binding in request.cookies.items()
                if name.startswith(self.login_cookie_prefix)
                and LOGIN_STATE.fullmatch(name.removeprefix(self.login_cookie_prefix)) and 0 < len(binding) <= 128]

    def signed_out_cookies(self, request):
        return [name for name, value in request.cookies.items() if value == "1"
                and name.startswith(self.signed_out_cookie_prefix)
                and LOGIN_STATE.fullmatch(name.removeprefix(self.signed_out_cookie_prefix))]

    async def principal(self, request, *, cleanup=False):
        if not self.enabled or self.signed_out_cookies(request):
            raise LoginRequired
        identifier = request.cookies.get(self.cookie)
        if not identifier or len(identifier) > 128:
            raise LoginRequired
        # Serialize refresh-token rotation for one session without holding every
        # other signed-in browser behind a slow identity-provider request.
        lock = self.refresh_locks.setdefault(identifier, asyncio.Lock())
        async with lock:
            session = self.store.session(identifier, self.settings.oidc_issuer)
            if not session:
                raise LoginRequired
            if not cleanup:
                self.service.workspaces.retire_lost_access(session["subject"])
                self.service.require_active(session["subject"])
            try:
                expiry = session["token"].get("expires_at", 0)
                if expiry < time.time() + TOKEN_REFRESH_WINDOW:
                    session["token"] = await self.identity.refresh(session["token"], session["subject"])
                    self.store.update_session(identifier, session["token"], session["csrf"])
                await self.identity.verify_access(session["token"], session["subject"])
            except (ValueError, KeyError, OAuthError) as exc:
                if isinstance(exc, OAuthError) and exc.error in ("server_error", "temporarily_unavailable"):
                    raise IdentityUnavailable("The identity provider is temporarily unavailable.") from None
                self.store.delete_session(identifier)
                raise LoginRequired from None
        if not self.store.session(identifier, self.settings.oidc_issuer):
            raise LoginRequired  # A provider notification may have arrived during refresh.
        if not cleanup:
            self.service.workspaces.retire_lost_access(session["subject"])
            self.service.require_active(session["subject"])
        self.service.state.observe_actor(session["subject"], self.settings.web_client_id)
        return session

    def check_csrf(self, request, session, token=None):
        if request.headers.get("origin") != self.settings.public_url:
            raise Denied("This request did not come from Wiki Hub. Reload the page and try again.")
        supplied = token or request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(supplied, session["csrf"]):
            raise Denied("This page has expired. Reload it before making changes.")

    async def body(self, request, maximum=8192):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > maximum:
                raise ContentError("This request is too large.")
        try:
            value = json.loads(data)
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, UnicodeError):
            raise ContentError("Provide a JSON object.") from None

    def visible_wiki(self, subject, slug, minimum="read"):
        wiki = self.service.allowed(subject, slug, minimum, metadata=True)
        if wiki["status"] in TRASH_STATES:
            raise Denied("This wiki was deleted by its owner.")
        return wiki

    def summarize(self, subject, slug):
        slug = self.service.resolve_wiki(slug)
        wiki = self.visible_wiki(subject, slug)
        role = "admin" if wiki["owner"] == subject else self.service.state.role(subject, slug)
        label = self.service.wiki_label(subject, wiki)
        return {"slug": slug, "short_name": wiki["short_name"], "name_version": wiki["name_version"],
                "title": label["title"], "label": label["label"], "owner": label["owner"],
                "is_owner": wiki["owner"] == subject, "shared_count": label["shared_count"],
                "status": wiki["status"], "role": role,
                "description": "" if wiki["status"] in ARCHIVE_STATES else wiki["description"],
                "archived": wiki["status"] in ARCHIVE_STATES,
                "state_label": {"ready": "Ready", "archived": "Archived", "archiving": "Archiving…",
                                "reopening": "Reopening…", "initializing": "Setting up…",
                                "importing": "Importing…"}.get(wiki["status"], "Unavailable"),
                "manage": role == "admin",
                "can_delete": wiki["owner"] == subject or subject == self.settings.owner_subject,
                "private": wiki["owner"] == subject and not self.service.state.grants(slug),
                "read_only": wiki["status"] in ARCHIVE_STATES or wiki["status"] in {"initializing", "importing"},
                "local_copies": self.service.state.copies_allowed(subject, slug)}

    def snapshot(self, subject, slug):
        slug = self.service.resolve_wiki(slug)
        wiki = self.service.allowed(subject, slug, "admin", metadata=True)
        result = self.service._access_result(wiki)
        for grant in result["grants"]:
            grant["effective_role"] = None
            for candidate in reversed(ROLES):
                try:
                    self.service.allowed(grant["subject"], slug, candidate, metadata=True)
                    grant["effective_role"] = candidate
                    break
                except Denied:
                    continue
            if grant["subject"].startswith("agent:"):
                agent = self.service.state.agent(grant["subject"])
                grant["profile"] = {"subject": grant["subject"], "name": agent["name"] if agent else "Unknown agent",
                                    "email": "", "username": "", "agent": True,
                                    "owner": agent["owner"] if agent else ""}
            else:
                grant["profile"] = self.store.profile(self.settings.oidc_issuer, grant["subject"])
        result["owner_profile"] = self.store.profile(self.settings.oidc_issuer, wiki["owner"])
        result["activity"] = self.service.state.access_activity(slug)
        # A pending removal must remain discoverable even after fifty later changes.
        with self.service.state.connect() as db:
            result["pending_operations"] = [dict(row) for row in db.execute(
                "SELECT * FROM access_operations WHERE wiki=? AND status='pending' ORDER BY created", (slug,))]
        for event in result["activity"]:
            event["actor_profile"] = self.store.profile(self.settings.oidc_issuer, event["actor"])
            event["target_profile"] = self.store.profile(self.settings.oidc_issuer, event["subject"])
        return result

    def _desktop_app(self, subject):
        if not self.settings.dav_enabled:
            return None
        client_id = self.settings.dav_oidc_client_id or self.settings.oidc_client_id
        if not client_id:
            return None
        for app in self.service.state.observed_apps(subject):
            if app.get("client_id") == client_id:
                return app
        return None

    @staticmethod
    def _stale_days(timestamp, now):
        if not timestamp:
            return None
        try:
            seen = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return None
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=UTC)
        days = int((now - seen).total_seconds() // 86400)
        return days if days >= 14 else None

    def _present_app(self, app, now):
        client_id = app["client_id"]
        is_current_web = bool(self.settings.web_client_id and client_id == self.settings.web_client_id)
        if (self.settings.dav_enabled and self.settings.dav_oidc_client_id
                and client_id == self.settings.dav_oidc_client_id):
            display_name = "OpenCloud Desktop"
        elif is_current_web:
            display_name = "Wiki Hub Web"
        elif self.settings.oidc_client_id and client_id == self.settings.oidc_client_id:
            display_name = "Wiki CLI"
        elif client_id == "trusted-gateway" and app.get("transport") == "gateway":
            display_name = "Gateway client"
        elif client_id.startswith("dcr-"):
            display_name = "Connected MCP client"
        elif client_id.startswith("mcp-") and len(client_id) > 4:
            brand_words = {"chatgpt": "ChatGPT", "mcp": "MCP", "cli": "CLI", "api": "API", "ai": "AI"}
            words = [brand_words.get(part.lower(), part.capitalize())
                     for part in re.split(r"[-_]+", client_id[4:]) if part]
            display_name = " ".join(words) or client_id
        else:
            display_name = client_id
        return {
            **app,
            "display_name": display_name,
            "show_client_id": display_name != client_id,
            "is_current_web": is_current_web,
            "stale_days": self._stale_days(app.get("last_seen"), now),
        }

    def _agents_page_context(self, agents, apps):
        now = datetime.now(UTC)
        active_agents = []
        pending_revocations = []
        revoked_agents = []
        for agent in agents:
            if agent["revoked"]:
                if agent.get("pending"):
                    pending_revocations.append(agent)
                else:
                    revoked_agents.append(agent)
                continue
            wikis = agent.get("wikis") or []
            contributors = sum(1 for w in wikis if w["role"] == "contribute")
            viewers = len(wikis) - contributors
            if not wikis:
                grant_summary = ""
            elif contributors and not viewers:
                grant_summary = f"{contributors} {'wiki' if contributors == 1 else 'wikis'} · Contributor"
            elif viewers and not contributors:
                grant_summary = f"{viewers} {'wiki' if viewers == 1 else 'wikis'} · Viewer"
            else:
                grant_summary = f"{len(wikis)} wikis ({contributors} Contributor, {viewers} Viewer)"
            active_agents.append({
                **agent,
                "stale_days": self._stale_days(agent.get("last_seen"), now),
                "grant_summary": grant_summary,
            })
        active_agents.sort(key=lambda a: a.get("created") or "", reverse=True)
        active_agents.sort(key=lambda a: (a.get("last_seen") is not None, a.get("last_seen") or ""), reverse=True)
        active_agents.sort(key=lambda a: a.get("last_seen") is None and not a["wikis"])
        pending_revocations.sort(key=lambda a: a.get("created") or "", reverse=True)
        revoked_agents.sort(key=lambda a: a.get("created") or "", reverse=True)
        presented_apps = [self._present_app(app, now) for app in apps]
        return {
            "agents": agents,
            "active_agents": active_agents,
            "pending_revocations": pending_revocations,
            "revoked_agents": revoked_agents,
            "agents_with_access_count": sum(1 for a in active_agents if a["wikis"]),
            "inactive_agents_count": sum(1 for a in active_agents if a["stale_days"] is not None),
            "apps": presented_apps,
        }

    async def page(self, request):
        if not self.enabled:
            return self.render("signin", enabled=False)
        try:
            session = await self.principal(request)
            subject = session["subject"]
            nav_current = {
                "/trash": "trash",
                "/creation-attempts": "creation-attempts",
                "/connections": "connections",
                "/desktop": "connections",
                "/drive/status": "connections",
                "/drive/job": "connections",
                "/agents": "agents",
                "/administration": "administration",
            }.get(request.url.path, "wikis")
            person_profile = self.store.profile(self.settings.oidc_issuer, subject)
            suite, suite_sections = self._suite_context(session, person_profile)
            common = {"person": person_profile, "csrf": session["csrf"],
                      "instance_owner": subject == self.settings.owner_subject, "current": nav_current,
                      "conversation_scope": hashlib.sha256((self.settings.oidc_issuer + "\0" + subject
                                                              + "\0" + session["csrf"]).encode()).hexdigest(),
                      "drive_enabled": self.service.drive.enabled,
                      "dav_enabled": self.settings.dav_enabled,
                      "dav_oidc_client_id": self.settings.dav_oidc_client_id,
                      "suite": suite,
                      "suite_sections": suite_sections}
            slug = request.path_params.get("slug")
            if request.url.path == "/drive/status":
                self.service._require_drive_person(subject)
                if request.method == "POST":
                    if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
                        raise ContentError("Submit the drive status form.")
                    raw = bytearray()
                    async for chunk in request.stream():
                        raw.extend(chunk)
                        if len(raw) > 16_384:
                            raise ContentError("The drive status form is too large.")
                    try:
                        data = parse_qs(raw.decode("ascii"), strict_parsing=True, max_num_fields=2)
                    except ValueError:
                        raise ContentError("Submit the drive status form.") from None
                    self.check_csrf(request, session, data.get("csrf", [""])[0])
                    await self.service.drive_ingest_now(subject, data.get("path", [""])[0])
                    return RedirectResponse("/drive/status", status_code=303, headers=HEADERS)
                rows = await self.service._thread(self.service.drive_drop_rows, subject)
                rows += await self.service._thread(self.service.drive_attention_rows, subject)
                return self.render("drive_status", drops=rows, selected=request.query_params.get("path"), **common)
            if request.url.path == "/drive/job":
                self.service._require_drive_person(subject)
                identifier = request.query_params.get("id")
                job = self.service.state.job(identifier)
                if not job or job["subject"] != subject or not job["drive_origin"]:
                    raise Denied("No access to this drop job.")
                return self.render("drive_status", job=await self.service.job(subject, identifier), **common)
            if request.url.path == '/creation-attempts':
                return self.render('creation_attempts', attempts=await self.service.creation_attempts(subject),
                                   **common)
            if request.url.path == "/trash":
                rows = await self.service.list_trash(subject)
                trash = []
                for row in rows:
                    current = self.service.state.wiki(row["slug"])
                    if current is not None:
                        trash.append({**row, **trash_deadline(row.get("purge_at")),
                                      "can_restore": current["owner"] == subject})
                return self.render("trash", wikis=trash, **common)
            if request.url.path == "/agents":
                context = self._agents_page_context(
                    await self.service.agents(subject),
                    await self.service.apps(subject),
                )
                return self.render("agents",
                                   authorized_apps_url=self.settings.authorized_apps_url or self.settings.oidc_issuer,
                                   **context, **common)
            if request.url.path == "/desktop":
                if not self.settings.dav_enabled:
                    return self.render(
                        "error",
                        status=404,
                        message="Desktop sync is not enabled on this installation.",
                        **common,
                    )
                return self.render(
                    "desktop",
                    origin=self.settings.public_url.rstrip("/"),
                    desktop_app=self._desktop_app(subject),
                    authorized_apps_url=self.settings.authorized_apps_url or self.settings.oidc_issuer,
                    **common,
                )
            if request.url.path == "/connections":
                recipient = request.query_params.get("subject", subject)
                if recipient != subject and not common["instance_owner"]:
                    raise Denied("Only the owner manages another person's devices.")
                devices = (await self.service.drive_devices(subject, recipient)
                           if self.service.drive.enabled else [])
                file_server = (self.service._file_server_state(self.service.drive.observed())
                               if self.service.drive.enabled else None)
                active_devices = [d for d in devices if not d["revoked"]]
                active_devices.sort(key=lambda d: d["last_seen"] or d["created"], reverse=True)
                active_devices.sort(key=lambda d: (not d["pending"], not d["connected"]))
                pending_revocations = sorted(
                    (d for d in devices if d["revoked"] and d["pending"]),
                    key=lambda d: d["created"], reverse=True,
                )
                revoked_devices = sorted(
                    (d for d in devices if d["revoked"] and not d["pending"]),
                    key=lambda d: d["created"], reverse=True,
                )
                return self.render(
                    "connections",
                    enabled=self.service.drive.enabled,
                    devices=devices,
                    active_devices=active_devices,
                    pending_revocations=pending_revocations,
                    revoked_devices=revoked_devices,
                    connected_count=sum(1 for d in active_devices if d["connected"]),
                    max_devices=MAX_DRIVE_DEVICES,
                    file_server=file_server,
                    origin=self.settings.public_url.rstrip("/"),
                    recipient=recipient,
                    drive=self.service.settings,
                    recipient_profile=self.store.profile(self.settings.oidc_issuer, recipient),
                    desktop_app=self._desktop_app(recipient),
                    authorized_apps_url=self.settings.authorized_apps_url or self.settings.oidc_issuer,
                    **common,
                )
            if request.url.path == "/administration":
                self.require_owner(subject)
                people = self.store.people(self.settings.oidc_issuer)
                for person in people:
                    person.update(status=self.service.state.user_status(person["subject"]),
                                  copies=self.service.state.copy_setting("user", person["subject"]))
                return self.render("administration", people=people, directory=self.directory.enabled, **common)
            if not slug:
                await self.service.ensure_starter_wiki(subject)
                wikis = []
                for row in self.service.state.list_wikis(subject):
                    if row["status"] in TRASH_STATES:
                        continue
                    try:
                        wikis.append(self.summarize(subject, row["slug"]))
                    except Denied:
                        continue
                show_desktop_banner = (
                    self.settings.dav_enabled
                    and self._desktop_app(subject) is None
                    and any(not w["archived"] and w.get("local_copies") for w in wikis)
                )
                return self.render("home", wikis=wikis,
                                   starter_pending=self.service.starter_wiki_pending(subject),
                                   show_desktop_banner=show_desktop_banner, **common)
            wiki = self.summarize(subject, slug)
            slug = wiki["slug"]
            if request.url.path.endswith("/view"):
                file_path = (request.query_params.get("path") or "").strip()
                if not file_path:
                    raise ContentError("Specify a file path to view.")
                page = await self.service.read_page(subject, slug, file_path)
                rendered_html = (render_markdown(page["content"], slug, page["path"])
                                 if page["path"].endswith(".md") else None)
                return self.render("page_view", wiki=wiki, path=page["path"], revision=page["revision"],
                                   rendered_html=rendered_html,
                                   raw_content=None if rendered_html is not None else page["content"], **common)
            if request.url.path.endswith("/access"):
                return self.render("access", wiki=wiki, access=self.snapshot(subject, slug),
                                   available_agents=[a for a in await self.service.agents(subject) if not a["revoked"]],
                                   directory=self.directory.enabled, **common)
            if request.url.path.endswith("/settings"):
                return self.render("settings", wiki=wiki,
                                   copies=await self.service.wiki_settings(subject, slug),
                                   archive=await self.service.archive(subject, slug), **common)
            update_index_default = False
            index_html = None
            wiki_pages, output_files, reference_files = [], [], []
            if not wiki["archived"] and wiki["status"] == "ready":
                try:
                    index = await self.service.read_page(subject, slug, "wiki/index.md")
                    if wiki["manage"] and not wiki["read_only"]:
                        first_line = (index["content"].splitlines() or [""])[0]
                        update_index_default = first_line.rstrip("\r\n") == "# " + wiki["title"]
                    index_html = render_markdown(index["content"], slug, "wiki/index.md")
                except (ContentError, GitError, ForgejoError):
                    pass
                try:
                    listing = await self.service.pages(subject, slug)
                    output_by_path = {}
                    for item in listing.get("files", []):
                        item_path = item.get("path", "")
                        if item_path.startswith("wiki/"):
                            wiki_pages.append(item)
                        elif item_path.startswith("output/"):
                            output_by_path[item_path] = item
                        elif item_path.startswith("reference/"):
                            reference_files.append(item)
                    repo = self.service.git.repo(slug)
                    all_paths = await self.service._thread(self.service.git.list_files, repo, listing["revision"])
                    output_files = [
                        {
                            **(output_by_path.get(p) or {}),
                            "path": p,
                            "title": (output_by_path.get(p) or {}).get("title") or p.rsplit("/", 1)[-1],
                            "readable": p.endswith(self.service.READABLE_TEXT_SUFFIXES),
                        }
                        for p in all_paths
                        if p.startswith("output/") and not any(0xD800 <= ord(c) <= 0xDFFF for c in p)
                    ]
                except (ContentError, GitError, ForgejoError):
                    pass
            return self.render("wiki", wiki=wiki, upload_limit=self.settings.upload_limit,
                               update_index_default=update_index_default,
                               index_html=index_html, wiki_pages=wiki_pages,
                               output_files=output_files, reference_files=reference_files, **common)
        except LoginRequired:
            path = request.url.path
            if (path in ("/drive/status", "/drive/job")
                    or (path.startswith("/wikis/") and path.endswith("/view"))) and request.url.query:
                path += "?" + request.url.query
            return_to = quote(local_return(path), safe="")
            if self.signed_out_cookies(request):
                return self.render("signin", enabled=True, return_to=return_to)
            return RedirectResponse("/auth/login?automatic=1&return_to=" + return_to,
                                    status_code=303, headers=HEADERS)
        except Denied as exc:
            # Preserve the service's intentional member notice without exposing
            # other denial details on unauthorised page navigation.
            message = ("This wiki was deleted by its owner." if "deleted by its owner" in str(exc).lower()
                       else "You do not have access to this page.")
            return self.render("error", message=message, status=403)
        except ContentError:
            return self.render("error", message="You do not have access to this page.", status=403)
        except Exception:
            log.warning("Browser page sign-in or loading unavailable")
            return self.render("error", message="Wiki Hub could not verify your sign-in. Try again shortly.",
                               status=503)

    async def login(self, request):
        if not self.enabled:
            return self.render("signin", enabled=False)
        return_to = local_return(request.query_params.get("return_to", "/"))
        automatic = request.query_params.get("automatic") == "1"
        if automatic and self.signed_out_cookies(request):
            return self.render("signin", enabled=True, return_to=quote(return_to, safe=""))
        previous = request.cookies.get(self.cookie)
        if previous and len(previous) > 128:
            previous = None
        try:
            if automatic and self.store.session(previous, self.settings.oidc_issuer):
                # The destination performs the normal identity and access checks.
                return RedirectResponse(return_to, status_code=303, headers=HEADERS)
            transaction, binding = self.store.login(return_to, previous_session=previous, automatic=automatic)
            response = RedirectResponse(await self.identity.authorize(transaction), status_code=303, headers=HEADERS)
        except Exception:
            return self.render("error", message="Sign-in is temporarily unavailable. Try again shortly.", status=503)
        self.set_cookie(response, self.login_cookie(transaction["state"]), binding, LOGIN_TTL)
        if previous and transaction["previous_session"] is None:
            self.clear_cookie(response, self.cookie)
        for cookie in self.signed_out_cookies(request):
            self.clear_cookie(response, cookie)
        return response

    async def callback(self, request):
        if not self.enabled:
            return self.render("error", message="Browser sign-in is not configured.", status=503)
        state = request.query_params.get("state", "")
        cookie = (self.login_cookie(state) if len(request.query_params.getlist("state")) == 1
                  and LOGIN_STATE.fullmatch(state) else None)
        transaction = self.store.claim_login(state, request.cookies.get(cookie)) if cookie else None
        try:
            if not transaction or self.signed_out_cookies(request):
                raise ValueError
            if request.query_params.get("iss", self.settings.oidc_issuer) != self.settings.oidc_issuer:
                raise ValueError
            if request.query_params.get("error") or len(request.query_params.getlist("code")) != 1:
                raise ValueError
            token, person = await self.identity.exchange(request.query_params["code"], transaction)
            if token["expires_at"] < time.time() + TOKEN_REFRESH_WINDOW:
                raise ValueError("The sign-in token expires too soon to establish a browser session.")
            self.service.require_active(person["subject"])
            identifier, _ = self.store.create_session(self.settings.oidc_issuer, person["subject"], token,
                                                      request.cookies.get(self.cookie), login_state=state,
                                                      logins=self.browser_logins(request))
            self.store.put_profile(self.settings.oidc_issuer, person)
            await self.service.update_owner_profile(person["subject"], person["name"])
            await self.service.ensure_starter_wiki(person["subject"])
            response = RedirectResponse(local_return(transaction["return_to"]), status_code=303, headers=HEADERS)
            self.set_cookie(response, self.cookie, identifier, 43200)
        except Exception:
            response = self.render("error", message="Sign-in could not be completed. Start sign-in again.", status=400)
        if cookie:
            self.clear_cookie(response, cookie)
        return response

    async def provider_logout(self, request):
        if not self.enabled:
            return Response(status_code=503, headers=HEADERS)
        try:
            if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
                raise ValueError
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 8192:
                    raise ValueError
            fields = parse_qs(raw.decode("ascii"), strict_parsing=True, max_num_fields=4)
            if len(fields.get("logout_token", [])) != 1:
                raise ValueError
            claims = await self.identity.logout_claims(fields["logout_token"][0])
            self.store.provider_logout(self.settings.oidc_issuer, claims)
            return Response(status_code=200, headers=HEADERS)
        except (ValueError, UnicodeError, JoseError):
            return JSONResponse({"error": "Logout notification could not be verified."}, status_code=400,
                                headers=HEADERS)
        except Exception:
            return JSONResponse({"error": "Logout notification is temporarily unavailable."}, status_code=503,
                                headers=HEADERS)

    async def logout(self, request):
        if request.headers.get("origin") != self.settings.public_url:
            return JSONResponse({"error": "Reload the page before signing out."}, status_code=403, headers=HEADERS)
        try:
            # A locally suspended or expired identity can still discard its browser
            # session. Logout neither refreshes tokens nor authorizes wiki access.
            session = (self.store.session(request.cookies.get(self.cookie), self.settings.oidc_issuer)
                       if self.store else None)
            if session:
                self.check_csrf(request, session)
        except Denied:
            return JSONResponse({"error": "Reload the page before signing out."}, status_code=403, headers=HEADERS)
        logins = self.browser_logins(request)
        if self.store:
            self.store.logout(request.cookies.get(self.cookie), logins)
        response = JSONResponse({"signed_out": True}, headers=HEADERS)
        self.clear_cookie(response, self.cookie)
        for state, _ in logins:
            self.clear_cookie(response, self.login_cookie(state))
        self.set_cookie(response, self.signed_out_cookie_prefix + secrets.token_urlsafe(32), "1", None)
        return response

    async def signed_out(self, request):
        if (self.store and not self.signed_out_cookies(request)
                and self.store.session(request.cookies.get(self.cookie), self.settings.oidc_issuer)):
            return RedirectResponse("/", status_code=303, headers=HEADERS)
        return self.render("signin", enabled=self.enabled)

    async def asset(self, request):
        name = request.path_params["name"]
        if name not in ("app.css", "app.js", "logo.svg"):
            return Response(status_code=404)
        media = {"app.css": "text/css", "app.js": "text/javascript", "logo.svg": "image/svg+xml"}[name]
        return Response(files("wiki_hub").joinpath("web/static", name).read_bytes(), media_type=media,
                        headers={**HEADERS, "Cache-Control": "public, max-age=3600"})

    def rate_search(self, subject):
        current = time.monotonic()
        # Bound memory as well as provider traffic; all callers are authenticated.
        for key in list(self.searches):
            if not self.searches[key] or self.searches[key][-1] < current - 60:
                del self.searches[key]
        queue = self.searches[subject]
        while queue and queue[0] < current - 60:
            queue.popleft()
        if len(queue) >= 30:
            raise Busy("Too many people searches. Wait a minute before searching again.")
        queue.append(current)

    async def resolve_person(self, subject):
        if (not isinstance(subject, str) or not 1 <= len(subject) <= 200 or subject.startswith(("agent:", "client-"))
                or any(c.isspace() or ord(c) < 32 for c in subject)):
            raise ContentError("Select a person from the results.")
        try:
            self.service.require_active(subject)
        except Denied:
            raise ContentError("This account is suspended or its access update is pending.") from None
        if self.directory.configured:
            try:
                value = await self.directory.resolve(subject)
            except DirectoryPersonRejected:
                raise ContentError("Select an active person who is admitted to Wiki Hub.") from None
            if self.store is not None:
                self.store.put_profile(self.settings.oidc_issuer, value)
            await self.service.update_owner_profile(subject, value["name"])
        # Without a directory, existing verified profiles and the explicitly labelled
        # advanced subject entry preserve compatibility with other issuers.

    def require_owner(self, subject):
        self.service.require_active(subject)
        if subject != self.settings.owner_subject:
            raise Denied("Only the configured owner manages instance accounts.")

    async def refresh_profiles(self, recipients, authorize):
        """Resolve known labels in small batches; lookup never changes permissions."""
        failed = 0
        not_found = 0

        async def refresh(recipient):
            nonlocal failed, not_found
            if recipient.startswith(("agent:", "client-")):
                return
            try:
                value = await self.directory.display(recipient)
                authorize()
                self.store.put_profile(self.settings.oidc_issuer, value)
                await self.service.update_owner_profile(recipient, value["name"])
            except Denied:
                raise
            except DirectoryPersonNotFound:
                not_found += 1
            except Exception:
                failed += 1

        recipients = list(recipients)
        for start in range(0, len(recipients), 4):
            await asyncio.gather(*(refresh(recipient) for recipient in recipients[start:start + 4]))
        authorize()
        return failed, not_found

    def creation_slug_suggestion(self, subject, slug):
        """Offer an available username suffix only after a person hits a taken slug."""
        self.service.require_active(subject)
        self.service.validate_human(subject)
        if not self.service.state.name_reserved(slug):
            return None
        username = self.store.profile(self.settings.oidc_issuer, subject)["username"]
        username = unicodedata.normalize("NFKD", username).encode("ascii", "ignore").decode().lower()
        suffix = re.sub(r"[^a-z0-9]+", "-", username).strip("-")[:30].rstrip("-")
        if not suffix:
            return None
        candidate = slug[:62 - len(suffix)].rstrip("-") + "-" + suffix
        return candidate if not self.service.state.name_reserved(candidate) else None

    async def controls(self, request, subject, path):
        """Browser controls reuse service authorization and projection contracts."""
        data = await self.body(request) if request.method == "POST" else {}
        post = request.method == "POST"
        if path == ["agents"]:
            if not post:
                return await self.service.agents(subject)
            if data.get("client_id"):
                return await self.service.add_workload_agent(subject, data["name"], data["client_id"],
                                                             data.get("owner") or None)
            return await self.service.add_agent(subject, data["name"])
        if len(path) == 3 and path[0] == "agents" and path[2] == "revoke" and post:
            agent = self.service.state.agent(path[1])
            if agent and agent["owner"] == subject:
                request.state.pending_check = lambda: bool(
                    (self.service.state.agent(path[1]) or {}).get("pending")
                )
            return await self.service.revoke_agent(subject, path[1])
        if len(path) == 2 and path[0] == "agents" and post:
            return await self.service.update_agent(subject, path[1], data["name"], data.get("purpose", ""))
        if path == ["devices"]:
            if post:
                return await self.service.add_drive_device(subject, data["name"])
            return await self.service.drive_devices(subject, request.query_params.get("subject"))
        if len(path) == 3 and path[0] == "devices" and path[2] == "revoke" and post:
            device = self.service.state.drive_device(path[1])
            if device and (device["subject"] == subject or subject == self.settings.owner_subject):
                request.state.pending_check = lambda: bool(self.service.state.drive_device(path[1])["revoked"])
            return await self.service.revoke_drive_device(subject, path[1])
        if len(path) == 2 and path[0] == "accounts" and post:
            self.require_owner(subject)
            if path[1] == "profiles":
                if not self.directory.enabled:
                    raise ContentError("The identity directory is not available for refreshing names.")
                self.rate_search(subject)
                failed, not_found = await self.refresh_profiles(
                    (person["subject"] for person in self.store.people(self.settings.oidc_issuer)),
                    lambda: self.require_owner(subject))
                return {"people": self.store.people(self.settings.oidc_issuer),
                        "unavailable": failed, "not_found": not_found}
            recipient = data["subject"]
            if path[1] == "status":
                if type(data.get("suspended")) is not bool:
                    raise ContentError("Choose whether the account is suspended.")
                request.state.pending_check = lambda: self.service.state.user_status(recipient)["pending"]
                return await self.service.user_status(subject, recipient, data["suspended"])
            if path[1] == "copies":
                if type(data.get("local_copies")) is not bool:
                    raise ContentError("Choose whether managed copies are allowed.")
                request.state.pending_check = lambda: self.service.state.copy_setting("user", recipient)["pending"]
                return await self.service.user_settings(subject, recipient, data["local_copies"])
        if len(path) == 3 and path[0] == "wikis":
            slug, operation = path[1:]
            self.service.allowed(subject, slug, "admin", metadata=True)
            if operation == "profiles" and post:
                if not self.directory.enabled:
                    raise ContentError("Configure the read-only identity directory to refresh names.")
                self.rate_search(subject)
                wiki = self.service.state.wiki(slug)
                recipients = {wiki["owner"], *(g["subject"] for g in self.service.state.grants(slug))}
                failed, not_found = await self.refresh_profiles(
                    recipients, lambda: self.service.allowed(subject, slug, "admin", metadata=True))
                return {"refreshed": True, "unavailable": failed, "not_found": not_found, "pending": bool(failed)}
            if operation == "settings":
                if post and set(data) == {"description"}:
                    return await self.service.describe_wiki(subject, slug, data["description"])
                if post and type(data.get("local_copies")) is not bool:
                    raise ContentError("Choose whether managed copies are allowed.")
                request.state.pending_check = lambda: self.service.state.copy_setting("wiki", slug)["pending"]
                return await self.service.wiki_settings(subject, slug, data["local_copies"] if post else None)
            if operation == "archive":
                if post and type(data.get("archived")) is not bool:
                    raise ContentError("Choose whether the wiki is archived.")
                request.state.pending_check = lambda: (self.service.state.wiki(slug) or {}).get("status") in {
                    "archiving", "reopening"}
                result = await self.service.archive(subject, slug, data["archived"] if post else None)
                if not post:
                    # Confirmation needs only a count, never job names or source material.
                    with self.service.state.connect() as db:
                        result["active_ingests"] = db.execute(
                            "SELECT count(*) FROM jobs WHERE wiki=? AND status IN ('queued','running')", (slug,)
                        ).fetchone()[0]
                return result
        return None

    async def api(self, request):
        operation_id = None
        subject = slug = None
        path = request.path_params["path"].strip("/").split("/")
        try:
            cleanup = (path[0] == "workspace-sessions" and len(path) == 3
                       and path[2] in ("stop", "cancel") and request.method == "POST")
            session = await self.principal(request, cleanup=cleanup)
            subject = session["subject"]
            if request.method in ("POST", "PATCH", "DELETE"):
                self.check_csrf(request, session)
            if path[0] == "workspace-sessions":
                raw = bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > BODY_LIMIT:
                        raise ContentError("Conversation request is too large.")
                data = decode(raw) if raw else {}
                if not isinstance(data, dict):
                    raise ContentError("Provide a JSON object.")
                owner = self.service.workspaces.owner(subject, cleanup=cleanup)
                result = await self.service.workspaces.dispatch(owner, path[1:], request.method, data)
                current = await self.principal(request, cleanup=cleanup)
                if current["subject"] != subject or current["csrf"] != session["csrf"]:
                    raise LoginRequired
                result = self.service.workspaces.recheck_result(owner, path[1:], request.method, data, result)
                return JSONResponse(result, headers=HEADERS)
            if path[0] == 'creation-attempts':
                allowed = 'GET' if len(path) in (1, 2) else 'POST' if len(path) == 3 and path[2] == 'retire' else None
                if allowed is None or request.method != allowed:
                    return JSONResponse({'error': 'Method not allowed.'}, status_code=405,
                                        headers={**HEADERS, 'Allow': allowed or 'GET'})
                result = (await self.service.creation_attempts(subject) if len(path) == 1 else
                          await self.service.inspect_creation(subject, path[1]) if len(path) == 2 else
                          await self.service.retire_creation(subject, path[1]))
                return JSONResponse(result, headers=HEADERS)
            if len(path) == 3 and path[0] == "wikis" and path[2] == "short-name":
                slug = path[1]
                if request.method == "GET":
                    result = await self.service.short_name(subject, path[1])
                elif request.method == "PATCH":
                    data = await self.body(request)
                    if set(data) != {"short_name", "expected_short_name", "expected_name_version"}:
                        raise ContentError("Provide short_name, expected_short_name and expected_name_version.")
                    result = await self.service.short_name(subject, path[1], **data)
                else:
                    return JSONResponse({"error": "Method not allowed."}, status_code=405,
                                        headers={**HEADERS, "Allow": "GET, PATCH"})
                return JSONResponse(result, headers=HEADERS)
            if request.method in {"PATCH", "DELETE"} and (len(path) != 2 or path[0] != "wikis"):
                return JSONResponse({"error": "Method not allowed."}, status_code=405,
                                    headers={**HEADERS, "Allow": "GET, POST"})
            if len(path) == 3 and path[0] == "wikis":
                slug = path[1]
            if path == ["session"] and request.method == "GET":
                raw_param = request.query_params.get("page", "/")
                if not isinstance(raw_param, str) or len(raw_param) > 16_384:
                    raise Denied("Invalid session revalidation target.")
                parsed_page = urlsplit(raw_param)
                if parsed_page.scheme or parsed_page.netloc:
                    raise Denied("Invalid session revalidation target.")
                target = unquote(parsed_page.path)
                if target == "/administration":
                    self.require_owner(subject)
                parts = target.strip("/").split("/")
                if parts[0] == "wikis" and len(parts) >= 2:
                    slug = parts[1]
                    if len(parts) == 3 and parts[2] == "view":
                        wiki = self.visible_wiki(subject, slug, "read")
                        self.service.allowed(subject, wiki["slug"], "read")
                    elif len(parts) == 3:
                        self.visible_wiki(subject, slug, "admin")
                    else:
                        self.visible_wiki(subject, slug, "read")
                return JSONResponse({"active": True}, headers=HEADERS)
            if path == ["wikis"] and request.method == "GET" and request.query_params.get("trash") == "true":
                return JSONResponse(await self.service.list_trash(subject), headers=HEADERS)
            if ((len(path) == 3 and path[0] == "wikis" and path[2] in {"trash", "restore"}
                 and request.method == "POST") or
                    (len(path) == 2 and path[0] == "wikis" and request.method == "DELETE")):
                slug = path[1]
                if request.method == "DELETE":
                    data = await self.body(request)
                    result = await self.service.purge(subject, slug, data.get("confirm"))
                else:
                    result = await getattr(self.service, path[2])(subject, slug)
                return JSONResponse(result, status_code=202 if result.get("pending") else 200, headers=HEADERS)
            if len(path) >= 2 and path[0] == "wikis":
                path[1] = self.service.resolve_wiki(path[1])
                self.visible_wiki(subject, path[1])
            if path == ["wikis"] and request.method == "POST":
                data = await self.body(request)
                try:
                    result = await self.service.create(subject, data["slug"], data["title"],
                                                       data.get("purpose", ""), new=True)
                except AccessConflict as exc:
                    suggestion = self.creation_slug_suggestion(subject, data["slug"])
                    return JSONResponse({"error": str(exc), "suggested_slug": suggestion},
                                        status_code=409, headers=HEADERS)
                return JSONResponse(result, status_code=201, headers=HEADERS)
            if len(path) == 2 and path[0] == "wikis" and request.method == "PATCH":
                slug = path[1]
                data = await self.body(request)
                if type(data.get("update_index", True)) is not bool:
                    raise ContentError("Choose whether to update the index heading.")
                result = await self.service.rename(subject, slug, data["title"], data["expected_title"],
                                                   update_index=data.get("update_index", True))
                return JSONResponse(result, headers=HEADERS)
            if len(path) == 3 and path[0] == "wikis" and path[2] in ("sources", "submission"):
                slug, operation = path[1:]
                if operation == "sources":
                    access = self.summarize(subject, slug)
                    if access["status"] in {"initializing", "importing"}:
                        if request.method == "POST":
                            message = (
                                "Finish the original wiki import before adding sources."
                                if access["status"] == "importing"
                                else "Finish the original wiki creation request before adding sources."
                            )
                            raise ContentError(message)
                        return JSONResponse({"has_sources": False, "access": access, "wiki": slug,
                                             "jobs": [], "next_before": None}, headers=HEADERS)
                    self.service.allowed(subject, slug)
                    if request.method == "POST":
                        self.service.allowed(subject, slug, "contribute")
                        maximum = (self.settings.upload_limit + 2) // 3 * 4 + 128 * 1024
                        data = await self.body(request, maximum)
                        result = await self.service.ingest(
                            subject, slug, data["filename"], data["content_base64"],
                            submission_id=data["submission_id"], client_id=self.settings.web_client_id,
                            placement=data.get("placement"))
                        return JSONResponse(result, status_code=202, headers=HEADERS)
                    pages = await self.service.pages(subject, slug, suggest_folders=access["role"] != "read")
                    jobs = await self.service.jobs(subject, slug, limit=10)
                    return JSONResponse({"has_sources": pages["has_sources"], "access": self.summarize(subject, slug),
                                         "filing_folders": pages.get("filing_folders", []),
                                         **jobs}, headers=HEADERS)
                self.service.allowed(subject, slug)
                if request.method == "GET":
                    row = self.service.state.submission(subject, slug, request.query_params.get("id", ""))
                    result = await self.service.job(subject, row["id"]) if row else None
                    self.service.allowed(subject, slug)
                    return JSONResponse({"job": result}, headers=HEADERS)
            if path and (path[0] in ("agents", "devices", "accounts") or
                         (len(path) == 3 and path[0] == "wikis" and path[2] in ("settings", "archive", "profiles"))):
                result = await self.controls(request, subject, path)
                if result is not None:
                    return JSONResponse(result, status_code=202 if isinstance(result, dict) and result.get("pending")
                                        else 200, headers=HEADERS)
            if len(path) == 3 and path[0] == "wikis":
                slug, operation = path[1:]
                self.service.allowed(subject, slug, "admin", metadata=True)
                if operation == "access":
                    if request.method == "GET":
                        return JSONResponse(self.snapshot(subject, slug), headers=HEADERS)
                    data = await self.body(request)
                    if type(data.get("version")) is not int or not isinstance(data.get("operation_id"), str):
                        raise ContentError("Reload access before making this change.")
                    role, recipient = data["role"], data["subject"]
                    if not isinstance(recipient, str) or role not in (*ROLES, "none"):
                        raise ContentError("Choose a person and a valid role.")
                    if role != "none" and not recipient.startswith("agent:"):
                        await self.resolve_person(recipient)
                    operation_id = data["operation_id"]
                    result = await self.service.share(subject, slug, recipient, role, operation_id=operation_id,
                                                      expected_version=data["version"], retry=data.get("retry", False))
                    # Self-demotion must not return the newly protected member list.
                    return JSONResponse({"operation": result["operation"]}, headers=HEADERS)
                if operation == "people" and request.method == "GET":
                    self.rate_search(subject)
                    query = request.query_params.get("q", "").strip()
                    if not 2 <= len(query) <= 100:
                        return JSONResponse({"people": [], "directory": self.directory.enabled}, headers=HEADERS)
                    rows = (await self.directory.search(query) if self.directory.enabled else
                            self.store.search_profiles(self.settings.oidc_issuer, query))
                    rows = [row for row in rows if not any(self.service.state.user_status(row["subject"]).values())
                            and not row["subject"].startswith(("agent:", "client-"))]
                    self.service.allowed(subject, slug, "admin", metadata=True)  # directory work may have waited
                    return JSONResponse({"people": rows, "directory": self.directory.enabled}, headers=HEADERS)
                if operation == "operation" and request.method == "GET":
                    event = self.service.state.access_operation(request.query_params.get("id", ""))
                    if not event or event["wiki"] != slug:
                        return JSONResponse({"error": "No such access change."}, status_code=404, headers=HEADERS)
                    return JSONResponse({"operation": event}, headers=HEADERS)
            return JSONResponse({"error": "No such operation."}, status_code=404, headers=HEADERS)
        except LoginRequired:
            return JSONResponse({"error": "Sign in again to continue."}, status_code=401, headers=HEADERS)
        except Denied as exc:
            if path[0] == "workspace-sessions":
                return JSONResponse({"error": "Workspace access changed. Sign in again to continue.",
                                     "access_lost": True}, status_code=403, headers=HEADERS)
            if path[0] == 'creation-attempts':
                return JSONResponse({'error': 'No access to this creation attempt.', 'access_lost': True},
                                    status_code=403, headers=HEADERS)
            access_lost = True
            if subject and path != ["session"]:
                try:
                    self.service.require_active(subject)
                    if slug:
                        level = "read" if path[-1] in ("sources", "submission") else "admin"
                        self.service.allowed(subject, slug, level, metadata=(level == "admin"))
                    access_lost = False
                except Denied:
                    pass
            return JSONResponse({"error": str(exc), "access_lost": access_lost}, status_code=403, headers=HEADERS)
        except AccessConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409, headers=HEADERS)
        except Busy as exc:
            return JSONResponse({"error": str(exc)}, status_code=429, headers={**HEADERS, "Retry-After": "60"})
        except ControlError as exc:
            value = {"error": str(exc), "code": exc.code, "retryable": exc.retryable}
            if path[0] == "workspace-sessions" and exc.status == 403:
                value["access_lost"] = True
            return JSONResponse(value, status_code=exc.status, headers=HEADERS)
        except ContentError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=HEADERS)
        except (GitError, ForgejoError, DriveError) as exc:
            check = getattr(request.state, "pending_check", None)
            if check and check():
                log.warning("Browser backend operation left pending (%s): %s", type(exc).__name__, exc)
                return JSONResponse({"pending": True}, status_code=202, headers=HEADERS)
            event = self.service.state.access_operation(operation_id) if operation_id else None
            if event and event["status"] == "pending":
                log.warning("Browser access operation left pending (%s): %s", type(exc).__name__, exc)
                return JSONResponse({"operation": event, "pending": True}, status_code=202, headers=HEADERS)
            log.warning("Browser backend operation failed (%s): %s", type(exc).__name__, exc)
            return JSONResponse({"error": "The backend update did not complete. Reload to check its status."},
                                status_code=503, headers=HEADERS)
        except (ValueError, TypeError, KeyError):
            return JSONResponse({"error": "Invalid request. Reload the page and review the change."},
                                status_code=400, headers=HEADERS)
        except Exception:
            log.warning("Browser identity or directory operation unavailable")
            return JSONResponse({"error": "Sign-in or people lookup is temporarily unavailable. Try again shortly."},
                                status_code=503, headers=HEADERS)
