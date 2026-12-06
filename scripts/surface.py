"""Snapshot the public `wiki` parser. Check mode never rewrites reviewed files."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from unittest.mock import patch

from wiki_hub.cli import parser

ROOT = Path(__file__).resolve().parents[1]
SECTIONS = ('tools', 'prompts', 'resources', 'resource_templates', 'instructions',
            'cli', 'environment', 'configuration', 'profiles', 'web')


def _extract_web() -> list[dict]:
    """Declare interactive browser UI pages and actions."""
    controls = [
        {
            'name': 'administration_accounts',
            'page': '/administration',
            'endpoints': [
                'POST /ui/api/accounts/copies',
                'POST /ui/api/accounts/profiles',
                'POST /ui/api/accounts/status',
            ],
        },
        {
            'name': 'agents_manage',
            'page': '/agents',
            'endpoints': [
                'GET /ui/api/agents',
                'POST /ui/api/agents',
                'POST /ui/api/agents/{id}',
                'POST /ui/api/agents/{id}/revoke',
            ],
        },
        {
            'name': 'auth_signin_signout',
            'page': '/auth/login',
            'endpoints': [
                'GET /auth/callback',
                'GET /auth/login',
                'GET /auth/signed-out',
                'POST /auth/logout',
            ],
        },
        {
            'name': 'catalog_create_wiki',
            'page': '/',
            'endpoints': ['POST /ui/api/wikis'],
        },
        {
            'name': 'catalog_filter',
            'page': '/',
            'endpoints': ['GET /'],
        },
        {
            'name': 'connections_devices',
            'page': '/connections',
            'endpoints': [
                'GET /ui/api/devices',
                'POST /ui/api/devices',
                'POST /ui/api/devices/{id}/revoke',
            ],
        },
        {
            'name': 'creation_attempts_retire',
            'page': '/creation-attempts',
            'endpoints': [
                'GET /ui/api/creation-attempts',
                'POST /ui/api/creation-attempts/{slug}/retire',
            ],
        },
        {
            'name': 'drive_windows_setup',
            'page': '/drive/windows',
            'endpoints': ['GET /drive/windows'],
        },
        {
            'name': 'trash_purge',
            'page': '/trash',
            'endpoints': ['DELETE /ui/api/wikis/{slug}'],
        },
        {
            'name': 'trash_restore',
            'page': '/trash',
            'endpoints': ['POST /ui/api/wikis/{slug}/restore'],
        },
        {
            'name': 'wiki_access_manage',
            'page': '/wikis/{slug}/access',
            'endpoints': [
                'GET /ui/api/wikis/{slug}/access',
                'GET /ui/api/wikis/{slug}/people',
                'POST /ui/api/wikis/{slug}/access',
                'POST /ui/api/wikis/{slug}/profiles',
            ],
        },
        {
            'name': 'wiki_conversation',
            'page': '/wikis/{slug}',
            'endpoints': [
                'POST /ui/api/workspace-sessions',
                'POST /ui/api/workspace-sessions/{id}/cancel',
                'POST /ui/api/workspace-sessions/{id}/stop',
            ],
        },
        {
            'name': 'wiki_rename',
            'page': '/wikis/{slug}',
            'endpoints': ['PATCH /ui/api/wikis/{slug}'],
        },
        {
            'name': 'wiki_settings_archive',
            'page': '/wikis/{slug}/settings',
            'endpoints': [
                'GET /ui/api/wikis/{slug}/archive',
                'POST /ui/api/wikis/{slug}/archive',
            ],
        },
        {
            'name': 'wiki_settings_copies',
            'page': '/wikis/{slug}/settings',
            'endpoints': [
                'GET /ui/api/wikis/{slug}/settings',
                'POST /ui/api/wikis/{slug}/settings',
            ],
        },
        {
            'name': 'wiki_settings_short_name',
            'page': '/wikis/{slug}/settings',
            'endpoints': [
                'GET /ui/api/wikis/{slug}/short-name',
                'PATCH /ui/api/wikis/{slug}/short-name',
            ],
        },
        {
            'name': 'wiki_settings_trash',
            'page': '/wikis/{slug}/settings',
            'endpoints': ['POST /ui/api/wikis/{slug}/trash'],
        },
        {
            'name': 'wiki_upload_source',
            'page': '/wikis/{slug}',
            'endpoints': [
                'GET /ui/api/wikis/{slug}/sources',
                'GET /ui/api/wikis/{slug}/submission',
                'POST /ui/api/wikis/{slug}/sources',
            ],
        },
    ]
    return sorted(controls, key=lambda item: item['name'])


def parser_surface(command: argparse.ArgumentParser, name: str = 'wiki') -> list[dict]:
    properties, required, children = {}, [], []
    position = 0
    selection_required = False
    for action in command._actions:
        if isinstance(action, argparse._SubParsersAction):
            selection_required = action.required
            for child_name, child in action.choices.items():
                children.extend(parser_surface(child, name + ' ' + child_name))
            continue
        key = action.option_strings[0] if action.option_strings else action.dest
        kind = {int: 'integer', float: 'number', bool: 'boolean'}.get(action.type, 'string')
        if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
            kind = 'boolean'
        item = {'type': kind, 'nargs': action.nargs,
                'action': type(action).__name__, 'aliases': action.option_strings}
        # Version output changes every release, but its invocation does not.
        if action.default != argparse.SUPPRESS:
            item['default'] = action.default
        if action.help is not None:
            item['description'] = action.help
        if action.choices is not None:
            item['enum'] = list(action.choices)
        if not action.option_strings:
            item['position'] = position
            position += 1
        properties[key] = item
        if action.required:
            required.append(key)
    # A new command with required operands is an addition. A new mandatory
    # operand on an existing command changes that command's request schema.
    return [{'name': name, 'schema': {'type': 'object', 'properties': properties,
                                    'required': sorted(required)},
             'subcommand_required': selection_required}, *children]


def extract(command: argparse.ArgumentParser | None = None) -> dict:
    # Do not capture local server URLs, home paths or credential settings.
    with patch.dict(os.environ, {}, clear=True):
        commands = parser_surface(command if command is not None else parser())
    return {'schema': 1, 'cli': sorted(commands, key=lambda item: item['name']),
            'web': _extract_web(),
            'coverage': {
                name: ('partial' if name == 'cli' else 'complete' if name == 'web' else 'unsupported')
                for name in SECTIONS
            },
            'coverage_notes': 'All wiki parser declarations and interactive web UI actions are extracted. '
                              'Other entrypoints, MCP, configuration and runtime behavior require separate review.'}


def reference(surface: dict) -> str:
    lines = ['# Wiki CLI declarations', '',
             'Generated from `wiki_hub.cli.parser` with `uv run python scripts/surface.py update`.',
             'Inherited root options apply to subcommands. This describes parser declarations;',
             'runtime validation and behavior need separate review.', '']
    for command in surface['cli']:
        lines.extend(['## `' + command['name'] + '`', '',
                      '| Input | Required | Type | Default |', '| --- | --- | --- | --- |'])
        for key, item in command['schema']['properties'].items():
            names = ', '.join(item['aliases']) or key
            default = json.dumps(item.get('default'), ensure_ascii=False).replace('|', r'\|')
            mandatory = 'yes' if key in command['schema']['required'] else 'no'
            lines.append(f"| `{names}` | {mandatory} | `{item['type']}` | `{default}` |")
        if command['subcommand_required']:
            lines.extend(['', 'Requires a subcommand.'])
        if command['name'] == 'wiki status':
            lines.extend(['', 'Without `--wait`, a successful read exits `0` regardless of the job state.',
                          'With `--wait`, exit codes are `0` for success, `1` for failure or cancellation',
                          '(including interrupted jobs), `2` for timeout with the job still in progress,',
                          '`3` for uncertain publication, and `4` when job status could not be observed.',
                          'The command prints the final or last observed job as JSON, or `null` if it saw no job.'])
        lines.append('')
    return '\n'.join(lines)


def synchronize(mode: str, root: Path = ROOT, command: argparse.ArgumentParser | None = None) -> int:
    surface = extract(command)
    files = {root / 'surface.json': json.dumps(surface, indent=2, sort_keys=True) + '\n',
             root / 'docs/cli-reference.md': reference(surface)}
    if mode == 'update':
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        return 0
    stale = [str(path.relative_to(root)) for path, content in files.items()
             if not path.exists() or path.read_text() != content]
    if stale:
        print('CLI declarations changed: ' + ', '.join(stale)
              + '; review compatibility and run uv run python scripts/surface.py update')
        return 3
    return 0


def main() -> int:
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument('mode', choices=('check', 'update'))
    return synchronize(options.parse_args().mode)


if __name__ == '__main__':
    raise SystemExit(main())
