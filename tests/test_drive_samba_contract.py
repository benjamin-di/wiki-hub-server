"""Offline controls for the opt-in real Samba acceptance assertions."""

from subprocess import CompletedProcess

import pytest
from test_drive_samba_acceptance import assert_authentication_refused
from test_drive_samba_integration import assert_authentication_refused as assert_engine_authentication_refused


@pytest.mark.parametrize("engine", [False, True])
@pytest.mark.parametrize("status", ["LOGON_FAILURE", "NO_SUCH_USER", "ACCOUNT_DISABLED"])
def test_only_explicit_authentication_refusal_proves_password_rejection(status, engine):
    result = CompletedProcess([], 1, b"", f"session setup failed: NT_STATUS_{status}\n".encode())
    if engine:
        result.stdout, result.stderr = result.stdout.decode(), result.stderr.decode()
    (assert_engine_authentication_refused if engine else assert_authentication_refused)(result)


@pytest.mark.parametrize("engine", [False, True])
@pytest.mark.parametrize("code,output", [
    (0, b"session setup failed: NT_STATUS_LOGON_FAILURE\n"),
    (1, b"NT_STATUS_CONNECTION_REFUSED\n"),
    (1, b"session setup failed: NT_STATUS_CONNECTION_DISCONNECTED\n"),
    (1, b"tree connect failed: NT_STATUS_ACCESS_DENIED\n"),
    (1, b""),
])
def test_transport_failure_or_share_denial_never_proves_authentication_rejection(code, output, engine):
    result = CompletedProcess([], code, output.decode() if engine else output, "" if engine else b"")
    with pytest.raises(AssertionError):
        (assert_engine_authentication_refused if engine else assert_authentication_refused)(result)
