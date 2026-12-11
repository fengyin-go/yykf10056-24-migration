"""称重记录领域服务（新版单位明确的标准称重台账）。

旧秤单迁移来的标准记录由 cutover 服务直接写入；本服务负责通用登记、
查询与状态动作。登记时若给出数值+单位，会即时算出标准公斤并归并到
cutover 车次档案，保证新页面提交与迁移链路使用同一身份。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store
from app.cutover import units
from app.cutover.repository import repo as cutover_repo, now_iso


class WeighingService(BaseModuleService):
    MODULE = "weighing"
    ENTITY = "称重记录"
    OPERATION_TERM = "确认称重"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "称重日期", "运输车辆", "地块编号", "原始编号",
        "称重数值", "称重单位", "净重公斤",
        "原始数值", "原始单位", "原始文本", "换算系数",
        "来源通道", "来源说明", "核对联编号", "迁移批次", "关联仓储编号",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["称重日期", "运输车辆", "称重数值", "称重单位"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认称重": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if missing or entry is None:
            return entry, missing
        # 结构化单位换算（新页面要求单位明确；换算只算一次并留档）。
        unit = str(values.get("称重单位") or "").strip()
        value = values.get("称重数值")
        try:
            snapshot = units.conversion_snapshot(value, unit)
        except units.UnitError:
            # 单位无法识别时不阻断登记，但标准公斤留空，交由迁移核对挂起。
            snapshot = None
        if snapshot is not None:
            entry["净重公斤"] = snapshot["net_kg"]
            entry["换算系数"] = snapshot["factor_to_kg"]
            entry.setdefault("原始数值", snapshot["raw_value"])
            entry.setdefault("原始单位", snapshot["raw_unit"])
            entry.setdefault("原始文本", f"{snapshot['raw_value']}{snapshot['raw_unit']}")
        entry.setdefault("来源通道", "new-page")
        entry.setdefault("生效版本", "v2-单位明确")

        # 在同一个 store 写事务连接上归并车次档案（co_tickets 表）。
        active = store.active.get()
        if active is not None:
            db, _module, _records = active
            try:
                identity = str(entry.get("原始编号") or entry["id"])
                entry["原始编号"] = identity
                ts = now_iso()
                ticket = {
                    "ticket_no": identity,
                    "trip_key": f"{entry.get('地块编号','')}|{entry.get('运输车辆','')}|{identity}",
                    "vehicle": entry.get("运输车辆", ""),
                    "plot_id": entry.get("地块编号", ""),
                    "weigh_date": entry.get("称重日期"),
                    "raw_value": str(entry.get("原始数值") or value or ""),
                    "raw_unit": entry.get("原始单位") or unit,
                    "raw_text": entry.get("原始文本") or f"{value}{unit}",
                    "source_channel": "new-page",
                    "source_name": "新版称重页面登记",
                    "status": "新版已提交", "unit_state": "explicit",
                    "conversion": {
                        "raw_value": snapshot["raw_value"], "raw_unit": snapshot["raw_unit"],
                        "factor_to_kg": snapshot["factor_to_kg"],
                        "canonical_unit": units.CANONICAL_UNIT,
                        "net_kg_text": snapshot["net_kg_text"], "net_kg": snapshot["net_kg"],
                        "formula": snapshot["formula"], "converted_once": True,
                    } if snapshot else None,
                    "verify_token": None, "verify_state": None, "verify_evidence": None,
                    "storage_id": None, "storage_no": entry.get("关联仓储编号"),
                    "harvest_id": None, "harvest_no": None,
                    "sheet_no": None, "line_no": None, "legacy_recheck": None,
                    "created_at": ts, "updated_at": ts,
                    "events": [{"at": ts, "action": "新版称重登记", "actor": entry.get("负责人") or "新版称重岗",
                                "detail": {"entry_id": entry["id"]}}],
                }
                cutover_repo.insert_ticket_if_absent(db, ticket)
            except Exception:  # noqa: BLE001
                # 切换域归并不应影响通用登记主流程；迁移扫描会再次归并。
                pass
        return entry, []
