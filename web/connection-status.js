// QQBotForge panel extension. Keep the vendored Vue build unchanged.
(() => {
  const colors = new Map([
    ['已连接', '#16a34a'], ['断线重连中', '#d97706'], ['等待接收中', '#2563eb'],
    ['未连接', '#dc2626'], ['已关闭', '#64748b'], ['状态未知', '#64748b'],
    ['多种状态', '#64748b'],
  ])
  const style = document.createElement('style')
  style.textContent = `
    .ws-dot[data-connection] { background: var(--bot-status) !important; }
    .bd-info .n-tag[data-connection] {
      --n-color: color-mix(in srgb, var(--bot-status) 11%, transparent) !important;
      --n-text-color: var(--bot-status) !important;
      --n-border: 1px solid color-mix(in srgb, var(--bot-status) 35%, transparent) !important;
    }`
  document.head.append(style)
  let bots = new Map()
  let selected = ''
  let pending = false
  let next = 0

  function status(bot) {
    if (bot?.enabled === false) return '已关闭'
    return colors.has(bot?.connection_status) ? bot.connection_status : '状态未知'
  }

  function paint(node, text) {
    if (!node) return
    node.dataset.connection = text
    node.title = text
    node.setAttribute('aria-label', text)
    node.style.setProperty('--bot-status', colors.get(text))
  }

  function render() {
    const header = document.querySelector('.topbar .bot-selector')
    if (!header) return
    const states = new Set([...bots.values()].map(status))
    const overall = states.size > 1 ? '多种状态' : states.values().next().value || '状态未知'
    for (const item of document.querySelectorAll('.bot-switch-item')) {
      const id = item.querySelector('.bot-info-col .bot-appid')?.textContent.trim()
      if (item.classList.contains('active')) selected = id || ''
      paint(item.querySelector('.ws-dot'), id ? status(bots.get(id)) : overall)
    }
    // The all-bots selector shows a count. Individual rows always carry AppID.
    const all = header.querySelector('.bot-appid')
    const current = selected ? bots.get(selected) : bots.size === 1 ? bots.values().next().value : null
    paint(header.querySelector('.ws-dot'), all ? overall : status(current))

    for (const panel of document.querySelectorAll('.bd-info')) {
      const id = panel.parentElement.querySelector('.bd-header-info .bd-sub')?.textContent.match(/^AppID:\s*(\S+)$/)?.[1]
      if (!id) continue
      for (const label of panel.querySelectorAll('.n-descriptions-table-content__label')) {
        if (label.firstChild?.textContent.trim() !== '状态') continue
        const tag = label.nextElementSibling?.querySelector('.n-tag')
        const content = tag?.querySelector('.n-tag__content')
        if (!content) continue
        const text = status(bots.get(id))
        if (content.textContent !== text) content.textContent = text
        paint(tag, text)
      }
    }
  }

  async function refresh() {
    if (document.hidden || pending || Date.now() < next || !document.querySelector('.topbar .bot-selector')) return
    pending = true
    try {
      const response = await fetch('/api/bots', {cache: 'no-store', signal: AbortSignal.timeout(5000)})
      if (!response.ok) throw new Error()
      const payload = await response.json()
      const items = payload.data?.bots
      if (!payload.success || !Array.isArray(items)) throw new Error()
      bots = new Map(items.map(bot => [String(bot.appid), bot]))
    } catch {
      bots.clear()
    } finally {
      next = Date.now() + 4500
      pending = false
      render()
    }
  }

  // The switcher and detail dialog are mounted outside the app root.
  let frame = 0
  const observer = new MutationObserver(() => {
    if (frame) return
    frame = requestAnimationFrame(() => {
      frame = 0
      render()
      refresh()
    })
  })
  observer.observe(document.body, {subtree: true, childList: true, characterData: true,
    attributes: true, attributeFilter: ['class']})
  document.addEventListener('visibilitychange', () => { next = 0; refresh() })
  setInterval(refresh, 5000)
  refresh()
})()
