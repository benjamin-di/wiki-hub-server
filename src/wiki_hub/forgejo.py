"""Small Forgejo adapter. Server credentials never leave this process."""

import secrets
import uuid
from urllib.parse import quote

import httpx


class ForgejoError(Exception):
    pass


class Forgejo:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(
            base_url=settings.forgejo_url + "/api/v1",
            auth=(settings.forgejo_username, settings.forgejo_password),
            timeout=30,
            trust_env=False,
        )

    def request(self, method, path, **kwargs):
        response = self.client.request(method, path, **kwargs)
        if not response.is_success:
            raise ForgejoError(f"Forgejo request failed (HTTP {response.status_code}).")
        return self._json(response) if response.content else None

    @staticmethod
    def _json(response):
        try:
            return response.json()
        except (ValueError, RecursionError):
            raise ForgejoError("Forgejo returned an invalid JSON response.") from None

    def ensure_owner(self, subject):
        # This is a backend account, never an alternative human sign-in.
        username = self.username(subject)
        return self._ensure_account(username)

    def ensure_storage(self, slug):
        # A disjoint namespace: no human subject can select this account.
        return self._ensure_account("wiki-store-" + uuid.uuid5(uuid.NAMESPACE_URL, slug).hex[:24])

    def _ensure_account(self, username):
        response = self.client.get("/users/" + username)
        if response.status_code == 404:
            self.request("POST", "/admin/users", json={
                "username": username, "email": username + "@accounts.example.invalid",
                "password": secrets.token_urlsafe(48), "must_change_password": False,
                "send_notify": False, "visibility": "private",
            })
        elif not response.is_success:
            raise ForgejoError(f"Cannot check repository owner (HTTP {response.status_code}).")
        return username

    @staticmethod
    def username(subject):
        return "wiki-" + uuid.uuid5(uuid.NAMESPACE_URL, subject).hex[:24]

    def create_repository(self, owner, slug):
        response = self.client.get(f"/repos/{owner}/{slug}")
        if response.status_code == 404:
            repo = self.request("POST", f"/admin/users/{owner}/repos", json={
                "name": slug, "private": True, "auto_init": False,
                "default_branch": "main", "description": "Managed by wiki-hub",
            })
        elif not response.is_success:
            raise ForgejoError(f"Cannot check repository (HTTP {response.status_code}).")
        else:
            repo = self._json(response)
            if (not isinstance(repo, dict) or repo.get("private") is not True
                    or repo.get("description") != "Managed by wiki-hub"):
                raise ForgejoError("A repository with this name already exists outside wiki-hub.")
        if not isinstance(repo, dict) or type(repo.get("id")) is not int or not 0 < repo["id"] < 2**63:
            raise ForgejoError("Forgejo did not confirm a valid repository identity.")
        if repo.get("private") is not True:
            raise ForgejoError("Forgejo did not confirm private repository storage.")
        return repo

    def repository_url(self, owner, slug, public=False):
        base = self.settings.forgejo_public_url if public else self.settings.forgejo_url
        return f"{base}/{quote(owner)}/{quote(slug)}.git"

    def branch_tip(self, owner, slug, branch="main", *, timeout=None):
        """Return the current commit SHA of a branch via Forgejo's lightweight branch API."""
        kwargs = {"timeout": timeout} if timeout is not None else {}
        path = f"/repos/{quote(owner, safe='')}/{quote(slug, safe='')}/branches/{quote(branch, safe='')}"
        response = self.client.get(path, **kwargs)
        if response.status_code == 404:
            return None
        if not response.is_success:
            raise ForgejoError(f"Cannot check branch tip (HTTP {response.status_code}).")
        data = self._json(response)
        if not isinstance(data, dict):
            return None
        commit = data.get("commit")
        sha = commit.get("id") if isinstance(commit, dict) else None
        return sha if isinstance(sha, str) and sha else None

    def delete_repository(self, owner, slug, identifier):
        """Delete a Forgejo repository after verifying its recorded immutable ID.

        Forgejo 17 exposes ``GET /repos/{owner}/{slug}``,
        ``DELETE /repos/{owner}/{slug}``, and ``GET /repositories/{id}``.
        Verify the recorded repository ID before issuing ``DELETE`` and confirm
        the immutable ID returns 404 afterward so retries after a lost response
        complete idempotently without deleting a mismatched repository.
        """
        if type(identifier) is not int or identifier <= 0:
            raise ForgejoError("Cannot confirm a valid recorded repository identity before permanent deletion.")

        def confirm_absent():
            response = self.client.get(f"/repositories/{identifier}")
            if response.status_code != 404:
                raise ForgejoError("Cannot confirm removal of the recorded repository ID. "
                                   "Inspect its storage identity before retrying permanent deletion.")

        path = f"/repos/{owner}/{slug}"
        response = self.client.get(path)
        if response.status_code == 404:
            confirm_absent()
            return
        repo = self._json(response) if response.is_success else None
        if not isinstance(repo, dict) or repo.get("id") != identifier:
            raise ForgejoError("Cannot confirm the repository identity before permanent deletion.")
        response = self.client.delete(path)
        if response.status_code not in (204, 404):
            raise ForgejoError("Repository deletion is pending; retry permanent deletion.")
        confirm_absent()

    def set_archived(self, owner, slug, archived):
        repo = self.request("PATCH", f"/repos/{owner}/{slug}", json={"archived": archived})
        if not isinstance(repo, dict) or repo.get("archived") is not archived:
            raise ForgejoError("Cannot confirm repository archive status; retry the operation.")

    def set_collaborator(self, owner, slug, subject, role):
        username = self.username(subject) if role == "none" else self.ensure_owner(subject)
        path = f"/repos/{owner}/{slug}/collaborators/{username}"
        if role == "none":
            response = self.client.delete(path)
            if response.status_code == 422:
                # Forgejo 17 DeleteCollaborator returns 422 when the user does not exist;
                # confirm absence before treating removal as complete.
                if self.client.get(f"/users/{username}").status_code == 404:
                    return
            if response.status_code not in (204, 404):
                raise ForgejoError(f"Cannot remove Git access (HTTP {response.status_code}). Retry unshare.")
        else:
            self.request("PUT", path, json={"permission": "write" if role in ("write", "admin") else "read"})

    def confirm_collaborator(self, owner, slug, subject, role):
        path = f"/repos/{owner}/{slug}/collaborators/{self.username(subject)}/permission"
        response = self.client.get(path)
        if role == "none" and response.status_code == 404:
            return
        if not response.is_success:
            raise ForgejoError("Cannot confirm repository permissions; retry the ownership operation.")
        repo = self._json(response)
        if not isinstance(repo, dict):
            raise ForgejoError("Cannot confirm repository permissions; retry the ownership operation.")
        permission = repo.get("permission")
        if permission != ("write" if role in ("write", "admin") else "read" if role != "none" else "none"):
            raise ForgejoError("Repository permissions have not converged; retry the ownership operation.")

    def transfer_storage(self, owner, target, slug, identifier):
        """Observe by immutable ID before retrying a possibly accepted transfer."""
        def matches(repo, namespace):
            return (isinstance(repo, dict) and type(repo.get("id")) is int and repo["id"] == identifier
                    and repo.get("private") is True
                    and repo.get("name") == slug and isinstance(repo.get("owner"), dict)
                    and repo["owner"].get("login") == namespace)

        response = self.client.get(f"/repos/{target}/{slug}")
        if response.is_success:
            if not matches(self._json(response), target):
                raise ForgejoError("The storage destination is occupied; no repository was adopted.")
            return
        if response.status_code != 404:
            raise ForgejoError("Cannot observe the storage destination; retry the ownership operation.")
        repo = self.request("GET", f"/repos/{owner}/{slug}")
        if not matches(repo, owner):
            raise ForgejoError("The source repository identity changed; inspect the ownership operation.")
        self.request("POST", f"/repos/{owner}/{slug}/transfer", json={"new_owner": target})
        repo = self.request("GET", f"/repos/{target}/{slug}")
        if not matches(repo, target):
            raise ForgejoError("Storage transfer is not confirmed; retry the ownership operation.")

    def repository_collaborators(self, owner, slug):
        result = set()
        for page in range(1, 1001):
            rows = self.request("GET", f"/repos/{owner}/{slug}/collaborators", params={"page": page, "limit": 100})
            if not isinstance(rows, list):
                raise ForgejoError("Cannot confirm the complete repository access list.")
            if not rows:
                return result
            for row in rows:
                login = row.get("login") if isinstance(row, dict) else None
                if not isinstance(login, str) or not login or "/" in login:
                    raise ForgejoError("Cannot confirm a repository collaborator identity.")
                result.add(login)
        raise ForgejoError("The repository access list is incomplete.")

    def confirm_repository_access(self, owner, slug, roles):
        collaborators = {subject: role for subject, role in roles.items() if self.username(subject) != owner}
        expected = {self.username(subject) for subject in collaborators}
        if self.repository_collaborators(owner, slug) - {owner} != expected:
            raise ForgejoError("Repository access has not converged; retry the ownership operation.")
        for subject, role in sorted(collaborators.items()):
            self.confirm_collaborator(owner, slug, subject, role)

    def project_repository_access(self, owner, slug, roles):
        collaborators = {subject: role for subject, role in roles.items() if self.username(subject) != owner}
        expected = {self.username(subject) for subject in collaborators}
        for username in sorted(self.repository_collaborators(owner, slug) - expected - {owner}):
            self.request("DELETE", f"/repos/{owner}/{slug}/collaborators/{username}")
        for subject, role in sorted(collaborators.items()):
            self.set_collaborator(owner, slug, subject, role)
        self.confirm_repository_access(owner, slug, collaborators)

    def revoke_copies(self, owner, slug, subject):
        username = self.username(subject)
        self._revoke_copies(owner, slug, username)

    def revoke_repository_credentials(self, owner, slug, identifier, subjects):
        # Include the old storage account itself, and ID-bound tokens after a move.
        for username in sorted({owner, *(self.username(subject) for subject in subjects)}):
            self._revoke_copies(owner, slug, username, identifier)

    def _revoke_copies(self, owner, slug, username, identifier=None):
        path = f"/admin/users/{username}/tokens"
        matched = []

        def matches(repo):
            if not isinstance(repo, dict):
                raise ForgejoError("Unexpected Git copy repository; retry the permission change.")
            if identifier is not None and type(repo.get("id")) is int and repo["id"] == identifier:
                return True
            namespace = repo.get("owner")
            if isinstance(namespace, dict):
                namespace = namespace.get("login")
            if (not isinstance(namespace, str) or not namespace
                    or not isinstance(repo.get("name"), str) or not repo["name"]):
                raise ForgejoError("Unexpected Git copy repository; retry the permission change.")
            return namespace == owner and repo["name"] == slug

        # Gather before deleting so pagination cannot skip tokens as rows disappear.
        for page in range(1, 1001):
            response = self.client.get(path, params={"page": page, "limit": 100})
            if response.status_code == 404:
                return
            if not response.is_success:
                raise ForgejoError("Cannot check existing Git copies; retry the permission change.")
            tokens = self._json(response)
            if not isinstance(tokens, list):
                raise ForgejoError("Unexpected Git copy listing; retry the permission change.")
            if not tokens:
                break
            for token in tokens:
                if not isinstance(token, dict) or not isinstance(token.get("name"), str) or not token["name"]:
                    raise ForgejoError("Unexpected Git copy listing; retry the permission change.")
                if not token.get("name", "").startswith("wiki-copy-"):
                    continue
                repositories = token.get("repositories")
                if repositories is not None and not isinstance(repositories, list):
                    raise ForgejoError("Unexpected Git copy repositories; retry the permission change.")
                if not repositories or any(matches(repo) for repo in repositories):
                    if type(token.get("id")) is not int or not 0 < token["id"] < 2**63:
                        raise ForgejoError("Unexpected Git copy identifier; retry the permission change.")
                    matched.append(token["id"])
        else:
            raise ForgejoError("Git copy listing is incomplete; no revocation was reported successful.")
        for identifier in matched:
            response = self.client.delete(path + "/" + str(identifier))
            if response.status_code not in (204, 404):
                raise ForgejoError("Cannot revoke an existing Git copy; retry the permission change.")

    def clone_credential(self, owner, slug, write=True, *, subject):
        username = self.ensure_owner(subject)
        token = self.request("POST", f"/admin/users/{username}/tokens", json={
            "name": "wiki-copy-" + uuid.uuid4().hex[:16],
            "scopes": ["write:repository" if write else "read:repository"],
            "repositories": [{"owner": owner, "name": slug}],
        })
        if not isinstance(token, dict) or not isinstance(token.get("sha1"), str) or not token["sha1"]:
            raise ForgejoError("Forgejo did not confirm a Git copy credential.")
        return {"url": self.repository_url(owner, slug, public=True), "username": username, "token": token["sha1"]}
