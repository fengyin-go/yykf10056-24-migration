<template>
  <section class="page cutover-page" data-testid="cutover-view">
    <header class="page-head">
      <div>
        <h2>单位迁移与实收核对联</h2>
        <p class="page-desc">
          新版数据库把存量称重/亩产记录迁移为带明确单位的记录（标准单位：公斤，1 斤 = 0.5 公斤）。
          车次身份只认原编号与车辆，450 斤的车 A 与原生 225 公斤的车 B 换算同值也不得串单；
          无单位旧秤单查实前挂起，不进正式亩产。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="refresh" type="button" :disabled="loading" @click="refreshAll">刷新核对状态</button>
        <button class="btn" data-testid="migrate-fault" type="button" :disabled="busy" @click="migrate(true)">
          注入中断迁移（第1项后）
        </button>
        <button class="btn primary" data-testid="migrate-full" type="button" :disabled="busy" @click="migrate(false)">
          执行全量迁移并出具核对联
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card"><span class="stat-label">车次秤单</span><strong class="stat-value">{{ status.ticket_counts?.total ?? tickets.length }}</strong></article>
      <article class="stat-card"><span class="stat-label">单位明确</span><strong class="stat-value">{{ status.ticket_counts?.explicit ?? 0 }}</strong></article>
      <article class="stat-card"><span class="stat-label">单位待核</span><strong class="stat-value">{{ status.ticket_counts?.unit_missing ?? 0 }}</strong></article>
      <article class="stat-card"><span class="stat-label">迁移批次</span><strong class="stat-value">{{ runs.length }}</strong></article>
      <article class="stat-card"><span class="stat-label">有效核对联</span><strong class="stat-value">{{ status.latest_sheet_no || selectedSheetNo || '—' }}</strong></article>
    </div>

    <p v-if="notice" class="notice" :class="notice.ok ? 'notice-ok' : 'notice-err'" data-testid="cutover-message">
      {{ notice.message }}
    </p>

    <div class="cutover-grid">
      <div class="panel">
        <div class="panel-head">
          <h3>车次与旧端协同</h3>
          <span class="panel-hint">按原编号办理：旧仓储申请 → 收获对账 → 仓储签收 → 旧号复查</span>
        </div>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>车辆</th><th>原编号</th><th>地块</th><th>历史原值</th><th>标准净重</th>
                <th>状态</th><th>凭据/链路</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="t in tickets" :key="t.ticket_no" :data-testid="`ticket-row-${t.ticket_no}`" :data-status="t.status">
                <td>{{ t.vehicle }}</td>
                <td class="mono">{{ t.ticket_no }}</td>
                <td>{{ t.plot_id }}</td>
                <td>
                  <span v-if="t.raw_unit">{{ t.raw_value }}{{ t.raw_unit }}</span>
                  <span class="warn-text">无单位：{{ t.raw_value }}</span>
                </td>
                <td>{{ t.conversion ? `${t.conversion.net_kg_text} 公斤` : '—' }}</td>
                <td><span class="status-pill" :class="statusClass(t.status)">{{ t.status }}</span></td>
                <td class="small">
                  <div v-if="t.verify_token">续核凭据 <code>{{ t.verify_token }}</code></div>
                  <div v-if="t.storage_no">台账 <code>{{ t.storage_no }}</code></div>
                  <div v-if="t.legacy_recheck">旧号复查：{{ t.legacy_recheck.state }}</div>
                </td>
                <td class="row-actions ticket-actions">
                  <button class="link" type="button" :data-testid="`ticket-action-${t.ticket_no}-apply`" @click="applyLegacy(t)">旧号申请入库</button>
                  <button class="link" type="button" :data-testid="`ticket-action-${t.ticket_no}-reconcile`" @click="reconcile(t)">收获对账</button>
                  <button class="link" type="button" :data-testid="`ticket-action-${t.ticket_no}-confirm`" @click="confirmOwn(t)">仓储签收</button>
                  <button class="link" type="button" :data-testid="`ticket-action-${t.ticket_no}-recheck`" @click="recheck(t)">旧号复查</button>
                  <button v-if="t.unit_state === 'missing'" class="link" type="button"
                          :data-testid="`ticket-action-${t.ticket_no}-credential`" @click="loadCredential(t)">续核凭据</button>
                  <button v-if="t.ticket_no === A_NO && t.storage_id" class="link danger" type="button"
                          :data-testid="`ticket-action-${t.ticket_no}-guard-demo`" @click="guardDemoA(t)">串单演练(用B身份签A)</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="credential" class="credential-box" data-testid="credential-box">
          <h4>第三单续核凭据 <code>{{ credential.verify_token }}</code></h4>
          <p class="small">{{ credential.message }}</p>
          <div class="credential-preview">
            <span v-for="(v, k) in credential.preview" :key="k">{{ k }}：{{ v }}</span>
          </div>
          <div class="row-actions">
            <label class="inline-field">查实单位
              <select v-model="verifyUnit" data-testid="verify-unit">
                <option value="斤">斤（1斤=0.5公斤）</option>
                <option value="公斤">公斤（1公斤=1公斤）</option>
              </select>
            </label>
            <button class="btn" type="button" data-testid="verify-dryrun" @click="verifyC(false)">先预览不落账</button>
            <button class="btn primary" type="button" data-testid="verify-commit" @click="verifyC(true)">凭凭据查实落账</button>
          </div>
          <p v-if="verifyResult" class="small" data-testid="verify-result">{{ verifyResult }}</p>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h3>实收单位转换核对联</h3>
          <select v-model="selectedSheetNo" class="sheet-select" data-testid="sheet-select" @change="loadSheetPrint">
            <option value="">选择核对联…</option>
            <option v-for="s in sheets" :key="s.sheet_no" :value="s.sheet_no">{{ s.sheet_no }}（{{ s.status }}）</option>
          </select>
        </div>
        <pre class="sheet-print" data-testid="sheet-print">{{ sheetText || '执行迁移后这里显示核对联全文，含每行原值、系数、标准净重与串单警示。' }}</pre>
        <div class="yield-box" data-testid="yield-box">
          <h4>正式亩产口径（地块 {{ yieldData.plot_id || PLOT }}）</h4>
          <template v-if="yieldData.current_season">
            <p>面积 {{ yieldData.area_mu }} 亩；已签收真实车次：
              <b data-testid="yield-trips">{{ confirmedTripText }}</b>
            </p>
            <p>实收合计 <b data-testid="yield-total">{{ yieldData.current_season.total_net_kg }} 公斤</b>；
              折合亩产 <b data-testid="yield-per-mu">{{ yieldData.current_season.yield_per_mu_kg }} 公斤/亩</b></p>
            <p class="warn-text" v-if="excludedText">
              未查实排除：{{ excludedText }}
            </p>
          </template>
        </div>
      </div>
    </div>

    <div class="panel runs-panel">
      <div class="panel-head"><h3>迁移批次与中断恢复 / 回滚</h3></div>
      <div class="table-scroll">
        <table class="data-table">
          <thead><tr><th>批次</th><th>核对联</th><th>状态</th><th>进度</th><th>说明</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="r in runs" :key="r.run_id" :data-testid="`run-row-${r.run_id}`">
              <td class="mono">{{ r.run_id }}</td>
              <td class="mono">{{ r.sheet_no }}</td>
              <td><span class="status-pill" :class="runStatusClass(r.status)">{{ r.status }}</span></td>
              <td>{{ r.done }}/{{ r.total }}</td>
              <td class="small">{{ r.message }}</td>
              <td class="row-actions">
                <button v-if="r.status === 'interrupted'" class="link" type="button"
                        :data-testid="`run-action-${r.run_id}-resume`" @click="resumeRun(r.run_id)">恢复续跑</button>
                <button v-if="r.status !== 'rolled_back'" class="link danger" type="button"
                        :data-testid="`run-action-${r.run_id}-rollback`" @click="rollbackRun(r.run_id)">回滚到迁移前版本</button>
              </td>
            </tr>
            <tr v-if="!runs.length"><td colspan="6" class="empty-state">还没有迁移批次，点击右上角「执行全量迁移」。</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { cutoverApi, type Reply } from '@/api/cutover'

