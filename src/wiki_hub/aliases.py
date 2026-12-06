"""Permanent, direct wiki-name reservations. Helpers use the caller's transaction.

Resolution does not authorize callers or change low-level canonical storage references.
Purge integrations must call ``preserve_purged_names`` in their final transaction.
"""

import hashlib
from uuid import uuid4

from .gitstore import validate_slug

SCHEMA = 2
UNAVAILABLE = "That short name is unavailable."


class AccessConflict(ValueError):
    """The current catalog no longer matches the caller's retained intent."""


def preserve_starter_skip(db, subject):
    """Known ownership never replaces an existing once-only onboarding receipt."""
    db.execute("INSERT OR IGNORE INTO starter_wikis(subject_hash,wiki) VALUES(?,NULL)",
               (hashlib.sha256(subject.encode()).hexdigest(),))


def migrate(db):
    """Lossless single-transaction adoption; restart verifies rather than repairs."""
    db.execute("BEGIN IMMEDIATE")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1, SCHEMA):
        raise AccessConflict("Unsupported catalog schema; inspect a complete copied state before recovery.")
    if version == 0:
        # Existing partial ledgers cannot be safely inferred from live rows alone.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_names'").fetchone():
            raise AccessConflict("Incomplete name ledger; explicit copied-state reconciliation is required.")
        db.execute("CREATE TABLE wiki_identities (slug TEXT PRIMARY KEY, purged_at TEXT)")
        db.execute("CREATE TABLE wiki_names (name TEXT PRIMARY KEY, wiki TEXT NOT NULL "
                   "REFERENCES wiki_identities(slug), UNIQUE(name,wiki))")
        db.execute("""CREATE TABLE wiki_creation_claims (
            wiki TEXT PRIMARY KEY REFERENCES wiki_identities(slug), actor TEXT NOT NULL, owner TEXT NOT NULL,
            title TEXT NOT NULL, purpose TEXT NOT NULL, created TEXT NOT NULL)""")
        db.execute("ALTER TABLE wikis ADD COLUMN short_name TEXT")
        db.execute("ALTER TABLE wikis ADD COLUMN name_version INTEGER NOT NULL DEFAULT 0")
        for row in db.execute("SELECT slug FROM wikis").fetchall():
            validate_slug(row['slug'])
            reserve_identity(db, row['slug'])
        # #49 completed purges are provable canonical history. Never infer an
        # alias target from labels or from a names-only reservation.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='purge_tombstones'").fetchone():
            for row in db.execute("SELECT slug,purged_at FROM purge_tombstones").fetchall():
                validate_slug(row['slug'])
                if db.execute("SELECT 1 FROM wiki_identities WHERE slug=?", (row['slug'],)).fetchone():
                    raise AccessConflict("Conflicting purged identity; explicit reconciliation is required.")
                db.execute("INSERT INTO wiki_identities VALUES(?,?)", (row['slug'], row['purged_at']))
                db.execute("INSERT INTO wiki_names VALUES(?,?)", (row['slug'], row['slug']))
        db.execute("UPDATE wikis SET short_name=slug")
    if version in (0, 1):
        # Existing claims have unknown backend outcomes. Never infer an ID from
        # the mutable repository name, including during copied-state adoption.
        for name, declaration in {
            'repo_owner': 'TEXT', 'repo_id': 'INTEGER',
            'backend_outcome': "TEXT NOT NULL DEFAULT 'unknown'", 'retired_at': 'TEXT',
        }.items():
            db.execute(f'ALTER TABLE wiki_creation_claims ADD COLUMN {name} {declaration}')
        db.execute(f"PRAGMA user_version={SCHEMA}")
    db.execute("""CREATE TABLE IF NOT EXISTS starter_wikis (
        subject_hash TEXT PRIMARY KEY, wiki TEXT UNIQUE REFERENCES wiki_identities(slug))""")
    # Freeze all ownership known at startup before an old writer can erase it.
    # Runtime creation and transfer transactions retain newly learned ownership.
    for row in db.execute("SELECT owner AS subject FROM wikis UNION SELECT owner FROM wiki_creation_claims "
                          "UNION SELECT previous_owner FROM ownership_operations WHERE status='completed'"):
        preserve_starter_skip(db, row['subject'])
    for action in ('UPDATE', 'DELETE'):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS retain_starter_wikis_{action} BEFORE {action} ON starter_wikis "
                   "BEGIN SELECT RAISE(ABORT,'Starter onboarding decisions are permanent'); END")
    verify(db)
    # These guards also stop an old binary (which has no connection function)
    # from writing an upgraded catalog. An old DB snapshot is not a rollback.
    for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        table = row['name']
        if not table.replace('_', '').isalnum():
            raise AccessConflict("Unexpected catalog table.")
        for action in ('INSERT', 'UPDATE', 'DELETE'):
            db.execute(f'DROP TRIGGER IF EXISTS alias_guard_{table}_{action}')
            db.execute(f'CREATE TRIGGER alias_guard_{table}_{action} BEFORE {action} ON "{table}" '
                       f"BEGIN SELECT CASE WHEN wiki_name_schema()!={SCHEMA} "
                       "THEN RAISE(ABORT,'Unsupported wiki name writer') END; END")
    db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_creation_cleanup BEFORE UPDATE ON wiki_creation_claims
        WHEN NEW.wiki!=OLD.wiki OR NEW.owner!=OLD.owner
            OR (OLD.repo_id IS NOT NULL AND NEW.repo_id IS NOT OLD.repo_id)
            OR (OLD.backend_outcome IN ('repository_pending','observed') AND NEW.repo_owner IS NOT OLD.repo_owner)
            OR (OLD.retired_at IS NOT NULL AND (NEW.retired_at IS NOT OLD.retired_at
                OR NEW.title!='' OR NEW.purpose!='' OR NEW.actor!=''
                OR NEW.repo_owner IS NOT OLD.repo_owner OR NEW.repo_id IS NOT OLD.repo_id
                OR NEW.backend_outcome!=OLD.backend_outcome))
        BEGIN SELECT RAISE(ABORT,'Creation cleanup identity is immutable'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS retain_creation_cleanup BEFORE DELETE ON wiki_creation_claims
        WHEN OLD.retired_at IS NOT NULL OR NOT EXISTS (SELECT 1 FROM wikis WHERE slug=OLD.wiki)
        BEGIN SELECT RAISE(ABORT,'Unconfirmed creation cleanup must be retained'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS wiki_name_insert BEFORE INSERT ON wikis BEGIN
        SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM wiki_names n JOIN wiki_identities i ON i.slug=n.wiki
            WHERE n.name=NEW.slug AND n.wiki=NEW.slug AND i.purged_at IS NULL)
            OR NOT EXISTS (SELECT 1 FROM wiki_names WHERE name=NEW.short_name AND wiki=NEW.slug)
            OR NEW.name_version < 0 THEN RAISE(ABORT,'Invalid wiki name identity') END; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS wiki_name_update BEFORE UPDATE ON wikis BEGIN
        SELECT CASE WHEN NEW.slug!=OLD.slug OR NEW.short_name IS NULL
            OR NOT EXISTS (SELECT 1 FROM wiki_names WHERE name=NEW.short_name AND wiki=NEW.slug)
            OR EXISTS (SELECT 1 FROM wiki_identities WHERE slug=NEW.slug AND purged_at IS NOT NULL)
            OR NEW.name_version < OLD.name_version THEN RAISE(ABORT,'Invalid wiki name identity') END; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS wiki_name_delete BEFORE DELETE ON wikis BEGIN
        SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM wiki_identities WHERE slug=OLD.slug AND purged_at IS NOT NULL)
            THEN RAISE(ABORT,'Purge must preserve wiki names') END; END""")
    for table in ('wiki_names', 'wiki_identities'):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_delete BEFORE DELETE ON {table} "
                   "BEGIN SELECT RAISE(ABORT,'Wiki names are permanently reserved'); END")
    db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_wiki_names_update BEFORE UPDATE ON wiki_names
        BEGIN SELECT RAISE(ABORT,'Wiki names cannot be retargeted'); END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS immutable_identity_update BEFORE UPDATE ON wiki_identities
        WHEN NEW.slug!=OLD.slug OR (OLD.purged_at IS NOT NULL AND NEW.purged_at IS NOT OLD.purged_at)
        BEGIN SELECT RAISE(ABORT,'Wiki identities cannot be resurrected'); END""")


