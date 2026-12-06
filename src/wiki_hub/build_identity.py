"""Offline application identity; build inputs are never read from runtime environment."""

import json
import re
import sys
import tomllib
from dataclasses import asdict, dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

METADATA = Path(__file__).with_name("_build_identity.json")


def normalize_version(value):
    value = value.removeprefix("v")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[a-zA-Z0-9.+-]*)", value):
        raise ValueError("Build version must be an application release version.")
    return value


@dataclass(frozen=True)
class BuildIdentity:
    version: str
    source_revision: str
    service: str = "wiki-hub"

    @property
    def short_revision(self):
        return self.source_revision[:12]


def validate_identity(data, installed_version):
    if (not isinstance(data, dict) or set(data) != {"service", "version", "source_revision"}
            or data["service"] != "wiki-hub" or not isinstance(data["version"], str)
            or normalize_version(data["version"]) != installed_version
            or not isinstance(data["source_revision"], str)
            or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", data["source_revision"])):
        raise ValueError("Build identity conflicts with the installed application or lacks a full source revision.")
    return BuildIdentity(installed_version, data["source_revision"].lower())


def read_identity(installed_version, path=METADATA):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return BuildIdentity(installed_version, "unknown")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid application build identity.") from exc
    return validate_identity(data, installed_version)


def write_identity(build_version, source_revision, *, project=Path("pyproject.toml"), output=METADATA):
    application_version = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    identity = validate_identity({"service": "wiki-hub", "version": build_version,
                                  "source_revision": source_revision}, application_version)
    output.write_text(json.dumps(asdict(identity), sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    write_identity(*sys.argv[1:])
else:
    try:
        installed_version = version("wiki-hub")
    except PackageNotFoundError:
        installed_version = "dev"
    IDENTITY = read_identity(installed_version)
