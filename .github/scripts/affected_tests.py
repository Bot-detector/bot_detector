import ast
import subprocess
import sys
import tomllib
from pathlib import Path

SIM = Path("test/sim")
ALL = {Path("test/bases"), Path("test/components"), SIM, Path("test/ci")}


def dependencies(path: Path) -> set[str]:
    """Collect brick and scenario imports, including imports inside functions."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith("dst.scenarios."):
                names.add(node.value.split(":")[0])
    return {
        ".".join(name.split(".")[: 3 if name.startswith("dst.scenarios.") else 2])
        for name in names
        if name.startswith(("bot_detector.", "dst."))
    }


def affected_tests(affected: set[str]) -> set[Path]:
    """Follow reverse imports at brick granularity and through DST scenarios."""
    graph: dict[str, set[str]] = {}
    for root in ("bases", "components", "dst"):
        for file in Path(root).rglob("*.py"):
            if root == "dst":
                key = ".".join(
                    file.with_suffix("").parts[
                        : 3 if file.parts[1] == "scenarios" else 2
                    ]
                )
            else:
                key = ".".join(file.parts[1:3])
            graph.setdefault(key, set()).update(dependencies(file))
    while new := {name for name, deps in graph.items() if affected & deps} - affected:
        affected.update(new)

    paths: set[Path] = set()
    for root in ("test/bases/bot_detector", "test/components/bot_detector"):
        for directory in Path(root).iterdir():
            if f"bot_detector.{directory.name}" in affected or any(
                dependencies(file) & affected for file in directory.rglob("*.py")
            ):
                paths.add(directory)
    paths.update(
        file for file in SIM.glob("test_*.py") if dependencies(file) & affected
    )
    return paths


def project_tests(project: Path) -> set[Path]:
    config = tomllib.loads((project / "pyproject.toml").read_text())
    bricks = config["tool"]["polylith"]["bricks"]
    return {
        directory
        for brick in bricks
        if any((directory := Path("test", *Path(brick).parts[-3:])).rglob("test_*.py"))
    }


def select(changes: list[Path]) -> set[Path]:
    selected: set[Path] = set()
    affected: set[str] = set()
    for path in changes:
        if path.suffix == ".md":
            continue
        match path.parts:
            case ("bases" | "components", "bot_detector", brick, *_):
                affected.add(f"bot_detector.{brick}")
            case ("dst", "scenarios", file) if file != "__init__.py":
                affected.add(f"dst.scenarios.{path.stem}")
                selected.update(
                    {SIM / "test_scenario_naming.py", SIM / "test_style_rules.py"}
                )
            case ("dst", *_):
                selected.add(SIM)
            case ("projects", project, *_):
                directory = Path("projects", project)
                if (directory / "pyproject.toml").exists():
                    selected.update(project_tests(directory))
            case ("test", "sim", *_):
                selected.add(SIM / "test_style_rules.py")
                selected.add(
                    path if path.is_file() and path.match("test_*.py") else SIM
                )
            case ("test", "bases" | "components", "bot_detector", brick, *_):
                selected.add(
                    path
                    if path.is_file()
                    and path.name.startswith("test_")
                    and path.suffix == ".py"
                    else Path(*path.parts[:4])
                )
            case ("test", "ci", *_):
                selected.add(Path("test/ci"))
            case ("_infra", "_clickhouse", *_):
                affected.add("bot_detector.clickhouse")
            case (
                (".github", "workflows", "_common.yml" | "tests.yml" | "sim.yml")
                | ("test" | "bases" | "components", *_)
                | (".github", "scripts", *_)
                | (
                    "pyproject.toml"
                    | "uv.lock"
                    | "workspace.toml"
                    | "pytest.ini"
                    | ".python-version",
                )
            ):
                return ALL

    if affected:
        selected.update(affected_tests(affected))

    return {
        path
        for path in selected
        if (path.is_file() or any(path.rglob("test_*.py")))
        and selected.isdisjoint(path.parents)
    }


def main() -> None:
    arg = sys.argv[1]
    if arg.startswith("projects/"):
        paths = project_tests(Path(arg))
    elif not arg or arg == "0" * 40:
        paths = ALL
    else:
        diff = subprocess.run(
            ["git", "diff", "--no-renames", "--name-only", "-z", arg, "HEAD"],
            capture_output=True,
        )
        paths = (
            select([Path(p) for p in diff.stdout.decode().split("\0") if p])
            if not diff.returncode
            else ALL
        )
    sim = "--sim" in sys.argv[2:]
    group = sorted(
        path for path in paths if (SIM == path or SIM in path.parents) == sim
    )
    if not group:
        print("No affected tests.")
        return
    options = []
    if sim and (SIM in group or len(group) > 1):
        workers = "auto" if SIM in group else str(min(4, len(group)))
        options = ["-n", workers, "--dist", "worksteal"]
    if sim and arg:
        options.extend(["-m", "not load"])
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--durations=10", *options, *group],
        check=True,
    )


if __name__ == "__main__":
    main()
