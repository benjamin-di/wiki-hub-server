"""Exercise the actual Unix transport and byte-identical frozen synthetic fixtures."""

import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path

import pytest

from wiki_hub.workspace_protocol import (
    FIXTURES_SHA256,
    BrokerClient,
    ControlError,
    check_result,
    decode,
    encode,
    read_document,
    valid,
)

FIXTURES = Path(__file__).parent / "fixtures" / "hosted-runtime-v5.json"
EXAMPLES = json.loads(FIXTURES.read_bytes())


def example(kind):
    return copy.deepcopy(next(row["value"] for row in EXAMPLES["valid"] if row["kind"] == kind))


def test_frozen_examples_are_byte_identical_and_validate():
    assert hashlib.sha256(FIXTURES.read_bytes()).hexdigest() == FIXTURES_SHA256
    for row in EXAMPLES["valid"]:
        assert valid(row["kind"], row["value"]), row
    for row in EXAMPLES["invalid"]:
        assert not valid(row["kind"], row["value"]), row


@pytest.mark.parametrize("body", [b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'"\xff"',
                                  b'{"a":1e999}', b'[' * 100000 + b']' * 100000],
                         ids=["duplicate", "nan", "infinity", "utf8", "float-overflow", "nesting"])
def test_invalid_json_is_rejected(body):
    with pytest.raises((ValueError, UnicodeError)):
        decode(body)


def test_booleans_never_substitute_for_integer_authority():
    document = example("receipt")
    document["epoch"] = True
    assert not valid("receipt", document)


def test_guard_observation_refuses_app_owned_and_symlink_files(tmp_path):
    path = tmp_path / "guard.json"
    path.write_text('{}')
    assert read_document(path, trusted=True) is None
    link = tmp_path / "link"
    link.symlink_to(path)
    assert read_document(link) is None


async def exchange(tmp_path, request, handler, **client_options):
    path = tmp_path / "broker.sock"
    server = await asyncio.start_unix_server(handler, path)
    try:
        return await BrokerClient(path, peer_uid=os.getuid(), **client_options).call(request)
    finally:
        server.close()
        await server.wait_closed()


async def read_request(reader):
    headers = await reader.readuntil(b'\r\n\r\n')
    length = int(next(line.split(b':', 1)[1] for line in headers.split(b'\r\n')
                      if line.lower().startswith(b'content-length:')))
    return decode(await reader.readexactly(length))


async def reply(writer, value, extra=b'', suffix=b''):
    data = encode(value)
    writer.write(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n'
                 + b'Content-Length: ' + str(len(data)).encode() + b'\r\n' + extra + b'\r\n' + data + suffix)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


async def test_actual_uds_checks_connected_peer_before_sending(tmp_path):
    path = tmp_path / "broker.sock"
    received = asyncio.Future()

    async def peer(reader, writer):
        received.set_result(await reader.read())
        writer.close()

    server = await asyncio.start_unix_server(peer, path)
    try:
        with pytest.raises(ControlError):
            await BrokerClient(path, peer_uid=os.getuid() + 1).call(example("control_request"))
        assert await asyncio.wait_for(received, 1) == b''
    finally:
        server.close()
        await server.wait_closed()


async def test_actual_uds_returns_canonical_bound_result(tmp_path):
    request = example("control_request")
    response = example("control_result")
    assert request['operation'] == response['operation'] == 'open'

    async def peer(reader, writer):
        assert await read_request(reader) == request
        await reply(writer, response)

    assert await exchange(tmp_path, request, peer) == response['result']


@pytest.mark.parametrize("extra,suffix", [(b'Content-Length: 1\r\n', b''),
                                           (b'Transfer-Encoding: chunked\r\n', b''),
                                           (b'Content-Encoding: gzip\r\n', b''), (b'', b'X')])
async def test_malformed_response_framing_is_closed(tmp_path, extra, suffix):
    async def peer(reader, writer):
        await read_request(reader)
        await reply(writer, example("control_result"), extra, suffix)

    with pytest.raises(ControlError):
        await exchange(tmp_path, example("control_request"), peer)


async def test_prompt_utf8_byte_bound_precedes_any_socket_connection(tmp_path):
    request = next(copy.deepcopy(row['value']) for row in EXAMPLES['valid']
                   if row['kind'] == 'control_request' and row['value']['operation'] == 'submit')
    request['prompt'] = 'é' * 32769
    with pytest.raises(ControlError) as refused:
        await BrokerClient(tmp_path / 'not-created').call(request)
    assert refused.value.code == 'bounds'


async def test_total_control_deadline_is_not_per_phase(tmp_path, monkeypatch):
    import wiki_hub.workspace_protocol as protocol
    monkeypatch.setattr(protocol, 'CONTROL_SECONDS', 0.05)
    finished = asyncio.Event()

    async def peer(reader, writer):
        await read_request(reader)
        await reader.read()
        writer.close()
        finished.set()

    with pytest.raises(ControlError):
        await exchange(tmp_path, example('control_request'), peer)
    await asyncio.wait_for(finished.wait(), 1)


def test_response_binding_and_immutable_deadline_are_enforced():
    request = example('control_request')
    response = example('control_result')
    response['session'] = 'f' * 16
    with pytest.raises(ControlError):
        check_result(request, response, 200)
    request = next(copy.deepcopy(row['value']) for row in EXAMPLES['valid']
                   if row['kind'] == 'control_request' and row['value']['operation'] == 'submit')
    response = next(copy.deepcopy(row['value']) for row in EXAMPLES['valid']
                    if row['kind'] == 'control_result' and row['value']['operation'] == 'submit')
    response['result']['acceptance']['deadline_at'] += 1
    with pytest.raises(ControlError):
        check_result(request, response, 200)
