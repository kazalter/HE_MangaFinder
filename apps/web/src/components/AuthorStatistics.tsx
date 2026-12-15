import { ArrowRight, CaretRight, MagnifyingGlass } from '@phosphor-icons/react'
import { useEffect, useRef, useState } from 'react'
import { api } from '../lib/api'
import type { DashboardTrendPoint, IntakeReport } from '../types'
import './AuthorStatistics.css'

type Point = DashboardTrendPoint
type Sort = 'works' | 'editions' | 'latest'
const count = new Intl.NumberFormat('zh-CN')
const sortLabels = { works: '作品数', editions: '版本数', latest: '最近入库' } as const

function totals(days: Point[]) {
  return days.reduce((sum, day) => ({
    works: sum.works + day.works,
    editions: sum.editions + day.editions,
  }), { works: 0, editions: 0 })
}

function daysBefore(today: string, n: number) {
  const day = new Date(today + 'T00:00:00Z')
  day.setUTCDate(day.getUTCDate() - n)
  return day.toISOString().slice(0, 10)
}

function summarize(days: Point[], today: string, period: number) {
  const start = period ? daysBefore(today, period - 1) : ''
  const previousStart = period ? daysBefore(today, 2 * period - 1) : ''
  const visible = days.filter(day => day.date >= start && day.date <= today)
  const previous = days.filter(day => day.date >= previousStart && day.date < start)
  return {
    days: visible, ...totals(visible), previous: totals(previous), previousDays: previous.length,
    first: days[0]?.date, latest: days.at(-1)?.date,
    peak: visible.reduce<Point | null>((best, day) =>
      !best || day.editions > best.editions ? day : best, null),
  }
}

interface Month {
  date: string
  days: Point[]
  works: number
  editions: number
}

function History({ days }: { days: Point[] }) {
  if (!days.length) return <p className="stats-empty">这段时间没有入库记录</p>
  const byMonth = new Map<string, Month>()
  for (const day of [...days].reverse()) {
    const date = day.date.slice(0, 7)
    const month: Month = byMonth.get(date) ?? { date, days: [], works: 0, editions: 0 }
    month.days.push(day)
    month.works += day.works
    month.editions += day.editions
    byMonth.set(date, month)
  }
  const months = [...byMonth.values()]
  const peak = Math.max(...months.map(month => month.editions))
  return (
    <div className="intake-history">
      <div className="intake-columns">
        <span>月份 / 日期</span><span>新作品</span><span>入库版本</span>
      </div>
      {months.map((month, i) => (
        <details key={month.date} open={i === 0}>
          <summary className="intake-columns">
            <span><CaretRight weight="bold" />{month.date}<small>{month.days.length} 天</small></span>
            <b>{count.format(month.works)}</b>
            <b>{count.format(month.editions)}</b>
            <i aria-hidden="true" style={{ width: month.editions / peak * 100 + '%' }} />
          </summary>
          {month.days.map(day => (
            <div className="intake-columns intake-day" key={day.date}>
              <time dateTime={day.date}>{day.date}</time>
              <span>{count.format(day.works)}</span>
              <span>{count.format(day.editions)}</span>
            </div>
          ))}
        </details>
      ))}
    </div>
  )
}

function Metric({ title, value, before }: { title: string, value: number, before?: number }) {
  const diff = value - (before ?? 0)
  return (
    <div>
      <dt>{title}</dt><dd>{count.format(value)}</dd>
      {before !== undefined && <small>较上期 {diff === 0 ? '持平' : (diff > 0 ? '+' : '') + count.format(diff)}</small>}
    </div>
  )
}

interface ReportProps {
  report: IntakeReport
  period: number
  onOpenWorks: (authorId: number) => void
}

