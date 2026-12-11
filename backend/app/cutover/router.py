"""单位迁移 / 实收核对联 / 新旧入口协同的 HTTP 接口。

路由分两组：
- ``/api/cutover/*``：新版部署的迁移、核对联、对账、签收、恢复回滚、续核、亩产口径；
- ``/api/legacy/*``：原页面/旧仓储端入口（按 A 的原编号提交与申请入库、旧确认别名）。

业务拒绝统一返回 ``200 + {ok:false,message}``（与资源路由 ActionResult 约定一致）；
资源不存在的查询返回 404。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import PlainTextResponse

from app.cutover.service import CutoverNotFound, CutoverReject, cutover

router = APIRouter(prefix="/api/cutover", tags=["单位迁移核对"])
legacy_router = APIRouter(prefix="/api/legacy", tags=["旧入口协同"])


def _fail(exc: CutoverReject) -> dict[str, Any]:
    return {"ok": False, "message": exc.message}


# ---------------- 总览与车次 ----------------

@router.get("/status")
def cutover_status() -> dict[str, Any]:
    return cutover.status()


@router.get("/tickets")
def list_tickets(
    vehicle: str | None = Query(default=None),
    plot_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    unit_state: str | None = Query(default=None),
    keyword: str | None = Query(default=None),
) -> dict[str, Any]:
    items = cutover.list_tickets(
        vehicle=vehicle, plot_id=plot_id, status=status,
        unit_state=unit_state, keyword=keyword,
    )
    return {"ok": True, "total": len(items), "items": items}


@router.get("/tickets/{ticket_no}")
def get_ticket(ticket_no: str) -> dict[str, Any]:
    try:
        return {"ok": True, "ticket": cutover.get_ticket(ticket_no)}
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


@router.get("/tickets/{ticket_no}/verify-credential")
def verify_credential(ticket_no: str) -> dict[str, Any]:
    try:
        return cutover.verify_credential(ticket_no)
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


@router.post("/tickets/{ticket_no}/verify")
def verify_ticket(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return cutover.verify_ticket(
            ticket_no,
            token=body.get("token"),
            unit=body.get("unit"),
            commit=bool(body.get("commit", False)),
            actor=str(body.get("actor") or "单位核查员"),
        )
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


@router.post("/tickets/{ticket_no}/legacy-recheck")
def legacy_recheck(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return cutover.legacy_recheck(
            ticket_no, actor=str(body.get("actor") or "旧仓储复查岗"))
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


# ---------------- 迁移批次与恢复/回滚 ----------------

@router.post("/migration")
@router.post("/migrate")
def run_migration(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    fault_after = body.get("fault_after")
    if fault_after is not None:
        try:
            fault_after = int(fault_after)
        except (TypeError, ValueError):
            return {"ok": False, "message": "fault_after 必须是整数（在第 N 项后注入中断）"}
    return cutover.migrate(fault_after=fault_after,
                           actor=str(body.get("actor") or "新版部署迁移"))


@router.get("/runs")
def list_runs() -> dict[str, Any]:
    return {"ok": True, "items": cutover.list_runs()}


@router.get("/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    try:
        return {"ok": True, "run": cutover.get_run(run_id)}
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


@router.post("/runs/{run_id}/resume")
def resume_run(run_id: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return cutover.resume(run_id, actor=str(body.get("actor") or "新版部署迁移"))
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


@router.post("/runs/{run_id}/rollback")
def rollback_run(run_id: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return cutover.rollback(run_id, actor=str(body.get("actor") or "部署回滚岗"))
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


# ---------------- 核对联 ----------------

@router.get("/sheets")
def list_sheets() -> dict[str, Any]:
    return {"ok": True, "items": cutover.list_sheets()}


@router.get("/sheets/latest")
def latest_sheet() -> dict[str, Any]:
    sheet = cutover.repo.latest_sheet()
    if sheet is None or sheet.get("status") == "已作废（回滚）":
        raise HTTPException(status_code=404, detail="当前没有有效核对联，请先执行迁移")
    return {"ok": True, "sheet": sheet}


# 「核对联 / reconciliation」命名别名，便于外部验收脚本按业务名访问。
@router.get("/reconciliation")
def latest_reconciliation() -> dict[str, Any]:
    return latest_sheet()


@router.get("/reconciliation/{sheet_no}")
def get_reconciliation(sheet_no: str) -> dict[str, Any]:
    return get_sheet(sheet_no)


@router.get("/convert")
def convert_weight(value: str = Query(...), unit: str = Query(...)) -> dict[str, Any]:
    """直接验算单位换算，例如 /api/cutover/convert?value=450&unit=斤。"""
    from app.cutover import units

    try:
        return {"ok": True, "conversion": units.conversion_snapshot(value, unit)}
    except units.UnitError as exc:
        return {"ok": False, "message": str(exc)}


@router.get("/sheets/{sheet_no}")
def get_sheet(sheet_no: str) -> dict[str, Any]:
    try:
        return {"ok": True, "sheet": cutover.get_sheet(sheet_no)}
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


@router.get("/sheets/{sheet_no}/print", response_class=PlainTextResponse)
def print_sheet(sheet_no: str, format: str = Query(default="text")) -> PlainTextResponse:
    try:
        content = cutover.render_sheet(sheet_no, fmt="markdown" if format == "markdown" else "text")
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    media = "text/markdown; charset=utf-8" if format == "markdown" else "text/plain; charset=utf-8"
    return PlainTextResponse(content, media_type=media)


# ---------------- 收获对账 → 仓储签收回写 ----------------

@router.post("/harvest/reconcile")
def harvest_reconcile(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    ticket_no = str(body.get("ticket_no") or "").strip()
    if not ticket_no:
        return {"ok": False, "message": "缺少 ticket_no（车次原编号）"}
    try:
        return cutover.reconcile_harvest(
            ticket_no,
            operator=str(body.get("operator") or "收获安排对账员"),
            warehouse=body.get("warehouse"),
            date=body.get("date"),
        )
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


@router.post("/reconcile")
def reconcile_alias(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """业务名别名：POST /api/cutover/reconcile。"""
    return harvest_reconcile(body)


@router.post("/tickets/{ticket_no}/confirm")
def confirm_ticket(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """按车次原编号直接签收（REST 风格别名，身份即该原编号）。"""
    try:
        return cutover.confirm_storage(
            ticket_no=ticket_no, claimed_ticket_no=ticket_no,
            actual_net_kg=body.get("actual_net_kg"),
            actor=str(body.get("actor") or "仓储实收确认岗"),
            channel=str(body.get("channel") or "new-page"),
        )
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


@router.post("/storage/{storage_id}/confirm")
def confirm_storage(storage_id: int, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        return cutover.confirm_storage(
            storage_id=storage_id,
            ticket_no=body.get("ticket_no"),
            claimed_ticket_no=body.get("ticket_no"),
            actual_net_kg=body.get("actual_net_kg"),
            actor=str(body.get("actor") or "仓储实收确认岗"),
            channel=str(body.get("channel") or "new-page"),
        )
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


@router.post("/storage/confirm")
def confirm_storage_by_ticket(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """按车次原编号签收（不依赖台账 id）。"""
    ticket_no = str(body.get("ticket_no") or "").strip()
    if not ticket_no:
        return {"ok": False, "message": "缺少 ticket_no（车次原编号）"}
    try:
        return cutover.confirm_storage(
            ticket_no=ticket_no, claimed_ticket_no=ticket_no,
            actual_net_kg=body.get("actual_net_kg"),
            actor=str(body.get("actor") or "仓储实收确认岗"),
            channel=str(body.get("channel") or "new-page"),
        )
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


@router.post("/sync-legacy")
def sync_legacy(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return cutover.sync_legacy(actor=str(body.get("actor") or "新版同步员"))


@router.get("/yield/official")
def official_yield(plot_id: str = Query(default="FIEL-AREA-01")) -> dict[str, Any]:
    return cutover.official_yield(plot_id=plot_id)


@router.get("/audit")
def audit_trail(ticket_no: str | None = Query(default=None)) -> dict[str, Any]:
    return {"ok": True, "items": cutover.audit_trail(ticket_no=ticket_no)}


# ---------------- 旧入口 ----------------

@legacy_router.post("/tickets")
def legacy_submit(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return cutover.legacy_submit(body, actor=str(body.get("actor") or "旧页面提交员"))


@legacy_router.post("/weighing")
def legacy_weighing_submit(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """旧称重页面提交别名：/api/legacy/weighing。"""
    values = dict(body)
    if "ticket_no" not in values and body.get("登记编号"):
        values["ticket_no"] = body["登记编号"]
    return legacy_submit(values)


@legacy_router.post("/storage/apply")
def legacy_storage_apply(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    ticket_no = str(body.get("ticket_no") or body.get("原编号") or "").strip()
    if not ticket_no:
        return {"ok": False, "message": "缺少 ticket_no（A 的原编号）"}
    try:
        return cutover.legacy_apply_storage(
            ticket_no,
            operator=str(body.get("operator") or "旧仓储岗"),
            warehouse=body.get("warehouse"),
            date=body.get("date"),
        )
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)


@legacy_router.post("/storage/{storage_id}/confirm")
def legacy_storage_confirm(storage_id: int, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """旧仓储入口的实收确认：与新版同一套身份守卫与回写。"""
    try:
        return cutover.confirm_storage(
            storage_id=storage_id,
            ticket_no=body.get("ticket_no"),
            claimed_ticket_no=body.get("ticket_no"),
            actual_net_kg=body.get("actual_net_kg"),
            actor=str(body.get("actor") or "旧仓储确认岗"),
            channel="old-page",
        )
    except CutoverNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    except CutoverReject as exc:
        return _fail(exc)