const PLOT = 'FIEL-AREA-01'
const A_NO = 'OLD-SCALE-A-0450'

const loading = ref(false)
const busy = ref(false)
const status = ref<Reply>({})
const tickets = ref<Reply[]>([])
const runs = ref<Reply[]>([])
const sheets = ref<Reply[]>([])
const yieldData = ref<Reply>({})
const selectedSheetNo = ref('')
const sheetText = ref('')
const notice = ref<{ ok: boolean; message: string } | null>(null)
const credential = ref<Reply | null>(null)
const verifyUnit = ref('斤')
const verifyResult = ref('')

function showNotice(res: Reply, fallback: string) {
  const ok = res.ok !== false
  notice.value = { ok, message: res.message || fallback }
}

function statusClass(s: string): string {
  if (s === '对账完成' || s === '已签收入库' || s === '已确认') return 'pill-green'
  if (s === '单位待核' || s === '迁移中断（检查点已保留）') return 'pill-amber'
  if (s === '仓储待确认' || s === '已出核对联' || s === '新版已提交' || s === '旧端处理中') return 'pill-blue'
  return 'pill-gray'
}
function runStatusClass(s: string): string {
  if (s === 'completed') return 'pill-green'
  if (s === 'interrupted' || s === 'running') return 'pill-amber'
  if (s === 'rolled_back') return 'pill-gray'
  return 'pill-blue'
}

