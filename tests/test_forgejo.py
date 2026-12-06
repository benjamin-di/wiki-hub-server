import json

import httpx
import pytest

from wiki_hub.forgejo import Forgejo, ForgejoError


def test_owner_clone_uses_person_identity_and_only_one_repository(settings):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.startswith("/api/v1/users/"):
            return httpx.Response(200, json={"id": 2})
        if request.url.path.endswith("/tokens"):
            return httpx.Response(201, json={"sha1": "synthetic-repository-token"})
        raise AssertionError(request.url)

    client = httpx.Client(base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(handle))
    forgejo = Forgejo(settings, client)
    result = forgejo.clone_credential("wiki-owner", "starter", subject="person")
    assert result == {"username": forgejo.username("person"), "token": "synthetic-repository-token",
                      "url": "https://git.example.test/wiki-owner/starter.git"}
    assert requests[-1].url.path == f"/api/v1/admin/users/{forgejo.username('person')}/tokens"
    payload = json.loads(requests[-1].content)
    assert payload["repositories"] == [{"owner": "wiki-owner", "name": "starter"}]
    assert payload["scopes"] == ["write:repository"]
    assert settings.forgejo_username not in result.values()
    assert settings.forgejo_password not in result.values()


def test_existing_external_repository_is_never_adopted(settings):
    client = httpx.Client(base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"id": 1, "private": False, "description": "Other repository"}),
    ))
    with pytest.raises(ForgejoError, match="outside wiki-hub"):
        Forgejo(settings, client).create_repository("owner", "starter")


def test_server_diagnostics_cannot_disclose_backend_response(settings):
    client = httpx.Client(base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(
        lambda request: httpx.Response(500, text="diagnostic with synthetic-backend-secret"),
    ))
    with pytest.raises(ForgejoError) as error:
        Forgejo(settings, client).request("GET", "/user")
    assert "synthetic-backend-secret" not in str(error.value)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("body", [b"synthetic-private-response", b"null", b"[]", b"{}",
                                  b'{"id":true}', b'{"id":0}', b'{"id":-1}', b'{"id":"42"}',
                                  b'{"id":9223372036854775808}'])
def test_repository_reply_requires_a_valid_immutable_identity(settings, existing, body):
    def handle(request):
        if request.method == "GET" and not existing:
            return httpx.Response(404)
        return httpx.Response(200 if existing else 201, content=body)

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    with pytest.raises(ForgejoError) as error:
        forgejo.create_repository("storage", "notebook")
    assert "synthetic-private-response" not in str(error.value)


def test_existing_managed_repository_also_requires_valid_identity(settings):
    client = httpx.Client(base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"private": True, "description": "Managed by wiki-hub"}),
    ))
    with pytest.raises(ForgejoError, match="valid repository identity"):
        Forgejo(settings, client).create_repository("storage", "notebook")


@pytest.mark.parametrize("repo", [{"id": 1}, {"id": 1, "private": False}, {"id": 1, "private": None},
                                  {"id": 1, "private": 1}, {"id": 1, "private": "true"}])
def test_created_repository_requires_explicit_private_storage_confirmation(settings, repo):
    def handle(request):
        if request.method == "GET":
            return httpx.Response(404)
        assert json.loads(request.content)["private"] is True
        return httpx.Response(201, json=repo)

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    with pytest.raises(ForgejoError, match="private repository storage"):
        forgejo.create_repository("storage", "notebook")


@pytest.mark.parametrize("method,args", [
    ("confirm_collaborator", ("storage", "notebook", "person", "read")),
    ("transfer_storage", ("storage", "target", "notebook", 42)),
    ("repository_collaborators", ("storage", "notebook")),
    ("revoke_copies", ("storage", "notebook", "person")),
    ("clone_credential", ("storage", "notebook")),
])
@pytest.mark.parametrize("body", [b"synthetic-private-response", b"null", b"[]", b"[null]",
                                  pytest.param(b"[" * 10000 + b"null" + b"]" * 10000,
                                               id="excessive-json-depth")])
