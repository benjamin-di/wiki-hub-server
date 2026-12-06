"""Canonical clone persistence/discovery and separate human metadata/CAS commands."""

from subprocess import CompletedProcess

import pytest
from test_cli import store as store

from wiki_hub import cli


def test_clone_saves_response_canonical_identity(tmp_path, store, monkeypatch):
    commands = []
    target = tmp_path / 'copy-chosen-by-person'

    def git(arguments, directory, credentials=None, **kwargs):
        commands.append(arguments)
        if arguments[0] == 'clone':
            target.mkdir()
        return CompletedProcess(arguments, 0, stdout='', stderr='')

    class Client:
        server = 'https://wiki.example.test'
        agent_id = None

        def __init__(self):
            self.store = store

        def request(self, method, path, **kwargs):
            assert (method, path) == ('POST', '/api/wikis/notes/clone')
            return {'wiki': 'atlas', 'url': 'https://git.example.test/storage/atlas.git',
                    'token': 'synthetic', 'username': 'person'}

    monkeypatch.setattr(cli, 'git_run', git)
    client = Client()
    cli.clone(client, 'notes', target, quiet=True)
    assert ['config', 'wikihub.wiki', 'atlas'] in commands
    assert ['config', 'wikihub.wiki', 'notes'] not in commands
    assert store.get(cli.repo_key(target))['wiki'] == 'atlas'


@pytest.mark.parametrize('identity', [None, '../bad', 'Wrong', 123])
def test_clone_refuses_missing_or_invalid_response_identity_before_git_clone(tmp_path, store, monkeypatch, identity):
    class Client:
        server = 'https://wiki.example.test'
        agent_id = None

        def request(self, *args, **kwargs):
            return {'wiki': identity, 'url': 'https://git.example.test/storage/atlas.git'}

    commands = []
    monkeypatch.setattr(cli, 'git_run', lambda args, *a, **kw: commands.append(args))
    with pytest.raises(cli.CLIError, match='canonical wiki identity'):
        cli.clone(Client(), 'notes', tmp_path / 'copy')
    assert commands == [['lfs', 'version']]


@pytest.mark.parametrize('set_name', [False, True])
def test_separate_short_name_command_uses_retained_cas_without_title_mutation(monkeypatch, capsys, set_name):
    class Store:
        def agent(self):
            return None

        def server(self):
            return 'https://wiki.example.test'

    calls = []

    class Client:
        def request(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {'slug': 'atlas', 'short_name': 'notes', 'name_version': 3}

    monkeypatch.setattr(cli, 'CredentialStore', Store)
    monkeypatch.setattr(cli, 'APIClient', lambda *args: Client())
    arguments = ['short-name', 'set', 'old-alias', 'notes', '--expected-short-name', 'before',
                 '--expected-name-version', '2'] if set_name else ['short-name', 'get', 'old-alias']
    assert cli.main(arguments) == 0
    assert calls == [(('PATCH' if set_name else 'GET', '/api/wikis/old-alias/short-name'),
                      {'json': {'short_name': 'notes', 'expected_short_name': 'before',
                                'expected_name_version': 2}} if set_name else {})]
    assert '"slug": "atlas"' in capsys.readouterr().out


def test_alias_clone_then_discovery_finds_one_canonical_copy(tmp_path, store, monkeypatch):
    import subprocess

    remote = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(remote)], check=True, capture_output=True)
    root = tmp_path / 'copies'
    target = root / 'custom-folder'
    url = 'https://git.example.test/storage/atlas.git'
    calls = []

    class Client:
        server = 'https://wiki.example.test'
        agent_id = None

        def __init__(self):
            self.store = store

        def request(self, method, path, **kwargs):
            calls.append((method, path))
            if path == '/api/wikis':
                return [{'slug': 'atlas', 'short_name': 'notes', 'name_version': 1}]
            assert (method, path) == ('POST', '/api/wikis/notes/clone')
            return {'wiki': 'atlas', 'url': url, 'username': 'person', 'token': 'synthetic', 'write': True}

    run = cli.git_run

    def git(arguments, directory, credentials=None, **kwargs):
        if arguments[0] == 'clone':
            result = run(['clone', str(remote), arguments[2]], directory)
            run(['config', 'remote.origin.url', url], target)
            return result
        return run(arguments, directory, credentials, **kwargs)

    monkeypatch.setattr(cli, 'git_run', git)
    client = Client()
    cli.clone(client, 'notes', target, quiet=True)
    assert cli.copy_metadata(target) == (client.server, 'atlas')
    assert cli.discover_copies(root, client) == []
    assert calls == [('POST', '/api/wikis/notes/clone'), ('GET', '/api/wikis')]
    assert {path for path in root.iterdir() if path.is_dir()} == {target}
