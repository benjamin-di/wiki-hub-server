"""Machine-checked surface.json drift guard and shrinking-uncovered coverage ratchet."""
from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SURFACE_PATH = ROOT / "surface.json"
TESTS_DIR = ROOT / "tests"
SECTIONS = (
    "tools",
    "prompts",
    "resources",
    "resource_templates",
    "instructions",
    "cli",
    "environment",
    "configuration",
    "profiles",
    "web",
)

# Shrinking-only allowlist of declared surfaces not yet tagged with @pytest.mark.surface(...).
# Adding a new public CLI command without a tagged test fails CI.
# Tagging a test for a surface below without removing it from this set also fails CI.
UNCOVERED_SURFACES: frozenset[str] = frozenset({
    "cli:wiki",
    "cli:wiki access",
    "cli:wiki agent",
    "cli:wiki agent add",
    "cli:wiki agent list",
    "cli:wiki agent revoke",
    "cli:wiki archive",
    "cli:wiki clone",
    "cli:wiki contribute",
    "cli:wiki create",
    "cli:wiki creation-attempt",
    "cli:wiki creation-attempt inspect",
    "cli:wiki creation-attempt list",
    "cli:wiki creation-attempt retire",
    "cli:wiki delete",
    "cli:wiki docs",
    "cli:wiki drive",
    "cli:wiki drive connect",
    "cli:wiki drive devices",
    "cli:wiki drive ingest-now",
    "cli:wiki drive status",
    "cli:wiki jobs",
    "cli:wiki list",
    "cli:wiki log",
    "cli:wiki login",
    "cli:wiki mcp",
    "cli:wiki purge",
    "cli:wiki read",
    "cli:wiki refile",
    "cli:wiki rename",
    "cli:wiki reopen",
    "cli:wiki restore",
    "cli:wiki rollback",
    "cli:wiki session",
    "cli:wiki session cancel",
    "cli:wiki session conversation",
    "cli:wiki session events",
    "cli:wiki session list",
    "cli:wiki session open",
    "cli:wiki session resume",
    "cli:wiki session status",
    "cli:wiki session stop",
    "cli:wiki session submit",
    "cli:wiki settings",
    "cli:wiki share",
    "cli:wiki short-name",
    "cli:wiki short-name get",
    "cli:wiki short-name set",
    "cli:wiki transfer-owner",
    "cli:wiki unshare",
    "cli:wiki user",
    "cli:wiki user resume",
    "cli:wiki user set",
    "cli:wiki user status",
    "cli:wiki user suspend",
})


def _load_surface_module():
    spec = importlib.util.spec_from_file_location("surface_script", ROOT / "scripts" / "surface.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _declared_surfaces(data: dict) -> set[str]:
    declared: set[str] = set()
    for section in SECTIONS:
        for entry in data.get(section, []):
            declared.add(f"{section}:{entry['name']}")
    return declared


def _surface_markers_in_call(node: ast.Call) -> list[str]:
    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and func.attr == "surface"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "mark"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "pytest"
    ):
        return []
    found: list[str] = []
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            found.append(arg.value)
    return found


def _collect_marked_surfaces(tests_dir: Path = TESTS_DIR) -> set[str]:
    marked: set[str] = set()
    for path in sorted(tests_dir.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                marked.update(_surface_markers_in_call(node))
    return marked


def test_surface_snapshot_matches_live_declarations() -> None:
    assert SURFACE_PATH.exists(), "surface.json is missing; run `uv run python scripts/surface.py update`"
    committed = json.loads(SURFACE_PATH.read_text(encoding="utf-8"))
    assert committed.get("schema") == 1
    assert set(committed.get("coverage", {})) == set(SECTIONS)
    live = _load_surface_module().extract()
    assert committed == live, (
        "surface.json drifted from public CLI declarations; "
        "review compatibility and run `uv run python scripts/surface.py update`"
    )


def test_surface_coverage_ratchet() -> None:
    committed = json.loads(SURFACE_PATH.read_text(encoding="utf-8"))
    declared = _declared_surfaces(committed)
    marked = _collect_marked_surfaces()

    unknown_markers = sorted(marked - declared)
    assert not unknown_markers, f"Unknown @pytest.mark.surface entries not in surface.json: {unknown_markers}"

    stale_uncovered = sorted(UNCOVERED_SURFACES - declared)
    assert not stale_uncovered, f"Stale entries in UNCOVERED_SURFACES not in surface.json: {stale_uncovered}"

    tighten_ratchet = sorted(marked & UNCOVERED_SURFACES)
    assert not tighten_ratchet, (
        "Covered surfaces must be removed from UNCOVERED_SURFACES so the ratchet only tightens: "
        f"{tighten_ratchet}"
    )

    missing = sorted(declared - marked - UNCOVERED_SURFACES)
    assert not missing, (
        "New or uncovered surfaces must be tagged with @pytest.mark.surface(...): "
        f"{missing}"
    )