def test_adapter_permission_and_credential_boundaries_reject_malformed_replies(settings, method, args, body):
    client = httpx.Client(base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=body)))
    forgejo = Forgejo(settings, client)
    kwargs = {"subject": "person"} if method == "clone_credential" else {}
    # An empty complete listing is valid for readers and token revocation.
    if body == b"[]" and method in ("repository_collaborators", "revoke_copies"):
        getattr(forgejo, method)(*args, **kwargs)
    else:
        with pytest.raises(ForgejoError) as error:
            getattr(forgejo, method)(*args, **kwargs)
        assert "synthetic-private-response" not in str(error.value)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("identifier", [1, 2**63 - 1])
def test_repository_identity_accepts_the_supported_integer_range(settings, existing, identifier):
    repo = {"id": identifier, "private": True, "description": "Managed by wiki-hub"}

    def handle(request):
        if request.method == "GET" and not existing:
            return httpx.Response(404)
        return httpx.Response(200 if existing else 201, json=repo)

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    assert forgejo.create_repository("storage", "notebook") == repo


def test_repository_deletion_verifies_id_deletes_and_confirms_absence(settings):
    path = "/api/v1/repos/storage/handbook"
    repositories = {path: {"id": 7}}
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == path:
            repo = repositories.get(path)
            return httpx.Response(200, json=repo) if repo else httpx.Response(404)
        if request.method == "DELETE" and request.url.path == path:
            repositories.pop(path, None)
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == "/api/v1/repositories/7":
            observed = next((repo for repo in repositories.values() if repo["id"] == 7), None)
            return httpx.Response(200, json=observed) if observed else httpx.Response(404)
        raise AssertionError((request.method, request.url))

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    forgejo.delete_repository("storage", "handbook", 7)
    assert repositories == {}
    assert calls == [("GET", path), ("DELETE", path), ("GET", "/api/v1/repositories/7")]


def test_repository_deletion_refuses_mismatched_id_without_sending_delete(settings):
    path = "/api/v1/repos/storage/handbook"
    repositories = {path: {"id": 8}}
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        assert request.method == "GET" and request.url.path == path
        return httpx.Response(200, json=repositories[path])

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    with pytest.raises(ForgejoError, match="repository identity"):
        forgejo.delete_repository("storage", "handbook", 7)
    assert repositories[path] == {"id": 8}
    assert calls == [("GET", path)]


def test_repository_absence_confirms_idempotent_deletion_by_immutable_id(settings):
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        assert request.method == "GET"
        assert request.url.path in {"/api/v1/repos/storage/handbook", "/api/v1/repositories/7"}
        return httpx.Response(404)

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    forgejo.delete_repository("storage", "handbook", 7)
    assert calls == [("GET", "/api/v1/repos/storage/handbook"), ("GET", "/api/v1/repositories/7")]


@pytest.mark.parametrize("subject", ["reader", "agent:fixture"])
def test_shared_copy_token_belongs_to_recipient_and_is_repository_bound(settings, subject):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.startswith("/api/v1/users/"):
            return httpx.Response(200, json={"id": 2})
        if request.url.path.endswith("/tokens"):
            return httpx.Response(201, json={"sha1": "synthetic-reader-token"})
        return httpx.Response(204)

    forgejo = Forgejo(settings, httpx.Client(
        base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(handle),
    ))
    forgejo.set_collaborator("wiki-owner", "starter", subject, "read")
    copy = forgejo.clone_credential("wiki-owner", "starter", write=False, subject=subject)
    assert copy["username"] != "wiki-owner"
    assert requests[1].method == "PUT"
    assert json.loads(requests[1].content) == {"permission": "read"}
    token = requests[-1]
    assert token.url.path == f"/api/v1/admin/users/{copy['username']}/tokens"
    assert json.loads(token.content)["repositories"] == [{"owner": "wiki-owner", "name": "starter"}]
    assert json.loads(token.content)["scopes"] == ["read:repository"]
    forgejo.set_collaborator("wiki-owner", "starter", subject, "none")
    assert requests[-1].method == "DELETE"
    assert requests[-1].url.path.endswith("/collaborators/" + copy["username"])


