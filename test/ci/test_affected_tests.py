from pathlib import Path

from affected_tests import ALL, SIM, project_tests, select


def test_test_only_and_docs_changes() -> None:
    path = Path("test/ci/test_affected_tests.py")
    assert select([Path("README.md")]) == set()
    assert select([path]) == {path.parent}
    assert select([Path("test/conftest.py")]) == ALL


def test_component_selects_consumers_once() -> None:
    component = Path("test/components/bot_detector/clickhouse")
    worker = Path("test/bases/bot_detector/worker_report_clickhouse")
    rollup = Path("test/bases/bot_detector/job_heat_rollup")
    assert select(
        [
            Path("components/bot_detector/clickhouse/client.py"),
            *component.glob("test_*.py"),
        ]
    ) == {component, worker, rollup}


def test_firehose_change_selects_dependent_scenarios() -> None:
    paths = select([Path("bases/bot_detector/firehose/core/server.py")])
    assert SIM / "test_scenarios_firehose_keyed.py" in paths
    assert SIM / "test_scraper_throughput.py" not in paths
    assert SIM not in paths


def test_dispatch_includes_only_project_bricks() -> None:
    paths = project_tests(Path("projects/worker_report_clickhouse"))
    assert Path("test/components/bot_detector/event_queue") in paths
    assert Path("test/bases/bot_detector/worker_report_clickhouse") in paths
    assert Path("test/bases/bot_detector/firehose") not in paths
