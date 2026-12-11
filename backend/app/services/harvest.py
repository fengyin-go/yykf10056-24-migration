"""收获安排领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

新增「实收对账」动作：在收获安排页面按车次原编号凭《实收单位转换核对联》
把实际净重移交仓储台账，并由仓储签收回写；该动作复用 cutover 事务链路，
保证 A/B 同值不同单时身份不串。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class HarvestService(BaseModuleService):
    MODULE = "harvest"
    ENTITY = "收获安排"
    OPERATION_TERM = "确认收获"
    ACTION_HOLD = None
    # 「办理该车对账」在不同入口可能使用的动作名，统一走同一对账链路。
    RECONCILE_ACTIONS = {"实收对账", "对账", "办理对账", "收获对账", "实收核对", "车次对账"}
    LIST_FIELDS = ["收获日期", "预计产量", "收割方式", "运输车辆", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["收获日期", "预计产量", "收割方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "确认收获": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "实收对账": "已确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action in self.RECONCILE_ACTIONS:
            entry = self.get_entry(entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            ticket_no = str(entry.get("ticket_no") or "").strip()
            if not ticket_no:
                # 兼容只填了登记编号/车辆的旧页面记录：按收获登记编号或车辆反查车次。
                from app.cutover.service import cutover

                reg_no = str(entry.get("登记编号") or "").strip()
                vehicle = str(entry.get("运输车辆") or "").strip()
                plot = str(entry.get("田块编号") or "").strip()
                for ticket in cutover.list_tickets():
                    if reg_no and reg_no in {
                        ticket["ticket_no"], ticket.get("harvest_no"), ticket.get("storage_no")
                    }:
                        ticket_no = ticket["ticket_no"]
                        break
                    if vehicle and ticket.get("vehicle") == vehicle and (
                        not plot or ticket.get("plot_id") == plot
                    ):
                        ticket_no = ticket["ticket_no"]
                        break
            if not ticket_no:
                return None, "该收获安排未关联车次原编号，无法凭核对联对账"
            from app.cutover.service import CutoverReject, cutover

            try:
                result = cutover.reconcile_harvest(
                    ticket_no, operator="收获安排对账员（原页面）")
                return result["harvest"], result["message"]
            except CutoverReject as exc:
                return None, exc.message
        return super().run_action(entry_id, action)

    def to_storage_entry(self, harvest_id: int) -> dict:
        """收割完成 → 仓储入库建议：生成入库建议信息。"""
        from app.store import store
        harvest = store.find(self.MODULE, harvest_id)
        if not harvest:
            return {"ok": False, "error": f"收获安排 {harvest_id} 不存在"}
        storages = store.rows("storage")
        running = [s for s in storages if s.get("status") == "待确认"]
        return {
            "ok": True,
            "harvest_date": harvest.get("收获日期"),
            "expected_yield": harvest.get("预计产量"),
            "method": harvest.get("收割方式"),
            "storage_pending": len(running),
            "suggest_entry": {
                "入库日期": harvest.get("收获日期"),
                "入库重量": harvest.get("预计产量"),
                "品质等级": "待检测",
            },
        }
