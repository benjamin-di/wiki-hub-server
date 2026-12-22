"""A missing derived index must not make accented accepted evidence disappear."""

import sqlite3

import pytest
from test_retrieval import push

from wiki_hub.search import SearchIndex


@pytest.mark.parametrize('query,expected', [
    ('cafe', {'wiki/café.md', 'wiki/notes.md'}),
    ('café', {'wiki/café.md', 'wiki/notes.md'}),
    ('resume', {'wiki/notes.md'}),
    ('résumé', {'wiki/notes.md'}),
    ('"naive cafe"', {'wiki/café.md'}),
    ('"naïve café"', {'wiki/café.md'}),
    ('"cafe menu"', {'wiki/café.md'}),
    ('cafe -resume', {'wiki/café.md'}),
    ('cafe -résumé', {'wiki/café.md'}),
    ('istanbul', {'wiki/notes.md'}),
    ('İstanbul', {'wiki/notes.md'}),
    ('naive', {'wiki/café.md', 'wiki/naïve.md'}),
])
async def test_fallback_preserves_accented_terms_phrases_and_exclusions(service, monkeypatch, query, expected):
    await service.create('owner', 'words', 'Words')
    revision = push(service, 'words', {
        'wiki/café.md': '# Menu\n\nA naïve café menu.\n',
        'wiki/notes.md': '# Notes\n\nRésumé for an Istanbul cafe.\n',
        'wiki/naïve.md': '# Quiet\n\nPlain source.\n',
    })
    indexed = await service.search('owner', 'words', query)
    assert {hit['path'] for hit in indexed['results']} == expected

    def unavailable(*args):
        raise sqlite3.DatabaseError('Synthetic unavailable derived index')

    monkeypatch.setattr(SearchIndex, 'connect', unavailable)
    fallback = await service.search('owner', 'words', query)
    assert fallback['revision'] == indexed['revision'] == revision
    assert fallback['match'] == indexed['match']
    assert {hit['path'] for hit in fallback['results']} == expected
    for result in (indexed, fallback):
        for hit in result['results']:
            if hit['path'] != 'wiki/naïve.md':
                assert hit['match_line'] == 3
                assert hit['heading'] in {'Menu', 'Notes'}


@pytest.mark.parametrize('text,query', [
    ('Café', 'cafe'),
    ('Cafe\u0301 menu', '"cafe menu"'),
    ('İstanbul', 'istanbul'),
    ('Nin\u0303o', 'nino'),
    ('ậ', 'a'),
    ('κόσμος', 'κοσμος'),
    ('Øresund', 'oresund'),
    ('東京', '東京'),
])
def test_fallback_diacritic_boundaries_follow_the_real_index(text, query):
    from wiki_hub.search import Query, spaced

    parsed = Query(query)
    with sqlite3.connect(':memory:') as db:
        db.execute("CREATE VIRTUAL TABLE pages USING fts5(body, tokenize='porter unicode61')")
        db.execute('INSERT INTO pages VALUES (?)', (spaced(text),))
        expression = parsed.expression(*parsed.include[0])
        indexed = bool(db.execute('SELECT 1 FROM pages WHERE pages MATCH ?', (expression,)).fetchone())
    assert bool(parsed.matches(text)) == indexed


