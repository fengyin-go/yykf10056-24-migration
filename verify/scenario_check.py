#!/usr/bin/env python3
"""任务场景端到端核对脚本（仅用标准库）。

它会用独立临时数据库分别启动两个后端：
- 相位 A（8014 类端口）：中断注入 → 回滚 → 原页面重提 A → 全量迁移 →
  旧号申请/收获对账 → B 新版签收 → 串单守卫 → A 签收回写 → 旧号复查 →
  第三单续核凭据/dry-run → 正式亩产口径 → 全部最终断言，并落盘核对联。
- 相位 B：中断后 resume 恢复完成，再回滚已完成批次，验证恢复/回滚两条路。

运行：python3 -I /workspace/verify/scenario_check.py
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

WORKSPACE = Path("/workspace")
BACKEND = WORKSPACE / "backend"
VENV_PY = BACKEND / ".venv" / "bin" / "python"
OUT_DIR = WORKSPACE / "verify" / "out"
LOG_DIR = OUT_DIR / "logs"

PLOT = "FIEL-AREA-01"
A = "OLD-SCALE-A-0450"
B = "NEW-W-B-225KG"
C = "OLD-SLIP-C-450-NU"
C_TOKEN = "VERIFY-C-450-003"

checks: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    checks.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None, raw: bool = False):
        url = self.base + path
        data = None
        headers = {"Content-Type": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            status = exc.code
        if raw:
            return status, text
        try:
            return status, json.loads(text)
        except json.JSONDecodeError:
            return status, {"_raw": text}

    def get(self, path: str):
        return self.call("GET", path)

    def post(self, path: str, body: dict | None = None):
        return self.call("POST", path, body or {})


def wait_health(client: Client, timeout: float = 40.0) -> None:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            status, data = client.get("/api/health")
            if status == 200 and data.get("ok"):
                return
            last = str(data)[:200]
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"后端未就绪：{last}")


def start_server(phase: str) -> tuple[subprocess.Popen, int, Path]:
    port = free_port()
    db = Path(tempfile.gettempdir()) / f"cutover-verify-{phase}-{port}.sqlite3"
    if db.exists():
        db.unlink()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOG_DIR / f"server-{phase}-{port}.log", "wb")  # noqa: SIM115
    env = dict(os.environ)
    env["WORKBENCH_DB"] = str(db)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [str(VENV_PY), "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    client = Client(f"http://127.0.0.1:{port}")
    wait_health(client)
    print(f"\n=== 相位 {phase}：server pid={proc.pid} port={port} db={db} ===")
    return proc, port, db


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def ticket_map(client: Client) -> dict[str, dict]:
    _, data = client.get("/api/cutover/tickets?size=200")
    return {t["ticket_no"]: t for t in data["items"]}


def storage_rows(client: Client) -> list[dict]:
    _, data = client.get("/api/storage?size=200")
    return data["items"]


def harvest_rows(client: Client) -> list[dict]:
    _, data = client.get("/api/harvest?size=200")
    return data["items"]


def weighing_rows(client: Client) -> list[dict]:
    _, data = client.get("/api/weighing?size=200")
    return data["items"]


# ---------------------------------------------------------------------------
# 相位 A：回滚 + 重提 A + 完整冲突协同 + 最终核对
# ---------------------------------------------------------------------------
def phase_a(client: Client) -> str:
    # A0 初始叙事状态
    tm = ticket_map(client)
    check("A0 种子三单齐全", set(tm) >= {A, B, C}, str(sorted(tm)))
    ta, tb, tc = tm[A], tm[B], tm[C]
    check("A0 车A原值450斤保留且单位明确",
          ta["raw_value"] == "450" and ta["raw_unit"] == "斤" and ta["unit_state"] == "explicit"
          and ta["status"] == "旧端处理中", json.dumps(ta, ensure_ascii=False)[:300])
    check("A0 车B原生225公斤", tb["raw_value"] == "225" and tb["raw_unit"] == "公斤"
          and tb["unit_state"] == "explicit")
    check("A0 第三单无单位450且有续核凭据",
          tc["raw_value"] == "450" and not tc.get("raw_unit") and tc["unit_state"] == "missing"
          and tc.get("verify_token") == C_TOKEN and tc.get("verify_state") == "待续核",
          json.dumps(tc.get("verify_evidence"), ensure_ascii=False)[:300])

    srows = storage_rows(client)
    sno = {r.get("登记编号"): r for r in srows}
    check("A0 现有已入库车D/E在台账且已确认",
          sno.get("STOR-HIST-D-1280", {}).get("status") == "已确认"
          and float(sno["STOR-HIST-D-1280"]["net_kg"]) == 1280
          and sno.get("STOR-HIST-E-960", {}).get("status") == "已确认"
          and float(sno["STOR-HIST-E-960"]["net_kg"]) == 960)
    check("A0 车B台账申请已在待确认",
          sno.get("STOR-B-225KG", {}).get("status") == "待确认"
          and sno["STOR-B-225KG"].get("ticket_no") == B)
    check("A0 脚手架既有仓储记录未被破坏",
          all(f"STOR-000{i}" in sno for i in range(1, 4)))
    hrows = harvest_rows(client)
    hno = {r.get("登记编号"): r for r in hrows}
    check("A0 收获安排预置A/B对账对象",
          hno.get("HARV-A-0450", {}).get("ticket_no") == A
          and hno.get("HARV-B-225KG", {}).get("ticket_no") == B)
    wrows = weighing_rows(client)
    check("A0 新版称重模块已有B的225公斤标准记录",
          any(r.get("原始编号") == B and float(r["净重公斤"]) == 225 for r in wrows))
    st, biz = client.get("/api/business/change-hold-plan")
    check("A0 既有跨模块固定路由未被动态路由吞掉", st == 200 and biz.get("ok") is True, str(biz)[:120])

    # A1 中断迁移（第 1 项 A 之后）
    st, mig = client.post("/api/cutover/migrate", {"fault_after": 1})
    r1 = mig.get("run", {}).get("run_id")
    s1_no = mig.get("sheet", {}).get("sheet_no")
    check("A1 故障注入使迁移在A项后中断",
          mig.get("ok") is True and mig.get("interrupted") is True
          and mig["run"]["status"] == "interrupted" and mig["run"]["done"] == 1
          and len(mig["sheet"]["lines"]) == 1, mig.get("message", ""))
    line_a1 = mig["sheet"]["lines"][0]
    check("A1 中断前A的换算精确为225公斤且公式留档",
          line_a1["ticket_no"] == A and line_a1["factor_to_kg"] == "0.5"
          and float(line_a1["net_kg"]) == 225
          and "450 斤 × 0.5 = 225 公斤" in line_a1["formula"], line_a1.get("formula"))
    tm = ticket_map(client)
    check("A1 中断后仅A入联，B/C未被处理",
          tm[A].get("sheet_no") == s1_no and tm[B].get("sheet_no") is None
          and tm[C].get("sheet_no") is None)
    check("A1 A的标准称重记录已随检查点落库",
          any(r.get("原始编号") == A and float(r.get("净重公斤") or 0) == 225
              and r.get("原始单位") == "斤" for r in weighing_rows(client)))

    # A2 回滚到当前可用版本
    st, rb = client.post(f"/api/cutover/runs/{r1}/rollback", {})
    check("A2 回滚成功并恢复模块", rb.get("ok") is True
          and set(["weighing", "storage", "harvest", "cropyield"]).issubset(set(rb.get("restored_modules", []))),
          str(rb.get("restored_modules")))
    st, run1 = client.get(f"/api/cutover/runs/{r1}")
    check("A2 批次状态为rolled_back", run1["run"]["status"] == "rolled_back")
    st, sheet1 = client.get(f"/api/cutover/sheets/{s1_no}")
    check("A2 中断联标记作废", sheet1["sheet"]["status"] == "已作废（回滚）")
    wrows = weighing_rows(client)
    check("A2 回滚移除迁移产生的A标准记录，B保留",
          not any(r.get("原始编号") == A for r in wrows)
          and any(r.get("原始编号") == B for r in wrows), f"weighing ids={[r.get('原始编号') for r in wrows]}")
    tm = ticket_map(client)
    check("A2 回滚后A历史原值450斤仍在、迁移标记撤销",
          tm[A]["raw_value"] == "450" and tm[A]["raw_unit"] == "斤"
          and tm[A].get("sheet_no") is None and tm[A]["status"] == "旧端处理中")
    srows = storage_rows(client)
    sno = {r.get("登记编号"): r for r in srows}
    check("A2 回滚后现有已入库车D/E/B与脚手架记录均不消失",
          all(k in sno for k in ["STOR-HIST-D-1280", "STOR-HIST-E-960", "STOR-B-225KG",
                                  "STOR-0001", "STOR-0002", "STOR-0003"]))

    # A3 从原页面重新提交 A（按原编号幂等）
    st, resub = client.post("/api/legacy/tickets", {
        "ticket_no": A, "vehicle": "车A", "plot_id": PLOT,
        "raw_value": "450", "raw_unit": "斤", "raw_text": "450斤",
        "source_channel": "old-page", "actor": "旧页面重新提交",
    })
    check("A3 原页面按A原编号重提被幂等接收",
          resub.get("ok") is True and resub.get("duplicate") is True
          and resub["ticket"]["raw_value"] == "450" and resub["ticket"]["raw_unit"] == "斤",
          resub.get("message", ""))
    tm = ticket_map(client)
    check("A3 重提没有产生第二张A单", len([t for t in tm.values() if t["ticket_no"] == A]) == 1
          and tm[A]["raw_text"] == "450斤")

    # A4 重新全量迁移 + 重复迁移不重复换算
    st, mig2 = client.post("/api/cutover/migrate", {})
    r2 = mig2["run"]["run_id"]
    s2 = mig2["sheet"]["sheet_no"]
    check("A4 重新迁移完成并出具核对联", mig2.get("ok") and not mig2.get("interrupted")
          and mig2["run"]["status"] == "completed", mig2.get("message", ""))
    lines2 = {l["ticket_no"]: l for l in mig2["sheet"]["lines"] if l.get("ticket_no")}
    check("A4 核对联A行 450斤→225公斤（系数0.5）",
          lines2[A]["factor_to_kg"] == "0.5" and float(lines2[A]["net_kg"]) == 225
          and lines2[A]["conversion_reused"] is False)
    check("A4 核对联B行 225公斤原生（系数1）",
          lines2[B]["factor_to_kg"] == "1" and float(lines2[B]["net_kg"]) == 225)
    cline = next(l for l in mig2["sheet"]["lines"] if l.get("ticket_no") == C)
    check("A4 核对联C行单位待核、无换算值、带凭据",
          cline["conversion_status"] == "单位待核" and cline.get("net_kg") is None
          and cline.get("verify_token") == C_TOKEN)
    yline = next(l for l in mig2["sheet"]["lines"] if l["source_type"] == "存量亩产记录（旧单位亩产台账）"
                 or l.get("source_ref", "").startswith("cropyield:"))
    check("A4 存量亩产3600斤迁移为1800公斤",
          yline["raw_value"] == "3600" and yline["raw_unit"] == "斤"
          and float(yline["net_kg"]) == 1800, str(yline))
    check("A4 A/B同值串单风险已在联上明示",
          any("车B" in w and "225" in w for w in lines2[A].get("warnings", []))
          and any("车A" in w and "225" in w for w in lines2[B].get("warnings", [])))

    st, mig3 = client.post("/api/cutover/migrate", {})
    s3 = mig3["sheet"]["sheet_no"]
    lines3 = {l["ticket_no"]: l for l in mig3["sheet"]["lines"] if l.get("ticket_no")}
    check("A4 再次迁移复用A首次换算、不重复转换",
          lines3[A]["conversion_reused"] is True and lines3[A]["factor_to_kg"] == "0.5"
          and float(lines3[A]["net_kg"]) == 225
          and "450 斤 × 0.5 = 225 公斤" in lines3[A]["formula"])
    wrows = weighing_rows(client)
    a_weigh = [r for r in wrows if r.get("原始编号") == A]
    b_weigh = [r for r in wrows if r.get("原始编号") == B]
    check("A4 标准称重记录A/B各一条且各为225公斤",
          len(a_weigh) == 1 and len(b_weigh) == 1
          and float(a_weigh[0]["净重公斤"]) == 225 and a_weigh[0]["原始单位"] == "斤"
          and float(b_weigh[0]["净重公斤"]) == 225 and b_weigh[0]["原始单位"] == "公斤",
          f"A={len(a_weigh)} B={len(b_weigh)}")

    # A5 旧仓储岗用 A 的原编号实际申请入库
    st, app1 = client.post("/api/legacy/storage/apply", {"ticket_no": A, "actor": "旧仓储岗"})
    id_a_ledger = app1.get("storage", {}).get("id")
    check("A5 旧仓储按A原编号申请入库，台账225公斤待确认",
          app1.get("ok") and app1.get("created") is True and id_a_ledger is not None
          and app1["storage"].get("ticket_no") == A
          and app1["storage"].get("入库重量") == "225 公斤"
          and app1["storage"].get("status") == "待确认", app1.get("message", ""))
    st, app2 = client.post("/api/legacy/storage/apply", {"ticket_no": A, "actor": "旧仓储岗"})
    check("A5 重复申请收敛到同一台账行（不重复建单）",
          app2.get("ok") and app2.get("created") is False
          and app2["storage"]["id"] == id_a_ledger)

    # A6 去收获安排实际办理 A 车对账（凭联给净重）
    hrows = harvest_rows(client)
    id_harvest_a = next(r["id"] for r in hrows if r.get("登记编号") == "HARV-A-0450")
    st, rec = client.post("/api/cutover/harvest/reconcile",
                          {"ticket_no": A, "operator": "收获安排对账员"})
    check("A6 收获安排凭联为A办理对账并移交225公斤",
          rec.get("ok") and rec["storage"]["id"] == id_a_ledger
          and float(rec["harvest"].get("实际净重公斤")) == 225
          and rec["harvest"].get("核对联编号") == s3
          and rec["line"]["link_state"] == "已移交仓储", rec.get("message", ""))
    hrows = harvest_rows(client)
    ha = next(r for r in hrows if r["id"] == id_harvest_a)
    check("A6 收获安排回写实际净重与关联台账",
          ha.get("实收重量") == "225 公斤" and ha.get("关联仓储编号")
          == app1["storage"].get("登记编号") and ha.get("实收确认状态") == "仓储待签收")

    # A7 新版处理 B：B 仓储签收 + 全链路回写
    srows = storage_rows(client)
    id_b_ledger = next(r["id"] for r in srows if r.get("登记编号") == "STOR-B-225KG")
    st, conf_b = client.post(f"/api/cutover/storage/{id_b_ledger}/confirm",
                              {"ticket_no": B, "actor": "新版仓储确认岗"})
    check("A7 车B以自己的原编号签收225公斤成功",
          conf_b.get("ok") and conf_b["storage"]["status"] == "已确认"
          and conf_b["line"]["link_state"] == "已签收"
          and conf_b["ticket"]["status"] == "已签收入库", conf_b.get("message", ""))
    hrows = harvest_rows(client)
    hb = next(r for r in hrows if r.get("登记编号") == "HARV-B-225KG")
    wrows = weighing_rows(client)
    wb = next(r for r in wrows if r.get("原始编号") == B)
    check("A7 B签收结果回写收获安排与标准称重记录",
          hb.get("status") == "已确认" and hb.get("实收确认状态", "").startswith("仓储已签收")
          and wb.get("status") == "已确认")

    # A8 串单/错重守卫
    st, guard1 = client.post(f"/api/cutover/storage/{id_a_ledger}/confirm",
                             {"ticket_no": B, "actor": "恶意/误操作"})
    check("A8 禁止用车B的225结果签收车A（身份冲突拒绝）",
          guard1.get("ok") is False and "身份冲突" in guard1.get("message", "")
          and A in guard1.get("message", "") and B in guard1.get("message", ""),
          guard1.get("message", ""))
    srows = storage_rows(client)
    sa = next(r for r in srows if r["id"] == id_a_ledger)
    check("A8 被拒后A台账仍为待确认、未被写入", sa["status"] == "待确认")
    st, guard2 = client.post(f"/api/cutover/storage/{id_b_ledger}/confirm",
                             {"ticket_no": A})
    check("A8 反向拿A身份签B同样拒绝", guard2.get("ok") is False and "身份冲突" in guard2.get("message", ""))
    st, guard3 = client.post(f"/api/cutover/storage/{id_a_ledger}/confirm",
                             {"ticket_no": A, "actual_net_kg": 225.5})
    check("A8 与核对联不符的实收净重被拒",
          guard3.get("ok") is False and "不一致" in guard3.get("message", ""), guard3.get("message", ""))
    sa = next(r for r in storage_rows(client) if r["id"] == id_a_ledger)
    check("A8 守卫失败后A仍待确认", sa["status"] == "待确认")

    # A9 用 A 自己的身份正确签收 → 回写
    st, conf_a = client.post(f"/api/cutover/storage/{id_a_ledger}/confirm",
                              {"ticket_no": A, "actor": "仓储实收确认岗"})
    check("A9 车A凭自身原编号签收成功并回写",
          conf_a.get("ok") and conf_a["storage"]["status"] == "已确认"
          and conf_a["line"]["link_state"] == "已签收"
          and conf_a["ticket"]["status"] == "已签收入库", conf_a.get("message", ""))
    ha = next(r for r in harvest_rows(client) if r["id"] == id_harvest_a)
    wa = next(r for r in weighing_rows(client) if r.get("原始编号") == A)
    check("A9 A签收结果回写收获安排(已确认)与称重记录(已确认)",
          ha.get("status") == "已确认" and "已回写" in ha.get("实收确认状态", "")
          and wa.get("status") == "已确认")

    # A10 用旧号复查 A
    st, recheck = client.post(f"/api/cutover/tickets/{A}/legacy-recheck", {"actor": "旧仓储复查岗"})
    check("A10 旧号复查A全部通过且状态到对账完成",
          recheck.get("ok") and recheck["ticket"].get("legacy_recheck", {}).get("state") == "通过"
          and recheck["ticket"]["status"] == "对账完成"
          and all(c["pass"] for c in recheck.get("checks", [])),
          json.dumps(recheck.get("checks"), ensure_ascii=False)[:400])

    # A11 原页面通用动作按钮链路（收获「实收对账」、仓储「确认入库」幂等）
    st, act_h = client.post(f"/api/harvest/{id_harvest_a}/actions", {"action": "实收对账"})
    check("A11 原收获页面「实收对账」动作可用且幂等",
          act_h.get("ok") is True and act_h.get("entry", {}).get("登记编号") == "HARV-A-0450",
          act_h.get("message", ""))
    st, act_s = client.post(f"/api/storage/{id_a_ledger}/actions", {"action": "确认入库"})
    check("A11 原仓储页面「确认入库」走同一守卫并幂等回写",
          act_s.get("ok") is True and act_s.get("entry", {}).get("status") == "已确认",
          act_s.get("message", ""))

    # A12 第三单续核凭据仍有效；dry-run 不改状态；错 token 拒绝
    st, cred = client.get(f"/api/cutover/tickets/{C}/verify-credential")
    check("A12 第三单续核凭据可查且给出两种单位预览",
          cred.get("ok") and cred.get("verify_token") == C_TOKEN
          and "225" in cred["preview"]["若查实单位为斤"]
          and "450" in cred["preview"]["若查实单位为公斤"], str(cred.get("preview")))
    st, badv = client.post(f"/api/cutover/tickets/{C}/verify",
                           {"token": "WRONG", "unit": "斤", "commit": True})
    check("A12 错误续核token被拒", badv.get("ok") is False and "token" in badv.get("message", ""))
    st, dry = client.post(f"/api/cutover/tickets/{C}/verify",
                          {"token": C_TOKEN, "unit": "斤", "commit": False})
    check("A12 dry-run展示450斤=225但不落账",
          dry.get("ok") and dry.get("committed") is False
          and dry["preview"]["formula"] == "450 斤 × 0.5 = 225 公斤")
    tc_now = ticket_map(client)[C]
    check("A12 第三单最终仍为单位待核、无换算、无标准记录（可续核凭据保留）",
          tc_now["unit_state"] == "missing" and tc_now.get("conversion") is None
          and tc_now.get("verify_token") == C_TOKEN and tc_now["status"] == "单位待核"
          and not any(r.get("原始编号") == C for r in weighing_rows(client)))

    # A13 正式亩产口径
    st, yld = client.get(f"/api/cutover/yield/official?plot_id={PLOT}")
    cs = yld.get("current_season", {})
    confirmed_nos = {t["ticket_no"] for t in cs.get("confirmed_trips", [])}
    check("A13 正式亩产只含A/B两个已签收真实车次",
          confirmed_nos == {A, B} and cs.get("total_net_kg") == "450"
          and cs.get("yield_per_mu_kg") == "75.00",
          json.dumps(cs, ensure_ascii=False)[:400])
    check("A13 第三单在排除清单并带凭据",
          any(e["ticket_no"] == C and e.get("verify_token") == C_TOKEN
              for e in yld.get("excluded_pending", [])))
    hist = yld.get("historical_yield_records", [])
    check("A13 存量亩产3600斤迁移结果可照查",
          any(h["登记编号"] == "CROP-LEGACY-3600JIN" and h.get("实收产量公斤") == "1800"
              and h.get("核对联编号") for h in hist))

    # A14 最终全局可查性
    tm = ticket_map(client)
    check("A14 最终能查到A/B两个真实车次各自225公斤且身份独立",
          tm[A]["conversion"]["net_kg"] == 225.0 and tm[A]["raw_value"] == "450"
          and tm[A]["raw_unit"] == "斤"
          and tm[B]["conversion"]["net_kg"] == 225.0 and tm[B]["raw_unit"] == "公斤"
          and tm[A]["ticket_no"] != tm[B]["ticket_no"]
          and tm[A]["trip_key"] != tm[B]["trip_key"])
    srows = storage_rows(client)
    final_ledgers = {r.get("登记编号"): r for r in srows}
    check("A14 台账中A/B各自一条225公斤已确认，且历史车全部在",
          final_ledgers.get(app1["storage"]["登记编号"], {}).get("status") == "已确认"
          and float(final_ledgers[app1["storage"]["登记编号"]]["net_kg"]) == 225
          and final_ledgers["STOR-B-225KG"]["status"] == "已确认"
          and all(k in final_ledgers for k in
                  ["STOR-HIST-D-1280", "STOR-HIST-E-960", "STOR-0001", "STOR-0002", "STOR-0003"]),
          f"storage total={len(srows)}")
    st, latest = client.get("/api/cutover/sheets/latest")
    canon = latest["sheet"]["summary"]["canonical_kg_by_ticket"]
    check("A14 最新核对联汇总中A/B均为225且互不覆盖",
          canon.get(A) == 225 and canon.get(B) == 225 and C not in canon)

    # A15 审计照查 + 落盘核对联
    st, aud = client.get(f"/api/cutover/audit?ticket_no={C}")
    actions_c = [a["action"] for a in aud["items"]]
    check("A15 第三单留痕含归档与迁移挂起",
          any("归档" in a for a in actions_c) and any("挂起" in a for a in actions_c), str(actions_c))
    st, text = client.call("GET", f"/api/cutover/sheets/{s3}/print?format=text", raw=True)
    st_md, md = client.call("GET", f"/api/cutover/sheets/{s3}/print?format=markdown", raw=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "实收单位转换核对联.txt").write_text(text, encoding="utf-8")
    (OUT_DIR / "实收单位转换核对联.md").write_text(md, encoding="utf-8")
    for needle in ["实收单位转换核对联", A, B, C_TOKEN, "450 斤 × 0.5 = 225 公斤",
                   "225 公斤", "禁止"]:
        check(f"A15 核对联文本含「{needle}」", needle in text)

    # A16 兼容别名与直接换算验算
    st, conv = client.get("/api/cutover/convert?value=450&unit=%E6%96%A4")
    check("A16 /convert 直接验算450斤=225公斤",
          conv.get("ok") and conv["conversion"]["net_kg_text"] == "225", str(conv)[:200])
    st, rec_alias = client.get("/api/cutover/reconciliation")
    check("A16 /reconciliation 别名可取最新联",
          rec_alias.get("ok") and rec_alias["sheet"]["sheet_no"] == s3)
    st, rec_by_no = client.get(f"/api/cutover/reconciliation/{s3}")
    check("A16 /reconciliation/{no} 别名可取联", rec_by_no.get("ok") and rec_by_no["sheet"]["sheet_no"] == s3)
    st, leg_w = client.post("/api/legacy/weighing", {
        "ticket_no": A, "vehicle": "车A", "raw_value": "450", "raw_unit": "斤", "raw_text": "450斤"})
    check("A16 /legacy/weighing 别名幂等接收A", leg_w.get("ok") and leg_w.get("duplicate") is True)
    st, act_alias = client.post(f"/api/harvest/{id_harvest_a}/actions", {"action": "对账"})
    check("A16 收获动作别名「对账」同样走链路且幂等",
          act_alias.get("ok") is True and act_alias.get("entry", {}).get("登记编号") == "HARV-A-0450",
          act_alias.get("message", ""))
    st, ticket_confirm = client.post(f"/api/cutover/tickets/{B}/confirm", {})
    check("A16 车次级签收别名对已签收B幂等成功",
          ticket_confirm.get("ok") and ticket_confirm.get("already_confirmed") is True)
    return s3


# ---------------------------------------------------------------------------
# 相位 B：resume 恢复 + 已完成批次回滚
# ---------------------------------------------------------------------------
def phase_b(client: Client) -> None:
    st, mig = client.post("/api/cutover/migrate", {"fault_after": 2})
    rb_run = mig["run"]["run_id"]
    check("B0 相位B中断在第2项后",
          mig["run"]["status"] == "interrupted" and mig["run"]["done"] == 2
          and len(mig["sheet"]["lines"]) == 2)
    st, res = client.post(f"/api/cutover/runs/{rb_run}/resume", {})
    check("B1 resume补齐全部4项并完成",
          res.get("ok") and res["run"]["status"] == "completed" and res["run"]["done"] == 4
          and len(res["sheet"]["lines"]) == 4, res.get("message", ""))
    lines = {l.get("ticket_no"): l for l in res["sheet"]["lines"] if l.get("ticket_no")}
    check("B1 恢复后A/B换算仍精确为225、C仍待核",
          float(lines[A]["net_kg"]) == 225 and float(lines[B]["net_kg"]) == 225
          and lines[C]["conversion_status"] == "单位待核")
    st, res2 = client.post(f"/api/cutover/runs/{rb_run}/resume", {})
    check("B2 对已完成批次再次resume幂等", res2.get("ok") and res2.get("idempotent") is True)
    wrows = weighing_rows(client)
    check("B2 恢复后标准称重A/B各一条",
          len([r for r in wrows if r.get("原始编号") == A]) == 1
          and len([r for r in wrows if r.get("原始编号") == B]) == 1)
    st, rb = client.post(f"/api/cutover/runs/{rb_run}/rollback", {})
    check("B3 已完成批次也可回滚", rb.get("ok") and rb["run"]["status"] == "rolled_back")
    wrows = weighing_rows(client)
    check("B3 回滚后仅余种子B称重记录",
          [r.get("原始编号") for r in wrows] == [B], str([r.get("原始编号") for r in wrows]))
    srows = storage_rows(client)
    check("B3 回滚不删台账（D/E/B与脚手架仍在）",
          all(any(r.get("登记编号") == k for r in srows)
              for k in ["STOR-HIST-D-1280", "STOR-HIST-E-960", "STOR-B-225KG", "STOR-0001"]))


# ---------------------------------------------------------------------------
# 相位 C：只走原页面通用资源接口（/api/storage、/api/harvest 动作）
# ---------------------------------------------------------------------------
def phase_c_generic(client: Client) -> None:
    st, mig = client.post("/api/cutover/migrate", {})
    sheet_no = mig["sheet"]["sheet_no"]
    check("C0 迁移完成（供通用旧页面链路复用核对联）", mig.get("ok") and mig["run"]["status"] == "completed")

    # 旧页面直接登记一条 A 的仓储记录：登记编号就用 A 的原编号，重量保留旧写法 450斤。
    st, created = client.post("/api/storage", {
        "values": {
            "入库日期": "2026-12-11",
            "仓号柜号": "旧仓储 3 号柜",
            "入库重量": "450斤",
            "品质等级": "待检",
            "登记编号": A,
            "负责人": "旧仓储岗",
            "生效版本": "v1-旧页面",
            "备注说明": "旧页面为车A原编号实际申请入库",
        }
    })
    check("C1 通用 /api/storage 登记A旧秤重量成功",
          created.get("ok") is True and created.get("entry", {}).get("id") is not None,
          str(created)[:200])
    ledger_id = created["entry"]["id"]

    # 原仓储页面点「确认入库」（通用动作），必须被识别为 A 车次并走统一回写。
    st, action = client.post(f"/api/storage/{ledger_id}/actions", {"action": "确认入库"})
    check("C2 原仓储页面确认A：通用动作接入身份链路并成功",
          action.get("ok") is True and action.get("entry", {}).get("status") == "已确认",
          action.get("message", ""))
    tm = ticket_map(client)
    check("C2 A车次档案回写为已签收入库并关联该台账",
          tm[A]["status"] == "已签收入库" and tm[A].get("storage_id") == ledger_id
          and tm[A]["conversion"]["net_kg"] == 225.0
          and tm[A]["raw_value"] == "450" and tm[A]["raw_unit"] == "斤")
    st, sheet = client.get(f"/api/cutover/sheets/{sheet_no}")
    line_a = next(l for l in sheet["sheet"]["lines"] if l.get("ticket_no") == A)
    check("C2 核对联A行被签收回写", line_a["link_state"] == "已签收"
          and line_a.get("storage_id") == ledger_id)

    # 串单守卫在通用台账 id 上同样生效。
    st, guard = client.post(f"/api/cutover/storage/{ledger_id}/confirm", {"ticket_no": B})
    check("C3 通用台账上用B身份签A仍被拒绝",
          guard.get("ok") is False and "身份冲突" in guard.get("message", ""))

    # 原收获安排页面点「实收对账」：按车辆/登记编号收敛到 A，幂等办理。
    hrows = harvest_rows(client)
    h_a = next(r for r in hrows if r.get("登记编号") == "HARV-A-0450")
    st, haction = client.post(f"/api/harvest/{h_a['id']}/actions", {"action": "实收对账"})
    check("C4 原收获页面「实收对账」收敛到A并回写净重",
          haction.get("ok") is True
          and float(haction.get("entry", {}).get("实际净重公斤") or 0) == 225,
          haction.get("message", ""))
    hrows = harvest_rows(client)
    h_a2 = next(r for r in hrows if r["id"] == h_a["id"])
    check("C4 收获A已确认且关联到同一旧页面台账",
          h_a2.get("status") == "已确认" and h_a2.get("关联仓储记录id") == ledger_id)

    # 最终两车次 225 仍可分别查到，且通用登记的 A 台账原始写法 450斤 保留。
    srows = storage_rows(client)
    generic_a = next(r for r in srows if r["id"] == ledger_id)
    check("C5 旧页面台账保留历史原值写法450斤，标准口径225公斤在车次/核对联可查",
          generic_a["入库重量"] == "450斤" and tm[A]["conversion"]["net_kg_text"] == "225"
          and tm[B]["conversion"]["net_kg_text"] == "225")


def main() -> int:
    if not VENV_PY.exists():
        print(f"找不到后端虚拟环境 Python：{VENV_PY}", file=sys.stderr)
        return 2
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    proc_a = port_a = db_a = None
    proc_b = port_b = db_b = None
    proc_c = port_c = db_c = None
    try:
        proc_a, port_a, db_a = start_server("rollback")
        phase_a(Client(f"http://127.0.0.1:{port_a}"))
        proc_b, port_b, db_b = start_server("resume")
        phase_b(Client(f"http://127.0.0.1:{port_b}"))
        proc_c, port_c, db_c = start_server("generic-old-page")
        phase_c_generic(Client(f"http://127.0.0.1:{port_c}"))
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("脚本执行未抛异常", False, repr(exc))
    finally:
        if proc_a is not None:
            stop_server(proc_a)
        if proc_b is not None:
            stop_server(proc_b)
        if proc_c is not None:
            stop_server(proc_c)

    passed = sum(1 for _, ok, _ in checks if ok)
    failed = [(n, d) for n, ok, d in checks if not ok]
    print("\n" + "=" * 72)
    print(f"核对断言：{passed}/{len(checks)} 通过")
    if failed:
        print("失败项：")
        for name, detail in failed:
            print(f"  - {name} {detail}")
        return 1
    print("全部场景断言通过：迁移/核对联/串单守卫/回滚恢复/重提A/对账回写/第三单续核均符合要求。")
    print(f"核对联落盘：{OUT_DIR / '实收单位转换核对联.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
