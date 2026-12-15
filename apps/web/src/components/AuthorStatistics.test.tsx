import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { api } from '../lib/api'
import type { IntakeReport } from '../types'
import { AuthorStatistics } from './AuthorStatistics'

vi.mock('../lib/api', () => ({ api: { intake: vi.fn() } }))

const intake = vi.mocked(api.intake)
const days = [
  { date: '2026-11-24', works: 3, editions: 5 },
  { date: '2026-11-30', works: 0, editions: 1 },
  { date: '2026-12-01', works: 1, editions: 2 },
  { date: '2026-12-07', works: 0, editions: 2 },
]
const report: IntakeReport = {
  today: '2026-12-07', library: days,
  authors: [
    { author_id: 1, name: '春', subscribed_on: '2026-10-01', days: days.slice(0, 2) },
    { author_id: 2, name: '夏', subscribed_on: '2026-11-15', days: [] },
    { author_id: 3, name: '秋', subscribed_on: '2026-12-01', days: days.slice(2) },
  ],
}

const props = { period: 0, refreshKey: 0, refresh: 0, onOpenWorks: vi.fn() }

afterEach(() => {
  cleanup()
  intake.mockReset()
  props.onOpenWorks.mockClear()
})

it('opens individual intake dates without counting a later edition as a new work', async () => {
  intake.mockResolvedValue(report)
  render(<AuthorStatistics {...props} />)
  const month = await screen.findByText('2026-11')
  const day = screen.getByText('2026-11-30')
  expect(day).not.toBeVisible()
  fireEvent.click(month)
  expect(day).toBeVisible()
  expect(within(day.parentElement!).getByText('0')).toBeVisible()
  expect(within(day.parentElement!).getByText('1')).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: /春/ }))
  expect(screen.getByText('订阅于 2026-10-01')).toBeVisible()
  expect(screen.getByText('首次入库 2026-11-24')).toBeVisible()
  expect(screen.getByText(/单日最高/)).toHaveTextContent('2026-11-24 入库 5 个版本')
  fireEvent.click(screen.getByRole('button', { name: '查看作品' }))
  expect(props.onOpenWorks).toHaveBeenCalledWith(1)
})

it('ranks, searches and compares adjacent calendar periods using one report', async () => {
  intake.mockResolvedValue(report)
  const { rerender } = render(<AuthorStatistics {...props} />)
  const first = await screen.findByRole('button', { name: /春/ })
  const list = within(first.parentElement!)
  expect(list.getAllByRole('button')[0]).toBe(first)
  fireEvent.click(screen.getByRole('button', { name: '最近入库' }))
  expect(list.getAllByRole('button')[0]).toHaveTextContent('秋')
  fireEvent.click(screen.getByRole('button', { name: '版本数' }))
  expect(list.getAllByRole('button')[0]).toBe(first)
  rerender(<AuthorStatistics {...props} period={7} />)
  expect(list.getAllByRole('button')[0]).toHaveTextContent('秋')
  expect(screen.getByText('较上期 持平')).toBeVisible()
  expect(screen.getAllByText('较上期 -2')).toHaveLength(2)
  expect(screen.queryByText('2026-11')).not.toBeInTheDocument()
  fireEvent.change(screen.getByRole('searchbox'), { target: { value: '夏' } })
  expect(list.getAllByRole('button')).toHaveLength(1)
  fireEvent.click(list.getByRole('button', { name: /夏/ }))
  expect(screen.getByText('这段时间没有入库记录')).toBeVisible()
  expect(intake).toHaveBeenCalledTimes(1)
})

it('allows retrying an unavailable report and displays an empty library', async () => {
  intake.mockRejectedValueOnce(new Error('offline')).mockResolvedValue({ ...report, library: [], authors: [] })
  render(<AuthorStatistics {...props} />)
  fireEvent.click(await screen.findByRole('button', { name: '重试' }))
  expect(await screen.findByText('暂无订阅作者')).toBeVisible()
  expect(screen.getByText('这段时间没有入库记录')).toBeVisible()
})