async def test_memory_fts_matches_indexed_paths_ranking_passages_and_query_modes(service, monkeypatch):
    await service.create('owner', 'parity', 'Parity')
    push(service, 'parity', {
        'wiki/café.md': '# Menu\n\nA naïve café au lait menu.\n',
        'wiki/decomposed.md': '# Menu\n\nA nai\u0308ve cafe\u0301 au lait menu.\n',
        'wiki/running.md': '# Exercise\n\nShe runs and walks every morning.\n',
        'wiki/nul.md': '# Schedule\n\x00Ignored prefix\nShe runs outside.\n',
        'wiki/walking.md': '# Exercise\n\nShe walks every morning.\n',
        'wiki/flights.md': '# Flight notes\n\nShe flies on long flights.\n',
        'wiki/greek.md': '# ΚΟΣΜΟΣ\n\nκοσμος κόσμος\n',
        'wiki/cjk.md': '# 東京\n\n東京 notes.\n',
        'wiki/passport.md': '# Identity\n\nExpires in 2031.\n',
        'wiki/mentions.md': '# Notes\n\nA passport and résumé for the café.\n',
        'wiki/record000123.md': '# Identifier\n\nDEC-0054, record000123suffix.\n',
        'wiki/art.md': '# Exhibition\n\nThe art is on display.\n',
        'wiki/articles.md': '# Articles\n\nArtificial lighting.\n',
        'reference/tie-a.txt': 'Identical café notes.\n',
        'reference/tie-b.txt': 'Identical café notes.\n',
    })
    queries = ['cafe', 'café', 'naive', 'running', 'run', 'walk -running', 'flying',
               '"long flights"', 'cafe -resume', 'κόσμος', 'κοσμοσ', '東京', 'record000123',
               'passport', 'passport submarine', '"cafe au lait"', '"cafe au lait" -resume',
               '-only', 'DEC-0054', 'art', 'resume café']
    indexed = {query: await service.search('owner', 'parity', query) for query in queries}

    def unavailable(*args):
        raise OSError('Synthetic persistent-cache failure')

    monkeypatch.setattr(SearchIndex, 'connect', unavailable)
    for query in queries:
        fallback = await service.search('owner', 'parity', query)
        expected = indexed[query]
        # Complete ordered hits include scores, match lines, headings and original snippets.
        assert fallback['results'] == expected['results'], query
        assert fallback['revision'] == expected['revision'] and fallback['match'] == expected['match'], query
        mode = 'none' if query == '-only' else 'memory'
        assert fallback['search_modes'] == {'parity': mode}
        assert expected['search_modes'] == {'parity': 'none' if mode == 'none' else 'index'}
    assert [hit['path'] for hit in indexed['walk -running']['results']] == ['wiki/walking.md']


@pytest.mark.parametrize('query,text,target', [
    ('run', '# Schedule\n\n' + 'Quiet context.\n' * 12 + 'She runs outside.\n', 'She runs outside.'),
    ('run', '# Schedule\n\x00Ignored prefix\nShe runs outside.\n', 'She runs outside.'),
    ('"cafe au lait"', '# Drinks\n\x00Ignored prefix\nThe café au\nlait is warm.\n', 'The café au'),
    ('"cafe au lait"', '# Drinks\n\nQuiet.\nThe café au\nlait is warm.\n', 'The café au'),
    ('run', '# Routes\r\n\r\n<wiki-match>unrelated</wiki-match>\r\n'
     + 'Quiet \u2028 context.\r\n' * 12 + 'She runs outside.\r\n', 'She runs outside.\r'),
])
async def test_indexed_passage_uses_the_actual_fts_match(service, query, text, target):
    await service.create('owner', 'passage', 'Passage')
    if '\r\n' in text:
        push(service, 'passage', {'wiki/notes.md': '# Initial\n'})
        service.git.run(service.forgejo.directory / 'passage-writer', 'config', 'core.autocrlf', 'false')
    push(service, 'passage', {'wiki/notes.md': text})
    result = await service.search('owner', 'passage', query)
    assert len(result['results']) == 1
    hit = result['results'][0]
    assert hit['match_line'] == text.split('\n').index(target) + 1
    assert target in hit['snippet']


async def test_batch_failure_uses_memory_fts_and_reports_the_mode(service, monkeypatch, caplog):
    from wiki_hub.gitstore import GitError

    await service.create('owner', 'batch', 'Batch')
    revision = push(service, 'batch', {'wiki/notes.md': '# Exercise\n\nShe runs daily.\n'})

    def unavailable(*args):
        raise GitError('Synthetic failed batch/spool reader')

    monkeypatch.setattr(service.git, 'texts', unavailable)
    result = await service.search('owner', 'batch', 'run')
    assert [hit['path'] for hit in result['results']] == ['wiki/notes.md']
    assert result['revision'] == revision and result['search_modes'] == {'batch': 'memory'}
    assert 'Search fallback for batch uses memory' in caplog.text


