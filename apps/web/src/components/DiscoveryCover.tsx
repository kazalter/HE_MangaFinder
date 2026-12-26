import { useState } from 'react'

export function DiscoveryCover({ url, label = '来源封面' }: { url?: string | null, label?: string | null }) {
  const [failed, setFailed] = useState('')
  return url && failed !== url
    ? <img src={url} alt={label || '作品图'} loading="lazy" decoding="async" onError={() => setFailed(url)} />
    : <small className="no-discovery-cover">{url ? '图片不可用' : '暂无可信封面'}</small>
}
