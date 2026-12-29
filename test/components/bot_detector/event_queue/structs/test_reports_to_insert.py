import time

from bot_detector.event_queue.structs import ReportsToInsertStruct
from bot_detector.structs._metadata import MetaData
from bot_detector.structs.reports import Equipment, ParsedDetection


def _build_report_struct(version: int = 1) -> ReportsToInsertStruct:
    detection = ParsedDetection(
        reporter_id=1,
        reported_id=2,
        region_id=0,
        x_coord=0,
        y_coord=0,
        z_coord=0,
        ts=int(time.time()),
        manual_detect=0,
        on_members_world=0,
        on_pvp_world=0,
        world_number=500,
        equipment=Equipment(),
        equip_ge_value=0,
    )
    return ReportsToInsertStruct(
        metadata=MetaData(version=version, source="test"),
        report=detection,
    )


def test_supported_report_v1_returns_detection():
    record = _build_report_struct(version=1)
    report = record.supported_report()
    assert report is record.report


def test_supported_report_unsupported_version_returns_none():
    record = _build_report_struct(version=2)
    assert record.supported_report() is None