async def test_only_unavailable_fts_uses_the_reported_approximate_scan(service, monkeypatch, caplog):
    await service.create('owner', 'scan', 'Scan')
    revision = push(service, 'scan', {'wiki/notes.md': '# Notes\n\nA café menu.\n'})
    connect, closed = sqlite3.connect, []

    class NoFTS:
        def execute(self, statement):
            raise sqlite3.OperationalError('no such module: fts5')

        def close(self):
            closed.append(True)

    def unavailable(*args):
        raise OSError('Synthetic unavailable disk cache')

    def memory_unavailable(path, *args, **kwargs):
        return NoFTS() if path == ':memory:' else connect(path, *args, **kwargs)

    monkeypatch.setattr(SearchIndex, 'connect', unavailable)
    monkeypatch.setattr(sqlite3, 'connect', memory_unavailable)
    result = await service.search('owner', 'scan', 'cafe')
    assert result['revision'] == revision and result['search_modes'] == {'scan': 'scan'}
    assert [hit['path'] for hit in result['results']] == ['wiki/notes.md']
    assert closed == [True] and 'Search fallback for scan uses scan' in caplog.text


async def test_cross_wiki_modes_and_ranking_follow_current_grants(service, monkeypatch):
    for slug, text in [('strict', 'A café menu.'), ('loose', 'A café.')]:
        await service.create('owner', slug, slug.title())
        push(service, slug, {'wiki/notes.md': '# Notes\n\n' + text + '\n'})
        await service.share('owner', slug, 'reader', 'read')
    connect = SearchIndex.connect

    def selective(index, *args):
        if index.path.stem == 'loose':
            raise OSError('Synthetic selective cache failure')
        return connect(index, *args)

    monkeypatch.setattr(SearchIndex, 'connect', selective)
    result = await service.search('reader', None, 'cafe menu')
    # A complete match ranks first without hiding another wiki's partial one.
    assert result['match'] == 'all' and [hit['wiki'] for hit in result['results']] == ['strict', 'loose']
    assert result['results'][1]['missing'] == ['menu']
    assert result['search_modes'] == {'strict': 'index', 'loose': 'memory'}
    search_wiki = service._search_wiki

    async def revoke_after(subject, wiki, *args):
        found = await search_wiki(subject, wiki, *args)
        if wiki == 'loose':
            await service.share('owner', wiki, 'reader', 'none')
        return found

    monkeypatch.setattr(service, '_search_wiki', revoke_after)
    revoked = await service.search('reader', None, 'cafe menu')
    assert 'loose' not in revoked['revisions'] and revoked['search_modes'] == {'strict': 'index'}


async def test_memory_query_failure_does_not_silently_switch_to_approximate_matching(service, monkeypatch):
    from wiki_hub.gitstore import ContentError

    await service.create('owner', 'failure', 'Failure')
    push(service, 'failure', {'wiki/notes.md': '# Notes\n\nA café menu.\n'})
    connect, closed = sqlite3.connect, []

    class TrackedConnection(sqlite3.Connection):
        def close(self):
            closed.append(True)
            super().close()

    def tracked(path, *args, **kwargs):
        if path == ':memory:':
            kwargs['factory'] = TrackedConnection
        return connect(path, *args, **kwargs)

    def disk_unavailable(*args):
        raise OSError('Synthetic unavailable disk cache')

    def failed_query(*args):
        raise sqlite3.OperationalError('Synthetic private query diagnostic')

    monkeypatch.setattr(SearchIndex, 'connect', disk_unavailable)
    monkeypatch.setattr(SearchIndex, 'select', failed_query)
    monkeypatch.setattr(sqlite3, 'connect', tracked)
    with pytest.raises(ContentError, match='^Search matching is temporarily unavailable for this wiki[.]$'):
        await service.search('owner', 'failure', 'cafe')
    assert closed == [True]