function AuthorReport({ report, period, onOpenWorks }: ReportProps) {
  const [selected, setSelected] = useState<number | null>(null)
  const [sort, setSort] = useState<Sort>('works')
  const [query, setQuery] = useState('')
  const detail = useRef<HTMLElement>(null)
  const ranking = useRef<HTMLElement>(null)
  const library = { id: null, name: '全部资料库', subscribed: '', ...summarize(report.library, report.today, period) }
  const authors = report.authors.map(author => ({
    id: author.author_id, name: author.name, subscribed: author.subscribed_on,
    ...summarize(author.days, report.today, period),
  })).sort((a, b) => {
    const order = sort === 'latest'
      ? (b.latest ?? '').localeCompare(a.latest ?? '')
      : b[sort] - a[sort]
    return order || b.works - a.works || a.name.localeCompare(b.name, 'zh-CN')
  })
  const current = authors.find(author => author.id === selected) ?? library
  const match = query.trim().toLocaleLowerCase()
  const rows = authors.filter(author => author.name.toLocaleLowerCase().includes(match))
  const max = Math.max(1, ...authors.map(author => sort === 'editions' ? author.editions : author.works))
  const currentId = current.id
  const compare = period ? current.previous : undefined

  function choose(id: number | null) {
    setSelected(id)
    if (detail.current && ranking.current && detail.current.offsetTop > ranking.current.offsetTop + 50) {
      window.requestAnimationFrame(() => detail.current?.scrollIntoView?.({ block: 'start' }))
    }
  }

  return (
    <div className="intake">
      <section className="stats-panel intake-ranking" ref={ranking}>
        <div className="stats-heading">
          <h2>作者排行</h2><small>{authors.length} 位作者</small>
        </div>
        <div className="intake-sort" role="group" aria-label="排行方式">
          {(Object.keys(sortLabels) as Sort[]).map(key => (
            <button key={key} aria-pressed={sort === key} onClick={() => setSort(key)}>{sortLabels[key]}</button>
          ))}
        </div>
        <label className="intake-search">
          <MagnifyingGlass size={16} />
          <input aria-label="筛选统计作者" type="search" placeholder="查找作者" value={query}
            onChange={event => setQuery(event.target.value)} />
        </label>
        <button className="intake-library" aria-pressed={current.id === null} onClick={() => choose(null)}>
          <span>全部资料库</span><b>{count.format(library.works)} 部 · {count.format(library.editions)} 版</b>
        </button>
        <div className="intake-list">
          {rows.map(author => (
            <button key={author.id} aria-pressed={current.id === author.id} onClick={() => choose(author.id)}>
              <span className="intake-name">{author.name}</span>
              <span className="intake-values">{count.format(author.works)} 部 · {count.format(author.editions)} 版</span>
              {sort === 'latest'
                ? <small>{author.latest ?? '暂无入库'}</small>
                : <span className="stats-track"><i style={{ width: (sort === 'works' ? author.works : author.editions) / max * 100 + '%' }} /></span>}
            </button>
          ))}
          {!rows.length && <p className="stats-empty">{match ? '没有匹配的作者' : '暂无订阅作者'}</p>}
        </div>
      </section>
      <section className="stats-panel intake-detail" ref={detail}>
        <div className="stats-heading">
          <h2>{current.name}</h2>
          {currentId !== null && <button className="intake-link" onClick={() => onOpenWorks(currentId)}>
            查看作品 <ArrowRight />
          </button>}
        </div>
        <div className="intake-dates">
          {current.subscribed && <span>订阅于 {current.subscribed}</span>}
          {current.first && <span>首次入库 {current.first}</span>}
          {current.latest && <span>最近入库 {current.latest}</span>}
        </div>
        <dl className="intake-totals">
          <Metric title={period ? '新增作品' : '作品总数'} value={current.works} before={compare?.works} />
          <Metric title="入库版本" value={current.editions} before={compare?.editions} />
          <Metric title="入库天数" value={current.days.length} before={period ? current.previousDays : undefined} />
        </dl>
        <div className="stats-heading">
          <h3>入库明细</h3>
          <small>{period ? daysBefore(report.today, period - 1) + ' 至 ' + report.today : '全部时间'} · 北京时间</small>
        </div>
        {current.peak && <p className="intake-peak">单日最高　{current.peak.date} 入库 {count.format(current.peak.editions)} 个版本</p>}
        <History key={String(current.id) + '-' + period} days={current.days} />
        <p className="intake-note">展开月份查看入库日期。按当前归类统计，每部作品计在首个版本入库日，版本数包含首版。合著作品在各作者名下分别统计，全库只计一次。</p>
        <button className="intake-back" onClick={() => ranking.current?.scrollIntoView?.()}>返回作者排行</button>
      </section>
    </div>
  )
}

interface Props extends Omit<ReportProps, 'report'> {
  refreshKey: number
  refresh: number
}

export function AuthorStatistics({ refreshKey, refresh, ...props }: Props) {
  const [report, setReport] = useState<IntakeReport | null>(null)
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    let cancelled = false
    setFailed(false)
    void api.intake().then(result => {
      if (!cancelled) setReport(result)
    }).catch(() => { if (!cancelled) setFailed(true) })
    return () => { cancelled = true }
  }, [refreshKey, refresh, retry])

  if (failed) return <div className="stats-message" role="alert">
    作者统计加载失败<button onClick={() => setRetry(value => value + 1)}>重试</button>
  </div>
  return report ? <AuthorReport report={report} {...props} />
    : <div className="stats-message" role="status"><span className="spinner" /> 正在加载作者统计…</div>
}
