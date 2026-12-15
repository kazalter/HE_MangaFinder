import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { api } from '../lib/api'
import type { DashboardData, SourceHealth } from '../types'
import Statistics from './Statistics'

vi.mock('../lib/api', () => ({ api: { dashboard: vi.fn() } }))

const dashboard = vi.mocked(api.dashboard)
const source: SourceHealth = {
  provider: 'wnacg', scans: 4, succeeded: 3, failed: 1, success_rate: 0.75,
  new_items: 2, average_duration_ms: 1300, current_failed_authors: 0, current_checked_authors: 2,
  failure_categories: { timeout: 1 }, retry_paused_until: null, last_success_at: null, last_error: null,
}
const data: DashboardData = {
  period_days: 30,
  summary: {
    authors: 3, works: 12, editions: 18, new_works: 2, new_editions: 1,
    unread_discoveries: 2, pending_merges: 1, pending_signals: 3,
    failed_provider_scans: 1, incomplete_works: 4,
  },
  trend: [
    { date: '2026-11-30', works: 2, editions: 0 },
    { date: '2026-12-01', works: 0, editions: 1 },
  ],
  source_health: [
    source,
    { ...source, provider: 'nhentai', scans: 1, succeeded: 1, failed: 0, success_rate: 1, failure_categories: {} },
  ],
  upcoming: [],
}

afterEach(() => {
  cleanup()
  dashboard.mockReset()
})

it('counts all completed scans, exposes individual days, and reports pending work', async () => {
  const onTodoCount = vi.fn()
  dashboard.mockResolvedValue(data)
  render(<Statistics onOpenWorks={vi.fn()} refreshKey={0} onTodoCount={onTodoCount} />)
  expect(await screen.findByText('80%')).toBeInTheDocument()
  expect(dashboard).toHaveBeenCalledWith(30)
  expect(onTodoCount).toHaveBeenCalledWith(6)
  expect(screen.getByText(/超时 1/)).toBeInTheDocument()
  const slider = screen.getByRole('slider', { name: '查看每日发现' })
  expect(slider.getAttribute('aria-valuetext')).toContain('2026-12-01')
  fireEvent.change(slider, { target: { value: '0' } })
  expect(slider.getAttribute('aria-valuetext')).toContain('新作品 2')
})

it('keeps the latest range if an older response arrives late', async () => {
  let finish!: (value: DashboardData) => void
  dashboard.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ ...data, period_days: 7, trend: [], source_health: [] })
  render(<Statistics onOpenWorks={vi.fn()} refreshKey={0} onTodoCount={vi.fn()} />)
  fireEvent.click(screen.getByRole('button', { name: '近 7 天' }))
  expect(await screen.findByText('暂无已完成的扫描')).toBeInTheDocument()
  expect(dashboard).toHaveBeenLastCalledWith(7)
  await act(async () => { finish(data) })
  expect(screen.getByText('这段时间暂无新发现')).toBeInTheDocument()
  expect(screen.queryByRole('slider')).not.toBeInTheDocument()
  expect(screen.queryByText('80%')).not.toBeInTheDocument()
})

it('retries a failed request and reloads the selected range after a library change', async () => {
  const onTodoCount = vi.fn()
  dashboard.mockRejectedValueOnce(new Error('offline')).mockResolvedValue(data)
  const { rerender } = render(<Statistics onOpenWorks={vi.fn()} refreshKey={0} onTodoCount={onTodoCount} />)
  fireEvent.click(await screen.findByRole('button', { name: '重试' }))
  expect(await screen.findByText('80%')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: '近 90 天' }))
  expect(await screen.findByText('80%')).toBeInTheDocument()
  rerender(<Statistics onOpenWorks={vi.fn()} refreshKey={1} onTodoCount={onTodoCount} />)
  expect(await screen.findByText('80%')).toBeInTheDocument()
  expect(dashboard.mock.calls).toEqual([[30], [30], [90], [90]])
})
