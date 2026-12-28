/** V2.2：框选区域覆盖窗口（无 Vue，纯 DOM，隐藏截图外内容仅用于选择）。 */

import { SCREENSHOT_LIMITS, regionFromDrag } from '../shared/screenshot'

const root = document.getElementById('region-root')
if (root) {
  const params = new URLSearchParams(window.location.search)
  const displayId = Number(params.get('displayId') ?? '0')
  const layer = document.createElement('div')
  layer.className = 'region-layer'
  const selection = document.createElement('div')
  selection.className = 'region-selection'
  selection.style.display = 'none'
  const hint = document.createElement('div')
  hint.className = 'region-hint'
  hint.textContent = '拖拽选择题目区域，按 Esc 取消'
  const style = document.createElement('style')
  style.textContent = `
    html, body { margin: 0; width: 100%; height: 100%; overflow: hidden; background: rgba(0,0,0,0.18); user-select: none; cursor: crosshair; }
    .region-layer { position: fixed; inset: 0; }
    .region-selection { position: fixed; border: 1px solid #4f9cf9; background: rgba(79,156,249,0.18); box-shadow: 0 0 0 9999px rgba(0,0,0,0.35); pointer-events: none; }
    .region-hint { position: fixed; top: 16px; left: 50%; transform: translateX(-50%); padding: 6px 14px; border-radius: 6px; background: rgba(16,17,20,0.85); color: #f2f4f8; font: 13px/1.4 system-ui, sans-serif; pointer-events: none; }
  `
  document.head.appendChild(style)
  document.body.appendChild(layer)
  layer.appendChild(selection)
  layer.appendChild(hint)

  let start: { x: number; y: number } | null = null
  const draw = (end: { x: number; y: number }): ReturnType<typeof regionFromDrag> => {
    const rect = regionFromDrag(start ?? end, end)
    selection.style.display = 'block'
    selection.style.left = `${rect.x}px`
    selection.style.top = `${rect.y}px`
    selection.style.width = `${rect.width}px`
    selection.style.height = `${rect.height}px`
    return rect
  }

  layer.addEventListener('mousedown', (event) => {
    if (event.button !== 0) return
    start = { x: event.clientX, y: event.clientY }
    draw(start)
  })
  layer.addEventListener('mousemove', (event) => {
    if (!start) return
    draw({ x: event.clientX, y: event.clientY })
  })
  layer.addEventListener('mouseup', (event) => {
    if (!start || event.button !== 0) return
    const rect = draw({ x: event.clientX, y: event.clientY })
    start = null
    if (rect.width < SCREENSHOT_LIMITS.minRegionSize || rect.height < SCREENSHOT_LIMITS.minRegionSize) {
      selection.style.display = 'none'
      hint.textContent = '选择区域太小，请拖拽至少 8×8 的区域'
      return
    }
    void window.copilot.submitRegion({ displayId, ...rect })
  })
  window.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      void window.copilot.cancelRegion()
    }
  })
  window.addEventListener('contextmenu', (event) => event.preventDefault())
}