def verify(db):
    invalid = db.execute("""SELECT 1 FROM wikis w WHERE w.short_name IS NULL OR w.name_version<0
        OR NOT EXISTS (SELECT 1 FROM wiki_identities i WHERE i.slug=w.slug AND i.purged_at IS NULL)
        OR NOT EXISTS (SELECT 1 FROM wiki_names n WHERE n.name=w.slug AND n.wiki=w.slug)
        OR NOT EXISTS (SELECT 1 FROM wiki_names n WHERE n.name=w.short_name AND n.wiki=w.slug)
        UNION ALL SELECT 1 FROM wiki_identities i WHERE
        NOT EXISTS (SELECT 1 FROM wiki_names n WHERE n.name=i.slug AND n.wiki=i.slug)
        OR (i.purged_at IS NULL AND NOT EXISTS (SELECT 1 FROM wikis w WHERE w.slug=i.slug)
            AND NOT EXISTS (SELECT 1 FROM wiki_creation_claims c WHERE c.wiki=i.slug))
        UNION ALL SELECT 1 FROM wiki_creation_claims c JOIN wiki_identities i ON i.slug=c.wiki
        WHERE i.purged_at IS NOT NULL OR EXISTS (SELECT 1 FROM wikis w WHERE w.slug=c.wiki)
            OR (c.retired_at IS NOT NULL AND (c.title!='' OR c.purpose!='' OR c.actor!=''))
            OR (c.repo_id IS NOT NULL AND (c.repo_owner IS NULL OR c.backend_outcome!='observed'))
            OR c.backend_outcome NOT IN ('unknown','storage_pending','repository_pending','observed')
        LIMIT 1""").fetchone()
    if invalid or db.execute("PRAGMA foreign_key_check").fetchone():
        raise AccessConflict("Inconsistent name ledger; explicit copied-state reconciliation is required.")


