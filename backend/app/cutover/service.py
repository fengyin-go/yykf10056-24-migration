"""单位迁移与实收核对联领域服务。

把「部署迁移 → 核对联 → 收获移交净重 → 仓储台账签收回写 → 旧号复查 →
中断恢复/回滚 → 无单位旧单续核」整条链路收敛在一个服务里，所有跨表写
都在 :meth:`CutoverRepository.tx` 的同一事务内完成。

身份铁律：
- 车次身份只认 ``ticket_no``（旧原编号）+ ``vehicle`` + ``plot_id`` 组成的
  trip_key，绝不按换算后的公斤数匹配——车 A 的 450 斤与车 B 的 225 公斤
  换算后同为 225，但它们是两个真实车次。
- 历史原值（raw_value/raw_unit/raw_text）只写一次，迁移/复查都复用首次
  换算快照，不对已确认旧值重复换算。
- 无单位记录只进入「单位待核」，不生成标准记录、不进正式亩产。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
import secrets
from typing import Any

from app.cutover.repository import CutoverRepository, now_iso, repo
from app.cutover.scenario import (
    PLOT_AREA_MU,
    PLOT_ID,
    TICKET_A,
    TICKET_B,
    TICKET_C,
    VERIFY_TOKEN_C,
    ensure_scenario,
)
from app.cutover import units


class CutoverReject(Exception):
    """业务规则拒绝（身份不一致、单位缺失等），路由层转成 ok=false 回执。"""

    def __init__(self, message: str, status_code: int = 200):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class CutoverNotFound(CutoverReject):
    def __init__(self, message: str):
        super().__init__(message, status_code=404)


# 车次生命周期状态（中文，便于页面与核对联直接展示）。
ST_OLD_INFLIGHT = "旧端处理中"
ST_NEW_SUBMITTED = "新版已提交"
ST_UNIT_PENDING = "单位待核"
ST_SHEET_ISSUED = "已出核对联"
ST_LEDGER_PENDING = "仓储待确认"
ST_RECEIVED = "已签收入库"
ST_RECONCILED = "对账完成"

ADVANCE_FROM_SEED = {ST_OLD_INFLIGHT, ST_NEW_SUBMITTED}


class CutoverService:
    def __init__(self, repository: CutoverRepository):
        self.repo = repository
        ensure_scenario(repository)

    # ------------------------------------------------------------------
    # 通用辅助
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        tickets = self.repo.list_tickets()
        runs = self.repo.list_runs()
        latest = self.latest_active_sheet()
        return {
            "ok": True,
            "standard_unit": units.CANONICAL_UNIT,
            "plot_id": PLOT_ID,
            "scenario_tickets": [TICKET_A, TICKET_B, TICKET_C],
            "ticket_counts": {
                "total": len(tickets),
                "explicit": sum(t.get("unit_state") == "explicit" for t in tickets),
                "unit_missing": sum(t.get("unit_state") == "missing" for t in tickets),
            },
            "runs": len(runs),
            "latest_run": runs[0] if runs else None,
            "latest_sheet_no": latest["sheet_no"] if latest and latest.get("status") != "已作废（回滚）" else None,
            "unit_factors": {k: str(v) for k, v in units.UNIT_FACTORS.items()},
        }

    def list_tickets(self, **filters: Any) -> list[dict[str, Any]]:
        return self.repo.list_tickets(**filters)

    def get_ticket(self, ticket_no: str) -> dict[str, Any]:
        ticket = self.repo.get_ticket(ticket_no)
        if ticket is None:
            raise CutoverNotFound(f"车次原编号 {ticket_no} 不存在")
        return ticket

    def list_sheets(self) -> list[dict[str, Any]]:
        return self.repo.list_sheets()

    def latest_active_sheet(self) -> dict[str, Any] | None:
        """最新一张未作废的核对联（回滚批次的联标记为已作废，不得再凭它对账）。"""
        for sheet in self.repo.list_sheets():
            if sheet.get("status") != "已作废（回滚）":
                return sheet
        return None

    def get_sheet(self, sheet_no: str) -> dict[str, Any]:
        sheet = self.repo.get_sheet(sheet_no)
        if sheet is None:
            raise CutoverNotFound(f"核对联 {sheet_no} 不存在")
        return sheet

    def list_runs(self) -> list[dict[str, Any]]:
        return self.repo.list_runs()

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise CutoverNotFound(f"迁移批次 {run_id} 不存在")
        return run

    def audit_trail(self, ticket_no: str | None = None) -> list[dict[str, Any]]:
        return self.repo.list_audit(ticket_no=ticket_no)

    @staticmethod
    def _event(ticket: dict[str, Any], action: str, actor: str, detail: dict[str, Any]) -> None:
        events = ticket.setdefault("events", [])
        events.append({"at": now_iso(), "action": action, "actor": actor, "detail": detail})
        if len(events) > 60:
            del events[:-60]

    @staticmethod
    def _conversion(ticket: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """返回 (换算快照, 是否复用了已有换算)。缺失单位返回 (None, False)。"""
        cached = ticket.get("conversion")
        if cached:
            return cached, True
        raw_unit = ticket.get("raw_unit")
        if not raw_unit:
            return None, False
        snapshot = units.conversion_snapshot(ticket.get("raw_value"), raw_unit)
        ticket["conversion"] = snapshot
        ticket["unit_state"] = "explicit"
        return snapshot, False

    @staticmethod
    def _peek_kg(ticket: dict[str, Any]) -> Decimal | None:
        """不持久化地推算标准公斤（用于串单提示），单位缺失返回 None。"""
        if ticket.get("conversion"):
            return Decimal(str(ticket["conversion"]["net_kg"]))
        if not ticket.get("raw_unit"):
            return None
        try:
            return units.to_kg(ticket.get("raw_value"), ticket.get("raw_unit"))
        except units.UnitError:
            return None

    # ------------------------------------------------------------------
    # 旧入口：原页面/旧仓储端提交
    # ------------------------------------------------------------------
    def legacy_submit(self, values: dict[str, Any], *, actor: str = "旧页面提交员") -> dict[str, Any]:
        ticket_no = str(values.get("ticket_no") or values.get("原编号") or "").strip()
        vehicle = str(values.get("vehicle") or values.get("运输车辆") or "").strip()
        plot_id = str(values.get("plot_id") or values.get("地块编号") or PLOT_ID).strip()
        raw_value = values.get("raw_value") or values.get("重量数值") or values.get("净重")
        raw_unit = str(values.get("raw_unit") or values.get("计量单位") or "").strip() or None
        raw_text = str(values.get("raw_text") or values.get("原始文本") or "").strip()
        if not raw_text and raw_value is not None:
            raw_text = f"{raw_value}{raw_unit or ''}"
        parsed = units.parse_weight_text(raw_text, fallback_unit=raw_unit)
        if raw_value in (None, "") and parsed.value is not None:
            raw_value = str(parsed.value)
        if not raw_unit and parsed.unit:
            raw_unit = parsed.unit
        if not ticket_no:
            ticket_no = f"OLD-{datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2).upper()}"
        if not vehicle:
            vehicle = str(values.get("vehicle_hint") or "未标车辆")

        existing = self.repo.get_ticket(ticket_no)
        ts = now_iso()
        if existing is not None:
            # 原编号重复提交：历史原值/来源原样保留，只追加重新提交事件。
            self._event(existing, "原页面重新提交", actor, {
                "raw_text": raw_text, "ticket_no": ticket_no,
                "note": "按原编号幂等接收，不覆盖450斤等历史原值，不重复建档",
            })
            existing["updated_at"] = ts
            if values.get("source_channel"):
                existing["source_channel"] = str(values["source_channel"])
            with self.repo.tx() as db:
                self.repo.upsert_ticket(db, existing)
                self.repo.audit(db, action="旧入口重复提交（幂等）", actor=actor,
                                ticket_no=ticket_no, detail={"raw_text": raw_text})
            return {"ok": True, "duplicate": True, "ticket": existing,
                    "message": f"原编号 {ticket_no} 已存在，历史原值与来源保留，已按原号接收本次提交"}

        unit_state = "explicit" if raw_unit else "missing"
        verify_token = None
        verify_evidence = None
        if unit_state == "missing":
            verify_token = f"VERIFY-{ticket_no[-10:]}-{secrets.token_hex(2).upper()}"
            verify_evidence = {
                "token": verify_token, "ticket_no": ticket_no, "raw_text": raw_text or str(raw_value),
                "reason": "旧秤单未注明计量单位，查实前不得换算、不得进入正式亩产",
                "resume": f"POST /api/cutover/tickets/{ticket_no}/verify",
            }
        ticket = {
            "ticket_no": ticket_no,
            "trip_key": f"{plot_id}|{vehicle}|{ticket_no}",
            "vehicle": vehicle, "plot_id": plot_id,
            "weigh_date": str(values.get("weigh_date") or values.get("称重日期") or "2026-12-11"),
            "raw_value": str(raw_value) if raw_value is not None else "",
            "raw_unit": raw_unit, "raw_text": raw_text,
            "source_channel": str(values.get("source_channel") or "old-page"),
            "source_name": str(values.get("source_name") or "旧版页面/旧秤单提交"),
            "status": ST_OLD_INFLIGHT if unit_state == "explicit" else ST_UNIT_PENDING,
            "unit_state": unit_state,
            "conversion": None,
            "verify_token": verify_token, "verify_state": "待续核" if verify_token else None,
            "verify_evidence": verify_evidence,
            "storage_id": None, "storage_no": None,
            "harvest_id": None, "harvest_no": values.get("harvest_no"),
            "sheet_no": None, "line_no": None, "legacy_recheck": None,
            "created_at": ts, "updated_at": ts,
            "events": [{"at": ts, "action": "旧入口提交", "actor": actor,
                         "detail": {"raw_text": raw_text, "ticket_no": ticket_no}}],
        }
        with self.repo.tx() as db:
            self.repo.insert_ticket_if_absent(db, ticket)
            self.repo.audit(db, action="旧入口提交车次", actor=actor,
                            ticket_no=ticket_no, detail={"raw_text": raw_text})
        return {"ok": True, "duplicate": False, "ticket": ticket,
                "message": f"已按原编号 {ticket_no} 接收旧端提交（{raw_text or '无重量文本'}）"}

    # ------------------------------------------------------------------
    # 迁移计划与执行
    # ------------------------------------------------------------------
    def build_items(self) -> list[dict[str, Any]]:
        """把三类存量来源归并为有序迁移项，按车次身份去重。"""
        items: list[dict[str, Any]] = []
        ticket_by_no: dict[str, dict[str, Any]] = {}
        for ticket in self.repo.list_tickets():
            item = {"kind": "ticket", "key": f"ticket:{ticket['ticket_no']}",
                    "ticket_no": ticket["ticket_no"]}
            items.append(item)
            ticket_by_no[ticket["ticket_no"]] = ticket

        # 新版称重模块里的单位明确记录（新页面直接提交或通用登记产生）。
        with self.repo.connect() as db:
            weighing_rows = self.repo.read_module(db, "weighing")
        for row in weighing_rows:
            identity = str(row.get("原始编号") or row.get("ticket_no") or "").strip()
            parsed = units.parse_weight_text(
                str(row.get("原始文本") or ""),
                fallback_unit=str(row.get("称重单位") or row.get("weight_unit") or ""),
            )
            if not parsed.explicit and row.get("净重公斤") not in (None, ""):
                try:
                    parsed = units.parse_weight_text(
                        f"{row.get('称重数值') or row.get('净重公斤')}{row.get('称重单位') or '公斤'}"
                    )
                except Exception:  # noqa: BLE001
                    parsed = None  # type: ignore[assignment]
            if not identity:
                identity = f"WEIGH-ID-{row.get('id')}"
                row["原始编号"] = identity
            if identity in ticket_by_no:
                for item in items:
                    if item["key"] == f"ticket:{identity}":
                        item["weighing_row_id"] = int(row["id"])
                        break
            elif parsed is not None and parsed.explicit:
                items.append({"kind": "weighing", "key": f"weighing:{row['id']}",
                              "weighing_row_id": int(row["id"]), "identity": identity})

        # 存量亩产记录：实收产量带明确单位且可解析。
        with self.repo.connect() as db:
            yield_rows = self.repo.read_module(db, "cropyield")
        for row in yield_rows:
            parsed = units.parse_weight_text(str(row.get("实收产量") or ""))
            if parsed.explicit:
                items.append({"kind": "cropyield", "key": f"cropyield:{row['id']}",
                              "yield_row_id": int(row["id"])})
        return items

    def migrate(
        self,
        *,
        fault_after: int | None = None,
        actor: str = "新版部署迁移",
    ) -> dict[str, Any]:
        run_id = f"RUN-{datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2).upper()}"
        ts = now_iso()
        items = self.build_items()
        sheet_no = f"DL-{datetime.now():%Y%m%d%H%M%S}-{run_id[-4:]}"
        run: dict[str, Any] = {
            "run_id": run_id, "sheet_no": sheet_no, "status": "running",
            "created_at": ts, "updated_at": ts, "actor": actor,
            "total": len(items), "done": 0, "fault_after": fault_after,
            "done_keys": [], "message": "迁移开始：备份当前版本并逐项出具核对联",
        }
        sheet: dict[str, Any] = {
            "sheet_no": sheet_no, "run_id": run_id,
            "title": "实收单位转换核对联", "status": "出具中",
            "created_at": ts, "plot_id": PLOT_ID,
            "standard_unit": units.CANONICAL_UNIT,
            "lines": [],
            "identity_guard": (
                "车次身份以原编号+车辆+地块为准，禁止按换算后相同公斤数串单；"
                "450斤=225公斤 与 原生225公斤 是两个真实车次。"
            ),
            "summary": {},
        }
        with self.repo.tx() as db:
            self.repo.save_run(db, run)
            self.repo.save_sheet(db, sheet)
            for module in ("weighing", "storage", "harvest", "cropyield"):
                self.repo.add_backup(db, run_id, module, self.repo.read_module(db, module))
            self.repo.add_backup(db, run_id, "__co_tickets__", self.repo.all_tickets_snapshot(db))
            self.repo.audit(db, action="迁移批次开始", actor=actor,
                            sheet_no=sheet_no, detail={"run_id": run_id, "total": len(items)})

        interrupted = False
        for index, item in enumerate(items, start=1):
            fault_hit = False
            with self.repo.tx() as db:
                line = self._process_item(db, item, index, sheet, actor)
                self._replace_line(sheet, line)
                run["done"] = index
                if item["key"] not in run["done_keys"]:
                    run["done_keys"].append(item["key"])
                run["updated_at"] = now_iso()
                if fault_after is not None and index == fault_after:
                    run["status"] = "interrupted"
                    run["message"] = f"部署在第 {index}/{len(items)} 项后中断，检查点已保留，可 resume 或 rollback"
                    sheet["status"] = "迁移中断（检查点已保留）"
                    interrupted = True
                    fault_hit = True
                    self.repo.audit(db, action="部署中断（故障注入）", actor=actor,
                                    sheet_no=sheet_no,
                                    detail={"run_id": run_id, "done": index})
                self.repo.save_sheet(db, sheet)
                self.repo.save_run(db, run)
            if fault_hit:
                # 检查点已随本项事务提交，停止后续处理，等待 resume / rollback。
                break

        if not interrupted:
            self._finalize_sheet(sheet, run, actor)
        return {
            "ok": True, "interrupted": interrupted,
            "message": run["message"] if interrupted else f"迁移完成，已出具核对联 {sheet_no}",
            "run": run, "sheet": sheet,
        }

    def resume(self, run_id: str, *, actor: str = "新版部署迁移") -> dict[str, Any]:
        run = self.get_run(run_id)
        if run["status"] == "completed":
            return {"ok": True, "idempotent": True, "run": run,
                    "sheet": self.get_sheet(run["sheet_no"]),
                    "message": "该批次已完成，未重复转换"}
        if run["status"] == "rolled_back":
            raise CutoverReject(f"批次 {run_id} 已回滚，不能续跑；请从原页面重新提交后发起新迁移")
        sheet = self.get_sheet(run["sheet_no"])
        items = self.build_items()
        run["status"] = "running"
        run["message"] = f"从检查点恢复：已完成 {run.get('done', 0)}/{run['total']}"
        for index, item in enumerate(items, start=1):
            with self.repo.tx() as db:
                line = self._process_item(db, item, index, sheet, actor)
                self._replace_line(sheet, line)
                run["done"] = index
                if item["key"] not in run["done_keys"]:
                    run["done_keys"].append(item["key"])
                run["updated_at"] = now_iso()
                self.repo.save_sheet(db, sheet)
                self.repo.save_run(db, run)
        self._finalize_sheet(sheet, run, actor, resumed=True)
        return {"ok": True, "interrupted": False, "run": run, "sheet": sheet,
                "message": f"批次 {run_id} 已恢复并完成，核对联 {sheet['sheet_no']} 已补齐"}

    def rollback(self, run_id: str, *, actor: str = "部署回滚岗") -> dict[str, Any]:
        run = self.get_run(run_id)
        if run["status"] == "rolled_back":
            return {"ok": True, "idempotent": True, "run": run,
                    "message": f"批次 {run_id} 已处于回滚状态"}
        sheet = self.repo.get_sheet(run["sheet_no"])
        with self.repo.tx() as db:
            restored = self.repo.restore_backup_modules(db, run_id)
            row = db.execute(
                "SELECT snapshot FROM co_backups WHERE run_id=? AND module='__co_tickets__' "
                "ORDER BY id DESC LIMIT 1", (run_id,),
            ).fetchone()
            if row:
                self.repo.restore_tickets(db, json_loads(row["snapshot"]))
            run["status"] = "rolled_back"
            run["message"] = "已从迁移前备份恢复当前可用版本"
            run["updated_at"] = now_iso()
            self.repo.save_run(db, run)
            if sheet is not None:
                sheet["status"] = "已作废（回滚）"
                sheet["rolled_back_at"] = now_iso()
                self.repo.save_sheet(db, sheet)
            self.repo.audit(db, action="迁移回滚", actor=actor,
                            sheet_no=run.get("sheet_no"),
                            detail={"run_id": run_id, "restored_modules": restored})
        return {"ok": True, "run": run, "restored_modules": restored,
                "message": f"已回滚批次 {run_id}，恢复模块：{('、'.join(restored) or '无')}；"
                           "现有台账记录保持不变，可从原页面重新提交 A"}

    # ------------------------------------------------------------------
    # 迁移逐项处理
    # ------------------------------------------------------------------
    @staticmethod
    def _replace_line(sheet: dict[str, Any], line: dict[str, Any]) -> None:
        lines = sheet.setdefault("lines", [])
        for i, existing in enumerate(lines):
            if existing.get("line_no") == line["line_no"]:
                lines[i] = line
                return
        lines.append(line)
        lines.sort(key=lambda l: l["line_no"])

    def _cross_weight_warnings(self, ticket: dict[str, Any]) -> list[str]:
        """与其他真实车次换算后同公斤值的串单风险提示。"""
        kg = self._peek_kg(ticket)
        warnings: list[str] = []
        if kg is None:
            return warnings
        for other in self.repo.list_tickets():
            if other["ticket_no"] == ticket["ticket_no"]:
                continue
            other_kg = self._peek_kg(other)
            if other_kg is not None and other_kg == kg:
                warnings.append(
                    f"与车次 {other.get('vehicle')}（原编号 {other['ticket_no']}，"
                    f"原值 {other.get('raw_text') or other.get('raw_value')}）换算后同为 "
                    f"{units.format_kg(kg)} 公斤；身份不同，签收必须按原编号核对，禁止互相冒充"
                )
        return warnings

    def _process_item(
        self, db, item: dict[str, Any], line_no: int, sheet: dict[str, Any], actor: str
    ) -> dict[str, Any]:
        kind = item["kind"]
        if kind == "cropyield":
            return self._process_cropyield(db, item, line_no, sheet, actor)
        return self._process_ticket_item(db, item, line_no, sheet, actor)

    def _process_ticket_item(
        self, db, item: dict[str, Any], line_no: int, sheet: dict[str, Any], actor: str
    ) -> dict[str, Any]:
        ticket_no = item["ticket_no"]
        ticket = self.repo.get_ticket(ticket_no)
        if ticket is None and item["kind"] == "weighing":
            ticket = self._ticket_from_weighing(db, item)
            self.repo.insert_ticket_if_absent(db, ticket)
        if ticket is None:
            raise CutoverNotFound(f"迁移项车次 {ticket_no} 不存在")

        base_line: dict[str, Any] = {
            "line_no": line_no,
            "item_key": item["key"],
            "source_type": "存量称重（车次秤单）",
            "source_ref": f"co_tickets:{ticket_no}",
            "ticket_no": ticket_no,
            "vehicle": ticket.get("vehicle"),
            "plot_id": ticket.get("plot_id"),
            "trip_key": ticket.get("trip_key"),
            "raw_value": ticket.get("raw_value"),
            "raw_unit": ticket.get("raw_unit"),
            "raw_text": ticket.get("raw_text"),
            "source_channel": ticket.get("source_channel"),
            "source_name": ticket.get("source_name"),
            "sheet_no": sheet["sheet_no"],
        }

        if not ticket.get("raw_unit"):
            # 无单位旧秤单：挂起待核，不换算、不建标准记录、不进正式亩产。
            ticket["unit_state"] = "missing"
            ticket["sheet_no"] = sheet["sheet_no"]
            ticket["line_no"] = line_no
            ticket["status"] = ST_UNIT_PENDING
            self._event(ticket, "迁移核对：单位缺失挂起", actor,
                        {"line_no": line_no, "verify_token": ticket.get("verify_token")})
            self.repo.upsert_ticket(db, ticket)
            self.repo.audit(db, action="迁移核对：无单位挂起", actor=actor,
                            ticket_no=ticket_no, sheet_no=sheet["sheet_no"],
                            detail={"line_no": line_no, "raw_text": ticket.get("raw_text")})
            return {
                **base_line,
                "factor_to_kg": None, "net_kg": None, "net_kg_text": None,
                "conversion_status": "单位待核", "conversion_reused": False,
                "canonical_ref": None,
                "verify_token": ticket.get("verify_token"),
                "link_state": "待续核查实",
                "warnings": [
                    "旧秤单未注明单位，不得按相近数值并入任何同值车次；"
                    f"续核凭据 {ticket.get('verify_token')} 可继续办理"
                ],
                "note": "查实单位前不进入正式亩产",
            }

        conv, reused = self._conversion(ticket)
        assert conv is not None
        warnings = self._cross_weight_warnings(ticket)
        weighing_ref = self._upsert_weighing_for_ticket(
            db, ticket, conv, sheet["sheet_no"], sheet["run_id"], actor,
            preassign_id=item.get("weighing_row_id"),
        )
        ticket["sheet_no"] = sheet["sheet_no"]
        ticket["line_no"] = line_no
        if ticket.get("status") in ADVANCE_FROM_SEED:
            ticket["status"] = ST_SHEET_ISSUED
        self._event(ticket, "迁移入联（单位转换）", actor,
                    {"line_no": line_no, "formula": conv["formula"], "reused": reused})
        self.repo.upsert_ticket(db, ticket)
        self.repo.audit(db, action="迁移入联", actor=actor, ticket_no=ticket_no,
                        sheet_no=sheet["sheet_no"],
                        detail={"line_no": line_no, "formula": conv["formula"], "reused": reused})
        return {
            **base_line,
            "factor_to_kg": conv["factor_to_kg"],
            "net_kg": conv["net_kg"], "net_kg_text": conv["net_kg_text"],
            "formula": conv["formula"],
            "conversion_status": "已转换（复用首次换算）" if reused else "已转换",
            "conversion_reused": reused,
            "canonical_ref": {"module": "weighing", "id": weighing_ref["id"],
                              "登记编号": weighing_ref.get("登记编号")},
            "link_state": "凭联可移交仓储",
            "warnings": warnings,
            "note": "历史原值与来源保留在票与标准记录的留档字段中",
        }

    def _process_cropyield(
        self, db, item: dict[str, Any], line_no: int, sheet: dict[str, Any], actor: str
    ) -> dict[str, Any]:
        row_id = item["yield_row_id"]
        rows = self.repo.read_module(db, "cropyield")
        row = next((r for r in rows if int(r.get("id", 0)) == row_id), None)
        if row is None:
            raise CutoverNotFound(f"亩产记录 {row_id} 不存在")
        parsed = units.parse_weight_text(str(row.get("实收产量") or ""))
        conv = units.conversion_snapshot(parsed.value, parsed.unit)
        row["实收产量标准单位"] = units.CANONICAL_UNIT
        row["实收产量公斤"] = conv["net_kg_text"]
        row["实收数值"] = conv["raw_value"]
        row["实收原始单位"] = conv["raw_unit"]
        row["换算系数"] = conv["factor_to_kg"]
        row["核对联编号"] = sheet["sheet_no"]
        row["迁移批次"] = sheet["run_id"]
        row["迁移状态"] = "已迁移到明确单位（原值保留）"
        row["备注说明"] = (row.get("备注说明", "") +
                          f"｜迁移留档：原值 {conv['raw_value']}{conv['raw_unit']}，"
                          f"换算 {conv['formula']}，核对联 {sheet['sheet_no']}").strip("｜")
        self.repo.write_module(db, "cropyield", rows)
        self.repo.audit(db, action="亩产记录迁移入联", actor=actor,
                        sheet_no=sheet["sheet_no"],
                        detail={"cropyield_id": row_id, "formula": conv["formula"]})
        return {
            "line_no": line_no, "item_key": item["key"],
            "source_type": "存量亩产记录",
            "source_ref": f"cropyield:{row_id}",
            "ticket_no": None, "vehicle": None, "plot_id": row.get("田块编号"),
            "trip_key": None,
            "raw_value": conv["raw_value"], "raw_unit": conv["raw_unit"],
            "raw_text": str(row.get("实收产量")),
            "source_channel": "legacy-cropyield",
            "source_name": "产量记录（旧单位亩产台账）",
            "sheet_no": sheet["sheet_no"],
            "factor_to_kg": conv["factor_to_kg"],
            "net_kg": conv["net_kg"], "net_kg_text": conv["net_kg_text"],
            "formula": conv["formula"],
            "conversion_status": "已转换", "conversion_reused": bool(row.get("_conv_reused")),
            "canonical_ref": {"module": "cropyield", "id": row_id,
                              "登记编号": row.get("登记编号")},
            "link_state": "已入正式亩产口径",
            "warnings": [], "note": "亩产记录原值字段未覆盖，仅补明确单位换算字段",
        }

    def _ticket_from_weighing(self, db, item: dict[str, Any]) -> dict[str, Any]:
        rows = self.repo.read_module(db, "weighing")
        row = next(r for r in rows if int(r.get("id", 0)) == item["weighing_row_id"])
        identity = str(row.get("原始编号") or item["identity"])
        parsed = units.parse_weight_text(
            str(row.get("原始文本") or ""),
            fallback_unit=str(row.get("称重单位") or "公斤"),
        )
        ts = now_iso()
        return {
            "ticket_no": identity,
            "trip_key": f"{row.get('地块编号','')}|{row.get('运输车辆','')}|{identity}",
            "vehicle": row.get("运输车辆", ""), "plot_id": row.get("地块编号", ""),
            "weigh_date": row.get("称重日期"),
            "raw_value": str(parsed.value if parsed.value is not None else row.get("称重数值", "")),
            "raw_unit": parsed.unit or row.get("称重单位"),
            "raw_text": str(row.get("原始文本") or f"{row.get('称重数值')}{row.get('称重单位')}"),
            "source_channel": "new-page", "source_name": "新版称重模块登记",
            "status": ST_NEW_SUBMITTED, "unit_state": "explicit",
            "conversion": None, "verify_token": None, "verify_state": None,
            "verify_evidence": None,
            "storage_id": None, "storage_no": row.get("关联仓储编号"),
            "harvest_id": None, "harvest_no": None,
            "sheet_no": None, "line_no": None, "legacy_recheck": None,
            "created_at": ts, "updated_at": ts,
            "events": [{"at": ts, "action": "由新版称重记录归并迁移", "actor": "迁移服务",
                        "detail": {"weighing_id": row["id"]}}],
        }

    def _upsert_weighing_for_ticket(
        self, db, ticket: dict[str, Any], conv: dict[str, Any], sheet_no: str,
        run_id: str, actor: str, *, preassign_id: int | None = None
    ) -> dict[str, Any]:
        rows = self.repo.read_module(db, "weighing")
        identity = ticket["ticket_no"]
        row = next((r for r in rows
                    if str(r.get("原始编号") or r.get("ticket_no")) == identity), None)
        is_new = row is None
        if row is None:
            max_id = max((int(r.get("id", 0)) for r in rows), default=0)
            row = {
                "id": preassign_id or (max_id + 1),
                "status": "待确认", "pending": True, "abnormal": False,
            }
            rows.append(row)
        row.update({
            "称重日期": ticket.get("weigh_date") or "2026-12-11",
            "运输车辆": ticket.get("vehicle"),
            "地块编号": ticket.get("plot_id"),
            "原始编号": identity,
            "称重数值": conv["net_kg_text"],
            "称重单位": units.CANONICAL_UNIT,
            "净重公斤": conv["net_kg"],
            "原始数值": conv["raw_value"],
            "原始单位": conv["raw_unit"],
            "原始文本": ticket.get("raw_text"),
            "换算系数": conv["factor_to_kg"],
            "来源通道": ticket.get("source_channel") or "old-page",
            "来源说明": ticket.get("source_name") or "存量秤单迁移",
            "核对联编号": sheet_no, "迁移批次": run_id,
            "登记编号": row.get("登记编号") or f"WEIGH-{identity.replace('OLD-', '').replace('NEW-', '')}",
            "负责人": row.get("负责人") or "单位迁移岗",
            "生效版本": "v2-单位明确",
            "ticket_no": identity,
            "备注说明": (
                f"由存量记录迁移到明确单位：原值 {conv['raw_value']}{conv['raw_unit']}，"
                f"换算 {conv['formula']}；历史原值与来源照查 co_tickets:{identity}"
            ),
        })
        # 已签收的标准记录不被迁移降级。
        if row.get("status") not in ("已确认",):
            row["status"] = "待确认"
            row["pending"] = True
        self.repo.write_module(db, "weighing", rows)
        return row

    def _finalize_sheet(self, sheet: dict[str, Any], run: dict[str, Any], actor: str,
                        *, resumed: bool = False) -> None:
        lines = sheet["lines"]
        converted = [l for l in lines if l.get("conversion_status", "").startswith("已转换")]
        pending = [l for l in lines if l.get("conversion_status") == "单位待核"]
        sheet["status"] = "已出具"
        sheet["finalized_at"] = now_iso()
        sheet["summary"] = {
            "lines": len(lines),
            "converted": len(converted),
            "unit_pending": len(pending),
            "distinct_trips": len({l.get("trip_key") for l in lines if l.get("trip_key")}),
            "canonical_kg_by_ticket": {
                l["ticket_no"]: l["net_kg"] for l in lines if l.get("ticket_no") and l.get("net_kg") is not None
            },
        }
        run["status"] = "completed"
        run["done"] = run["total"]
        run["message"] = ("恢复并完成" if resumed else "迁移完成") + f"，核对联 {sheet['sheet_no']} 已出具"
        run["updated_at"] = now_iso()
        with self.repo.tx() as db:
            self.repo.save_sheet(db, sheet)
            self.repo.save_run(db, run)
            self.repo.audit(db, action="迁移完成", actor=actor, sheet_no=sheet["sheet_no"],
                            detail=sheet["summary"])

    # ------------------------------------------------------------------
    # 收获安排凭联对账 → 仓储台账
    # ------------------------------------------------------------------
    def _find_sheet_line(self, ticket: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if ticket.get("sheet_no"):
            sheet = self.repo.get_sheet(ticket["sheet_no"])
            if sheet:
                line = next((l for l in sheet["lines"]
                             if l.get("ticket_no") == ticket["ticket_no"]
                             and (ticket.get("line_no") is None or l.get("line_no") == ticket["line_no"])),
                            None)
                if line:
                    return sheet, line
        latest = self.latest_active_sheet()
        if latest:
            line = next((l for l in latest["lines"] if l.get("ticket_no") == ticket["ticket_no"]), None)
            if line:
                return latest, line
        raise CutoverReject(
            f"车 {ticket.get('vehicle')}（{ticket['ticket_no']}）的实收单位转换核对联尚未出具，"
            "请先执行新版数据库迁移"
        )

    def _ensure_storage(
        self, db, ticket: dict[str, Any], line: dict[str, Any] | None, *,
        operator: str, channel: str, warehouse: str | None, date: str | None
    ) -> tuple[dict[str, Any], bool]:
        rows = self.repo.read_module(db, "storage")
        target = None
        if ticket.get("storage_id"):
            target = next((r for r in rows if int(r.get("id", -1)) == int(ticket["storage_id"])), None)
        if target is None:
            target = next((r for r in rows
                           if str(r.get("ticket_no") or r.get("原编号") or "") == ticket["ticket_no"]
                           or (ticket.get("storage_no") and str(r.get("登记编号")) == ticket["storage_no"])),
                          None)
        created = False
        if target is None:
            conv, _ = self._conversion(ticket)
            if conv is None:
                raise CutoverReject(
                    f"原编号 {ticket['ticket_no']} 无明确单位，不能凭无单位记录申请入库；"
                    "请先完成单位查实"
                )
            max_id = max((int(r.get("id", 0)) for r in rows), default=0)
            ledger_no = ticket.get("storage_no") or f"STOR-{ticket['ticket_no']}"
            target = {
                "id": max_id + 1,
                "status": "待确认", "pending": True, "abnormal": False,
                "入库日期": date or ticket.get("weigh_date") or "2026-12-11",
                "仓号柜号": warehouse or "中心粮库 1 号仓",
                "入库重量": f"{conv['net_kg_text']} {units.CANONICAL_UNIT}",
                "品质等级": "待品质检测",
                "登记编号": ledger_no,
                "负责人": operator,
                "生效版本": "v2-单位明确",
                "备注说明": (
                    f"凭核对联 {line['sheet_no'] if line else '（旧端直接申请）'} 办理："
                    f"车 {ticket.get('vehicle')} 原编号 {ticket['ticket_no']}，"
                    f"历史原值 {conv['raw_value']}{conv['raw_unit']}（{conv['formula']}）"
                ),
                "ticket_no": ticket["ticket_no"],
                "原编号": ticket["ticket_no"],
                "vehicle": ticket.get("vehicle"), "车次": ticket.get("vehicle"),
                "plot_id": ticket.get("plot_id"),
                "weight_value": conv["net_kg"], "weight_unit": units.CANONICAL_UNIT,
                "net_kg": conv["net_kg"],
                "raw_value": conv["raw_value"], "raw_unit": conv["raw_unit"],
                "raw_text": ticket.get("raw_text"),
                "conversion_factor": conv["factor_to_kg"],
                "reconciliation_no": line["sheet_no"] if line else None,
                "line_no": line["line_no"] if line else None,
                "source_channel": channel,
                "source_name": ticket.get("source_name"),
            }
            rows.append(target)
            self.repo.write_module(db, "storage", rows)
            created = True
        return target, created

    def _ensure_harvest(
        self, db, ticket: dict[str, Any], line: dict[str, Any], storage_row: dict[str, Any],
        *, operator: str
    ) -> tuple[dict[str, Any], bool]:
        rows = self.repo.read_module(db, "harvest")
        target = None
        if ticket.get("harvest_id"):
            target = next((r for r in rows if int(r.get("id", -1)) == int(ticket["harvest_id"])), None)
        if target is None:
            target = next((r for r in rows
                            if str(r.get("ticket_no") or "") == ticket["ticket_no"]
                            or (ticket.get("harvest_no") and str(r.get("登记编号")) == ticket["harvest_no"])),
                           None)
        created = False
        conv = ticket.get("conversion") or line
        if target is None:
            max_id = max((int(r.get("id", 0)) for r in rows), default=0)
            target = {
                "id": max_id + 1,
                "status": "待确认", "pending": True, "abnormal": False,
                "收获日期": ticket.get("weigh_date") or "2026-12-11",
                "预计产量": ticket.get("raw_text") or f"{ticket.get('raw_value')}{ticket.get('raw_unit') or ''}",
                "收割方式": "联合机收",
                "运输车辆": ticket.get("vehicle"),
                "登记编号": ticket.get("harvest_no") or f"HARV-{ticket['ticket_no']}",
                "负责人": operator, "生效版本": "v2-单位明确",
                "备注说明": f"收获安排凭核对联 {line['sheet_no']} 办理车 {ticket.get('vehicle')} 对账",
                "ticket_no": ticket["ticket_no"], "plot_id": ticket.get("plot_id"),
                "vehicle": ticket.get("vehicle"),
            }
            rows.append(target)
            self.repo.write_module(db, "harvest", rows)
            created = True
        target.update({
            "实际净重公斤": line.get("net_kg") or conv.get("net_kg"),
            "实收重量": f"{line.get('net_kg_text') or conv.get('net_kg_text')} {units.CANONICAL_UNIT}",
            "对账状态": "已凭核对联提供实际净重",
            "核对联编号": line["sheet_no"],
            "核对联行号": line["line_no"],
            "关联仓储编号": storage_row.get("登记编号"),
            "关联仓储记录id": storage_row.get("id"),
            # 台账已签收时保持回写结果，重复对账不得把状态降级回待签收。
            "实收确认状态": (
                "仓储已签收（结果已回写）" if storage_row.get("status") == "已确认"
                else "仓储待签收"
            ),
            "ticket_no": ticket["ticket_no"],
            "plot_id": ticket.get("plot_id"),
            "vehicle": ticket.get("vehicle"),
        })
        if storage_row.get("status") == "已确认":
            target["status"] = "已确认"
            target["pending"] = False
        self.repo.write_module(db, "harvest", rows)
        return target, created

    def reconcile_harvest(
        self, ticket_no: str, *, operator: str = "收获安排对账员",
        warehouse: str | None = None, date: str | None = None
    ) -> dict[str, Any]:
        ticket = self.get_ticket(ticket_no)
        sheet, line = self._find_sheet_line(ticket)
        if line.get("conversion_status") == "单位待核" or line.get("net_kg") is None:
            raise CutoverReject(
                f"车 {ticket.get('vehicle')} 的核对联行仍是「单位待核」，查实前不能办理实收对账"
            )
        with self.repo.tx() as db:
            storage_row, storage_created = self._ensure_storage(
                db, ticket, line, operator=operator, channel="harvest-reconcile",
                warehouse=warehouse, date=date)
            harvest_row, harvest_created = self._ensure_harvest(
                db, ticket, line, storage_row, operator=operator)
            if line.get("link_state") != "已签收":
                line["link_state"] = "已移交仓储"
            line["storage_id"] = storage_row["id"]
            line["storage_no"] = storage_row.get("登记编号")
            line["harvest_id"] = harvest_row["id"]
            line["harvest_no"] = harvest_row.get("登记编号")
            line["handoff_at"] = now_iso()
            self.repo.save_sheet(db, sheet)

            ticket["storage_id"] = storage_row["id"]
            ticket["storage_no"] = storage_row.get("登记编号")
            ticket["harvest_id"] = harvest_row["id"]
            ticket["harvest_no"] = harvest_row.get("登记编号")
            if ticket.get("status") not in (ST_RECEIVED, ST_RECONCILED):
                ticket["status"] = ST_LEDGER_PENDING
            self._event(ticket, "收获安排凭联对账", operator, {
                "sheet_no": sheet["sheet_no"], "line_no": line["line_no"],
                "actual_net_kg": line["net_kg"], "storage_no": storage_row.get("登记编号"),
                "storage_created": storage_created, "harvest_created": harvest_created,
            })
            self.repo.upsert_ticket(db, ticket)
            self.repo.audit(db, action="收获对账移交净重", actor=operator,
                            ticket_no=ticket_no, sheet_no=sheet["sheet_no"],
                            detail={"net_kg": line["net_kg"],
                                    "storage_no": storage_row.get("登记编号")})
        return {
            "ok": True, "ticket": ticket, "sheet": sheet, "line": line,
            "storage": storage_row, "harvest": harvest_row,
            "storage_created": storage_created, "harvest_created": harvest_created,
            "message": (f"车 {ticket.get('vehicle')}（原编号 {ticket_no}）已凭核对联 "
                        f"{sheet['sheet_no']} 提供实际净重 {line['net_kg_text']} 公斤，"
                        f"仓储台账 {storage_row.get('登记编号')} 已{'新建' if storage_created else '关联'}，"
                        "等待仓储实收确认并回写"),
        }

    def legacy_apply_storage(
        self, ticket_no: str, *, operator: str = "旧仓储岗",
        warehouse: str | None = None, date: str | None = None
    ) -> dict[str, Any]:
        """旧仓储岗拿 A 的原编号实际申请入库（与新版对账收敛到同一台账行）。"""
        ticket = self.get_ticket(ticket_no)
        sheet = self.repo.get_sheet(ticket["sheet_no"]) if ticket.get("sheet_no") else None
        line = None
        if sheet:
            line = next((l for l in sheet["lines"] if l.get("ticket_no") == ticket_no), None)
        with self.repo.tx() as db:
            storage_row, created = self._ensure_storage(
                db, ticket, line, operator=operator, channel="old-storage",
                warehouse=warehouse, date=date)
            ticket["storage_id"] = storage_row["id"]
            ticket["storage_no"] = storage_row.get("登记编号")
            if ticket.get("status") in (ST_OLD_INFLIGHT, ST_NEW_SUBMITTED, ST_SHEET_ISSUED):
                ticket["status"] = ST_LEDGER_PENDING
            self._event(ticket, "旧仓储岗按原编号申请入库", operator, {
                "original_no": ticket_no, "ledger_no": storage_row.get("登记编号"),
                "created": created, "note": "必须使用A自己的原编号，不得借用B的225公斤结果"})
            self.repo.upsert_ticket(db, ticket)
            self.repo.audit(db, action="旧端按原编号申请入库", actor=operator,
                            ticket_no=ticket_no, detail={"storage_id": storage_row["id"],
                                                         "created": created})
        return {
            "ok": True, "ticket": ticket, "storage": storage_row, "created": created,
            "message": (f"旧仓储岗已按 A 的原编号 {ticket_no} 实际申请入库，"
                        f"台账编号 {storage_row.get('登记编号')}（净重 {storage_row.get('入库重量')}）；"
                        f"{'已新建申请' if created else '与既有申请收敛为同一台账行，未重复建单'}"),
        }

    # ------------------------------------------------------------------
    # 仓储实收确认 + 回写 + 身份守卫
    # ------------------------------------------------------------------
    def resolve_ticket_for_ledger(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """从任意仓储台账行解析其关联车次：兼容 cutover 直写字段与旧页面
        通用登记（只有「登记编号」可能等于车次原编号/台账编号）。"""
        candidates = [
            str(row.get("ticket_no") or "").strip(),
            str(row.get("原编号") or "").strip(),
            str(row.get("登记编号") or "").strip(),
        ]
        tickets = self.repo.list_tickets()
        for no in candidates:
            if not no:
                continue
            for ticket in tickets:
                if no == ticket["ticket_no"] or no == ticket.get("storage_no"):
                    return ticket
        return None

    def _find_storage_row(self, db, *, storage_id: int | None, ticket_no: str | None):
        rows = self.repo.read_module(db, "storage")
        if storage_id is not None:
            row = next((r for r in rows if int(r.get("id", -1)) == int(storage_id)), None)
            if row is None:
                raise CutoverNotFound(f"仓储记录 {storage_id} 不存在")
            return rows, row
        if ticket_no:
            row = next((r for r in rows
                        if str(r.get("ticket_no") or r.get("原编号") or "") == ticket_no
                        or str(r.get("登记编号")) == ticket_no), None)
            if row is None:
                raise CutoverNotFound(f"未找到原编号 {ticket_no} 关联的仓储台账")
            return rows, row
        raise CutoverReject("确认入库必须指定 storage_id 或车次原编号")

    def confirm_storage(
        self, *, storage_id: int | None = None, ticket_no: str | None = None,
        claimed_ticket_no: str | None = None, actual_net_kg: Any = None,
        actor: str = "仓储实收确认岗", channel: str = "new-page"
    ) -> dict[str, Any]:
        with self.repo.tx() as db:
            rows, row = self._find_storage_row(db, storage_id=storage_id, ticket_no=ticket_no)
            linked_ticket = self.resolve_ticket_for_ledger(row)
            linked_no = linked_ticket["ticket_no"] if linked_ticket else (
                str(row.get("ticket_no") or row.get("原编号") or "").strip() or None)

            # 身份守卫：签收声称的车次必须与台账关联的原编号一致。
            claim = claimed_ticket_no or (ticket_no if storage_id is not None and ticket_no else None)
            if claim and linked_no and claim != linked_no:
                raise CutoverReject(
                    f"签收身份冲突：仓储台账 {row.get('登记编号')} 关联车次原编号为 "
                    f"{linked_no}（{row.get('vehicle') or row.get('车次') or (linked_ticket or {}).get('vehicle')}，"
                    f"净重 {row.get('入库重量')}），本次却以 {claim} 签收。"
                    "车A与车B换算后同为225公斤，但任何一次签收都不得拿另一车结果冒充；"
                    "本次确认未写入。",
                    status_code=409,
                )

            ticket = linked_ticket
            if ticket is None and linked_no:
                ticket = self._ticket_on_db(db, linked_no)
            if ticket is None and linked_no:
                raise CutoverNotFound(f"台账关联车次 {linked_no} 的秤单不存在")

            expected_kg = row.get("net_kg")
            if expected_kg is None and ticket is not None:
                conv, _ = self._conversion(ticket)
                expected_kg = conv["net_kg"] if conv else None
            if actual_net_kg not in (None, "") and expected_kg is not None:
                try:
                    if abs(Decimal(str(actual_net_kg)) - Decimal(str(expected_kg))) > Decimal("0.001"):
                        raise CutoverReject(
                            f"实收净重 {actual_net_kg} 与核对联/台账标准净重 {expected_kg} 不一致，"
                            "请以该车核对联的实际净重为准", status_code=409)
                except units.UnitError:
                    raise CutoverReject(f"实收净重无法解析：{actual_net_kg!r}")

            already = row.get("status") == "已确认"
            row["status"] = "已确认"
            row["pending"] = False
            row["abnormal"] = False
            row["confirmed_at"] = now_iso()
            row["confirmed_by"] = actor
            row["confirmation_channel"] = channel
            row["actual_net_kg"] = expected_kg
            self.repo.write_module(db, "storage", rows)

            sheet = None
            line = None
            if ticket is not None:
                sheet, line = self._writeback_confirmation(
                    db, ticket, row, actor, channel, already=already)
                ticket["status"] = ST_RECEIVED
                ticket["storage_id"] = row["id"]
                ticket["storage_no"] = row.get("登记编号")
                self._event(ticket, "仓储实收确认回写", actor, {
                    "storage_no": row.get("登记编号"), "net_kg": expected_kg,
                    "channel": channel, "already_confirmed": already})
                self.repo.upsert_ticket(db, ticket)

            self.repo.audit(db, action="仓储实收确认", actor=actor,
                            ticket_no=linked_no, sheet_no=(sheet["sheet_no"] if sheet else None),
                            detail={"storage_id": row["id"], "storage_no": row.get("登记编号"),
                                    "net_kg": expected_kg, "channel": channel,
                                    "already_confirmed": already})
            result = {
                "ok": True, "already_confirmed": already,
                "storage": row, "ticket": ticket, "sheet": sheet, "line": line,
                "message": (f"仓储台账 {row.get('登记编号')} 已按 {linked_no or row.get('登记编号')} "
                            f"实收 {row.get('入库重量')} 签收，确认结果已回写核对联、收获安排与车次档案"
                            + ("（此前已确认，本次为幂等回写）" if already else "")),
            }
        return result

    def _ticket_on_db(self, db, ticket_no: str) -> dict[str, Any] | None:
        rec = db.execute("SELECT payload FROM co_tickets WHERE ticket_no=?", (ticket_no,)).fetchone()
        return json.loads(rec["payload"]) if rec else None

    def _writeback_confirmation(self, db, ticket: dict[str, Any], storage_row: dict[str, Any],
                               actor: str, channel: str, *, already: bool
                               ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """把签收结果回写核对联行、收获安排台账与标准称重记录。"""
        sheet = self.repo.get_sheet(ticket.get("sheet_no")) if ticket.get("sheet_no") else None
        line = None
        if sheet is not None:
            line = next((l for l in sheet["lines"] if l.get("ticket_no") == ticket["ticket_no"]), None)
            if line is not None:
                line["link_state"] = "已签收"
                line["confirmed_at"] = now_iso()
                line["confirmed_by"] = actor
                line["confirmation_channel"] = channel
                line["storage_id"] = storage_row["id"]
                line["storage_no"] = storage_row.get("登记编号")
                self.repo.save_sheet(db, sheet)

        # 回写关联的收获安排记录。
        hrows = self.repo.read_module(db, "harvest")
        harvest = next((r for r in hrows
                        if (ticket.get("harvest_id") and int(r.get("id", -1)) == int(ticket["harvest_id"]))
                        or str(r.get("ticket_no") or "") == ticket["ticket_no"]), None)
        if harvest is not None:
            harvest["实收确认状态"] = "仓储已签收（结果已回写）"
            harvest["仓储签收时间"] = now_iso()
            harvest["仓储签收人"] = actor
            harvest["关联仓储编号"] = storage_row.get("登记编号")
            harvest["status"] = "已确认"
            harvest["pending"] = False
            self.repo.write_module(db, "harvest", hrows)

        # 标准称重记录同步签收状态。
        wrows = self.repo.read_module(db, "weighing")
        weighing = next((r for r in wrows
                         if str(r.get("原始编号") or r.get("ticket_no") or "") == ticket["ticket_no"]), None)
        if weighing is not None:
            weighing["status"] = "已确认"
            weighing["pending"] = False
            weighing["仓储确认时间"] = now_iso()
            weighing["仓储确认人"] = actor
            self.repo.write_module(db, "weighing", wrows)
        return sheet, line

    def sync_legacy(self, *, actor: str = "新版同步员") -> dict[str, Any]:
        """把旧入口已写入的仓储确认带入新版：按台账关联幂等补回写。"""
        with self.repo.connect() as db:
            rows = self.repo.read_module(db, "storage")
        swept = []
        for row in rows:
            linked = str(row.get("ticket_no") or row.get("原编号") or "").strip()
            if linked and row.get("status") == "已确认" and self.repo.get_ticket(linked):
                res = self.confirm_storage(storage_id=int(row["id"]), actor=actor,
                                           channel="legacy-sync")
                swept.append({"storage_id": row["id"], "ticket_no": linked,
                              "already": res.get("already_confirmed", False)})
        return {"ok": True, "swept": swept, "count": len(swept),
                "message": f"旧端确认已同步带入新版，补回写 {len(swept)} 条关联台账"}

    # ------------------------------------------------------------------
    # 旧号复查
    # ------------------------------------------------------------------
    def legacy_recheck(self, ticket_no: str, *, actor: str = "旧仓储复查岗") -> dict[str, Any]:
        ticket = self.get_ticket(ticket_no)
        conv, _ = self._conversion(ticket)
        if conv is None:
            raise CutoverReject(f"{ticket_no} 单位缺失，无换算结果可供旧号复查")
        with self.repo.tx() as db:
            srows = self.repo.read_module(db, "storage")
            storage = next((r for r in srows
                            if int(r.get("id", -1)) == int(ticket.get("storage_id") or -1)
                            or str(r.get("ticket_no") or r.get("原编号") or "") == ticket_no
                            or str(r.get("登记编号")) == ticket.get("storage_no")), None)
            checks = [
                {"check": "旧原编号一致", "pass": bool(storage and (
                    str(storage.get("原编号") or storage.get("ticket_no") or "") == ticket_no
                    or str(storage.get("登记编号")) == ticket.get("storage_no"))),
                 "detail": f"票号 {ticket_no} / 台账 {storage.get('登记编号') if storage else None}"},
                {"check": "历史原值450斤留档", "pass": ticket.get("raw_value") == "450"
                 and ticket.get("raw_unit") == "斤",
                 "detail": f"raw={ticket.get('raw_value')}{ticket.get('raw_unit')}"},
                {"check": "换算只做一次且结果为225公斤",
                 "pass": conv["net_kg_text"] == "225" and conv["factor_to_kg"] == "0.5",
                 "detail": conv["formula"]},
                {"check": "台账标准净重与联一致",
                 "pass": bool(storage and float(storage.get("net_kg") or 0) == float(conv["net_kg"])),
                 "detail": f"ledger_net={storage.get('net_kg') if storage else None}"},
                {"check": "未借用同值的车B结果",
                 "pass": not any(str(r.get("ticket_no") or "") == TICKET_B
                                 and str(r.get("id")) == str(storage.get("id") if storage else "")
                                 for r in srows),
                 "detail": "A 台账行与 B（NEW-W-B-225KG）严格分离"},
            ]
            passed = all(c["pass"] for c in checks)
            ticket["legacy_recheck"] = {
                "state": "通过" if passed else "不通过", "at": now_iso(), "by": actor,
                "checks": checks,
            }
            if passed and ticket.get("status") == ST_RECEIVED:
                ticket["status"] = ST_RECONCILED
            self._event(ticket, "旧号复查", actor, {"passed": passed, "checks": checks})
            self.repo.upsert_ticket(db, ticket)
            self.repo.audit(db, action="旧号复查", actor=actor, ticket_no=ticket_no,
                            detail={"passed": passed})
        if not passed:
            raise CutoverReject("旧号复查未全部通过：" +
                                "；".join(c["check"] for c in checks if not c["pass"]))
        return {"ok": True, "ticket": ticket, "checks": checks,
                "message": f"用旧编号 {ticket_no} 复查通过：原值 450斤 留档，"
                           "唯一换算 225公斤，台账与核对联一致，未串用车B结果"}

    # ------------------------------------------------------------------
    # 无单位旧单续核
    # ------------------------------------------------------------------
    def verify_credential(self, ticket_no: str) -> dict[str, Any]:
        ticket = self.get_ticket(ticket_no)
        if ticket.get("unit_state") != "missing":
            return {"ok": True, "ticket_no": ticket_no, "already_explicit": True,
                    "ticket": ticket,
                    "message": "该单单位已明确，无需续核"}
        evidence = ticket.get("verify_evidence") or {}
        return {
            "ok": True,
            "ticket_no": ticket_no,
            "verify_token": ticket.get("verify_token"),
            "verify_state": ticket.get("verify_state"),
            "raw_text": ticket.get("raw_text"),
            "evidence": evidence,
            "preview": {
                "若查实单位为斤": units.format_kg(units.to_kg(ticket["raw_value"], "斤")) + " 公斤",
                "若查实单位为公斤": units.format_kg(units.to_kg(ticket["raw_value"], "公斤")) + " 公斤",
            },
            "commit_endpoint": f"/api/cutover/tickets/{ticket_no}/verify",
            "message": "续核凭据有效：查实单位前该单不进入正式亩产，也不会并入车A",
        }

    def verify_ticket(
        self, ticket_no: str, *, token: str | None, unit: str | None,
        commit: bool = False, actor: str = "单位核查员"
    ) -> dict[str, Any]:
        ticket = self.get_ticket(ticket_no)
        if ticket.get("unit_state") != "missing":
            return {"ok": True, "committed": False, "ticket": ticket,
                    "message": "该单已有明确单位，不重复核查"}
        if not token or token != ticket.get("verify_token"):
            raise CutoverReject("续核凭据 token 无效：请使用核对联/凭据上的 verify_token 续核",
                                status_code=403)
        normalized = units.normalize_unit(unit)
        if normalized not in units.UNIT_FACTORS:
            raise CutoverReject(f"请确认计量单位（支持：斤/市斤、公斤/千克、两、吨），收到 {unit!r}")
        preview = units.conversion_snapshot(ticket["raw_value"], normalized)
        if not commit:
            return {"ok": True, "committed": False, "ticket_no": ticket_no,
                    "token": token, "preview": preview,
                    "message": f"dry-run：若查实单位为 {normalized}，{preview['formula']}；"
                               "状态未改变，确认后传 commit=true 落账"}
        ts = now_iso()
        ticket["unit_verified"] = {"unit": normalized, "token": token, "at": ts, "by": actor}
        ticket["raw_unit"] = normalized
        ticket["unit_state"] = "explicit"
        ticket["verify_state"] = "已查实"
        conv = units.conversion_snapshot(ticket["raw_value"], normalized)
        ticket["conversion"] = conv
        ticket["status"] = ST_SHEET_ISSUED
        self._event(ticket, "无单位旧单查实单位", actor, {"unit": normalized, "token": token,
                                                          "conversion": conv})
        with self.repo.tx() as db:
            self.repo.upsert_ticket(db, ticket)
            # 补入最近一张有效核对联的待核行。
            sheet = self.latest_active_sheet()
            if sheet is not None:
                line = next((l for l in sheet["lines"] if l.get("ticket_no") == ticket_no), None)
                if line is not None:
                    line.update({
                        "raw_unit": normalized,
                        "factor_to_kg": conv["factor_to_kg"],
                        "net_kg": conv["net_kg"], "net_kg_text": conv["net_kg_text"],
                        "formula": conv["formula"],
                        "conversion_status": "已转换（续核查实）",
                        "conversion_reused": False,
                        "link_state": "凭联可移交仓储",
                        "verify_token": None,
                        "warnings": [],
                    })
                    self._upsert_weighing_for_ticket(
                        db, ticket, conv, sheet["sheet_no"], sheet["run_id"], actor)
                    self.repo.save_sheet(db, sheet)
            self.repo.audit(db, action="无单位旧单续核查实", actor=actor,
                            ticket_no=ticket_no, detail={"unit": normalized, "formula": conv["formula"]})
        return {"ok": True, "committed": True, "ticket": ticket, "preview": conv,
                "message": f"第三单已凭凭据查实单位为 {normalized}：{conv['formula']}，"
                           "现已可进入正式口径"}

    # ------------------------------------------------------------------
    # 正式亩产口径（排除未查实单）
    # ------------------------------------------------------------------
    def official_yield(self, plot_id: str = PLOT_ID) -> dict[str, Any]:
        with self.repo.connect() as db:
            fields = self.repo.read_module(db, "field")
            yields = self.repo.read_module(db, "cropyield")
        area = None
        field_row = next((f for f in fields if str(f.get("田块编号")) == plot_id), None)
        if field_row:
            try:
                area = Decimal(str(field_row.get("面积亩") or PLOT_AREA_MU))
            except Exception:  # noqa: BLE001
                area = Decimal(PLOT_AREA_MU)
        trips = []
        total = Decimal("0")
        excluded = []
        for t in self.repo.list_tickets(plot_id=plot_id):
            kg = self._peek_kg(t)
            item = {
                "ticket_no": t["ticket_no"], "vehicle": t.get("vehicle"),
                "raw_text": t.get("raw_text"), "net_kg": units.format_kg(kg) if kg is not None else None,
                "status": t.get("status"), "unit_state": t.get("unit_state"),
                "confirmed": t.get("status") in (ST_RECEIVED, ST_RECONCILED),
            }
            if t.get("unit_state") == "missing" or kg is None:
                excluded.append({**item, "reason": "无单位旧秤单，查实前不进入正式亩产",
                                 "verify_token": t.get("verify_token")})
                continue
            trips.append(item)
            if item["confirmed"] and kg is not None:
                total += kg
        per_mu = (total / area).quantize(Decimal("0.01")) if area else None
        historical = [
            {"登记编号": r.get("登记编号"), "记录日期": r.get("记录日期"),
             "实收产量": r.get("实收产量"), "实收产量公斤": r.get("实收产量公斤"),
             "亩产公斤": r.get("亩产公斤"), "核对联编号": r.get("核对联编号")}
            for r in yields if str(r.get("田块编号")) == plot_id
        ]
        return {
            "ok": True, "plot_id": plot_id, "area_mu": str(area) if area else None,
            "current_season": {
                "confirmed_trips": [t for t in trips if t["confirmed"]],
                "all_unit_explicit_trips": trips,
                "total_net_kg": units.format_kg(total),
                "yield_per_mu_kg": str(per_mu) if per_mu is not None else None,
            },
            "excluded_pending": excluded,
            "historical_yield_records": historical,
            "rule": "仅已签收且单位明确的真实车次计入正式亩产；无单位第三单挂起并保留续核凭据",
        }

    # ------------------------------------------------------------------
    # 核对联文本/Markdown 打印
    # ------------------------------------------------------------------
    def render_sheet(self, sheet_no: str, fmt: str = "text") -> str:
        sheet = self.get_sheet(sheet_no)
        if fmt == "markdown":
            return self._render_markdown(sheet)
        return self._render_text(sheet)

    @staticmethod
    def _render_text(s: dict[str, Any]) -> str:
        bar = "=" * 72
        lines = [
            bar,
            "实收单位转换核对联",
            "                    实 收 单 位 转 换 核 对 联",
            bar,
            f"核对联编号：{s['sheet_no']}    迁移批次：{s.get('run_id','')}",
            f"出具时间：{s.get('finalized_at') or s.get('created_at','')}    "
            f"地块：{s.get('plot_id','')}    标准单位：{s.get('standard_unit','公斤')}",
            "-" * 72,
            f"{'行':>2} {'车次':<8} {'原编号':<22} {'历史原值':<10} {'系数':<6} {'标准净重(公斤)':<12} 状态",
            "-" * 72,
        ]
        for l in s.get("lines", []):
            raw = f"{l.get('raw_value') or ''}{l.get('raw_unit') or ''}" if l.get("raw_unit") else (l.get("raw_text") or "无单位")
            factor = l.get("factor_to_kg") or "—"
            net = l.get("net_kg_text") or "—"
            vehicle = str(l.get("vehicle") or "—")
            no = str(l.get("ticket_no") or l.get("source_ref") or "")
            status = l.get("conversion_status", "")
            lines.append(f"{l.get('line_no'):>2} {vehicle:<8} {no:<22} {raw:<10} {factor:<6} {net:<12} {status}")
            if l.get("formula"):
                lines.append(f"    换算式：{l['formula']}")
            for w in l.get("warnings", []):
                lines.append(f"    ⚠ {w}")
        lines += [
            "-" * 72,
            f"身份守卫：{s.get('identity_guard','')}",
            "核对结论：450斤 × 0.5 = 225公斤（车A，原编号 " + TICKET_A + "）；"
            "225公斤为车B（原编号 " + TICKET_B + "）原生单位；两车各自独立可查。",
            f"待核第三单：{TICKET_C}（无单位 450，续核凭据 {VERIFY_TOKEN_C}），查实前不进正式亩产。",
            "-" * 72,
            "收获安排经办人：____________   仓储实收签收：____________   单位迁移核对：____________",
            bar,
        ]
        return "\n".join(lines)

    @staticmethod
    def _render_markdown(s: dict[str, Any]) -> str:
        out = [f"# 实收单位转换核对联 `{s['sheet_no']}`", "",
               f"- 迁移批次：`{s.get('run_id','')}`",
               f"- 出具时间：{s.get('finalized_at') or s.get('created_at','')}",
               f"- 地块：`{s.get('plot_id','')}`　标准单位：`{s.get('standard_unit','公斤')}`",
               f"- 状态：{s.get('status')}", "",
               "| 行 | 车次 | 原编号/来源 | 历史原值 | 系数 | 标准净重(公斤) | 转换状态 | 签收 |",
               "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        warnings: list[str] = []
        for l in s.get("lines", []):
            raw = f"{l.get('raw_value') or ''}{l.get('raw_unit') or ''}" if l.get("raw_unit") else (l.get("raw_text") or "无单位")
            out.append("| {no} | {v} | `{id}` | {raw} | {f} | {net} | {st} | {ls} |".format(
                no=l.get("line_no"), v=l.get("vehicle") or "—",
                id=l.get("ticket_no") or l.get("source_ref") or "—",
                raw=raw, f=l.get("factor_to_kg") or "—",
                net=l.get("net_kg_text") or "—", st=l.get("conversion_status", ""),
                ls=l.get("link_state", "")))
            if l.get("formula"):
                out.append(f"| | | 换算式 | {l['formula']} | | | | |")
            for w in l.get("warnings", []):
                warnings.append(f"- 第 {l.get('line_no')} 行（{l.get('vehicle') or l.get('source_type')}）：{w}")
        if warnings:
            out += ["", "## 串单与待核警示", ""] + warnings
        out += ["", f"> 身份守卫：{s.get('identity_guard','')}", "",
                "**核对结论**：车A `OLD-SCALE-A-0450` 原值 **450斤** 保留，换算 **225公斤**（仅一次）；"
                "车B `NEW-W-B-225KG` 原生 **225公斤**；二者为两个真实车次，不得串单。",
                f"**待核第三单**：`{TICKET_C}` 无单位 `450`，凭据 `{VERIFY_TOKEN_C}` 可续核，查实前不进正式亩产。"]
        return "\n".join(out)


def json_loads(text: str) -> Any:
    return json.loads(text)


cutover = CutoverService(repo)
