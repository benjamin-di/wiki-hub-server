"""Detect actual parser drift without silently accepting a new baseline."""
import argparse
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location('surface', Path(__file__).parents[1] / 'scripts/surface.py')
surface = importlib.util.module_from_spec(spec)
spec.loader.exec_module(surface)


def test_real_parser_matches_reviewed_snapshot(monkeypatch):
    monkeypatch.setenv('WIKI_SERVER_URL', 'https://private.example.invalid')
    assert surface.synchronize('check') == 0
    assert 'private.example.invalid' not in str(surface.extract())


def test_required_flag_drift_fails_without_rewriting_baseline(tmp_path):
    parser = argparse.ArgumentParser(prog='wiki')
    commands = parser.add_subparsers(required=True)
    export = commands.add_parser('export')
    option = export.add_argument('--format')
    assert surface.synchronize('update', tmp_path, parser) == 0
    before = {path: path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    assert surface.synchronize('check', tmp_path, parser) == 0
    option.required = True
    assert surface.synchronize('check', tmp_path, parser) == 3
    assert all(path.read_bytes() == data for path, data in before.items())
    assert surface.synchronize('update', tmp_path, parser) == 0
    assert surface.synchronize('check', tmp_path, parser) == 0


def test_new_command_operands_are_nested_and_existing_mandatory_inputs_are_recorded():
    parser = argparse.ArgumentParser(prog='wiki')
    commands = parser.add_subparsers(required=True)
    commands.add_parser('empty')
    command = commands.add_parser('export')
    command.add_argument('destination', type=Path)
    command.add_argument('--format', choices=('json', 'text'), default='json')
    snapshot = {item['name']: item for item in surface.extract(parser)['cli']}
    assert 'wiki empty' in snapshot
    assert 'required' not in snapshot['wiki export']
    assert snapshot['wiki export']['schema']['required'] == ['destination']
    assert snapshot['wiki export']['schema']['properties']['--format']['enum'] == ['json', 'text']
    command.add_argument('--owner', required=True)
    assert surface.extract(parser)['cli'][-1]['schema']['required'] == ['--owner', 'destination']
