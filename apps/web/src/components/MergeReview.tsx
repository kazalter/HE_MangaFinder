import { memo, useState } from 'react'
import type { AgentStatus, MergeSuggestion, WorkGroup } from '../types'
import { CoverImage } from './CoverImage'

const decisionLabel = {
  same_work: '倾向同一作品',
  different_work: '倾向不同作品',
  uncertain: '无法确定',
}

const confidenceLabel = {
  same_work: '同一作品置信度',
  different_work: '不同作品置信度',
  uncertain: '不确定度',
}

const CandidateWork = memo(function CandidateWork({ groupId, title, group, busy, onOpen }: {
  groupId: number
  title: string
  group: WorkGroup | null
  busy: boolean
  onOpen: (groupId: number) => void
}) {
  return (
    <button
      type="button"
      className="candidate-work"
      disabled={busy || !group}
      onClick={() => onOpen(groupId)}
      aria-label={`查看《${title}》的作品详情`}
    >
      <span className="candidate-cover">
        <CoverImage src={group?.cover_url ?? null} alt={`${title} 封面`} loading="lazy" fallback={<span>封面加载失败</span>} />
      </span>
      <span className="candidate-copy">
        <strong>{title}</strong>
        <small>{group ? `${group.edition_count} 个版本${group.year ? ` · ${group.year}` : ''}${group.language ? ` · ${group.language.toUpperCase()}` : ''}` : '作品资料不可用'}</small>
        <span className="source-badges">
          {group?.providers.map((provider) => <span className={`source-badge source-${provider}`} key={provider}>{provider}</span>)}
        </span>
        <em>点击查看全部版本 →</em>
      </span>
    </button>
  )
})

