"""Disposable catalog adoption, permanent reservations and transactional name CAS."""

import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from wiki_hub.aliases import UNAVAILABLE, preserve_purged_names, verify
from wiki_hub.state import AccessConflict, State


def wiki(state, slug, status="ready"):
    state.add_wiki(slug, slug.title(), "owner", "storage", 7)
    with state.connect() as db:
        db.execute("UPDATE wikis SET status=? WHERE slug=?", (status, slug))


def change(state, slug, name, old=None, version=0, actor="owner"):
    return state.change_short_name(slug, actor, name, old or slug, version)


def test_copied_state_backfill_is_lossless_and_restart_preserves_names(tmp_path):
    original = tmp_path / "original"
    original.mkdir()
    path = original / "wiki-hub.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE wikis (slug TEXT PRIMARY KEY,title TEXT NOT NULL,owner TEXT NOT NULL,
                repo_owner TEXT NOT NULL,repo_id INTEGER NOT NULL,status TEXT NOT NULL,created TEXT NOT NULL);
            CREATE TABLE jobs (id TEXT PRIMARY KEY,wiki TEXT REFERENCES wikis(slug),subject TEXT NOT NULL,
                filename TEXT NOT NULL,source_path TEXT NOT NULL,instructions TEXT NOT NULL,status TEXT NOT NULL,
                revision TEXT,error TEXT,created TEXT NOT NULL,updated TEXT NOT NULL);
            CREATE TABLE grants (wiki TEXT REFERENCES wikis(slug),subject TEXT,role TEXT
                CHECK(role IN ('read','contribute','write','admin','none')),pending INTEGER,updated TEXT,
                PRIMARY KEY(wiki,subject));
        """)
        statuses = ['ready', 'initializing', 'archived', 'trash', 'purging', 'provisioning', 'archiving']
        for n, status in enumerate(statuses):
            slug = 'wiki-' + str(n)
            db.execute("INSERT INTO wikis VALUES(?,?,?,?,?,?,?)", (slug, 'Exact title', 'person', 'storage', n,
                                                                  status, 'original-date'))
            db.execute("INSERT INTO grants VALUES(?,?,?,?,?)", (slug, 'reader', 'read', n % 2, 'grant-date'))
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (str(n), slug, 'reader', 'original.txt', '/stable/sources/' + str(n), 'exact', 'failed',
                        'abc', 'kept error', 'created', 'updated'))
        before = {table: db.execute('SELECT * FROM ' + table).fetchall() for table in ('wikis', 'grants', 'jobs')}
    copied = tmp_path / 'copied'
    shutil.copytree(original, copied)
    state = State(copied)
    with state.connect() as db:
        for table, rows in before.items():
            assert [tuple(row)[:len(rows[0])] for row in db.execute('SELECT * FROM ' + table)] == rows
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('SELECT count(*) FROM wiki_names').fetchone()[0] == len(statuses)
        assert all(row['short_name'] == row['slug'] and row['name_version'] == 0
                   for row in db.execute('SELECT * FROM wikis'))
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 0  # original untouched
    # A separate owner created with the backfilled bytes can still change metadata.
    result = change(state, 'wiki-0', 'notes', actor='person')
    assert result == {'slug': 'wiki-0', 'short_name': 'notes', 'name_version': 1}
    reopened = State(copied)
    assert reopened.wiki('wiki-0')['short_name'] == 'notes'
    assert reopened.wiki('wiki-0')['name_version'] == 1
    assert reopened.resolve_name('notes') == reopened.resolve_name('wiki-0') == 'wiki-0'


def test_cas_aba_noop_history_and_other_wiki_collision(tmp_path):
    state = State(tmp_path)
    wiki(state, 'atlas')
    wiki(state, 'other')
    assert change(state, 'atlas', 'atlas')['name_version'] == 0
    assert state.access_activity('atlas') == []
    assert change(state, 'atlas', 'notes')['name_version'] == 1
    assert change(state, 'atlas', 'atlas', 'notes', 1)['name_version'] == 2
    with pytest.raises(AccessConflict, match='changed'):
        change(state, 'atlas', 'atlas')
    with pytest.raises(AccessConflict, match='changed'):
        change(state, 'atlas', 'new-name', version=0)
    assert not state.name_reserved('new-name')
    assert change(state, 'atlas', 'notes', version=2)['name_version'] == 3
    with pytest.raises(AccessConflict) as error:
        change(state, 'other', 'notes')
    assert str(error.value) == UNAVAILABLE
    assert all(event['kind'] == 'short_name' for event in state.access_activity('atlas'))
    assert len(state.access_activity('atlas')) == 3
    assert state.wiki('notes') is None  # storage APIs remain canonical only
    with state.connect() as db:
        verify(db)


def test_competing_names_and_claims_serialize(tmp_path):
    state = State(tmp_path)
    for slug in ('one', 'two'):
        wiki(state, slug)

    def attempt(slug):
        try:
            return change(state, slug, 'shared')['slug']
        except AccessConflict as error:
            assert str(error) == UNAVAILABLE
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(pool.map(attempt, ['one', 'two']))
    assert sum(winner is not None for winner in winners) == 1
    assert state.resolve_name('shared') in ('one', 'two')
    with pytest.raises(AccessConflict, match='unavailable'):
        state.claim_creation('shared', 'owner', 'owner', 'Private', '')
    claim = state.claim_creation('retained', 'owner', 'owner', 'Exact', 'purpose')
    assert state.claim_creation('retained', 'owner', 'owner', 'Exact', 'purpose') == claim
    for values in [('owner', 'owner', 'Changed', 'purpose'), ('different', 'owner', 'Exact', 'purpose')]:
        with pytest.raises(AccessConflict, match='unavailable'):
            state.claim_creation('retained', *values)
    assert state.resolve_name('retained') is None
    state.add_wiki('retained', 'Exact', 'owner', 'storage', 8, claim=claim)
    assert state.resolve_name('retained') == 'retained'
    with pytest.raises(AccessConflict):
        state.add_wiki('retained', 'Exact', 'owner', 'storage', 8, claim=claim)


def test_purge_hook_is_atomic_minimal_permanent_and_cannot_resurrect(tmp_path):
    state = State(tmp_path)
    wiki(state, 'atlas')
    change(state, 'atlas', 'notes')
    change(state, 'atlas', 'research', 'notes', 1)
    with pytest.raises(sqlite3.IntegrityError, match='preserve'):
        with state.connect() as db:
            db.execute("DELETE FROM wikis WHERE slug='atlas'")
    with pytest.raises(RuntimeError):
        with state.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            preserve_purged_names(db, 'atlas', 'purge-date')
            db.execute("DELETE FROM access_operations WHERE wiki='atlas'")
            db.execute("DELETE FROM wikis WHERE slug='atlas'")
            raise RuntimeError('interrupted final transaction')
    assert state.resolve_name('notes') == 'atlas'
    with state.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        preserve_purged_names(db, 'atlas', 'purge-date')
        db.execute("DELETE FROM access_operations WHERE wiki='atlas'")
        db.execute("DELETE FROM wikis WHERE slug='atlas'")
        preserve_purged_names(db, 'atlas', 'another-date')  # idempotent receipt retry
        assert dict(db.execute('SELECT * FROM wiki_identities').fetchone()) == {
            'slug': 'atlas', 'purged_at': 'purge-date'}
        verify(db)
    for name in ('atlas', 'notes', 'research'):
        assert state.name_reserved(name) and state.resolve_name(name) is None
        with pytest.raises(AccessConflict) as error:
            state.claim_creation(name, 'owner', 'owner', 'New', '')
        assert str(error.value) == UNAVAILABLE
    with state.connect() as db:
        for statement in ("DELETE FROM wiki_names", "UPDATE wiki_names SET wiki='other'",
                          "UPDATE wiki_identities SET purged_at=NULL"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
    assert State(tmp_path).resolve_name('atlas') is None


def test_retired_interrupted_claim_removes_private_inputs_and_retains_cleanup(tmp_path):
    state = State(tmp_path)
    claim = state.claim_creation('atlas', 'owner', 'person', 'Private title', 'Private purpose')
    with pytest.raises(AccessConflict, match='cleanup'):
        with state.connect() as db:
            preserve_purged_names(db, 'atlas', 'date')
    state.retire_creation('atlas')
    assert state.creation_claims()[0]['title'] == state.creation_claims()[0]['purpose'] == ''
    with pytest.raises(AccessConflict):
        state.add_wiki('atlas', 'Private title', 'person', 'storage', 3, claim=claim)
    with pytest.raises(AccessConflict):
        state.claim_creation('atlas', 'owner', 'person', 'Private title', 'Private purpose')
    State(tmp_path)


def test_old_writer_and_corrupt_ledger_refused(tmp_path):
    state = State(tmp_path)
    wiki(state, 'atlas')
    with sqlite3.connect(state.path) as old:
        with pytest.raises(sqlite3.OperationalError, match='wiki_name_schema'):
            old.execute("UPDATE wikis SET title='Old writer'")
    with state.connect() as db:
        db.execute('DROP TRIGGER immutable_wiki_names_update')
        db.execute("UPDATE wiki_names SET name='wrong'")
    with pytest.raises(AccessConflict, match='Inconsistent'):
        State(tmp_path)


@pytest.mark.parametrize('status', ['initializing', 'archived', 'archiving', 'reopening', 'trash', 'purging',
                                   'provisioning', 'activating'])
def test_pending_lifecycle_cas_never_reserves_proposed_name(tmp_path, status):
    state = State(tmp_path)
    wiki(state, 'atlas', status)
    with pytest.raises(AccessConflict):
        change(state, 'atlas', 'notes')
    assert not state.name_reserved('notes')


def test_denied_and_pending_fences_rechecked_inside_transaction(tmp_path):
    state = State(tmp_path)
    wiki(state, 'atlas')
    for subject, role, pending in [('reader', 'read', False), ('manager', 'admin', True),
                                   ('agent:test', 'admin', False)]:
        state.set_grant('atlas', subject, role)
        if not pending:
            state.projected('atlas', subject)
        with pytest.raises(AccessConflict):
            change(state, 'atlas', 'notes', actor=subject)
    state.projected('atlas', 'manager')
    state.set_user_status('manager', True)
    state.user_projected('manager')
    with pytest.raises(AccessConflict):
        change(state, 'atlas', 'notes', actor='manager')
    state.set_grant('atlas', 'manager', 'none')
    state.projected('atlas', 'manager')
    state.set_copy_setting('wiki', 'atlas', False)
    with pytest.raises(AccessConflict):
        change(state, 'atlas', 'notes')
    assert not state.name_reserved('notes')


def test_competing_cas_on_one_wiki_has_one_winner_and_no_loser_reservation(tmp_path):
    state = State(tmp_path)
    wiki(state, 'atlas')

    def attempt(name):
        try:
            change(state, 'atlas', name)
            return name
        except AccessConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ['notes', 'research']))
    assert len([name for name in results if name]) == 1
    winner = next(name for name in results if name)
    assert state.wiki('atlas')['short_name'] == winner
    assert state.wiki('atlas')['name_version'] == 1
    assert sum(state.name_reserved(name) for name in ('notes', 'research')) == 1


def test_backfill_interruption_rolls_back_entire_alias_schema(tmp_path, monkeypatch):
    from wiki_hub import aliases

    path = tmp_path / 'wiki-hub.db'
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE wikis (slug TEXT PRIMARY KEY,title TEXT NOT NULL,owner TEXT NOT NULL,
            repo_owner TEXT NOT NULL,repo_id INTEGER NOT NULL,status TEXT NOT NULL,created TEXT NOT NULL)''')
        db.execute("INSERT INTO wikis VALUES('atlas','Exact','owner','storage',1,'ready','date')")

    def interrupted(db):
        assert db.execute('SELECT count(*) FROM wiki_names').fetchone()[0] == 1
        raise RuntimeError('power loss before alias schema commit')

    with monkeypatch.context() as patch:
        patch.setattr(aliases, 'verify', interrupted)
        with pytest.raises(RuntimeError):
            State(tmp_path)
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 0
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_names'").fetchone()
        columns = {row[1] for row in db.execute('PRAGMA table_info(wikis)')}
        assert columns == {'slug', 'title', 'owner', 'repo_owner', 'repo_id', 'status', 'created',
                           'previous_status', 'purge_at', 'trash_sealed', 'description'}
        expected = ('atlas', 'Exact', 'owner', 'storage', 1, 'ready', 'date', None, None, 0, '')
        assert db.execute('SELECT * FROM wikis').fetchone() == expected
    assert State(tmp_path).resolve_name('atlas') == 'atlas'


def test_backend_finish_purge_hook_reserves_every_name_and_claim_checks_shared_namespace(tmp_path):
    state = State(tmp_path)
    wiki(state, 'atlas')
    change(state, 'atlas', 'notes')
    change(state, 'atlas', 'research', 'notes', 1)
    with state.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        # Exactly the #49 hook, called before its ordinary live-row cleanup.
        state.reserve_purged_names(db, 'atlas')
        db.execute("DELETE FROM access_operations WHERE wiki='atlas'")
        db.execute("DELETE FROM wikis WHERE slug='atlas'")
        assert {row[0] for row in db.execute('SELECT name FROM wiki_name_reservations')} == {
            'atlas', 'notes', 'research'}
    for name in ('atlas', 'notes', 'research'):
        with pytest.raises(AccessConflict, match='^That short name is unavailable.$'):
            state.check_name_available(name)
    wiki(state, 'different')
    with state.connect() as db:
        state.reserve_name(db, 'reserved-by-backend')
    with pytest.raises(AccessConflict, match='unavailable'):
        change(state, 'different', 'reserved-by-backend')
    with pytest.raises(AccessConflict, match='unavailable'):
        state.claim_creation('reserved-by-backend', 'owner', 'owner', 'Title', '')


def test_backfill_imports_backend_canonical_purge_receipts_without_owner_metadata(tmp_path):
    path = tmp_path / 'wiki-hub.db'
    with sqlite3.connect(path) as db:
        db.executescript('''
            CREATE TABLE wikis (slug TEXT PRIMARY KEY,title TEXT NOT NULL,owner TEXT NOT NULL,
                repo_owner TEXT NOT NULL,repo_id INTEGER NOT NULL,status TEXT NOT NULL,created TEXT NOT NULL);
            CREATE TABLE wiki_name_reservations (name TEXT PRIMARY KEY NOT NULL);
            CREATE TABLE purge_tombstones (slug TEXT PRIMARY KEY,owner_hash TEXT NOT NULL,purged_at TEXT NOT NULL);
            INSERT INTO wiki_name_reservations VALUES('retired');
            INSERT INTO purge_tombstones VALUES('retired','synthetic-owner-hash','purge-date');
            INSERT INTO wikis VALUES('atlas','Exact','owner','storage',1,'ready','date');
        ''')
    state = State(tmp_path)
    assert state.resolve_name('retired') is None
    assert state.name_reserved('retired')
    with state.connect() as db:
        assert dict(db.execute("SELECT * FROM wiki_identities WHERE slug='retired'").fetchone()) == {
            'slug': 'retired', 'purged_at': 'purge-date'}
        assert db.execute("SELECT wiki FROM wiki_names WHERE name='retired'").fetchone()[0] == 'retired'
        verify(db)
    with pytest.raises(AccessConflict, match='unavailable'):
        state.claim_creation('retired', 'owner', 'owner', 'New', '')
    State(tmp_path)