def test_copy_revocation_covers_legacy_tokens_and_paginates_before_deleting(settings):
    calls = []
    pages = {
        1: [{"id": 1, "name": "wiki-copy-first", "repositories": [{"owner": "owner", "name": "starter"}]}],
        2: [{"id": 2, "name": "wiki-copy-other", "repositories": [{"owner": "owner", "name": "private"}]}],
        3: [{"id": 3, "name": "unmanaged-token", "repositories": None}],
        4: [{"id": 4, "name": "wiki-copy-legacy", "repositories": None}],
        5: [],
    }

    def handle(request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=pages[int(request.url.params["page"])])
        assert len([r for r in calls if r.method == "GET"]) == 5
        return httpx.Response(204)

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                            transport=httpx.MockTransport(handle)))
    forgejo.revoke_copies("owner", "starter", "owner-subject")
    assert [r.url.path.rsplit("/", 1)[1] for r in calls if r.method == "DELETE"] == ["1", "4"]


def test_revoking_copies_of_a_nonexistent_backend_identity_does_not_create_an_account(settings):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(404)

    Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                  transport=httpx.MockTransport(handle))).revoke_copies("owner", "starter", "absent")
    assert len(calls) == 1 and calls[0].method == "GET"


@pytest.mark.parametrize("user_status,should_succeed", [(404, True), (200, False), (500, False)])
def test_remove_collaborator_accepts_422_only_when_user_absence_is_confirmed(settings, user_status, should_succeed):
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(422, json={"message": "user does not exist"})
        if request.method == "GET" and request.url.path.startswith("/api/v1/users/"):
            return httpx.Response(user_status, json={"id": 2} if user_status == 200 else None)
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    username = forgejo.username("agent:absent")
    if should_succeed:
        forgejo.set_collaborator("wiki-owner", "starter", "agent:absent", "none")
    else:
        with pytest.raises(ForgejoError, match="HTTP 422"):
            forgejo.set_collaborator("wiki-owner", "starter", "agent:absent", "none")
    assert calls == [
        ("DELETE", f"/api/v1/repos/wiki-owner/starter/collaborators/{username}"),
        ("GET", f"/api/v1/users/{username}"),
    ]


@pytest.mark.parametrize("archived", [True, False])
def test_archive_checks_forgejo_confirmation(settings, archived):
    def handle(request):
        assert request.method == "PATCH" and request.url.path == "/api/v1/repos/owner/handbook"
        assert json.loads(request.content) == {"archived": archived}
        return httpx.Response(200, json={"archived": archived})

    Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                  transport=httpx.MockTransport(handle))).set_archived("owner", "handbook", archived)


@pytest.mark.parametrize("response", [None, {}, {"archived": False}, {"archived": 1}, {"archived": "true"}])
def test_archive_never_reports_unconfirmed_backend_success(settings, response):
    client = httpx.Client(base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=response) if response is not None else httpx.Response(204),
    ))
    with pytest.raises(ForgejoError, match="confirm repository archive"):
        Forgejo(settings, client).set_archived("owner", "handbook", True)


