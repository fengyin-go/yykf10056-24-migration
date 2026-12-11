"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.field import FieldService
from app.services.season import SeasonService
from app.services.machine import MachineService
from app.services.task import TaskService
from app.services.tillage import TillageService
from app.services.seed import SeedService
from app.services.irrigate import IrrigateService
from app.services.fertilize import FertilizeService
from app.services.pesticide import PesticideService
from app.services.harvest import HarvestService
from app.services.weighing import WeighingService
from app.services.drying import DryingService
from app.services.storage import StorageService
from app.services.quality import QualityService
from app.services.change import ChangeService
from app.services.progress import ProgressService
from app.services.note import NoteService
from app.services.handover import HandoverService
from app.services.seasonplan import SeasonplanService
from app.services.cropyield import CropyieldService
from app.services.soil import SoilService

SERVICES: dict[str, BaseModuleService] = {
    "field": FieldService(),
    "season": SeasonService(),
    "machine": MachineService(),
    "task": TaskService(),
    "tillage": TillageService(),
    "seed": SeedService(),
    "irrigate": IrrigateService(),
    "fertilize": FertilizeService(),
    "pesticide": PesticideService(),
    "harvest": HarvestService(),
    "weighing": WeighingService(),
    "drying": DryingService(),
    "storage": StorageService(),
    "quality": QualityService(),
    "change": ChangeService(),
    "progress": ProgressService(),
    "note": NoteService(),
    "handover": HandoverService(),
    "seasonplan": SeasonplanService(),
    "cropyield": CropyieldService(),
    "soil": SoilService(),
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