def reserve_identity(db, slug):
    validate_slug(slug)
    if (db.execute("SELECT 1 FROM wiki_name_reservations WHERE name=?", (slug,)).fetchone()
            or db.execute("SELECT 1 FROM wiki_names WHERE name=?", (slug,)).fetchone() or db.execute(
            "SELECT 1 FROM wiki_identities WHERE slug=?", (slug,)).fetchone()):
        raise AccessConflict(UNAVAILABLE)
    db.execute("INSERT INTO wiki_identities(slug) VALUES(?)", (slug,))
    db.execute("INSERT INTO wiki_names VALUES(?,?)", (slug, slug))


def preserve_purged_names(db, slug, purged_at):
    """#49 final purge hook: same transaction as row cleanup and purge receipt.

    The caller verifies backend deletion first. No content, actor or grant is
    retained here. Incomplete claims require separate explicit retirement.
    """
    identity = db.execute("SELECT * FROM wiki_identities WHERE slug=?", (slug,)).fetchone()
    if not identity or not purged_at:
        raise AccessConflict("Purge requires a retained canonical identity.")
    if db.execute("SELECT 1 FROM wiki_creation_claims WHERE wiki=?", (slug,)).fetchone():
        raise AccessConflict("Incomplete creation cleanup must remain inspectable; storage removal is unconfirmed.")
    if identity['purged_at'] is None:
        db.execute("UPDATE wiki_identities SET purged_at=? WHERE slug=?", (purged_at, slug))


def change(db, slug, actor, name, expected_name, expected_version, stamp):
    """Authorize and CAS under BEGIN IMMEDIATE, without Git/model work."""
    validate_slug(name)
    validate_slug(expected_name)
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("Provide the current short name and name version.")
    wiki = db.execute("SELECT * FROM wikis WHERE slug=?", (slug,)).fetchone()
    role = db.execute("SELECT role,pending FROM grants WHERE wiki=? AND subject=?", (slug, actor)).fetchone()
    status = db.execute("SELECT suspended,pending FROM user_status WHERE subject=?", (actor,)).fetchone()
    if (not wiki or actor.startswith('agent:') or (status and any(status))
            or (wiki['owner'] != actor and (not role or role['pending'] or role['role'] != 'admin'))):
        raise AccessConflict("No access to this wiki.")
    if (wiki['status'] != 'ready'
            or db.execute("SELECT 1 FROM grants WHERE wiki=? AND pending=1", (slug,)).fetchone()
            or db.execute("SELECT 1 FROM ownership_operations WHERE wiki=? AND status='pending'", (slug,)).fetchone()
            or db.execute("SELECT 1 FROM access_operations WHERE wiki=? AND status='pending'", (slug,)).fetchone()
            or db.execute("SELECT 1 FROM rename_intents WHERE wiki=? AND status='pending'", (slug,)).fetchone()
            or db.execute("SELECT 1 FROM jobs WHERE wiki=? AND kind='rename' AND status IN ('publishing','uncertain')",
                          (slug,)).fetchone()
            or db.execute("SELECT 1 FROM copy_settings WHERE pending=1 AND "
                          "((kind='wiki' AND key=?) OR (kind='user' AND key IN (?,?)))",
                          (slug, actor, wiki['owner'])).fetchone()):
        raise AccessConflict("Wiki access or another change is pending. Reload before changing its short name.")
    if wiki['short_name'] != expected_name or wiki['name_version'] != expected_version:
        raise AccessConflict("The short name changed. Reload before changing it.")
    if name != expected_name:
        reservation = db.execute("SELECT wiki FROM wiki_names WHERE name=?", (name,)).fetchone()
        if reservation and reservation['wiki'] != slug:
            raise AccessConflict(UNAVAILABLE)
        if reservation is None:
            if db.execute("SELECT 1 FROM wiki_name_reservations WHERE name=?", (name,)).fetchone():
                raise AccessConflict(UNAVAILABLE)
            db.execute("INSERT INTO wiki_names VALUES(?,?)", (name, slug))
        db.execute("UPDATE wikis SET short_name=?,name_version=name_version+1 WHERE slug=?", (name, slug))
        db.execute("""INSERT INTO access_operations
            (id,wiki,actor,subject,before_role,role,status,created,updated,kind,old_title,new_title)
            VALUES(?,?,?,?,NULL,'admin','completed',?,?,'short_name',?,?)""",
                   (uuid4().hex, slug, actor, actor, stamp, stamp, expected_name, name))
    return dict(db.execute("SELECT slug,short_name,name_version FROM wikis WHERE slug=?", (slug,)).fetchone())
