"""Runtime configuration; deployment values stay outside application source."""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from signin_window.connections import SuiteDirectory

log = logging.getLogger(__name__)
MAX_WORKSPACE_RETENTION_SECONDS = 365 * 86400


def parse_suite_directory(value: str) -> SuiteDirectory | None:
    text = value.strip()
    if not text:
        return None
    try:
        return SuiteDirectory.from_json(text)
    except ValueError as error:
        log.warning("Ignoring SIGNIN_WINDOW_SUITE: %s", error)
        return None


def parse_workspace_retention(value: str) -> int:
    seconds = int(value)
    if seconds < 0 or seconds > MAX_WORKSPACE_RETENTION_SECONDS:
        raise ValueError(
            f"WIKI_FAILED_WORKSPACE_RETENTION_SECONDS must be between 0 and {MAX_WORKSPACE_RETENTION_SECONDS}."
        )
    return seconds


def parse_max_retained_workspaces(value: str) -> int:
    count = int(value)
    if count < 0:
        raise ValueError("WIKI_MAX_RETAINED_WORKSPACES must be >= 0.")
    return count


def parse_max_concurrent_models(value: str) -> int:
    count = int(value)
    if count < 1:
        raise ValueError("WIKI_MAX_CONCURRENT_MODELS must be >= 1.")
    return count


