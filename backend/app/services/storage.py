"""仓储记录领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

对带车次原编号关联的台账行，「确认入库」改走 cutover 统一签收链路：
身份守卫（不得拿车 B 的 225 公斤冒充车 A）、确认结果回写核对联/收获安排/
车次档案；普通台账行仍走基类状态流转。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class StorageService(BaseModuleService):
    MODULE = "storage"
    ENTITY = "仓储记录"
    OPERATION_TERM = "确认入库"
    ACTION_HOLD = None
    LIST_FIELDS = ["入库日期", "仓号柜号", "入库重量", "品质等级", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["入库日期", "仓号柜号", "入库重量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认入库": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "确认入库":
            entry = self.get_entry(entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            # 兼容 cutover 直写关联字段与旧页面通用登记（登记编号=车次原编号）。
            from app.cutover.service import CutoverReject, cutover

            linked = str(entry.get("ticket_no") or entry.get("原编号") or "").strip()
            if not linked and cutover.resolve_ticket_for_ledger(entry) is not None:
                linked = cutover.resolve_ticket_for_ledger(entry)["ticket_no"]
            if linked:
                try:
                    result = cutover.confirm_storage(
                        storage_id=entry_id, actor="仓储确认岗（原页面）", channel="old-page")
                    return result["storage"], result["message"]
                except CutoverReject as exc:
                    return None, exc.message
        return super().run_action(entry_id, action)
