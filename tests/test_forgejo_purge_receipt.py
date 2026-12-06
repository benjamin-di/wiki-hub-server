"""Immutable-ID verification guards Forgejo repository deletion; no external endpoints."""

from types import SimpleNamespace

import httpx
import pytest

from wiki_hub.forgejo import Forgejo, ForgejoError


def test_absent_path_and_immutable_id_confirm_idempotent_deletion():
    calls = []

    def absent(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(404)

    adapter = Forgejo(SimpleNamespace(), httpx.Client(base_url="https://git.example.test/api/v1",
                                                    transport=httpx.MockTransport(absent)))
    for _ in range(2):
        adapter.delete_repository("storage", "handbook", 7)
    assert calls == [("GET", "/api/v1/repos/storage/handbook"), ("GET", "/api/v1/repositories/7")] * 2


@pytest.mark.parametrize("identifier", [None, False, True, 0, -1, "7", "7/../8"])
def test_invalid_recorded_identity_cannot_be_confirmed_absent(identifier):
    def unexpected(request):
        raise AssertionError("An invalid identity must not reach the backend")

    adapter = Forgejo(SimpleNamespace(), httpx.Client(base_url="https://git.example.test/api/v1",
                                                    transport=httpx.MockTransport(unexpected)))
    with pytest.raises(ForgejoError, match="valid recorded repository identity"):
        adapter.delete_repository("storage", "handbook", identifier)