def test_passages_do_not_render_original_marker_text_or_lose_matches_to_long_context():
    from wiki_hub.search import Query, merge

    text = '<' * 20_000 + 'wiki-match>\n<wiki-' + '0' * 32 + '>not a match\n'
    text += 'Runs daily. ' * 2000 + '\n' + 'Runs daily. ' * 2001 + '\n'
    with sqlite3.connect(':memory:') as db:
        SearchIndex.create(db)
        SearchIndex.populate(db, [('wiki/dense.md', text)])
        query = Query('run')
        hit = merge({'wiki': SearchIndex.select(db, 'a' * 40, query, 10)}, query, 10)[1][0]
    assert hit['match_line'] in {3, 4}
    assert 'Runs daily.' in hit['snippet']


def test_dense_accepted_text_search_completes_without_full_body_highlighting():
    import subprocess
    import sys

    # The former full-body highlight takes quadratic time on this synthetic
    # accepted-size page. The deadline also terminates the disposable process.
    source = """
import sqlite3
from wiki_hub.search import Query, SearchIndex, merge
with sqlite3.connect(':memory:') as db:
    SearchIndex.create(db)
    SearchIndex.populate(db, [('wiki/dense.md', '# Exercise\\n' + 'run ' * 100_000)])
    query = Query('run')
    hit = merge({'wiki': SearchIndex.select(db, 'a' * 40, query, 10)}, query, 10)[1][0]
    assert hit['match_line'] == 2
"""
    result = subprocess.run([sys.executable, '-c', source], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr.decode()


async def test_unreadable_accepted_blob_reports_the_wiki_unavailable_instead_of_partial_parity(service, monkeypatch):
    from wiki_hub.gitstore import GitError

    for slug in ('damaged', 'healthy'):
        await service.create('owner', slug, slug.title())
        push(service, slug, {'wiki/a.md': '# Notes\n\nA café menu.\n',
                             'wiki/b.md': '# Other\n\nAnother café menu.\n'})
    read = service.git.read

    def disk_unavailable(*args):
        raise OSError('Synthetic unavailable disk cache')

    def one_blob_unavailable(repo, path, revision):
        if repo.name == 'damaged' and path == 'wiki/b.md':
            raise GitError('Synthetic unreadable accepted blob')
        return read(repo, path, revision)

    monkeypatch.setattr(SearchIndex, 'connect', disk_unavailable)
    monkeypatch.setattr(service.git, 'read', one_blob_unavailable)
    with pytest.raises(GitError, match='Synthetic unreadable accepted blob'):
        await service.search('owner', 'damaged', 'cafe')
    result = await service.search('owner', None, 'cafe')
    assert result['unavailable'] == ['damaged'] and set(result['revisions']) == {'healthy'}
    assert result['search_modes'] == {'healthy': 'memory'}
    assert {hit['wiki'] for hit in result['results']} == {'healthy'}


async def test_search_rejects_nul_byte_queries_before_touching_or_discarding_index(service, monkeypatch):
    from wiki_hub.gitstore import ContentError
    from wiki_hub.search import Query

    await service.create('owner', 'nulcheck', 'Nul Check')
    push(service, 'nulcheck', {'wiki/notes.md': '# Notes\n\nA cafe menu.\n'})
    # Build the on-disk derived index first.
    initial = await service.search('owner', 'nulcheck', 'cafe')
    assert initial['search_modes'] == {'nulcheck': 'index'}
    index_path = SearchIndex(service.settings, 'nulcheck').path
    assert index_path.exists()

    def unexpected_connect(*args):
        raise AssertionError('FTS5 index must not be touched for NUL-byte queries')

    monkeypatch.setattr(SearchIndex, 'connect', unexpected_connect)
    for bad_query in ('\x00', 'cafe\x00menu', '"cafe\x00"'):
        with pytest.raises(ContentError):
            Query(bad_query)
        with pytest.raises(ContentError):
            await service.search('owner', 'nulcheck', bad_query)
        with pytest.raises(ContentError):
            await service.search('owner', None, bad_query)
    assert index_path.exists()
