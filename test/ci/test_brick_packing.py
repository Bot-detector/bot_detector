import ast
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PROJECTS_ROOT = REPO_ROOT / "projects"


def _brick_imports(root: Path) -> set[str]:
    """Collect bot_detector.<brick> modules imported anywhere under root."""
    names: set[str] = set()
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_bytes())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return {
        ".".join(name.split(".")[:2])
        for name in names
        if name.startswith("bot_detector.") and "." in name
    }


def _packed_bricks(project: Path) -> dict[str, set[str]]:
    """Map each declared [tool.polylith.bricks] target to its imports."""
    config = tomllib.loads((project / "pyproject.toml").read_text())
    bricks = config["tool"].get("polylith", {}).get("bricks", {})
    return {
        ".".join(Path(target).parts[-2:]): _brick_imports((project / target).resolve())
        for target in bricks
    }


def test_project_wheels_pack_every_imported_brick() -> None:
    """Dev-mode sys.path masks bricks missing from [tool.polylith.bricks].

    The prd worker_report_clickhouse crash-looped because its wheel packed
    only the declared bricks while the base imported bot_detector.wide_event.
    Imports resolve from source in tests and CI, so only this static check
    sees the gap.
    """
    violations: list[str] = []
    checked = [
        project
        for project in sorted(PROJECTS_ROOT.iterdir())
        if (project / "pyproject.toml").exists()
    ]
    assert checked, "no projects found"
    for project in checked:
        packed = _packed_bricks(project)
        for brick, imports in sorted(packed.items()):
            for missing in sorted(imports - set(packed)):
                violations.append(
                    f"{project.name}: {brick} imports unpacked brick {missing}"
                )
    assert violations == []
