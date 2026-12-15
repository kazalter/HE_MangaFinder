import { ArrowClockwise, Books, Stack, Users } from '@phosphor-icons/react'
import { useEffect, useState } from 'react'
import { api } from '../lib/api'
import { failureLabels, sourceLabels } from '../lib/sourceLabels'
import type { DashboardData, DashboardTrendPoint, SourceHealth } from '../types'
import './Statistics.css'
import { AuthorStatistics } from './AuthorStatistics'

const number = new Intl.NumberFormat('zh-CN')
const scanTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
})
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 })

function Trend({ points }: { points: DashboardTrendPoint[] }) {
  const [index, setIndex] = useState(points.length - 1)
  const works = points.reduce((sum, point) => sum + point.works, 0)
  const editions = points.reduce((sum, point) => sum + point.editions, 0)
  const peak = Math.max(0, ...points.map(point => point.works + point.editions))
  const step = Math.max(1, Math.ceil(peak / 4))
  const current = points[index]
  const label = current && `${current.date}　新作品 ${current.works} · 新版本 ${current.editions}`

  return (
    <section className="stats-panel stats-trend">
      <div className="stats-heading">
        <h2>发现趋势</h2>
        <div className="stats-legend">
          <span>新作品 <b>{number.format(works)}</b></span>
          <span>新版本 <b>{number.format(editions)}</b></span>
        </div>
      </div>
      {!peak ? <p className="stats-empty">这段时间暂无新发现</p> : <>
        <div className="stats-plot" style={{ '--day-width': 100 / points.length + '%' } as React.CSSProperties}>
          {[4, 3, 2, 1, 0].map(mark => (
            <div key={mark} className="stats-gridline" style={{ bottom: mark * 25 + '%' }}>
              <span>{mark * step}</span>
            </div>
          ))}
          <div className="stats-bars" aria-hidden="true">
            {points.map((point, i) => (
              <div key={point.date} className={index === i ? 'selected' : ''}>
                <i style={{ height: point.works / step * 25 + '%', minHeight: point.works ? 2 : 0 }} />
                <i style={{ height: point.editions / step * 25 + '%', minHeight: point.editions ? 2 : 0 }} />
              </div>
            ))}
          </div>
          <input type="range" aria-label="查看每日发现" aria-valuetext={label} min={0}
            max={points.length - 1} value={index} onChange={event => setIndex(event.target.valueAsNumber)}
            onPointerMove={event => {
              if (event.pointerType !== 'mouse') return
              const rect = event.currentTarget.getBoundingClientRect()
              const day = Math.floor((event.clientX - rect.left) / rect.width * points.length)
              setIndex(Math.max(0, Math.min(day, points.length - 1)))
            }} />
        </div>
        <div className="stats-dates" aria-hidden="true">
          {[0, 1, 2, 3].map(tick => <span key={tick}>
            {points[Math.round(tick * (points.length - 1) / 3)].date.slice(5).replace('-', '/')}
          </span>)}
        </div>
        <div className="stats-current"><span>{label}</span><small>北京时间</small></div>
        <small className="stats-explainer">按发现时的记录统计。首次发现计为新作品，后续版本计为新版本。</small>
      </>}
    </section>
  )
}

function ScanSummary({ sources }: { sources: SourceHealth[] }) {
  const total = sources.reduce((sum, source) => sum + source.scans, 0)
  const succeeded = sources.reduce((sum, source) => sum + source.succeeded, 0)
  const rate = total ? succeeded / total : 0
  return (
    <section className="stats-panel stats-scans">
      <div className="stats-heading"><h2>扫描成功率</h2><small>含重试</small></div>
      {!total ? <p className="stats-empty">暂无已完成的扫描</p> : <>
        <div className="stats-ring" style={{ background: `conic-gradient(var(--stats-green) ${rate * 100}%, var(--accent) 0)` }}>
          <div><strong>{percent.format(rate)}</strong><span>{number.format(total)} 次扫描</span></div>
        </div>
        <div className="stats-legend">
          <span>成功 <b>{number.format(succeeded)}</b></span>
          <span>失败 <b>{number.format(total - succeeded)}</b></span>
        </div>
      </>}
    </section>
  )
}

