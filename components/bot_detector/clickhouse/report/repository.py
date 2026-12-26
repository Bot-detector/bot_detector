import orjson
from bot_detector.structs import ParsedDetection
from pydantic import BaseModel, Field, ValidationError

REPORT_EVENTS_TABLE = "analytics.report_events"


class ReportEvent(BaseModel):
    """One analytics.report_events row, bounded by the ClickHouse columns.

    Feed a ParsedDetection in via from_detection; records outside the
    columns raise ValidationError, which callers drop like unsupported
    versions.
    """

    reported_at: int = Field(ge=0, le=2**32 - 1)
    reporting_id: int = Field(ge=0, le=2**32 - 1)
    reported_id: int = Field(ge=0, le=2**32 - 1)
    region_id: int = Field(ge=0, le=2**32 - 1)
    x: int = Field(ge=0, le=2**31 - 1)
    y: int = Field(ge=0, le=2**31 - 1)
    z: int = Field(ge=0, le=2**31 - 1)
    world_number: int = Field(ge=0, le=2**16 - 1)
    on_members_world: int = Field(ge=0, le=2**8 - 1)
    on_pvp_world: int = Field(ge=0, le=2**8 - 1)
    manual_detect: int = Field(ge=0, le=2**8 - 1)
    equip_head_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_amulet_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_torso_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_legs_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_boots_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_cape_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_hands_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_weapon_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_shield_id: int | None = Field(None, ge=0, le=2**32 - 1)
    equip_ge_value: int | None = Field(None, ge=-(2**63), le=2**63 - 1)

    @classmethod
    def from_detection(cls, report: ParsedDetection) -> "ReportEvent":
        equipment = report.equipment
        return cls(
            # producers send epoch ms or s; > 10**10 can only be ms
            reported_at=report.ts // 1000 if report.ts > 10**10 else report.ts,
            reporting_id=report.reporter_id,
            reported_id=report.reported_id,
            region_id=report.region_id,
            x=report.x_coord,
            y=report.y_coord,
            # the archive maps out-of-range floors (plugin floor ids) to 0
            z=report.z_coord if report.z_coord <= 3 else 0,
            world_number=report.world_number,
            on_members_world=report.on_members_world,
            on_pvp_world=report.on_pvp_world,
            manual_detect=report.manual_detect,
            equip_head_id=equipment.equip_head_id,
            equip_amulet_id=equipment.equip_amulet_id,
            equip_torso_id=equipment.equip_torso_id,
            equip_legs_id=equipment.equip_legs_id,
            equip_boots_id=equipment.equip_boots_id,
            equip_cape_id=equipment.equip_cape_id,
            equip_hands_id=equipment.equip_hands_id,
            equip_weapon_id=equipment.equip_weapon_id,
            equip_shield_id=equipment.equip_shield_id,
            equip_ge_value=report.equip_ge_value,
        )


def encode_report(report: ParsedDetection) -> bytes | None:
    """Encode a parsed detection as one analytics.report_events JSONEachRow.

    Returns None for records outside the ClickHouse columns; callers drop
    them the same way as unsupported versions.
    """
    try:
        event = ReportEvent.from_detection(report)
    except ValidationError:
        return None
    return orjson.dumps(event.model_dump())