async function refreshAll() {
  loading.value = true
  try {
    const [st, tk, rn, sh, yd] = await Promise.all([
      cutoverApi.status(),
      cutoverApi.tickets(),
      cutoverApi.runs(),
      cutoverApi.sheets(),
      cutoverApi.officialYield(PLOT),
    ])
    status.value = st
    tickets.value = tk.items || []
    runs.value = rn.items || []
    sheets.value = (sh.items || []).filter((s: Reply) => s.status !== '已作废（回滚）')
    yieldData.value = yd
    if (!selectedSheetNo.value) {
      const latest = sheets.value[0]
      if (latest) selectedSheetNo.value = latest.sheet_no
    }
    await loadSheetPrint()
  } catch (error) {
    notice.value = { ok: false, message: error instanceof Error ? error.message : '刷新失败' }
  } finally {
    loading.value = false
  }
}

async function loadSheetPrint() {
  if (!selectedSheetNo.value) {
    sheetText.value = ''
    return
  }
  sheetText.value = await cutoverApi.sheetPrint(selectedSheetNo.value, 'text')
}

async function migrate(fault: boolean) {
  busy.value = true
  notice.value = null
  try {
    const res = await cutoverApi.migrate(fault ? 1 : null)
    showNotice(res, '迁移已执行')
    if (res.sheet?.sheet_no) {
      selectedSheetNo.value = res.sheet.sheet_no
    }
    await refreshAll()
    if (res.interrupted && res.run?.run_id) {
      // 中断批次进入表格，供恢复/回滚。
      await refreshAll()
    }
  } finally {
    busy.value = false
  }
}

async function resumeRun(runId: string) {
  busy.value = true
  try {
    const res = await cutoverApi.resume(runId)
    showNotice(res, '恢复完成')
    if (res.sheet?.sheet_no) selectedSheetNo.value = res.sheet.sheet_no
    await refreshAll()
  } finally {
    busy.value = false
  }
}

async function rollbackRun(runId: string) {
  busy.value = true
  try {
    const res = await cutoverApi.rollback(runId)
    showNotice(res, '回滚完成')
    await refreshAll()
  } finally {
    busy.value = false
  }
}

async function applyLegacy(t: Reply) {
  const res = await cutoverApi.legacyApply(t.ticket_no)
  showNotice(res, '旧号申请入库已办理')
  await refreshAll()
}

async function reconcile(t: Reply) {
  const res = await cutoverApi.reconcileHarvest(t.ticket_no)
  showNotice(res, '收获对账已办理')
  await refreshAll()
}

async function confirmOwn(t: Reply) {
  const res = await cutoverApi.confirmByTicket(t.ticket_no)
  showNotice(res, '仓储签收完成')
  await refreshAll()
}