function SourceDetails({ source }: { source: SourceHealth }) {
  const failures = Object.entries(source.failure_categories).sort((a, b) => b[1] - a[1])
  return (
    <article className="stats-source">
      <div className="stats-heading">
        <h3>{sourceLabels[source.provider] ?? source.provider}</h3>
        <strong>{source.scans ? percent.format(source.success_rate) : '—'}</strong>
      </div>
      <div className="stats-track" aria-hidden="true">
        <div style={{ width: source.success_rate * 100 + '%' }} />
      </div>
      <dl>
        <div><dt>已扫描</dt><dd>{number.format(source.scans)} 次</dd></div>
        <div><dt>失败</dt><dd>{number.format(source.failed)} 次</dd></div>
        <div><dt>平均耗时</dt><dd>{source.scans ? (source.average_duration_ms / 1000).toFixed(1) + ' 秒' : '—'}</dd></div>
      </dl>
      <div className="stats-last-scan">
        <span>{source.last_success_at ? '最近成功 ' + scanTime.format(new Date(source.last_success_at)) : '暂无成功记录'}</span>
        {source.current_checked_authors > 0 && <span>最近检查正常 {source.current_checked_authors - source.current_failed_authors} / {source.current_checked_authors} 位作者</span>}
      </div>
      {failures.length > 0 && <p>失败原因　{failures.map(([key, count]) =>
        (failureLabels[key] ?? key) + ' ' + number.format(count)
      ).join(' · ')}</p>}
    </article>
  )
}

function Report({ data }: { data: DashboardData }) {
  const { summary, trend, source_health: sources } = data
  return (
    <>
      <dl className="stats-totals">
        <div><dt><Books />作品总数</dt><dd>{number.format(summary.works)}</dd></div>
        <div><dt><Stack />收录版本</dt><dd>{number.format(summary.editions)}</dd></div>
        <div><dt><Users />订阅作者</dt><dd>{number.format(summary.authors)}</dd></div>
      </dl>
      <div className="stats-grid">
        <Trend points={trend} />
        <ScanSummary sources={sources} />
      </div>
      {sources.length > 0 && <section className="stats-panel">
        <div className="stats-heading"><h2>来源表现</h2><small>近 {data.period_days} 天</small></div>
        <div className="stats-sources">
          {sources.map(source => <SourceDetails key={source.provider} source={source} />)}
        </div>
      </section>}
    </>
  )
}

interface Props {
  refreshKey: number
  onTodoCount: (count: number) => void
  onOpenWorks: (authorId: number) => void
}

export default function Statistics({ refreshKey, onTodoCount, onOpenWorks }: Props) {
  const [authors, setAuthors] = useState(() => new URLSearchParams(window.location.search).get('section') === 'authors')
  const [authorDays, setAuthorDays] = useState(0)
  const [days, setDays] = useState(30)
  const [refresh, setRefresh] = useState(0)
  const [data, setData] = useState<DashboardData | null>(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let cancelled = false
    setData(null)
    setFailed(false)
    void api.dashboard(days).then(result => {
      if (cancelled) return
      const { unread_discoveries, pending_merges, pending_signals } = result.summary
      onTodoCount(unread_discoveries + pending_merges + pending_signals)
      setData(result)
    }).catch(() => { if (!cancelled) setFailed(true) })
    return () => { cancelled = true }
  }, [days, refresh, refreshKey, onTodoCount])

  function switchSection(showAuthors: boolean) {
    setAuthors(showAuthors)
    const url = new URL(window.location.href)
    if (showAuthors) url.searchParams.set('section', 'authors')
    else url.searchParams.delete('section')
    window.history.replaceState(null, '', url)
  }

  return (
    <div className="statistics">
      <header className="stats-heading">
        <h1>数据统计</h1>
        <div className="stats-tools">
          <div role="group" aria-label="统计时段">
            {(authors ? [0, 7, 30, 90] : [7, 30, 90]).map(value => (
              <button key={value} aria-pressed={(authors ? authorDays : days) === value}
                onClick={() => authors ? setAuthorDays(value) : setDays(value)}>
                {value ? '近 ' + value + ' 天' : '全部'}
              </button>
            ))}
          </div>
          <button aria-label="刷新统计" title="刷新统计" disabled={!authors && !failed && !data}
            onClick={() => setRefresh(value => value + 1)}><ArrowClockwise size={18} /></button>
        </div>
      </header>
      <nav className="stats-tabs" aria-label="统计分类">
        <button aria-pressed={!authors} onClick={() => switchSection(false)}>资料库概览</button>
        <button aria-pressed={authors} onClick={() => switchSection(true)}>作者统计</button>
      </nav>
      {authors ? <AuthorStatistics period={authorDays} refreshKey={refreshKey} refresh={refresh} onOpenWorks={onOpenWorks} />
      : failed ? <div className="stats-message" role="alert">
        统计数据加载失败<button onClick={() => setRefresh(value => value + 1)}>重试</button>
      </div> : data ? <Report data={data} /> : <div className="stats-message" role="status">
        <span className="spinner" /> 正在加载统计…
      </div>}
    </div>
  )
}
