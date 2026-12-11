/** 单位迁移核对联控制台的接口封装。所有动作回执统一为 { ok, message, ... }。 */
import { request } from './client'

export type Reply = Record<string, any>

async function send(method: string, path: string, body?: unknown): Promise<Reply> {
  const response = await request(path, {
    method,
    body: body === undefined ? undefined : JSON.stringify(body ?? {}),
  })
  const text = await response.text()
  const data: Reply = text ? (JSON.parse(text) as Reply) : {}
  if (!response.ok && typeof data.detail === 'string') {
    return { ok: false, message: data.detail }
  }
  if (!response.ok && data.message) {
    return data
  }
  return data
}

async function sendText(path: string, format: 'text' | 'markdown' = 'text'): Promise<string> {
  const response = await request(`${path}?format=${format}`)
  return await response.text()
}

export const cutoverApi = {
  status: () => send('GET', '/api/cutover/status'),
  tickets: (params: Record<string, string> = {}) => {
    const query = new URLSearchParams(params).toString()
    return send('GET', `/api/cutover/tickets${query ? `?${query}` : ''}`)
  },
  ticket: (ticketNo: string) => send('GET', `/api/cutover/tickets/${encodeURIComponent(ticketNo)}`),
  credential: (ticketNo: string) =>
    send('GET', `/api/cutover/tickets/${encodeURIComponent(ticketNo)}/verify-credential`),
  verify: (ticketNo: string, payload: { token: string; unit: string; commit: boolean }) =>
    send('POST', `/api/cutover/tickets/${encodeURIComponent(ticketNo)}/verify`, payload),
  recheck: (ticketNo: string) =>
    send('POST', `/api/cutover/tickets/${encodeURIComponent(ticketNo)}/legacy-recheck`, {}),
  migrate: (faultAfter?: number | null) =>
    send('POST', '/api/cutover/migrate', { fault_after: faultAfter ?? null }),
  runs: () => send('GET', '/api/cutover/runs'),
  resume: (runId: string) => send('POST', `/api/cutover/runs/${encodeURIComponent(runId)}/resume`, {}),
  rollback: (runId: string) =>
    send('POST', `/api/cutover/runs/${encodeURIComponent(runId)}/rollback`, {}),
  sheets: () => send('GET', '/api/cutover/sheets'),
  sheet: (sheetNo: string) => send('GET', `/api/cutover/sheets/${encodeURIComponent(sheetNo)}`),
  sheetPrint: (sheetNo: string, format: 'text' | 'markdown' = 'text') =>
    sendText(`/api/cutover/sheets/${encodeURIComponent(sheetNo)}/print`, format),
  reconcileHarvest: (ticketNo: string) =>
    send('POST', '/api/cutover/harvest/reconcile', { ticket_no: ticketNo }),
  confirmStorage: (storageId: number, ticketNo: string) =>
    send('POST', `/api/cutover/storage/${storageId}/confirm`, { ticket_no: ticketNo }),
  confirmByTicket: (ticketNo: string) =>
    send('POST', '/api/cutover/storage/confirm', { ticket_no: ticketNo }),
  legacyApply: (ticketNo: string) =>
    send('POST', '/api/legacy/storage/apply', { ticket_no: ticketNo }),
  legacySubmit: (values: Record<string, string>) =>
    send('POST', '/api/legacy/tickets', values),
  officialYield: (plotId = 'FIEL-AREA-01') =>
    send('GET', `/api/cutover/yield/official?plot_id=${encodeURIComponent(plotId)}`),
  audit: (ticketNo?: string) =>
    send('GET', `/api/cutover/audit${ticketNo ? `?ticket_no=${encodeURIComponent(ticketNo)}` : ''}`),
}
