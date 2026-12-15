export const sourceLabels: Record<string, string> = { wnacg: 'WNACG', nhentai: 'nHentai' }
export const failureLabels: Record<string, string> = {
  timeout: '超时', proxy: '代理', forbidden: '访问受限', rate_limit: '限流',
  connection: '连接 / 域名', unavailable: '来源不可用', parse: '页面解析', other: '其他',
}
