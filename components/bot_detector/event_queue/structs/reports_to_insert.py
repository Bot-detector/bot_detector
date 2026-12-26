import logging


from bot_detector.structs._metadata import MetaData
from bot_detector.structs.reports import ParsedDetection
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class ReportsToInsertStruct(BaseModel):
    metadata: MetaData
    report: ParsedDetection

    def supported_report(self) -> ParsedDetection | None:
        if self.metadata.version != 1:
            logger.warning("Unsupported report version: %s", self.metadata.version)
            return None
        return self.report