async function recheck(t: Reply) {
  const res = await cutoverApi.recheck(t.ticket_no)
  showNotice(res, '旧号复查完成')
  await refreshAll()
}

async function guardDemoA(t: Reply) {
  // 故意拿车B的身份去签A关联的台账，后端身份守卫必须拒绝。
  const res = await cutoverApi.confirmStorage(Number(t.storage_id), B_NO)
  showNotice(res, '串单演练返回')
}

const B_NO = 'NEW-W-B-225KG'

async function loadCredential(t: Reply) {
  credential.value = await cutoverApi.credential(t.ticket_no)
  verifyResult.value = ''
}

async function verifyC(commit: boolean) {
  if (!credential.value?.verify_token) return
  const res = await cutoverApi.verify(C_NO, {
    token: credential.value.verify_token,
    unit: verifyUnit.value,
    commit,
  })
  verifyResult.value = res.message || ''
  notice.value = { ok: res.ok !== false, message: res.message || '' }
  if (commit && res.ok !== false) {
    credential.value = null
    await refreshAll()
  }
}

const C_NO = 'OLD-SLIP-C-450-NU'

const confirmedTripText = computed(() => {
  const trips = (yieldData.value.current_season?.confirmed_trips ?? []) as Reply[]
  const text = trips.map((t) => `${t.vehicle}(${t.net_kg}公斤)`).join('、')
  return text || '暂无'
})

const excludedText = computed(() => {
  const items = (yieldData.value.excluded_pending ?? []) as Reply[]
  return items.map((t) => `${t.ticket_no}（${t.raw_text}，凭据${t.verify_token}）`).join('；')
})

onMounted(refreshAll)
</script>

<style scoped>
.cutover-grid { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(320px, 1fr); gap: 16px; margin: 16px 0; }
.panel { background: #fff; border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-bottom: 16px; min-width: 0; }
.panel-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.panel-head h3 { margin: 0; font-size: 16px; }
.panel-hint { color: var(--muted); font-size: 12px; }
.notice { border-radius: 8px; padding: 10px 14px; font-size: 13px; margin: 8px 0; border: 1px solid; }
.notice-ok { background: #ecfdf3; border-color: #86efac; color: #166534; }
.notice-err { background: #fef3f2; border-color: #fda29b; color: #b42318; }
.mono { font-family: 'IBM Plex Mono', ui-monospace, monospace; font-size: 12px; }
.small { font-size: 12px; color: var(--muted); }
.warn-text { color: #b45309; font-weight: 600; }
.danger { color: #b42318 !important; }
.status-pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; white-space: nowrap; }
.pill-green { background: #dcfce7; color: #166534; }
.pill-amber { background: #fef3c7; color: #92400e; }
.pill-blue { background: #dbeafe; color: #1e40af; }
.pill-gray { background: #e5e7eb; color: #374151; }
.ticket-actions { flex-direction: column; align-items: flex-start; gap: 2px; }
.sheet-select { min-height: 36px; border: 1px solid #9eafa4; border-radius: 6px; padding: 6px 8px; font-size: 12px; max-width: 100%; }
.sheet-print { background: #1e293b; color: #e2e8f0; border-radius: 8px; padding: 14px; font-size: 12px; line-height: 1.55; overflow: auto; max-height: 560px; white-space: pre; margin: 0; }
.yield-box { margin-top: 12px; border-top: 1px dashed var(--border); padding-top: 10px; font-size: 13px; }
.yield-box h4, .credential-box h4 { margin: 0 0 6px; font-size: 14px; }
.credential-box { margin-top: 12px; border: 1px dashed #b45309; background: #fffbeb; border-radius: 8px; padding: 12px; }
.credential-preview { display: flex; gap: 16px; flex-wrap: wrap; font-size: 12px; margin: 8px 0; }
.inline-field { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
.inline-field select { padding: 6px 8px; border: 1px solid #9eafa4; border-radius: 6px; font-size: 13px; }
.runs-panel { margin-top: 0; }
@media (max-width: 1100px) { .cutover-grid { grid-template-columns: 1fr; } }
</style>