export const MergeReview = memo(function MergeReview({ suggestions, agentStatus, busy, onRunAgent, onOpenGroup, onAccept, onReject, onBatchAccept }: {
  suggestions: MergeSuggestion[]
  agentStatus: AgentStatus | null
  busy: boolean
  onRunAgent: () => void
  onOpenGroup: (groupId: number) => void
  onAccept: (id: number) => void
  onReject: (id: number) => void
  onBatchAccept?: (ids: number[]) => void
}) {
  const [selected, setSelected] = useState<number[]>([])
  const ordered = [...suggestions].sort((a, b) => Number(!!b.batch_eligible) - Number(!!a.batch_eligible))
  const high = ordered.filter((item) => item.batch_eligible)
  const selectedIds = high.filter((item) => selected.includes(item.id)).map((item) => item.id)
  const occupied = new Set(high.filter((item) => selectedIds.includes(item.id))
    .flatMap((item) => [item.source_group_id, item.target_group_id]))
  function selectIndependentPairs() {
    const groups = new Set<number>()
    const ids: number[] = []
    for (const item of high) {
      if (ids.length === 50) break
      if (groups.has(item.source_group_id) || groups.has(item.target_group_id)) continue
      ids.push(item.id)
      groups.add(item.source_group_id)
      groups.add(item.target_group_id)
    }
    setSelected(ids)
  }
  return (
    <section className="merge-review-panel" aria-label="聚合候选审核">
      <div className="agent-review-toolbar">
        <div>
          <strong>Agent 证据复核</strong>
          <small>{agentStatus?.configured ? `${agentStatus.model} · ${agentStatus.review_after_discovery ? '扫描后自动细查' : '手动细查'} · 只读建议` : '尚未在设置中启用并配置模型'}</small>
        </div>
        <button disabled={busy || !agentStatus?.configured || !suggestions.length} onClick={onRunAgent}>细查全部候选</button>
      </div>
      {onBatchAccept && high.length > 0 && (
        <div className="todo-bulk" aria-label="高把握聚合">
          <strong>高把握候选 {high.length} 对</strong>
          <button type="button" disabled={busy} onClick={selectIndependentPairs}>选中互不重叠的候选</button>
          <button type="button" disabled={busy || !selectedIds.length} onClick={() => {
            if (window.confirm(`合并选中的 ${selectedIds.length} 对作品？可在操作历史中撤销。`)) {
              onBatchAccept(selectedIds)
              setSelected([])
            }
          }}>批量确认 {selectedIds.length} 对</button>
        </div>
      )}
      <div className="suggestion-list">
        {ordered.map((item) => (
          <article key={item.id}>
            {item.batch_eligible && onBatchAccept && (
              <label className="candidate-reason">
                <input
                  type="checkbox"
                  checked={selectedIds.includes(item.id)}
                  disabled={busy || (!selectedIds.includes(item.id)
                    && (selectedIds.length >= 50 || occupied.has(item.source_group_id) || occupied.has(item.target_group_id)))}
                  onChange={(event) => setSelected(event.target.checked
                    ? [...selectedIds, item.id]
                    : selectedIds.filter((id) => id !== item.id))}
                />
                加入批量确认
              </label>
            )}
            <div className="candidate-pair">
              <CandidateWork groupId={item.source_group_id} title={item.source_title} group={item.source_group} busy={busy} onOpen={onOpenGroup} />
              <span className="candidate-vs">可能是<br />同一部</span>
              <CandidateWork groupId={item.target_group_id} title={item.target_title} group={item.target_group} busy={busy} onOpen={onOpenGroup} />
            </div>
            <p className="candidate-reason">{item.reasons.join(' · ')} · 置信度 {Math.round(item.confidence * 100)}%</p>
            <p className="candidate-identity">
              核心标题：{item.source_identity_titles.join(' / ') || '未知'} ↔ {item.target_identity_titles.join(' / ') || '未知'}
              {item.core_title_similarity !== null ? ` · 核心相似度 ${Math.round(item.core_title_similarity * 100)}%` : ''}
              {item.cover_hash_distance !== null ? ` · 封面视觉距离 ${item.cover_hash_distance}${item.cover_match_mode === 'crop' ? `（同图裁切匹配${item.cover_legacy_distance !== null ? `，旧 dHash ${item.cover_legacy_distance}` : ''}）` : item.cover_match_mode === 'legacy' ? '（旧指纹，仅作正向参考）' : ''}` : ''}
              {item.shared_context.length ? ` · 共同语境 ${item.shared_context.join(' / ')}` : ''}
            </p>
            {item.soft_conflicts.length > 0 && <div className="candidate-warning"><strong>软警告，不阻止 Agent</strong><span>{item.conflict_details.join(' · ') || item.soft_conflicts.join(' · ')}</span></div>}
            {item.hard_conflicts.length > 0 && <div className="candidate-warning hard"><strong>硬冲突</strong><span>{item.conflict_details.join(' · ') || item.hard_conflicts.join(' · ')}</span></div>}
            {item.agent_review && (
              <div className={`agent-verdict agent-${item.agent_review.decision ?? item.agent_review.status}`}>
                {item.agent_review.is_stale && <b className="stale-review">证据已变化，请重新细查</b>}
                <strong>{item.agent_review.decision ? decisionLabel[item.agent_review.decision] : item.agent_review.status === 'blocked' ? '硬规则已拦截' : 'Agent 检查失败'}</strong>
                {item.agent_review.confidence !== null && <span>{item.agent_review.decision ? confidenceLabel[item.agent_review.decision] : '置信度'} {Math.round(item.agent_review.confidence * 100)}%</span>}
                <p>{item.agent_review.rationale ?? item.agent_review.error}</p>
                {(item.agent_review.evidence_codes.length > 0 || item.agent_review.conflict_codes.length > 0) && <small>{[...item.agent_review.evidence_codes, ...item.agent_review.conflict_codes].join(' · ')}</small>}
              </div>
            )}
            <div className="candidate-actions"><button disabled={busy} onClick={() => onReject(item.id)}>保持分开</button><button disabled={busy} onClick={() => onAccept(item.id)}>确认合并</button></div>
          </article>
        ))}
        {!suggestions.length && <div className="review-empty">没有待确认的聚合候选。</div>}
      </div>
    </section>
  )
})
