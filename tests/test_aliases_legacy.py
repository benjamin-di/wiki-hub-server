"""Run the actual prealias 3.0 State source against a copied upgraded catalog.

Source exports without private-source Git history skip this qualification. No
network fetch is allowed; the pinned source object must already exist locally.
"""

import importlib.util
import sqlite3
import subprocess
from pathlib import Path

import pytest

from wiki_hub.state import State

PREALIAS = '72bb81ba579aaf634dea2e5df1d2720c56b1a17f'


def test_actual_prealias_state_cannot_reuse_names_or_reopen_trash(tmp_path):
    result = subprocess.run(['git', 'show', PREALIAS + ':src/wiki_hub/state.py'],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True)
    if result.returncode:
        pytest.skip('Pinned prealias source is unavailable in this source export')
    source = tmp_path / 'prealias_state.py'
    source.write_bytes(result.stdout)
    module_spec = importlib.util.spec_from_file_location('prealias_state', source)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    upgraded = State(tmp_path / 'upgraded')
    upgraded.add_wiki('atlas', 'Atlas', 'owner', 'storage', 1)
    upgraded.ready('atlas')
    upgraded.change_short_name('atlas', 'owner', 'notes', 'atlas', 0)
    upgraded.add_wiki('purged', 'Purged', 'owner', 'storage', 2)
    with upgraded.connect() as db:
        db.execute("UPDATE wikis SET status='trashed' WHERE slug='atlas'")
        upgraded.reserve_purged_names(db, 'purged')
        db.execute("DELETE FROM wikis WHERE slug='purged'")
    copied = tmp_path / 'copied'
    copied.mkdir()
    with upgraded.connect() as db, sqlite3.connect(copied / 'wiki-hub.db') as snapshot:
        db.backup(snapshot)
    legacy = module.State(copied)
    for name in ('notes', 'purged', 'never-claimed'):
        with pytest.raises(sqlite3.OperationalError, match='wiki_name_schema'):
            legacy.add_wiki(name, 'Attempted old creation', 'owner', 'storage', 3)
    # The old service's existing-row creation recovery calls ready(); archive
    # recovery is another possible old-binary resurrection path.
    with pytest.raises(sqlite3.OperationalError, match='wiki_name_schema'):
        legacy.ready('atlas')
    with pytest.raises(sqlite3.OperationalError, match='wiki_name_schema'):
        legacy.archive_transition('atlas', 'reopening')
    current = State(copied)
    assert current.wiki('atlas')['status'] == 'trashed'
    assert current.wiki('atlas')['short_name'] == 'notes'
    assert current.wiki('notes') is None and current.wiki('purged') is None
    assert not current.name_reserved('never-claimed')
    assert current.name_reserved('notes') and current.name_reserved('purged')