@pytest.mark.parametrize("lost_reply", [False, True])
def test_storage_transfer_observes_identity_after_a_lost_reply(settings, lost_reply):
    moved = False
    transfers = 0

    def handle(request):
        nonlocal moved, transfers
        if request.method == "POST":
            transfers += 1
            moved = True
            if lost_reply:
                raise httpx.ReadError("Synthetic lost transfer response")
            return httpx.Response(202, json={})
        target = request.url.path == "/api/v1/repos/storage/starter"
        if target and not moved:
            return httpx.Response(404)
        return httpx.Response(200, json={"id": 42, "private": True, "name": "starter",
                                         "owner": {"login": "storage" if target else "person"}})

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    if lost_reply:
        with pytest.raises(httpx.ReadError):
            forgejo.transfer_storage("person", "storage", "starter", 42)
    forgejo.transfer_storage("person", "storage", "starter", 42)
    assert transfers == 1


def test_storage_transfer_refuses_an_unrelated_destination(settings):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"id": 99, "private": True, "name": "starter",
                                         "owner": {"login": "storage"}})

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    with pytest.raises(ForgejoError, match="occupied"):
        forgejo.transfer_storage("person", "storage", "starter", 42)
    assert len(calls) == 1 and calls[0].method == "GET"


def test_ownership_revocation_matches_repository_id_after_its_namespace_changes(settings):
    deleted = []

    def handle(request):
        if request.method == "DELETE":
            deleted.append(request.url.path)
            return httpx.Response(204)
        page = int(request.url.params["page"])
        return httpx.Response(200, json=[] if page > 1 else [
            {"id": 1, "name": "wiki-copy-moved", "repositories": [
                {"id": 42, "owner": {"login": "new-storage"}, "name": "starter"}]},
            {"id": 2, "name": "wiki-copy-unrelated", "repositories": [
                {"id": 43, "owner": {"login": "old-storage"}, "name": "unrelated"}]},
        ])

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    forgejo.revoke_repository_credentials("old-storage", "starter", 42, {"person"})
    assert len(deleted) == 2 and all(path.endswith("/1") for path in deleted)


def test_repository_access_projection_removes_unexpected_members_and_checks_permissions(settings):
    roles = {"person": "admin"}
    wanted = Forgejo.username("person")
    members = {"unexpected": "read"}

    def handle(request):
        tail = request.url.path.rsplit("/", 1)[-1]
        if "/users/" in request.url.path and "/admin/" not in request.url.path:
            return httpx.Response(200, json={"id": 1})
        if request.method == "DELETE":
            del members[tail]
            return httpx.Response(204)
        if request.method == "PUT":
            members[tail] = json.loads(request.content)["permission"]
            return httpx.Response(204)
        if tail == "permission":
            return httpx.Response(200, json={"permission": members[request.url.path.split("/")[-2]]})
        return httpx.Response(200, json=[{"login": login} for login in members]
                              if int(request.url.params["page"]) == 1 else [])

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    forgejo.project_repository_access("storage", "starter", roles)
    assert members == {wanted: "write"}
    members[wanted] = "admin"
    with pytest.raises(ForgejoError, match="permissions have not converged"):
        forgejo.confirm_repository_access("storage", "starter", roles)


def test_project_and_confirm_repository_access_ignore_repo_owner_in_roles(settings):
    forgejo_owner = Forgejo(settings).username("owner")
    reader_user = Forgejo(settings).username("reader")
    members = {reader_user: "read"}
    put_targets = []

    def handle(request):
        tail = request.url.path.rsplit("/", 1)[-1]
        if "/users/" in request.url.path:
            return httpx.Response(200, json={"login": tail})
        if request.method == "PUT":
            put_targets.append(tail)
            assert tail != forgejo_owner
            members[tail] = json.loads(request.content)["permission"]
            return httpx.Response(204)
        if tail == "permission":
            target = request.url.path.split("/")[-2]
            assert target != forgejo_owner
            return httpx.Response(200, json={"permission": members[target]})
        return httpx.Response(200, json=[{"login": login} for login in members]
                              if int(request.url.params["page"]) == 1 else [])

    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    roles = {"owner": "admin", "reader": "write"}
    forgejo.project_repository_access(forgejo_owner, "starter", roles)
    assert put_targets == [reader_user]
    assert members == {reader_user: "write"}
