from app.ingestion.adapters.ashby import Ashby
from app.ingestion.adapters.bamboohr import BambooHR
from app.ingestion.adapters.base import Adapter
from app.ingestion.adapters.greenhouse import Greenhouse
from app.ingestion.adapters.lever import Lever
from app.ingestion.adapters.rippling import Rippling
from app.ingestion.adapters.workable import Workable

ADAPTERS: dict[str, Adapter] = {a.source_id: a for a in (Greenhouse(), Lever(), Ashby(), BambooHR(), Rippling(), Workable())}
