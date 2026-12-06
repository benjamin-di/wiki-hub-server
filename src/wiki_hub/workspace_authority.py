"""Guard-owned admission and storage observations, independent of broker readiness."""

from uuid import UUID

from .build_identity import IDENTITY
from .drive import DriveUnavailable
from .workspace_protocol import FIXTURES_SHA256, read_document, valid


class Authority:
    def __init__(self, workspaces):
        self.workspaces = workspaces
        self.read = read_document

    def admission(self, owner, wikis):
        ws = self.workspaces
        now = ws.now()
        root = ws.settings.workspace_admission_dir
        permit = self.read(root / "admission.json", trusted=True)
        if (not valid("admission", permit) or permit["mode"] == "disabled"
                or permit["fixtures_sha256"] != FIXTURES_SHA256
                or permit["artifacts"]["hub_source"] != IDENTITY.source_revision
                or not permit["issued_at"] <= now + 30
                or not permit["issued_at"] < permit["expires_at"] <= permit["issued_at"] + 7200
                or permit["expires_at"] <= now
                or not permit["subjects"] or not permit["wikis"]
                or {"issuer": owner.issuer, "subject": owner.subject} not in permit["subjects"]
                or not set(wikis) <= set(permit["wikis"])):
            raise DriveUnavailable("Hosted workspace admission is unavailable or expired.")
        if permit["mode"] == "acceptance":
            if len(permit["subjects"]) > 2 or len(permit["wikis"]) > 2 or permit["evidence"]:
                raise DriveUnavailable("Hosted acceptance admission is invalid.")
        else:
            manifest = self.read(root / "activation-manifest.json", trusted=True)
            if not valid("activation_manifest", manifest) or manifest["state"] != "active":
                raise DriveUnavailable("Hosted activation evidence is unavailable.")
            initial = manifest["initial_admission"]
            if (any(initial[k] != permit[k] for k in permit if k not in ("issued_at", "expires_at"))
                    or initial["mode"] != "general" or not permit["evidence"]
                    or initial["issued_at"] > manifest["activated_at"]
                    or initial["expires_at"] <= manifest["activated_at"]
                    or manifest["activated_at"] > now + 30):
                raise DriveUnavailable("Hosted activation does not match its admission.")
            for digest in {*permit["evidence"].values(), manifest["activation_receipt_sha256"]}:
                receipt = self.read(root / "evidence" / (digest + ".json"), trusted=True, digest=digest)
                if (not valid("acceptance", receipt)
                        or any(receipt[k] != permit[k] for k in (
                            "contract_revision", "fixtures_sha256", "artifacts", "subjects", "wikis"))
                        or not receipt["installed_at"] <= receipt["observed_at"] <= manifest["activated_at"]
                        or manifest["activated_at"] - receipt["observed_at"] > 86400):
                    raise DriveUnavailable("Hosted acceptance evidence cannot be verified.")
        return permit

    def storage(self, number):
        ws = self.workspaces
        runtime = ws.state.workspace_runtime_number(number)
        if runtime is None:
            raise DriveUnavailable("Hosted storage has no bound owner.")
        owner = ws.owner_record(runtime)
        permit = self.admission(owner, ())
        receipt = self.read(ws.receipts / "storage.json", trusted=True)
        if (not valid("storage_ready", receipt) or receipt["state"] != "ready" or receipt["reason"] != "none"
                or not ws.now() - 60 <= receipt["observed_at"] <= ws.now() + 30
                or receipt["storage_config_sha256"] != permit["artifacts"]["storage_config_sha256"]):
            raise DriveUnavailable("Hosted storage quotas are not freshly qualified.")
        slots = receipt["slots"]
        matches = [slot for slot in slots if slot["runtime"] == f"wr{number}"]
        if (len(matches) != 1 or len({slot["runtime"] for slot in slots}) != len(slots)
                or len({(slot["projection"]["filesystem_uuid"], slot["projection"]["project_id"])
                        for slot in slots}) != len(slots)):
            raise DriveUnavailable("Hosted storage slot binding is ambiguous.")
        slot = matches[0]
        if (slot["owner"] != {"issuer": owner.issuer, "subject": owner.subject}
                or slot["home"]["uid"] != 1000000 + number):
            raise DriveUnavailable("Hosted storage slot belongs to another owner.")
        try:
            for area in (slot["home"], slot["projection"], *receipt["stores"].values()):
                UUID(area["filesystem_uuid"])
        except ValueError:
            raise DriveUnavailable("Hosted storage filesystem identity is invalid.") from None
        root = ws.views.person_root(number)
        if root.is_symlink() or not root.is_dir():
            raise DriveUnavailable("Hosted quota project must be provisioned before use.")
        return permit