@dataclass(frozen=True)
class Settings:
    state_dir: Path = field(default_factory=lambda: Path("state"))
    workspace_dir: Path = field(default_factory=lambda: Path("workspaces"))
    public_url: str = "http://localhost:8000"
    oidc_issuer: str = ""
    oidc_jwks_url: str = ""
    oidc_audience: str = ""
    oidc_client_id: str = ""
    # Optional trusted MCP gateway. Never a human OAuth or local agent credential.
    gateway_bearer_tokens: str = field(default="", repr=False)
    gateway_allowed_hosts: tuple[str, ...] = ()
    # Browser login is independently configured; CLI/MCP remain bearer-only.
    web_client_id: str = ""
    web_client_secret: str = field(default="", repr=False)
    web_session_key: str = field(default="", repr=False)
    authorized_apps_url: str = ""
    suite_directory: SuiteDirectory | None = None
    # Optional compatible directory adapter; keep provider admin keys outside the application.
    directory_url: str = ""
    directory_api_key: str = field(default="", repr=False)
    owner_subject: str = ""
    forgejo_url: str = ""
    forgejo_public_url: str = ""
    forgejo_username: str = ""
    forgejo_password: str = field(default="", repr=False)
    ingest_url: str = ""
    extraction_url: str = ""
    reader_url: str = ""
    reader_token_file: Path | None = None
    embedder_url: str = ""
    ingest_tier: str = "daily"
    upload_limit: int = 32 * 1024 * 1024
    max_pending_jobs: int = 32
    max_concurrent_models: int = 1
    # Bound retained working copies of failed/interrupted jobs so failure storms
    # never fill the workspace volume or bloat cold backups.
    failed_workspace_retention_seconds: int = 24 * 3600
    max_retained_workspaces: int = 5
    # Optional read-only network drive. All three locations enable it together.
    drive_dir: Path | None = None
    drive_control_dir: Path | None = None
    drive_server: str = ""
    drive_share: str = "wikis"
    drive_domain: str = ""
    # Optional writable intake share; offered only when the file server serves it.
    drive_inbox_share: str = ""
    # The agent's report; deployments should keep it outside the app-writable directory.
    drive_observed_file: Path | None = None
    drive_refresh_seconds: int = 60
    drive_confirm_seconds: int = 20
    # Saved pages publish once they have been unchanged this long.
    drive_edit_quiet_seconds: int = 20
    drive_edit_scan_seconds: int = 5
    drive_daily_ingests: int = 30
    workspace_sessions_enabled: bool = False
    workspace_runtime_dir: Path | None = None
    workspace_receipts_dir: Path | None = None
    workspace_admission_dir: Path | None = None
    workspace_readiness_dir: Path | None = None
    workspace_broker_socket: Path = Path("/run/workspace-broker/control.sock")
    workspace_share: str = "sessions"
    # Feature-flagged Phase 0 spike: ownCloud/OpenCloud Desktop Spaces + WebDAV adapter.
    dav_enabled: bool = False
    dav_oidc_client_id: str = ""
    dav_oidc_scopes: tuple[str, ...] = ()

    @property
    def effective_dav_oidc_scopes(self) -> tuple[str, ...]:
        scopes = list(self.dav_oidc_scopes) if self.dav_oidc_scopes else ["openid", "offline_access"]
        if "openid" not in scopes:
            scopes.insert(0, "openid")
        if not self.dav_oidc_client_id and "wiki:access" not in scopes:
            scopes.append("wiki:access")
        return tuple(dict.fromkeys(scopes))

    @property
    def upload_request_limit(self):
        # Base64 source bytes plus filenames, instructions and the JSON envelope.
        return (self.upload_limit + 2) // 3 * 4 + 128 * 1024

    @property
    def drive_enabled(self):
        return bool(self.drive_dir and self.drive_control_dir and self.drive_server)

    @property
    def workspace_sessions(self):
        return bool(self.workspace_sessions_enabled and self.drive_enabled and self.workspace_runtime_dir
                    and self.workspace_receipts_dir and self.workspace_admission_dir and self.workspace_readiness_dir)

    @classmethod
    def from_env(cls):
        public = os.environ["WIKI_PUBLIC_URL"].rstrip("/")
        return cls(
            state_dir=Path(os.environ.get("WIKI_STATE_DIR", "/data")),
            workspace_dir=Path(os.environ.get("WIKI_WORKSPACE_DIR", "/workspaces")),
            public_url=public,
            oidc_issuer=os.environ["OIDC_ISSUER"].rstrip("/"),
            oidc_jwks_url=os.environ.get("OIDC_JWKS_URL", ""),
            oidc_audience=public + "/mcp",
            oidc_client_id=os.environ["WIKI_OIDC_CLIENT_ID"],
            gateway_bearer_tokens=os.environ.get("WIKI_GATEWAY_BEARER_TOKENS", ""),
            gateway_allowed_hosts=tuple(host.strip() for host in
                                        os.environ.get("WIKI_GATEWAY_ALLOWED_HOSTS", "").split(",") if host.strip()),
            web_client_id=os.environ.get("WIKI_WEB_CLIENT_ID", ""),
            web_client_secret=os.environ.get("WIKI_WEB_CLIENT_SECRET", ""),
            web_session_key=os.environ.get("WIKI_WEB_SESSION_KEY", ""),
            authorized_apps_url=os.environ.get("WIKI_AUTHORIZED_APPS_URL", ""),
            suite_directory=parse_suite_directory(os.environ.get("SIGNIN_WINDOW_SUITE", "")),
            directory_url=os.environ.get("WIKI_DIRECTORY_URL", "").rstrip("/"),
            directory_api_key=os.environ.get("WIKI_DIRECTORY_API_KEY", ""),
            owner_subject=os.environ.get("WIKI_OWNER_SUBJECT", ""),
            forgejo_url=os.environ["FORGEJO_URL"].rstrip("/"),
            forgejo_public_url=os.environ["FORGEJO_PUBLIC_URL"].rstrip("/"),
            forgejo_username=os.environ["FORGEJO_USERNAME"],
            forgejo_password=os.environ["FORGEJO_PASSWORD"],
            ingest_url=os.environ["WIKI_INGEST_URL"].rstrip("/"),
            extraction_url=os.environ["WIKI_EXTRACTION_URL"].rstrip("/"),
            reader_url=os.environ.get("WIKI_READER_URL", "").strip().rstrip("/"),
            reader_token_file=(Path(os.environ["WIKI_READER_TOKEN_FILE"])
                               if os.environ.get("WIKI_READER_TOKEN_FILE") else None),
            embedder_url=os.environ.get("WIKI_EMBEDDER_URL", "").strip().rstrip("/"),
            ingest_tier=os.environ.get("WIKI_INGEST_TIER", "daily"),
            upload_limit=int(os.environ.get("WIKI_UPLOAD_LIMIT", 32 * 1024 * 1024)),
            max_pending_jobs=int(os.environ.get("WIKI_MAX_PENDING_JOBS", 32)),
            max_concurrent_models=parse_max_concurrent_models(
                os.environ.get("WIKI_MAX_CONCURRENT_MODELS", "1")
            ),
            failed_workspace_retention_seconds=parse_workspace_retention(
                os.environ.get("WIKI_FAILED_WORKSPACE_RETENTION_SECONDS", str(24 * 3600))
            ),
            max_retained_workspaces=parse_max_retained_workspaces(
                os.environ.get("WIKI_MAX_RETAINED_WORKSPACES", "5")
            ),
            drive_dir=Path(os.environ["WIKI_DRIVE_DIR"]) if os.environ.get("WIKI_DRIVE_DIR") else None,
            drive_control_dir=(Path(os.environ["WIKI_DRIVE_CONTROL_DIR"])
                               if os.environ.get("WIKI_DRIVE_CONTROL_DIR") else None),
            drive_server=os.environ.get("WIKI_DRIVE_SERVER", ""),
            drive_share=os.environ.get("WIKI_DRIVE_SHARE", "wikis"),
            drive_domain=os.environ.get("WIKI_DRIVE_DOMAIN", ""),
            drive_inbox_share=os.environ.get("WIKI_DRIVE_INBOX_SHARE", ""),
            drive_observed_file=(Path(os.environ["WIKI_DRIVE_OBSERVED_FILE"])
                                 if os.environ.get("WIKI_DRIVE_OBSERVED_FILE") else None),
            drive_refresh_seconds=int(os.environ.get("WIKI_DRIVE_REFRESH_SECONDS", 60)),
            drive_confirm_seconds=int(os.environ.get("WIKI_DRIVE_CONFIRM_SECONDS", 20)),
            drive_edit_quiet_seconds=int(os.environ.get("WIKI_DRIVE_EDIT_QUIET_SECONDS", 20)),
            drive_edit_scan_seconds=int(os.environ.get("WIKI_DRIVE_EDIT_SCAN_SECONDS", 5)),
            drive_daily_ingests=max(0, int(os.environ.get("WIKI_DRIVE_DAILY_INGESTS", 30))),
            workspace_sessions_enabled=switch(os.environ.get("WIKI_WORKSPACE_SESSIONS", ""), "WIKI_WORKSPACE_SESSIONS"),
            workspace_runtime_dir=optional_path("WIKI_WORKSPACE_RUNTIME_DIR"),
            workspace_receipts_dir=optional_path("WORKSPACE_GUARD_RECEIPTS_DIR"),
            workspace_admission_dir=optional_path("WIKI_WORKSPACE_ADMISSION_DIR"),
            workspace_readiness_dir=optional_path("WIKI_WORKSPACE_READINESS_DIR"),
            workspace_broker_socket=Path(os.environ.get("WIKI_WORKSPACE_BROKER_SOCKET",
                                                       "/run/workspace-broker/control.sock")),
            workspace_share=os.environ.get("WIKI_WORKSPACE_SHARE", "sessions"),
            dav_enabled=switch(os.environ.get("WIKI_DAV_ENABLED", ""), "WIKI_DAV_ENABLED"),
            dav_oidc_client_id=os.environ.get("WIKI_DAV_OIDC_CLIENT_ID", "").strip(),
            dav_oidc_scopes=tuple(
                part for part in os.environ.get("WIKI_DAV_OIDC_SCOPES", "").replace(",", " ").split() if part
            ),
        )


def optional_path(name):
    return Path(os.environ[name]) if os.environ.get(name) else None


def switch(value, name="WIKI_WORKSPACE_SESSIONS"):
    if value not in ("", "0", "false", "1", "true"):
        raise ValueError(f"{name} must be true or false.")
    return value in ("1", "true")
