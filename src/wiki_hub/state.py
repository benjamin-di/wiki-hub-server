"""Small durable catalog and job journal. Content remains in Git."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from . import aliases
from .aliases import AccessConflict
from .gitstore import ContentError


def now():
    return datetime.now(UTC).isoformat()


def _chunked(values, size=500):
    for index in range(0, len(values), size):
        yield values[index:index + size]


@dataclass(frozen=True)
class UploadGrant:
    subject: str
    wiki: str
    filename: str
    instructions: str
    submission_id: str
    client_id: str | None
    expires: float
    folder: str | None = None


class State:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "wiki-hub.db"
        with self.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1, aliases.SCHEMA):
                raise AccessConflict("Unsupported catalog schema.")
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS wiki_name_reservations (name TEXT PRIMARY KEY NOT NULL);
                CREATE TABLE IF NOT EXISTS wikis (
                    slug TEXT PRIMARY KEY, title TEXT NOT NULL, owner TEXT NOT NULL,
                    repo_owner TEXT NOT NULL, repo_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'initializing', created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, wiki TEXT NOT NULL REFERENCES wikis(slug),
                    subject TEXT NOT NULL, filename TEXT NOT NULL, source_path TEXT NOT NULL,
                    instructions TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
                    revision TEXT, error TEXT, created TEXT NOT NULL, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS drive_drops (
                    subject TEXT NOT NULL, view_name TEXT NOT NULL, wiki TEXT NOT NULL,
                    path TEXT NOT NULL, occurrence TEXT NOT NULL, updated REAL NOT NULL, record TEXT NOT NULL,
                    PRIMARY KEY(subject, view_name, wiki, path, occurrence));
                CREATE TABLE IF NOT EXISTS drive_ingest_usage (
                    job TEXT PRIMARY KEY, subject TEXT NOT NULL, day TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS drive_ingest_day ON drive_ingest_usage(subject,day);
                CREATE TABLE IF NOT EXISTS grants (
                    wiki TEXT NOT NULL REFERENCES wikis(slug), subject TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('read','contribute','write','admin','none')),
                    pending INTEGER NOT NULL DEFAULT 1, updated TEXT NOT NULL,
                    PRIMARY KEY(wiki,subject));
                CREATE TABLE IF NOT EXISTS upload_links (
                    token_hash TEXT PRIMARY KEY, subject TEXT NOT NULL, wiki TEXT NOT NULL,
                    filename TEXT NOT NULL, instructions TEXT NOT NULL, submission_id TEXT NOT NULL,
                    client_id TEXT, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS upload_link_folders (
                    token_hash TEXT PRIMARY KEY REFERENCES upload_links(token_hash) ON DELETE CASCADE,
                    folder TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE, revoked INTEGER NOT NULL DEFAULT 0,
                    created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS agent_workloads (
                    agent TEXT PRIMARY KEY REFERENCES agents(id), issuer TEXT NOT NULL,
                    client_id TEXT NOT NULL, subject TEXT NOT NULL,
                    UNIQUE(issuer,client_id), UNIQUE(issuer,subject));
                CREATE TABLE IF NOT EXISTS observed_apps (
                    subject TEXT NOT NULL, client_id TEXT NOT NULL, transport TEXT NOT NULL,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                    PRIMARY KEY(subject,client_id,transport));
                CREATE TABLE IF NOT EXISTS copy_settings (
                    kind TEXT NOT NULL CHECK(kind IN ('user','wiki')), key TEXT NOT NULL,
                    enabled INTEGER NOT NULL, pending INTEGER NOT NULL, updated TEXT NOT NULL,
                    PRIMARY KEY(kind,key));
                CREATE TABLE IF NOT EXISTS user_status (
                    subject TEXT PRIMARY KEY, suspended INTEGER NOT NULL,
                    pending INTEGER NOT NULL, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS owner_profiles (
                    subject TEXT PRIMARY KEY, name TEXT NOT NULL, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS rename_intents (
                    job TEXT PRIMARY KEY REFERENCES jobs(id), wiki TEXT NOT NULL REFERENCES wikis(slug),
                    actor TEXT NOT NULL, old_title TEXT NOT NULL, new_title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending');
                CREATE UNIQUE INDEX IF NOT EXISTS pending_rename ON rename_intents(wiki)
                    WHERE status='pending';
                CREATE TABLE IF NOT EXISTS drive_people (
                    subject TEXT PRIMARY KEY, number INTEGER NOT NULL UNIQUE, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS drive_devices (
                    id TEXT PRIMARY KEY, subject TEXT NOT NULL REFERENCES drive_people(subject),
                    name TEXT NOT NULL, number INTEGER NOT NULL UNIQUE, created TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0, confirmed INTEGER NOT NULL DEFAULT 0,
                    last_seen TEXT);
                CREATE TABLE IF NOT EXISTS drive_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS access_versions (
                    wiki TEXT PRIMARY KEY REFERENCES wikis(slug), version INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS access_operations (
                    id TEXT PRIMARY KEY, wiki TEXT NOT NULL REFERENCES wikis(slug),
                    actor TEXT NOT NULL, subject TEXT NOT NULL, before_role TEXT,
                    role TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS access_activity ON access_operations(wiki,created);
                CREATE TABLE IF NOT EXISTS ownership_operations (
                    id TEXT PRIMARY KEY, wiki TEXT NOT NULL REFERENCES wikis(slug), actor TEXT NOT NULL,
                    previous_owner TEXT NOT NULL, owner TEXT NOT NULL, source_storage TEXT NOT NULL,
                    target_storage TEXT NOT NULL, repo_id INTEGER NOT NULL, expected_version INTEGER NOT NULL,
                    snapshot TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS pending_ownership ON ownership_operations(wiki)
                    WHERE status='pending';
                CREATE TABLE IF NOT EXISTS purge_tombstones (
                    slug TEXT PRIMARY KEY, owner_hash TEXT NOT NULL, purged_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS purge_cleanup (
                    wiki TEXT PRIMARY KEY REFERENCES wikis(slug), storage TEXT NOT NULL,
                    removed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS workspace_runtimes (
                    number INTEGER PRIMARY KEY AUTOINCREMENT, issuer TEXT NOT NULL, subject TEXT NOT NULL,
                    profile TEXT NOT NULL CHECK(profile IN ('wiki')),
                    state TEXT NOT NULL DEFAULT 'stopped' CHECK(state IN ('running','stopped')),
                    epoch INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0,
                    account INTEGER, issued_at INTEGER, expires_at INTEGER, created TEXT NOT NULL,
                    UNIQUE(issuer,subject,profile));
                CREATE TABLE IF NOT EXISTS workspace_accounts (
                    number INTEGER PRIMARY KEY AUTOINCREMENT,
                    runtime INTEGER NOT NULL REFERENCES workspace_runtimes(number),
                    epoch INTEGER NOT NULL, retired INTEGER NOT NULL DEFAULT 0, retired_generation INTEGER,
                    closed TEXT, UNIQUE(runtime,epoch));
                CREATE TABLE IF NOT EXISTS workspace_sessions (
                    id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL, wiki TEXT NOT NULL,
                    runtime INTEGER NOT NULL REFERENCES workspace_runtimes(number),
                    state TEXT NOT NULL CHECK(state IN ('active','stopped','closed')),
                    mode TEXT CHECK(mode IN ('read','write')), epoch INTEGER, created TEXT NOT NULL,
                    stopped_generation INTEGER, closed TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS open_workspace_session
                    ON workspace_sessions(issuer,subject,wiki) WHERE state!='closed';
                CREATE TABLE IF NOT EXISTS workspace_challenges (
                    id TEXT PRIMARY KEY, runtime INTEGER NOT NULL REFERENCES workspace_runtimes(number),
                    epoch INTEGER NOT NULL, owner_page TEXT NOT NULL, expires_at INTEGER NOT NULL,
                    submitted TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_epoch_scopes (
                    runtime INTEGER NOT NULL REFERENCES workspace_runtimes(number), epoch INTEGER NOT NULL,
                    issuer TEXT NOT NULL, subject TEXT NOT NULL, wikis TEXT NOT NULL,
                    revision INTEGER NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(runtime,epoch));
                CREATE TABLE IF NOT EXISTS workspace_exposures (
                    runtime INTEGER NOT NULL, epoch INTEGER NOT NULL, wiki TEXT NOT NULL,
                    phase TEXT NOT NULL CHECK(phase IN ('pending','applied','fenced')),
                    PRIMARY KEY(runtime,epoch,wiki));
                CREATE TABLE IF NOT EXISTS workspace_resets (
                    runtime INTEGER PRIMARY KEY REFERENCES workspace_runtimes(number),
                    epoch INTEGER NOT NULL, previous_epoch INTEGER NOT NULL,
                    prior_scope TEXT NOT NULL, phase TEXT NOT NULL,
                    targets TEXT NOT NULL, steps TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_control_turns (
                    turn TEXT PRIMARY KEY, runtime INTEGER NOT NULL, session TEXT NOT NULL,
                    conversation TEXT NOT NULL, acceptance TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspace_control_conversations (
                    conversation TEXT PRIMARY KEY, runtime INTEGER NOT NULL,
                    session TEXT NOT NULL, epoch INTEGER NOT NULL);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(wikis)")}
            for name, declaration in {
                "previous_status": "TEXT", "purge_at": "TEXT", "trash_sealed": "INTEGER NOT NULL DEFAULT 0",
                "description": "TEXT NOT NULL DEFAULT ''",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE wikis ADD COLUMN {name} {declaration}")
            schema = db.execute("SELECT sql FROM sqlite_master WHERE name='grants'").fetchone()[0]
            if "'admin'" not in schema:
                # A transaction preserves every grant while widening the role check.
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE grants_next (
                    wiki TEXT NOT NULL REFERENCES wikis(slug), subject TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('read','contribute','write','admin','none')),
                    pending INTEGER NOT NULL DEFAULT 1, updated TEXT NOT NULL,
                    PRIMARY KEY(wiki,subject))""")
                db.execute("INSERT INTO grants_next SELECT wiki,subject,role,pending,updated FROM grants")
                db.execute("DROP TABLE grants")
                db.execute("ALTER TABLE grants_next RENAME TO grants")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            for name, declaration in {
                "submission_id": "TEXT", "fingerprint": "TEXT", "candidate_revision": "TEXT",
                "kind": "TEXT NOT NULL DEFAULT 'ingest'", "client_id": "TEXT",
                "placement": "TEXT", "filed_path": "TEXT", "filing_note": "TEXT", "bundle_name": "TEXT",
                "drive_bundle": "TEXT", "drive_phase": "TEXT", "drive_origin": "INTEGER NOT NULL DEFAULT 0",
                "drive_changed_pages": "TEXT",
                "on_unsupported": "TEXT", "extraction_status": "TEXT", "unextracted_sources": "TEXT",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {declaration}")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(agents)")}
            for name, declaration in {
                "purpose": "TEXT NOT NULL DEFAULT ''",
                "last_seen": "TEXT",
                "revocation_pending": "INTEGER NOT NULL DEFAULT 0",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE agents ADD COLUMN {name} {declaration}")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(access_operations)")}
            for name, declaration in {
                "kind": "TEXT NOT NULL DEFAULT 'share'", "old_title": "TEXT", "new_title": "TEXT",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE access_operations ADD COLUMN {name} {declaration}")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS job_submissions ON jobs(wiki,subject,submission_id)")
            db.execute("DELETE FROM grants WHERE role='none' AND pending=0")
            db.commit()
            aliases.migrate(db)
        self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.row_factory = sqlite3.Row
            db.create_function("wiki_name_schema", 0, lambda: aliases.SCHEMA)
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def all_wikis(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM wikis ORDER BY slug")]

    def owner_profile(self, subject):
        with self.connect() as db:
            row = db.execute("SELECT name FROM owner_profiles WHERE subject=?", (subject,)).fetchone()
        return row["name"] if row else None

    def update_owner_profile(self, subject, name):
        with self.connect() as db:
            return db.execute("""INSERT INTO owner_profiles VALUES(?,?,?) ON CONFLICT(subject) DO UPDATE SET
                name=excluded.name,updated=excluded.updated WHERE owner_profiles.name!=excluded.name""",
                              (subject, name, now())).rowcount > 0

    @staticmethod
    def _check_rename(db, slug, actor, expected_title):
        wiki = db.execute("SELECT * FROM wikis WHERE slug=?", (slug,)).fetchone()
        role = db.execute("SELECT role FROM grants WHERE wiki=? AND subject=? AND pending=0",
                          (slug, actor)).fetchone()
        if (not wiki or wiki["title"] != expected_title or wiki["status"] != "ready"
                or (wiki["owner"] != actor and (not role or role["role"] != "admin"))
                or db.execute("SELECT 1 FROM ownership_operations WHERE wiki=? AND status='pending'",
                              (slug,)).fetchone()
                or db.execute("SELECT 1 FROM grants WHERE wiki=? AND pending=1", (slug,)).fetchone()
                or db.execute("SELECT 1 FROM access_operations WHERE wiki=? AND status='pending'",
                              (slug,)).fetchone()
                or db.execute("SELECT 1 FROM jobs WHERE wiki=? AND kind='rename' "
                              "AND status IN ('publishing','uncertain')", (slug,)).fetchone()
                or db.execute("SELECT 1 FROM rename_intents WHERE wiki=? AND status='pending'",
                              (slug,)).fetchone()
                or db.execute("SELECT 1 FROM copy_settings WHERE pending=1 AND "
                              "((kind='wiki' AND key=?) OR (kind='user' AND key IN (?,?)))",
                              (slug, actor, wiki["owner"])).fetchone()):
            raise AccessConflict("The title or access changed or is pending. Reload before renaming.")

    def check_rename(self, slug, actor, expected_title):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_rename(db, slug, actor, expected_title)

    def begin_rename(self, job, slug, actor, title, expected_title):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_rename(db, slug, actor, expected_title)
            db.execute("INSERT INTO rename_intents(job,wiki,actor,old_title,new_title) VALUES(?,?,?,?,?)",
                       (job, slug, actor, expected_title, title))

    def complete_rename(self, job, revision=None):
        """Finish the already-authorized intent, activity and job in one transaction.

        Recovery observes an accepted publication; it does not authorize another
        edit. A later grant revocation must not strand the accepted half-change.
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            intent = db.execute("SELECT * FROM rename_intents WHERE job=?", (job,)).fetchone()
            if not intent or intent["status"] != "pending":
                if intent and intent["status"] == "completed":
                    return
                raise AccessConflict("The rename intent needs inspection.")
            changed = db.execute("UPDATE wikis SET title=? WHERE slug=? AND title=?",
                                 (intent["new_title"], intent["wiki"], intent["old_title"])).rowcount
            if changed != 1:
                raise AccessConflict("Accepted heading has a conflicting catalog title; inspect the rename job.")
            stamp = now()
            db.execute("""INSERT INTO access_operations
                (id,wiki,actor,subject,before_role,role,status,created,updated,kind,old_title,new_title)
                VALUES(?,?,?,?,NULL,'admin','completed',?,?,'rename',?,?)""",
                       (job, intent["wiki"], intent["actor"], intent["actor"], stamp, stamp,
                        intent["old_title"], intent["new_title"]))
            db.execute("UPDATE rename_intents SET status='completed' WHERE job=?", (job,))
            db.execute("UPDATE jobs SET status='completed',revision=?,error=NULL,updated=? WHERE id=?",
                       (revision, stamp, job))

    def fail_rename(self, job):
        with self.connect() as db:
            db.execute("UPDATE rename_intents SET status='failed' WHERE job=? AND status='pending'", (job,))

    def rename(self, slug, actor, title, expected_title):
        """Compare title and current authority at the storage transaction boundary."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_rename(db, slug, actor, expected_title)
            changed = db.execute("UPDATE wikis SET title=? WHERE slug=? AND title=?",
                                 (title, slug, expected_title)).rowcount
            if changed != 1:
                raise AccessConflict("The title changed. Reload before renaming.")
            if title != expected_title:
                stamp = now()
                db.execute("""INSERT INTO access_operations
                    (id,wiki,actor,subject,before_role,role,status,created,updated,kind,old_title,new_title)
                    VALUES(?,?,?,?,NULL,'admin','completed',?,?,'rename',?,?)""",
                           (uuid4().hex, slug, actor, actor, stamp, stamp, expected_title, title))

    def ownership_operation(self, identifier):
        with self.connect() as db:
            row = db.execute("SELECT * FROM ownership_operations WHERE id=?", (identifier,)).fetchone()
        return dict(row) if row else None

    def ownership_pending(self, slug):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM ownership_operations WHERE wiki=? AND status='pending'",
                              (slug,)).fetchone() is not None

    def begin_ownership(self, identifier, slug, actor, owner, previous_owner, expected_version, target_storage):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM ownership_operations WHERE id=?", (identifier,)).fetchone()
            if existing:
                if any(existing[key] != value for key, value in {
                    "wiki": slug, "actor": actor, "owner": owner, "previous_owner": previous_owner,
                    "expected_version": expected_version,
                }.items()):
                    raise AccessConflict("This ownership operation belongs to different inputs.")
                return dict(existing)
            wiki = db.execute("SELECT * FROM wikis WHERE slug=?", (slug,)).fetchone()
            version = db.execute("SELECT version FROM access_versions WHERE wiki=?", (slug,)).fetchone()
            if (not wiki or wiki["owner"] != previous_owner or actor != previous_owner
                    or expected_version != (version["version"] if version else 0)
                    or wiki["status"] not in {"ready", "archived"}
                    or db.execute("SELECT 1 FROM ownership_operations WHERE wiki=? AND status='pending'",
                                  (slug,)).fetchone()
                    or db.execute("SELECT 1 FROM grants WHERE wiki=? AND pending=1", (slug,)).fetchone()
                    or db.execute("SELECT 1 FROM copy_settings WHERE kind='wiki' AND key=? AND pending=1",
                                  (slug,)).fetchone()):
                raise AccessConflict("Ownership or access changed or is pending. Reload before transferring.")
            grants = [dict(row) for row in db.execute("SELECT * FROM grants WHERE wiki=?", (slug,))]
            stamp = now()
            db.execute("INSERT INTO ownership_operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (identifier, slug, actor, previous_owner, owner, wiki["repo_owner"], target_storage,
                        wiki["repo_id"], expected_version, json.dumps({"wiki": dict(wiki), "grants": grants}),
                        "pending", stamp, stamp))
            db.execute("INSERT INTO access_versions VALUES(?,1) ON CONFLICT(wiki) DO UPDATE SET version=version+1",
                       (slug,))
            return dict(db.execute("SELECT * FROM ownership_operations WHERE id=?", (identifier,)).fetchone())

    def complete_ownership(self, identifier):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            op = db.execute("SELECT * FROM ownership_operations WHERE id=? AND status='pending'",
                            (identifier,)).fetchone()
            if not op:
                raise AccessConflict("This ownership operation is no longer pending.")
            result = db.execute("UPDATE wikis SET owner=?,repo_owner=? WHERE slug=? AND owner=? AND repo_id=? "
                                "AND repo_owner=?", (op["owner"], op["target_storage"], op["wiki"],
                                                     op["previous_owner"], op["repo_id"], op["source_storage"]))
            if result.rowcount != 1:
                raise AccessConflict("The repository identity changed. Inspect before completing ownership.")
            # Ownership is authoritative; an old explicit recipient role must
            # never override the new owner's backend/copy permissions.
            db.execute("DELETE FROM grants WHERE wiki=? AND subject IN (?,?)",
                       (op["wiki"], op["previous_owner"], op["owner"]))
            db.execute("UPDATE ownership_operations SET status='completed',updated=? WHERE id=?", (now(), identifier))
            aliases.preserve_starter_skip(db, op["previous_owner"])
            aliases.preserve_starter_skip(db, op["owner"])
            db.execute("UPDATE access_versions SET version=version+1 WHERE wiki=?", (op["wiki"],))

    def set_description(self, slug, description):
        with self.connect() as db:
            db.execute("UPDATE wikis SET description=? WHERE slug=?", (description, slug))

    def copy_setting(self, kind, key):
        with self.connect() as db:
            row = db.execute("SELECT enabled,pending FROM copy_settings WHERE kind=? AND key=?",
                             (kind, key)).fetchone()
        return {"local_copies": bool(row["enabled"]) if row else True,
                "pending": bool(row["pending"]) if row else False}

    def set_copy_setting(self, kind, key, enabled):
        with self.connect() as db:
            db.execute("""INSERT INTO copy_settings(kind,key,enabled,pending,updated) VALUES(?,?,?,1,?)
                ON CONFLICT(kind,key) DO UPDATE SET enabled=excluded.enabled,pending=1,updated=excluded.updated""",
                       (kind, key, int(enabled), now()))

    def copy_projected(self, kind, key):
        with self.connect() as db:
            db.execute("UPDATE copy_settings SET pending=0 WHERE kind=? AND key=?", (kind, key))

    def copies_allowed(self, subject, wiki, *, ready=True):
        flags = [self.copy_setting("user", subject), self.copy_setting("wiki", wiki)]
        status = self.user_status(subject)
        return (not status["suspended"] and (not ready or not status["pending"])
                and all(flag["local_copies"] and (not ready or not flag["pending"]) for flag in flags))

    def user_status(self, subject):
        with self.connect() as db:
            row = db.execute("SELECT suspended,pending FROM user_status WHERE subject=?", (subject,)).fetchone()
        return {"suspended": bool(row["suspended"]) if row else False,
                "pending": bool(row["pending"]) if row else False}

    def set_user_status(self, subject, suspended):
        with self.connect() as db:
            db.execute("""INSERT INTO user_status VALUES(?,?,1,?) ON CONFLICT(subject) DO UPDATE SET
                suspended=excluded.suspended,pending=1,updated=excluded.updated""", (subject, int(suspended), now()))

    def user_projected(self, subject):
        with self.connect() as db:
            db.execute("UPDATE user_status SET pending=0 WHERE subject=?", (subject,))

    def drive_generation(self, bump=False):
        with self.connect() as db:
            if bump:
                db.execute("INSERT INTO drive_meta VALUES('generation',1) "
                           "ON CONFLICT(key) DO UPDATE SET value=value+1")
            row = db.execute("SELECT value FROM drive_meta WHERE key='generation'").fetchone()
        return row["value"] if row else 0

    def inbox_person(self, subject):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT number FROM drive_people WHERE subject=?", (subject,)).fetchone()
            if row:
                return row["number"]
            number = db.execute("SELECT COALESCE(MAX(number),0)+1 FROM drive_people").fetchone()[0]
            db.execute("INSERT INTO drive_people VALUES(?,?,?)", (subject, number, now()))
            return number

    def add_drive_device(self, identifier, subject, name):
        # Numbers are never reused, so a revoked device's file-server identity
        # cannot be inherited by a later device or person.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM drive_people WHERE subject=?", (subject,)).fetchone() is None:
                number = db.execute("SELECT COALESCE(MAX(number),0)+1 FROM drive_people").fetchone()[0]
                db.execute("INSERT INTO drive_people VALUES(?,?,?)", (subject, number, now()))
            number = db.execute("SELECT COALESCE(MAX(number),0)+1 FROM drive_devices").fetchone()[0]
            db.execute("INSERT INTO drive_devices(id,subject,name,number,created) VALUES(?,?,?,?,?)",
                       (identifier, subject, name, number, now()))
            db.execute("INSERT INTO drive_meta VALUES('generation',1) ON CONFLICT(key) DO UPDATE SET value=value+1")
        return self.drive_device(identifier)

    def drive_device(self, identifier):
        with self.connect() as db:
            row = db.execute("""SELECT d.*, p.number AS person FROM drive_devices d
                JOIN drive_people p ON p.subject=d.subject WHERE d.id=?""", (identifier,)).fetchone()
        return dict(row) if row else None

    def drive_devices(self, subject=None, include_revoked=True):
        query = "SELECT d.*, p.number AS person FROM drive_devices d JOIN drive_people p ON p.subject=d.subject"
        clauses, values = [], []
        if subject is not None:
            clauses.append("d.subject=?")
            values.append(subject)
        if not include_revoked:
            clauses.append("d.revoked=0")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with self.connect() as db:
            return [dict(row) for row in db.execute(query + " ORDER BY d.number", values)]

    def drive_people(self):
        """People with at least one unrevoked device; only they need file-server access."""
        with self.connect() as db:
            return [dict(row) for row in db.execute("""SELECT subject, number FROM drive_people WHERE subject IN
                (SELECT subject FROM drive_devices WHERE revoked=0) ORDER BY number""")]

    def revoke_drive_device(self, identifier):
        with self.connect() as db:
            changed = db.execute("UPDATE drive_devices SET revoked=1 WHERE id=? AND revoked=0",
                                 (identifier,)).rowcount
            if changed:
                db.execute("UPDATE drive_meta SET value=value+1 WHERE key='generation'")
            return changed > 0

    def revoke_unconfirmed_drive_devices(self):
        """Devices whose enrolment never completed (for example after a restart)."""
        with self.connect() as db:
            rows = [row["number"] for row in db.execute(
                "SELECT number FROM drive_devices WHERE revoked=0 AND confirmed=0")]
            if rows:
                db.execute("UPDATE drive_devices SET revoked=1 WHERE revoked=0 AND confirmed=0")
                db.execute("UPDATE drive_meta SET value=value+1 WHERE key='generation'")
        return rows

    def workspace_runtime(self, issuer, subject, profile="wiki", *, create=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM workspace_runtimes WHERE issuer=? AND subject=? AND profile=?",
                             (issuer, subject, profile)).fetchone()
            if row is None and create:
                number = db.execute("INSERT INTO workspace_runtimes(issuer,subject,profile,created) VALUES(?,?,?,?)",
                                    (issuer, subject, profile, now())).lastrowid
                row = db.execute("SELECT * FROM workspace_runtimes WHERE number=?", (number,)).fetchone()
        return dict(row) if row else None

    def workspace_runtime_number(self, number):
        with self.connect() as db:
            row = db.execute("SELECT * FROM workspace_runtimes WHERE number=?", (number,)).fetchone()
        return dict(row) if row else None

    def workspace_runtimes(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM workspace_runtimes ORDER BY number")]

    def workspace_session(self, identifier):
        with self.connect() as db:
            row = db.execute("SELECT * FROM workspace_sessions WHERE id=?", (identifier,)).fetchone()
        return dict(row) if row else None

    def workspace_sessions(self, *, issuer=None, subject=None, runtime=None, wiki=None, state=None):
        clauses, values = [], []
        for column, value in (("issuer", issuer), ("subject", subject), ("runtime", runtime), ("wiki", wiki),
                              ("state", state)):
            if value is not None:
                clauses.append(column + "=?")
                values.append(value)
        query = "SELECT * FROM workspace_sessions" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        with self.connect() as db:
            return [dict(row) for row in db.execute(query + " ORDER BY created DESC,id", values)]

    def add_workspace_session(self, identifier, issuer, subject, wiki, runtime):
        try:
            with self.connect() as db:
                db.execute("INSERT INTO workspace_sessions(id,issuer,subject,wiki,runtime,state,created) "
                           "VALUES(?,?,?,?,?,'active',?)", (identifier, issuer, subject, wiki, runtime, now()))
        except sqlite3.IntegrityError:
            raise AccessConflict("This wiki already has an open workspace session.") from None
        return self.workspace_session(identifier)

    def set_workspace_session(self, identifier, **values):
        if not set(values) <= {"state", "stopped_generation", "closed"}:
            raise ValueError("Unsupported workspace session field.")
        try:
            with self.connect() as db:
                db.execute("UPDATE workspace_sessions SET " + ",".join(name + "=?" for name in values)
                           + " WHERE id=?", (*values.values(), identifier))
        except sqlite3.IntegrityError:
            raise AccessConflict("This wiki already has an open workspace session.") from None

    def workspace_transition(self, runtime, modes, *, hold=False, rotate=False, reset=False, activate=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = dict(db.execute("SELECT * FROM workspace_runtimes WHERE number=?", (runtime,)).fetchone())
            current = {item["id"]: item["mode"] for item in db.execute(
                "SELECT id,mode FROM workspace_sessions WHERE runtime=? AND mode IS NOT NULL", (runtime,))}
            target = {key: mode for key, mode in {**current, **modes}.items() if mode is not None}
            state = "running" if target and not hold else "stopped"
            result = {"runtime": row, "changed": False, "account": None, "retired": None}
            if target == current and row["state"] == state and not rotate:
                return result
            for key in {*current, *modes}:
                db.execute("UPDATE workspace_sessions SET mode=? WHERE id=? AND runtime=?",
                           (target.get(key), key, runtime))
            epoch, account = row["epoch"], row["account"]
            growth = (not rotate and row["state"] == "running" == state
                      and all(target.get(key) == mode for key, mode in current.items()))
            if not growth:
                previous_epoch = epoch
                pending = db.execute("SELECT * FROM workspace_resets WHERE runtime=?", (runtime,)).fetchone()
                if activate and (not pending or pending["epoch"] != epoch or pending["phase"] != "ready"):
                    raise ValueError("An epoch can activate only after its durable reset is ready.")
                if not activate:
                    epoch += 1
                retired = db.execute("SELECT number FROM workspace_accounts WHERE runtime=? AND retired=0",
                                     (runtime,)).fetchone()
                if retired:
                    db.execute("UPDATE workspace_accounts SET retired=1 WHERE number=?", (retired["number"],))
                    result["retired"] = retired["number"]
                account = None
                if state == "running":
                    account = db.execute("INSERT INTO workspace_accounts(runtime,epoch) VALUES(?,?)",
                                         (runtime, epoch)).lastrowid
                    result["account"] = account
                db.execute("UPDATE workspace_runtimes SET state=?,epoch=?,account=? WHERE number=?",
                           (state, epoch, account, runtime))
                if reset:
                    if pending and pending["phase"] != "active":
                        progress = json.loads(pending["steps"])
                        if not progress["archived"] and not progress["materialized"]:
                            # A stopped intermediate epoch never replaced the old buffers.
                            previous_epoch = pending["previous_epoch"]
                    scope = db.execute("SELECT * FROM workspace_epoch_scopes WHERE runtime=? AND epoch=?",
                                       (runtime, previous_epoch)).fetchone()
                    prior = dict(scope) if scope else None
                    db.execute("INSERT OR REPLACE INTO workspace_resets VALUES(?,?,?,?,?,?,?)",
                               (runtime, epoch, previous_epoch, json.dumps(prior), "fence_pending",
                                json.dumps(target, sort_keys=True), json.dumps({"archived": [], "materialized": []})))
                elif activate:
                    db.execute("UPDATE workspace_resets SET phase='active' WHERE runtime=?", (runtime,))
            db.execute("UPDATE workspace_sessions SET epoch=? WHERE runtime=? AND mode IS NOT NULL", (epoch, runtime))
            result["runtime"] = dict(db.execute("SELECT * FROM workspace_runtimes WHERE number=?",
                                                (runtime,)).fetchone())
            result["changed"] = True
        return result

    def workspace_scope(self, runtime, epoch):
        with self.connect() as db:
            row = db.execute("SELECT * FROM workspace_epoch_scopes WHERE runtime=? AND epoch=?",
                             (runtime, epoch)).fetchone()
        if row:
            result = dict(row)
            result["wikis"] = json.loads(result["wikis"])
            return result
        return None

    def workspace_exposure(self, runtime, epoch, wiki):
        """Commit conservative provenance and intent BEFORE any filesystem exposure."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = db.execute("SELECT * FROM workspace_runtimes WHERE number=?", (runtime,)).fetchone()
            if not owner or owner["epoch"] != epoch:
                raise ValueError("The exposure epoch is no longer current.")
            scope = db.execute("SELECT * FROM workspace_epoch_scopes WHERE runtime=? AND epoch=?",
                               (runtime, epoch)).fetchone()
            if scope and scope["complete"]:
                raise ValueError("A sealed historical epoch cannot expose another wiki.")
            wikis = set(json.loads(scope["wikis"])) if scope else set()
            revision = scope["revision"] if scope else 0
            revision += int(wiki not in wikis)
            wikis.add(wiki)
            db.execute("INSERT OR REPLACE INTO workspace_epoch_scopes VALUES(?,?,?,?,?,?,0)",
                       (runtime, epoch, owner["issuer"], owner["subject"], json.dumps(sorted(wikis)), revision))
            db.execute("INSERT OR REPLACE INTO workspace_exposures VALUES(?,?,?,'pending')", (runtime, epoch, wiki))

    def workspace_exposed(self, runtime, epoch, wiki):
        with self.connect() as db:
            db.execute("UPDATE workspace_exposures SET phase='applied' WHERE runtime=? AND epoch=? AND wiki=?",
                       (runtime, epoch, wiki))

    def seal_workspace_scope(self, runtime, epoch):
        """Caller has proved writer/engine/CIFS closure; unresolved exposure stays in the union."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE workspace_exposures SET phase='fenced' WHERE runtime=? AND epoch=?", (runtime, epoch))
            db.execute("UPDATE workspace_epoch_scopes SET complete=1 WHERE runtime=? AND epoch=?", (runtime, epoch))

    def workspace_reset(self, runtime):
        with self.connect() as db:
            row = db.execute("SELECT * FROM workspace_resets WHERE runtime=?", (runtime,)).fetchone()
        if row:
            result = dict(row)
            for key in ("prior_scope", "targets", "steps"):
                result[key] = json.loads(result[key])
            return result
        return None

    def checkpoint_workspace_reset(self, runtime, epoch, phase, steps):
        with self.connect() as db:
            changed = db.execute("UPDATE workspace_resets SET phase=?,steps=? WHERE runtime=? AND epoch=?",
                                 (phase, json.dumps(steps, sort_keys=True), runtime, epoch)).rowcount
            if not changed:
                raise ValueError("The workspace reset was superseded.")

    def bind_workspace_turn(self, runtime, session, conversation, turn, acceptance):
        encoded = json.dumps(acceptance, sort_keys=True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM workspace_control_turns WHERE turn=?", (turn,)).fetchone()
            expected = (runtime, session, conversation, encoded)
            if row and tuple(row[k] for k in ("runtime", "session", "conversation", "acceptance")) != expected:
                raise ValueError("Conversation turn provenance changed.")
            if not row:
                db.execute("INSERT INTO workspace_control_turns VALUES(?,?,?,?,?)", (turn, *expected))

    def workspace_conversation(self, conversation, runtime, session):
        with self.connect() as db:
            row = db.execute("SELECT epoch FROM workspace_control_conversations "
                             "WHERE conversation=? AND runtime=? AND session=?",
                             (conversation, runtime, session)).fetchone()
        return row["epoch"] if row else None

    def bind_workspace_conversation(self, conversation, runtime, session, epoch):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM workspace_control_conversations WHERE conversation=?",
                             (conversation,)).fetchone()
            if row and (row["runtime"], row["session"], row["epoch"]) != (runtime, session, epoch):
                raise ValueError("Conversation provenance changed.")
            if not row:
                db.execute("INSERT INTO workspace_control_conversations VALUES(?,?,?,?)",
                           (conversation, runtime, session, epoch))

    def issue_workspace_desired(self, runtime, issued_at, expires_at):
        with self.connect() as db:
            db.execute("UPDATE workspace_runtimes SET generation=generation+1,issued_at=?,expires_at=? WHERE number=?",
                       (issued_at, expires_at, runtime))
            return dict(db.execute("SELECT * FROM workspace_runtimes WHERE number=?", (runtime,)).fetchone())

    def workspace_accounts(self, runtime=None):
        query, values = "SELECT * FROM workspace_accounts", ()
        if runtime is not None:
            query, values = query + " WHERE runtime=?", (runtime,)
        with self.connect() as db:
            return [dict(row) for row in db.execute(query + " ORDER BY number", values)]

    def retire_workspace_accounts(self, generation):
        with self.connect() as db:
            db.execute("UPDATE workspace_accounts SET retired_generation=? "
                       "WHERE retired=1 AND retired_generation IS NULL", (generation,))

    def close_workspace_account(self, number):
        with self.connect() as db:
            db.execute("UPDATE workspace_accounts SET closed=? WHERE number=? AND retired=1 AND closed IS NULL",
                       (now(), number))

    def drive_observed(self, number, *, confirmed=None, seen=False):
        with self.connect() as db:
            if confirmed is not None:
                db.execute("UPDATE drive_devices SET confirmed=? WHERE number=?", (int(confirmed), number))
            if seen:
                db.execute("UPDATE drive_devices SET last_seen=? WHERE number=?", (now(), number))

    def add_upload_link(self, token, grant, issued):
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with self.connect() as db:
            db.execute("DELETE FROM upload_links WHERE expires<=?", (issued,))
            db.execute("INSERT INTO upload_links(token_hash,subject,wiki,filename,instructions,submission_id,client_id,"
                       "expires) VALUES(?,?,?,?,?,?,?,?)",
                       (token_hash, grant.subject, grant.wiki, grant.filename,
                        grant.instructions, grant.submission_id, grant.client_id, grant.expires))
            if grant.folder is not None:
                db.execute("INSERT INTO upload_link_folders(token_hash,folder) VALUES(?,?)", (token_hash, grant.folder))

    def upload_link(self, token):
        with self.connect() as db:
            row = db.execute("SELECT subject,wiki,filename,instructions,submission_id,client_id,expires,folder "
                             "FROM upload_links LEFT JOIN upload_link_folders USING(token_hash) WHERE token_hash=?",
                             (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
            return UploadGrant(**dict(row)) if row else None

    def recover(self):
        with self.connect() as db:
            db.execute("UPDATE jobs SET status='uncertain',error=?,updated=? WHERE status='publishing'",
                       ("Publication was interrupted. Checking accepted Git history is required.", now()))
            db.execute(
                "UPDATE jobs SET status='interrupted', error=? || CASE WHEN kind IN ('ingest','maintenance') "
                "THEN ' Resubmit with a new submission ID.' ELSE '' END, updated=? "
                "WHERE status IN ('queued','running')",
                ("Server restarted. Inspect this job before resubmitting.", now()),
            )
            # No push can start before its candidate is durably recorded. These
            # interrupted intents therefore have no accepted Git half to finish.
            db.execute("UPDATE rename_intents SET status='failed' WHERE status='pending' AND job IN "
                       "(SELECT id FROM jobs WHERE candidate_revision IS NULL "
                       "AND status IN ('interrupted','failed'))")

    def uncertain_publications(self, limit=25, after=None):
        with self.connect() as db:
            if after is None:
                rows = db.execute(
                    "SELECT id, wiki, updated FROM jobs "
                    "WHERE status='uncertain' AND candidate_revision IS NOT NULL "
                    "ORDER BY updated ASC, id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                updated, job_id = after
                rows = db.execute(
                    "SELECT id, wiki, updated FROM jobs "
                    "WHERE status='uncertain' AND candidate_revision IS NOT NULL "
                    "AND (updated > ? OR (updated = ? AND id > ?)) "
                    "ORDER BY updated ASC, id ASC LIMIT ?",
                    (updated, updated, job_id, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def wiki(self, slug):
        with self.connect() as db:
            row = db.execute("SELECT * FROM wikis WHERE slug=?", (slug,)).fetchone()
        return dict(row) if row else None

    def list_wikis(self, subject):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT wikis.* FROM wikis WHERE owner=? OR slug IN "
                "(SELECT wiki FROM grants WHERE subject=? AND role!='none' AND pending=0) ORDER BY slug",
                (subject, subject),
            )]

    def list_snapshot(self, subject):
        """Read catalog state needed to authorize and label a viewer's wikis in one connection."""
        with self.connect() as db:
            agent = None
            if subject and subject.startswith("agent:"):
                row = db.execute("SELECT id,owner,revoked FROM agents WHERE id=?", (subject,)).fetchone()
                agent = dict(row) if row else None
            candidates = [dict(row) for row in db.execute(
                "SELECT wikis.* FROM wikis WHERE owner=? OR slug IN "
                "(SELECT wiki FROM grants WHERE subject=? AND role!='none' AND pending=0) ORDER BY slug",
                (subject, subject),
            )] if subject else []
            slugs = [row["slug"] for row in candidates]
            resolved = set()
            ownership_pending = set()
            grants_by_wiki = {slug: [] for slug in slugs}
            for chunk in _chunked(slugs):
                placeholders = ",".join("?" * len(chunk))
                resolved.update(
                    row["name"] for row in db.execute(
                        f"SELECT n.name FROM wiki_names n JOIN wiki_identities i ON i.slug=n.wiki "
                        f"WHERE n.name IN ({placeholders}) AND i.purged_at IS NULL",
                        chunk,
                    )
                )
                ownership_pending.update(
                    row["wiki"] for row in db.execute(
                        f"SELECT wiki FROM ownership_operations WHERE status='pending' AND wiki IN ({placeholders})",
                        chunk,
                    )
                )
                for row in db.execute(
                    f"SELECT wiki,subject,role,pending,updated FROM grants WHERE wiki IN ({placeholders}) "
                    f"AND (role!='none' OR pending=1) ORDER BY subject",
                    chunk,
                ):
                    grants_by_wiki[row["wiki"]].append(dict(row))
            subjects = set()
            if subject:
                subjects.add(subject)
            if agent:
                subjects.add(agent["owner"])
            for wiki_grants in grants_by_wiki.values():
                for grant in wiki_grants:
                    subjects.add(grant["subject"])
            user_statuses = {}
            for chunk in _chunked(sorted(subjects)):
                placeholders = ",".join("?" * len(chunk))
                for row in db.execute(
                    f"SELECT subject,suspended,pending FROM user_status WHERE subject IN ({placeholders})",
                    chunk,
                ):
                    user_statuses[row["subject"]] = {
                        "suspended": bool(row["suspended"]),
                        "pending": bool(row["pending"]),
                    }
            owners = sorted({row["owner"] for row in candidates})
            owner_profiles = {}
            for chunk in _chunked(owners):
                placeholders = ",".join("?" * len(chunk))
                for row in db.execute(
                    f"SELECT subject,name FROM owner_profiles WHERE subject IN ({placeholders})",
                    chunk,
                ):
                    owner_profiles[row["subject"]] = row["name"]
        return {
            "viewer": subject,
            "agent": agent,
            "wikis": candidates,
            "resolved": resolved,
            "ownership_pending": ownership_pending,
            "grants": grants_by_wiki,
            "user_statuses": user_statuses,
            "owner_profiles": owner_profiles,
        }

    def role(self, subject, slug):
        with self.connect() as db:
            row = db.execute(
                "SELECT role FROM grants WHERE wiki=? AND subject=? AND role!='none' AND pending=0",
                (slug, subject),
            ).fetchone()
        return row["role"] if row else None

    def grants(self, slug):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT subject,role,pending,updated FROM grants WHERE wiki=? "
                "AND (role!='none' OR pending=1) ORDER BY subject", (slug,),
            )]

    def set_grant(self, slug, subject, role):
        with self.connect() as db:
            db.execute(
                "INSERT INTO grants(wiki,subject,role,pending,updated) VALUES(?,?,?,1,?) "
                "ON CONFLICT(wiki,subject) DO UPDATE SET role=excluded.role,pending=1,updated=excluded.updated",
                (slug, subject, role, now()),
            )

    def projected(self, slug, subject):
        with self.connect() as db:
            db.execute("DELETE FROM grants WHERE wiki=? AND subject=? AND role='none'", (slug, subject))
            db.execute("UPDATE grants SET pending=0 WHERE wiki=? AND subject=?", (slug, subject))

    def access_version(self, slug):
        with self.connect() as db:
            row = db.execute("SELECT version FROM access_versions WHERE wiki=?", (slug,)).fetchone()
        return row["version"] if row else 0

    def access_operation(self, identifier):
        with self.connect() as db:
            row = db.execute("SELECT * FROM access_operations WHERE id=?", (identifier,)).fetchone()
        return dict(row) if row else None

    def access_activity(self, slug, limit=50):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM access_operations WHERE wiki=? ORDER BY created DESC,id DESC LIMIT ?", (slug, limit))]

    def begin_share(self, slug, actor, subject, role, identifier, expected=None, retry=False):
        """Journal intent and its fail-closed grant atomically, including legacy API writes."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM access_operations WHERE id=?", (identifier,)).fetchone()
            if existing:
                if any(existing[k] != v for k, v in
                       (("wiki", slug), ("subject", subject), ("role", role))):
                    raise AccessConflict("This operation identifier belongs to another change.")
                if not retry:
                    return dict(existing), False
                if existing["status"] == "completed":
                    return dict(existing), False
                if existing["status"] != "pending":
                    raise AccessConflict("A newer change replaced this operation. Reload access before editing.")
            elif retry:
                raise AccessConflict("This operation does not exist. Reload access before editing.")
            version = db.execute("SELECT version FROM access_versions WHERE wiki=?", (slug,)).fetchone()
            if expected is not None and expected != (version["version"] if version else 0):
                raise AccessConflict(
                    "Access changed since this page was loaded. Review the current access and try again.")
            if existing:
                return dict(existing), True
            previous = db.execute("SELECT role FROM grants WHERE wiki=? AND subject=?", (slug, subject)).fetchone()
            stamp = now()
            db.execute("UPDATE access_operations SET status='superseded',updated=? "
                       "WHERE wiki=? AND subject=? AND status='pending'", (stamp, slug, subject))
            db.execute("""INSERT INTO access_operations
                (id,wiki,actor,subject,before_role,role,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
                       (identifier, slug, actor, subject, previous["role"] if previous else None,
                        role, "pending", stamp, stamp))
            db.execute("INSERT INTO grants(wiki,subject,role,pending,updated) VALUES(?,?,?,1,?) "
                       "ON CONFLICT(wiki,subject) DO UPDATE SET role=excluded.role,pending=1,updated=excluded.updated",
                       (slug, subject, role, stamp))
            db.execute("INSERT INTO access_versions VALUES(?,1) ON CONFLICT(wiki) DO UPDATE SET version=version+1",
                       (slug,))
            return dict(db.execute("SELECT * FROM access_operations WHERE id=?", (identifier,)).fetchone()), True

    def complete_share(self, slug, subject, identifier):
        with self.connect() as db:
            db.execute("DELETE FROM grants WHERE wiki=? AND subject=? AND role='none'", (slug, subject))
            db.execute("UPDATE grants SET pending=0 WHERE wiki=? AND subject=?", (slug, subject))
            db.execute("UPDATE access_operations SET status='completed',updated=? WHERE id=?", (now(), identifier))
            db.execute("UPDATE access_versions SET version=version+1 WHERE wiki=?", (slug,))

    def add_agent(self, identifier, owner, name, token):
        with self.connect() as db:
            db.execute("INSERT INTO agents(id,owner,name,token_hash,created) VALUES(?,?,?,?,?)",
                       (identifier, owner, name, hashlib.sha256(token.encode()).hexdigest(), now()))

    def agent(self, identifier):
        with self.connect() as db:
            row = db.execute(
                "SELECT id,owner,name,purpose,last_seen,revoked,revocation_pending,created FROM agents WHERE id=?",
                (identifier,),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["pending"] = bool(result.pop("revocation_pending"))
        binding = self.workload_binding(identifier)
        if binding:
            result["workload"] = binding
        return result

    def add_workload_agent(self, identifier, owner, name, issuer, client_id, subject):
        with self.connect() as db:
            # No local bearer exists for a workload. This cannot match a SHA-256
            # credential hash, including after a rollback to a key-only release.
            db.execute("INSERT INTO agents(id,owner,name,token_hash,created) VALUES(?,?,?,?,?)",
                       (identifier, owner, name, "workload:" + identifier, now()))
            db.execute("INSERT INTO agent_workloads(agent,issuer,client_id,subject) VALUES(?,?,?,?)",
                       (identifier, issuer, client_id, subject))

    def workload_binding(self, identifier):
        with self.connect() as db:
            row = db.execute("SELECT issuer,client_id,subject FROM agent_workloads WHERE agent=?",
                             (identifier,)).fetchone()
        return dict(row) if row else None

    def workload_agent(self, issuer, client_id, subject):
        with self.connect() as db:
            row = db.execute("""SELECT a.id FROM agent_workloads w JOIN agents a ON a.id=w.agent
                WHERE w.issuer=? AND w.client_id=? AND w.subject=? AND a.revoked=0""",
                             (issuer, client_id, subject)).fetchone()
        return row["id"] if row else None

    def is_workload_client(self, issuer, client_id):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM agent_workloads WHERE issuer=? AND client_id=?",
                              (issuer, client_id)).fetchone() is not None

    def token_agent(self, token):
        with self.connect() as db:
            row = db.execute("SELECT id FROM agents WHERE token_hash=? AND revoked=0",
                             (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        return row["id"] if row else None

    def agents(self, owner):
        with self.connect() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT id,owner,name,purpose,last_seen,revoked,revocation_pending,created "
                "FROM agents WHERE owner=? ORDER BY created,id",
                (owner,),
            )]
        for row in rows:
            row["pending"] = bool(row.pop("revocation_pending"))
            binding = self.workload_binding(row["id"])
            if binding:
                row["workload"] = binding
        return rows

    def update_agent(self, owner, identifier, name, purpose):
        with self.connect() as db:
            return db.execute("UPDATE agents SET name=?,purpose=? WHERE owner=? AND id=?",
                              (name, purpose, owner, identifier)).rowcount > 0

    def observe_actor(self, subject, client_id, transport="oauth"):
        stamp = now()
        cutoff = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        with self.connect() as db:
            if subject.startswith("agent:"):
                db.execute("UPDATE agents SET last_seen=? WHERE id=? AND revoked=0 "
                           "AND (last_seen IS NULL OR last_seen<?)", (stamp, subject, cutoff))
            else:
                db.execute("""INSERT INTO observed_apps VALUES(?,?,?,?,?)
                    ON CONFLICT(subject,client_id,transport) DO UPDATE SET last_seen=excluded.last_seen
                    WHERE observed_apps.last_seen<?""", (subject, client_id, transport, stamp, stamp, cutoff))

    def observed_apps(self, subject):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT client_id,transport,first_seen,last_seen FROM observed_apps WHERE subject=? "
                "ORDER BY last_seen DESC,client_id", (subject,))]

    def revoke_agent(self, owner, identifier):
        with self.connect() as db:
            return db.execute(
                "UPDATE agents SET revoked=1, revocation_pending=1 WHERE owner=? AND id=?",
                (owner, identifier),
            ).rowcount > 0

    def agent_revocation_projected(self, owner, identifier):
        with self.connect() as db:
            db.execute(
                "UPDATE agents SET revocation_pending=0 WHERE owner=? AND id=? AND revoked=1",
                (owner, identifier),
            )

    def resolve_name(self, name):
        """Lookup only. Callers must authorize before exposing any metadata."""
        aliases.validate_slug(name)
        with self.connect() as db:
            row = db.execute("""SELECT n.wiki FROM wiki_names n JOIN wiki_identities i ON i.slug=n.wiki
                JOIN wikis w ON w.slug=i.slug WHERE n.name=? AND i.purged_at IS NULL""", (name,)).fetchone()
        return row["wiki"] if row else None

    def name_reserved(self, name):
        with self.connect() as db:
            return (db.execute("SELECT 1 FROM wiki_names WHERE name=?", (name,)).fetchone() is not None
                    or db.execute("SELECT 1 FROM wiki_name_reservations WHERE name=?", (name,)).fetchone() is not None)

    @staticmethod
    def _check_name_available(db, name):
        if (db.execute("SELECT 1 FROM wiki_names WHERE name=?", (name,)).fetchone()
                or db.execute("SELECT 1 FROM wiki_name_reservations WHERE name=?", (name,)).fetchone()):
            raise AccessConflict(aliases.UNAVAILABLE)

    def check_name_available(self, name):
        with self.connect() as db:
            self._check_name_available(db, name)

    @staticmethod
    def reserve_name(db, name):
        """#49 names-only reservation hook; idempotent, with no retargeting."""
        aliases.validate_slug(name)
        db.execute("INSERT OR IGNORE INTO wiki_name_reservations(name) VALUES(?)", (name,))

    @classmethod
    def reserve_purged_names(cls, db, slug):
        """#49 finish_purge hook: preserve every alias in the same final transaction."""
        for row in db.execute("SELECT name FROM wiki_names WHERE wiki=?", (slug,)).fetchall():
            cls.reserve_name(db, row['name'])
        cls.reserve_name(db, slug)
        aliases.preserve_purged_names(db, slug, now())

    @staticmethod
    def _claim_creation(db, slug, actor, owner, title, purpose):
        existing = db.execute("SELECT * FROM wiki_creation_claims WHERE wiki=?", (slug,)).fetchone()
        inputs = {"wiki": slug, "actor": actor, "owner": owner, "title": title, "purpose": purpose}
        if existing:
            if existing['retired_at'] or any(existing[key] != value for key, value in inputs.items()):
                raise AccessConflict(aliases.UNAVAILABLE)
            return dict(existing)
        aliases.reserve_identity(db, slug)
        db.execute("INSERT INTO wiki_creation_claims(wiki,actor,owner,title,purpose,created) VALUES(?,?,?,?,?,?)",
                   (slug, actor, owner, title, purpose, now()))
        return dict(db.execute("SELECT * FROM wiki_creation_claims WHERE wiki=?", (slug,)).fetchone())

    def claim_creation(self, slug, actor, owner, title, purpose):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            claim = self._claim_creation(db, slug, actor, owner, title, purpose)
            aliases.preserve_starter_skip(db, owner)
            return claim

    def starter_wiki(self, subject):
        with self.connect() as db:
            row = db.execute("SELECT wiki FROM starter_wikis WHERE subject_hash=?",
                             (hashlib.sha256(subject.encode()).hexdigest(),)).fetchone()
        return dict(row) if row else None

    def claim_starter_wiki(self, subject, title, purpose):
        """Decide once and reserve the creation identity in the same transaction."""
        key = hashlib.sha256(subject.encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT wiki FROM starter_wikis WHERE subject_hash=?", (key,)).fetchone()
            if row:
                return dict(row), None
            owned = (db.execute("SELECT 1 FROM wikis WHERE owner=?", (subject,)).fetchone()
                     or db.execute("SELECT 1 FROM wiki_creation_claims WHERE owner=?", (subject,)).fetchone()
                     or db.execute("SELECT 1 FROM ownership_operations WHERE previous_owner=? AND status='completed'",
                                   (subject,)).fetchone()
                     or db.execute("SELECT 1 FROM purge_tombstones WHERE owner_hash=?", (key,)).fetchone())
            claim = None
            slug = None
            if not owned:
                while True:
                    slug = "general-" + uuid4().hex
                    if not (db.execute("SELECT 1 FROM wiki_names WHERE name=?", (slug,)).fetchone()
                            or db.execute("SELECT 1 FROM wiki_name_reservations WHERE name=?", (slug,)).fetchone()):
                        break
                claim = self._claim_creation(db, slug, subject, subject, title, purpose)
            db.execute("INSERT INTO starter_wikis VALUES(?,?)", (key, slug))
            return {"wiki": slug}, claim

    def creation_claims(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute('SELECT * FROM wiki_creation_claims ORDER BY created,wiki')]

    def creation_claim(self, slug):
        with self.connect() as db:
            row = db.execute('SELECT * FROM wiki_creation_claims WHERE wiki=?', (slug,)).fetchone()
            return dict(row) if row else None

    def creation_backend(self, slug, storage, outcome, repo_id=None):
        """Journal before mutation, and retain an actually observed ID before auth rechecks."""
        if ((outcome == 'observed' and (type(repo_id) is not int or repo_id <= 0))
                or (outcome != 'observed' and repo_id is not None)):
            raise AccessConflict('Backend repository identity is unconfirmed.')
        with self.connect() as db:
            updated = db.execute("UPDATE wiki_creation_claims SET repo_owner=?,backend_outcome=?,repo_id=? "
                                 "WHERE wiki=? AND retired_at IS NULL", (storage, outcome, repo_id, slug))
            if not updated.rowcount:
                raise AccessConflict('Creation attempt is unavailable for backend work.')
            return dict(db.execute('SELECT * FROM wiki_creation_claims WHERE wiki=?', (slug,)).fetchone())

    def retire_creation(self, slug):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE wiki_creation_claims SET retired_at=COALESCE(retired_at,?),title='',purpose='',actor='' "
                       "WHERE wiki=?", (now(), slug))
            return dict(db.execute('SELECT * FROM wiki_creation_claims WHERE wiki=?', (slug,)).fetchone())

    def add_wiki(self, slug, title, subject, repo_owner, repo_id, *, claim=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if claim is None:
                aliases.reserve_identity(db, slug)
            else:
                retained = db.execute("SELECT * FROM wiki_creation_claims WHERE wiki=?", (slug,)).fetchone()
                identity = db.execute("SELECT purged_at FROM wiki_identities WHERE slug=?", (slug,)).fetchone()
                if (not retained or retained['retired_at'] or dict(retained) != claim
                        or not identity or identity['purged_at'] is not None
                        or (retained['repo_id'] is not None
                            and (retained['repo_owner'], retained['repo_id']) != (repo_owner, repo_id))
                        or (claim['wiki'], claim['title'], claim['owner']) != (slug, title, subject)):
                    raise AccessConflict(aliases.UNAVAILABLE)
            db.execute(
                "INSERT INTO wikis(slug,title,owner,repo_owner,repo_id,created,short_name) VALUES(?,?,?,?,?,?,?)",
                (slug, title, subject, repo_owner, repo_id, now(), slug),
            )
            aliases.preserve_starter_skip(db, subject)
            db.execute("DELETE FROM wiki_creation_claims WHERE wiki=?", (slug,))

    def change_short_name(self, slug, actor, name, expected_name, expected_version):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return aliases.change(db, slug, actor, name, expected_name, expected_version, now())

    def ready(self, slug):
        with self.connect() as db:
            db.execute("UPDATE wikis SET status='ready' WHERE slug=?", (slug,))

    def begin_trash(self, slug):
        """Keep the original deadline on every retry, and fence publication atomically."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            wiki = db.execute("SELECT * FROM wikis WHERE slug=?", (slug,)).fetchone()
            if wiki["status"] in {"trashing", "trashed"}:
                return
            if (wiki["status"] not in {"ready", "archived", "initializing"}
                    or db.execute("SELECT 1 FROM ownership_operations WHERE wiki=? AND status='pending'",
                                  (slug,)).fetchone()
                    or db.execute("SELECT 1 FROM rename_intents WHERE wiki=? AND status='pending'",
                                  (slug,)).fetchone()
                    or db.execute("SELECT 1 FROM jobs WHERE wiki=? AND kind='rename' "
                                  "AND status IN ('queued','running','publishing','uncertain')", (slug,)).fetchone()):
                raise AccessConflict("Finish the pending import, rename, ownership or lifecycle operation first.")
            deadline = (datetime.now(UTC) + timedelta(days=30)).isoformat()
            db.execute("UPDATE wikis SET previous_status=status,status='trashing',purge_at=?,trash_sealed=0 "
                       "WHERE slug=?", (deadline, slug))
            db.execute("UPDATE jobs SET status='interrupted',error=? || CASE WHEN kind IN ('ingest','maintenance') "
                       "THEN ' Resubmit with a new submission ID.' ELSE '' END,updated=? "
                       "WHERE wiki=? AND status IN ('queued','running')",
                       ("Wiki moved to Trash. Inspect this job before resubmitting after restoration.", now(), slug))
            # Preserve a possibly accepted push; never turn it into a retry.
            db.execute("UPDATE jobs SET status='uncertain',error=?,updated=? WHERE wiki=? AND status='publishing'",
                       ("Publication outcome is uncertain; inspect this job.", now(), slug))

    def lifecycle_status(self, slug, status):
        with self.connect() as db:
            db.execute("UPDATE wikis SET status=? WHERE slug=?", (status, slug))
            if status == "trashed":
                db.execute("UPDATE wikis SET trash_sealed=1 WHERE slug=?", (slug,))

    def restored(self, slug):
        with self.connect() as db:
            db.execute("UPDATE wikis SET status=previous_status,previous_status=NULL,purge_at=NULL,trash_sealed=0 "
                       "WHERE slug=? AND status='restoring'", (slug,))

    def purge_jobs(self, slug):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM jobs WHERE wiki=?", (slug,))]

    def purge_tombstone(self, slug):
        with self.connect() as db:
            row = db.execute("SELECT * FROM purge_tombstones WHERE slug=?", (slug,)).fetchone()
            return dict(row) if row else None

    def purge_cleanups(self):
        """Obligations outlive removable manifests, including after partial cleanup."""
        with self.connect() as db:
            return [{**dict(row), "storage": json.loads(row["storage"])}
                    for row in db.execute("SELECT * FROM purge_cleanup ORDER BY wiki")]

    def begin_purge_cleanup(self, slug, storage):
        """Persist the original cleanup roots and purge fence in one transaction."""
        encoded = json.dumps(storage, sort_keys=True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            wiki = db.execute("SELECT status,trash_sealed FROM wikis WHERE slug=?", (slug,)).fetchone()
            if not wiki or wiki["status"] not in {"trashed", "purging"} or not wiki["trash_sealed"]:
                raise AccessConflict("Only a fully sealed wiki in Trash can be permanently deleted.")
            row = db.execute("SELECT storage FROM purge_cleanup WHERE wiki=?", (slug,)).fetchone()
            if row and row["storage"] != encoded:
                raise AccessConflict("Restore the original purge storage configuration before retrying cleanup.")
            db.execute("INSERT INTO purge_cleanup(wiki,storage) VALUES(?,?) "
                       "ON CONFLICT(wiki) DO UPDATE SET removed=0", (slug, encoded))
            db.execute("UPDATE wikis SET status='purging' WHERE slug=?", (slug,))

    def confirm_purge_cleanup(self, slug, storage):
        with self.connect() as db:
            changed = db.execute("UPDATE purge_cleanup SET removed=1 WHERE wiki=? AND storage=?",
                                 (slug, json.dumps(storage, sort_keys=True))).rowcount
            if not changed:
                raise AccessConflict("Purge storage obligation changed before cleanup was confirmed.")

    def finish_purge(self, slug):
        """Called only after every external/local store confirmed removal."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            wiki = db.execute("SELECT * FROM wikis WHERE slug=? AND status='purging'", (slug,)).fetchone()
            if not wiki:
                raise AccessConflict("Purge is no longer pending.")
            cleanup = db.execute("SELECT removed FROM purge_cleanup WHERE wiki=?", (slug,)).fetchone()
            if not cleanup or not cleanup["removed"]:
                raise AccessConflict("Original purge storage removal has not been confirmed.")
            self.reserve_purged_names(db, slug)
            db.execute("INSERT OR REPLACE INTO purge_tombstones VALUES(?,?,?)",
                       (slug, hashlib.sha256(wiki["owner"].encode()).hexdigest(), now()))
            # Retain prior owners' once-only decisions before removing transfer history.
            for row in db.execute("SELECT DISTINCT previous_owner FROM ownership_operations "
                                  "WHERE wiki=? AND status='completed'", (slug,)).fetchall():
                aliases.preserve_starter_skip(db, row["previous_owner"])
            for table in ("rename_intents", "ownership_operations", "access_operations", "access_versions",
                          "grants", "jobs", "drive_drops", "upload_links", "purge_cleanup"):
                db.execute(f"DELETE FROM {table} WHERE wiki=?", (slug,))
            db.execute("DELETE FROM copy_settings WHERE kind='wiki' AND key=?", (slug,))
            db.execute("DELETE FROM wikis WHERE slug=?", (slug,))
            return True

    def archive_transition(self, slug, status):
        """Close publication and interrupt outstanding jobs in the same transaction."""
        with self.connect() as db:
            db.execute("UPDATE wikis SET status=? WHERE slug=?", (status, slug))
            db.execute(
                "UPDATE jobs SET status='interrupted',error=? || CASE WHEN kind IN ('ingest','maintenance') "
                "THEN ' Resubmit with a new submission ID.' ELSE '' END,updated=? "
                "WHERE wiki=? AND status IN ('queued','running')",
                ("Wiki archived. Inspect this job before resubmitting after reopening.", now(), slug),
            )

    def archive_projected(self, slug, archived):
        with self.connect() as db:
            db.execute("UPDATE wikis SET status=? WHERE slug=?", ("archived" if archived else "ready", slug))

    def add_job(self, job_id, wiki, subject, filename, source_path, instructions,
                submission_id=None, fingerprint=None, kind="ingest", client_id=None, placement=None, bundle_name=None,
                drive_bundle=None, drive_origin=False, on_unsupported=None):
        stamp = now()
        with self.connect() as db:
            db.execute(
                "INSERT INTO jobs(id,wiki,subject,filename,source_path,instructions,status,created,updated,"
                "submission_id,fingerprint,kind,client_id,placement,bundle_name,drive_bundle,drive_origin,"
                "on_unsupported) VALUES(?,?,?,?,?,?,'queued',?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, wiki, subject, filename, source_path, instructions, stamp, stamp,
                 submission_id, fingerprint, kind, client_id, json.dumps(placement) if placement else None,
                 bundle_name, json.dumps(drive_bundle) if drive_bundle else None, int(drive_origin),
                 on_unsupported),
            )
            if drive_origin:
                db.execute("INSERT INTO drive_ingest_usage VALUES(?,?,?)", (job_id, subject, stamp[:10]))

    def drive_ingest_count(self, subject):
        day = datetime.now(UTC).date().isoformat()
        with self.connect() as db:
            return db.execute("SELECT count(*) FROM drive_ingest_usage WHERE subject=? AND day=?",
                              (subject, day)).fetchone()[0]

    def drive_drop_phase(self, job, phase):
        with self.connect() as db:
            db.execute("UPDATE jobs SET drive_phase=? WHERE id=?", (phase, job))

    def drive_drops(self, subject, *, view=None, wiki=None):
        with self.connect() as db:
            return [(row["view_name"], row["wiki"], row["path"], json.loads(row["record"])) for row in db.execute(
                "SELECT * FROM drive_drops WHERE subject=? AND (? IS NULL OR view_name=?) AND (? IS NULL OR wiki=?) "
                "ORDER BY updated DESC, path", (subject, view, view, wiki, wiki))]

    def save_drive_drop(self, subject, view, wiki, path, record):
        with self.connect() as db:
            db.execute("INSERT INTO drive_drops VALUES(?,?,?,?,?,?,?) "
                       "ON CONFLICT(subject,view_name,wiki,path,occurrence) "
                       "DO UPDATE SET updated=excluded.updated, record=excluded.record",
                       (subject, view, wiki, path, record["occurrence"], record["updated"], json.dumps(record)))

    def prune_drive_drops(self, before):
        with self.connect() as db:
            db.execute("DELETE FROM drive_drops WHERE updated<? AND json_extract(record, '$.inactive')=1", (before,))
            db.execute("DELETE FROM drive_ingest_usage WHERE day<?", (datetime.now(UTC).date().isoformat(),))

    def record_filing(self, job_id, path, note):
        with self.connect() as db:
            db.execute("UPDATE jobs SET filed_path=?,filing_note=? WHERE id=?", (path, note, job_id))

    def record_extraction_outcome(self, job_id, extraction_status, unextracted_sources=None):
        with self.connect() as db:
            db.execute(
                "UPDATE jobs SET extraction_status=?,unextracted_sources=? WHERE id=?",
                (extraction_status, json.dumps(unextracted_sources) if unextracted_sources else None, job_id),
            )

    def submission(self, subject, wiki, identifier):
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE subject=? AND wiki=? AND submission_id=?",
                             (subject, wiki, identifier)).fetchone()
        return dict(row) if row else None

    def pending_jobs(self):
        with self.connect() as db:
            query = "SELECT count(*) FROM jobs WHERE status IN ('queued','running','publishing')"
            return db.execute(query).fetchone()[0]

    def backfill_summary(self, job_id):
        with self.connect() as db:
            rows = db.execute(
                "SELECT CASE WHEN status='failed' AND extraction_status='unsupported' THEN 'unsupported' "
                "ELSE status END, count(*) FROM jobs WHERE kind='reference-extract' "
                "AND submission_id LIKE ? GROUP BY 1",
                (f"backfill:{job_id}:%",),
            ).fetchall()
        result = dict(rows)
        return {"total": sum(result.values()), **result}

    def jobs(self, wiki, status=None, limit=50, before=None):
        query, values = "SELECT * FROM jobs WHERE wiki=?", [wiki]
        with self.connect() as db:
            if status:
                query += " AND status=?"
                values.append(status)
            if before:
                cursor = db.execute("SELECT created,id FROM jobs WHERE wiki=? AND id=?", (wiki, before)).fetchone()
                if cursor is None:
                    raise ContentError("Invalid job cursor.")
                query += " AND (created,id) < (?,?)"
                values.extend(cursor)
            return [dict(row) for row in db.execute(query + " ORDER BY created DESC,id DESC LIMIT ?",
                                                    [*values, limit])]

    def job(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def jobs_by_ids(self, job_ids):
        unique = list(dict.fromkeys(job_ids))
        if not unique:
            return {}
        found = {}
        with self.connect() as db:
            for offset in range(0, len(unique), 500):
                batch = unique[offset : offset + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(f"SELECT * FROM jobs WHERE id IN ({placeholders})", batch).fetchall()
                for row in rows:
                    found[row["id"]] = dict(row)
        return found

    def drive_jobs(self, wiki, subject):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM jobs WHERE wiki=? AND subject=? AND kind='drive-edit' "
                "ORDER BY created DESC,id DESC LIMIT 10", (wiki, subject))]

    def update_job(self, job_id, status, revision=None, error=None, candidate_revision=None, *, changed_pages=None):
        with self.connect() as db:
            db.execute(
                "UPDATE jobs SET status=?,revision=COALESCE(?,revision),candidate_revision="
                "COALESCE(?,candidate_revision),error=?,updated=?,"
                "drive_changed_pages=COALESCE(?,drive_changed_pages) WHERE id=?",
                (status, revision, candidate_revision, error, now(),
                 json.dumps(changed_pages) if changed_pages is not None else None, job_id),
            )

    def public_job(self, job_id):
        row = self.job(job_id)
        if row:
            result = {k: v for k, v in row.items()
                      if k not in ("source_path", "subject", "instructions", "fingerprint",
                                   "placement", "filed_path", "filing_note", "bundle_name", "drive_bundle",
                                   "drive_phase", "drive_origin", "drive_changed_pages",
                                   "on_unsupported", "extraction_status", "unextracted_sources")}
            if row["kind"] == "maintenance" and row["status"] == "completed" and not row["revision"]:
                result["note"] = "The run finished without changing any page."
            if row["kind"] == "ingest":
                result["placement"] = json.loads(row["placement"]) if row["placement"] else {"mode": "auto"}
                if row["status"] == "completed":
                    if row["filed_path"]:
                        result["filed_path"] = row["filed_path"]
                        if row["filing_note"]:
                            result["filing_note"] = row["filing_note"]
                    result["extraction_status"] = row["extraction_status"] or "extracted"
                    raw_changed = json.loads(row["drive_changed_pages"]) if row["drive_changed_pages"] else []
                    result["changed_pages"] = (
                        [p for p in raw_changed if isinstance(p, str)] if isinstance(raw_changed, list) else []
                    )
                    if row["unextracted_sources"]:
                        unextracted = json.loads(row["unextracted_sources"])
                        if unextracted:
                            result["unextracted_sources"] = unextracted
            if row["kind"] == "rename":
                with self.connect() as db:
                    intent = db.execute("SELECT old_title,new_title,status FROM rename_intents WHERE job=?",
                                        (job_id,)).fetchone()
                if intent:
                    result["rename"] = dict(intent)
            return result
        return None


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"
