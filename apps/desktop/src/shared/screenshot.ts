/** V2.2：截图问答共享类型与纯函数（主进程 / preload / 渲染进程 / 测试共用）。 */

import type { EventOf } from '@realtime-copilot/protocol'

export type ScreenshotMode = 'fullscreen' | 'display' | 'region'

export const SCREENSHOT_MODES: { key: ScreenshotMode; label: string }[] = [
  { key: 'fullscreen', label: '全屏截图' },
  { key: 'display', label: '当前显示器' },
  { key: 'region', label: '框选区域' },
]

export function isScreenshotMode(value: unknown): value is ScreenshotMode {
  return value === 'fullscreen' || value === 'display' || value === 'region'
}

/** 与 Core ScreenshotRuntime 对齐的任务状态（桌面端只负责采集与展示）。 */
export type ScreenshotState =
  | 'idle'
  | 'capturing'
  | 'preprocessing'
  | 'recognizing'
  | 'answering'
  | 'completed'
  | 'cancelled'
  | 'failed'
  | 'timeout'

export const SCREENSHOT_STATE_LABELS: Record<ScreenshotState, string> = {
  idle: '等待截图',
  capturing: '截图中',
  preprocessing: '预处理中',
  recognizing: '识别题目中',
  answering: '生成回答中',
  completed: '已完成',
  cancelled: '已取消',
  failed: '失败',
  timeout: '超时',
}

export function isTerminalScreenshotState(state: ScreenshotState): boolean {
  return state === 'completed' || state === 'cancelled' || state === 'failed' || state === 'timeout'
}

/** Electron display 的 DIP 坐标（与 screen.getAllDisplays().bounds 一致）。 */
export interface ScreenshotDisplay {
  id: number
  x: number
  y: number
  width: number
  height: number
  scaleFactor: number
  primary: boolean
  label?: string
}

export interface ScreenshotPoint {
  x: number
  y: number
}

/** 框选区域：相对所在显示器左上角的 DIP 坐标。 */
export interface ScreenshotRegion {
  displayId: number
  x: number
  y: number
  width: number
  height: number
}

export interface PhysicalRect {
  x: number
  y: number
  width: number
  height: number
}

export interface ScreenshotImage {
  id: string
  displayId: number
  width: number
  height: number
  dataUrl: string
  bytes: number
  tempPath?: string
}

export interface ScreenshotCapture {
  requestId: string
  mode: ScreenshotMode
  capturedAt: number
  images: ScreenshotImage[]
  previewDataUrl: string
  totalBytes: number
}

export interface ScreenshotLimits {
  maxWidth: number
  maxHeight: number
  maxImageBytes: number
  maxTotalBytes: number
  maxImages: number
  minRegionSize: number
}

export const SCREENSHOT_LIMITS: ScreenshotLimits = {
  maxWidth: 2560,
  maxHeight: 1600,
  maxImageBytes: 5 * 1024 * 1024,
  maxTotalBytes: 12 * 1024 * 1024,
  maxImages: 4,
  minRegionSize: 8,
}

export const SCREENSHOT_TEMP_MAX_AGE_MS = 24 * 60 * 60 * 1000
export const SCREENSHOT_CAPTURE_TIMEOUT_MS = 20_000
export const SCREENSHOT_REGION_TIMEOUT_MS = 90_000

/** 按最大宽高等比缩小；不放大。 */
export function fitDimensions(
  width: number,
  height: number,
  limits: Pick<ScreenshotLimits, 'maxWidth' | 'maxHeight'> = SCREENSHOT_LIMITS,
): { width: number; height: number; scale: number } {
  if (width <= 0 || height <= 0) return { width: 0, height: 0, scale: 0 }
  const scale = Math.min(1, limits.maxWidth / width, limits.maxHeight / height)
  return {
    width: Math.max(1, Math.round(width * scale)),
    height: Math.max(1, Math.round(height * scale)),
    scale,
  }
}

/** 将 DIP 框选区域映射为截图图片的物理像素矩形（处理 DPI/缩放并钳制到图片范围）。 */
export function mapRegionToImageRect(
  region: Pick<ScreenshotRegion, 'x' | 'y' | 'width' | 'height'>,
  displayBounds: Pick<ScreenshotDisplay, 'x' | 'y' | 'width' | 'height'>,
  imageSize: { width: number; height: number },
): PhysicalRect | null {
  if (
    !region ||
    region.width <= 0 ||
    region.height <= 0 ||
    displayBounds.width <= 0 ||
    displayBounds.height <= 0 ||
    imageSize.width <= 0 ||
    imageSize.height <= 0
  ) {
    return null
  }
  const scaleX = imageSize.width / displayBounds.width
  const scaleY = imageSize.height / displayBounds.height
  const left = Math.max(0, Math.min(displayBounds.width, region.x))
  const top = Math.max(0, Math.min(displayBounds.height, region.y))
  const right = Math.max(left, Math.min(displayBounds.width, region.x + region.width))
  const bottom = Math.max(top, Math.min(displayBounds.height, region.y + region.height))
  const x = Math.max(0, Math.round(left * scaleX))
  const y = Math.max(0, Math.round(top * scaleY))
  const maxWidth = Math.max(0, imageSize.width - x)
  const maxHeight = Math.max(0, imageSize.height - y)
  const width = Math.min(maxWidth, Math.max(0, Math.round((right - left) * scaleX)))
  const height = Math.min(maxHeight, Math.max(0, Math.round((bottom - top) * scaleY)))
  if (width <= 0 || height <= 0) return null
  return { x, y, width, height }
}

/** 找到包含指定点的显示器；越界时退化为主显示器或第一块显示器。 */
export function displayForPoint(displays: ScreenshotDisplay[], point: ScreenshotPoint): ScreenshotDisplay | null {
  if (displays.length === 0) return null
  const hit = displays.find(
    (display) =>
      point.x >= display.x &&
      point.x < display.x + display.width &&
      point.y >= display.y &&
      point.y < display.y + display.height,
  )
  if (hit) return hit
  return displays.find((display) => display.primary) ?? displays[0] ?? null
}

/** 由拖拽起止点得到规范化正矩形。 */
export function regionFromDrag(
  start: ScreenshotPoint,
  end: ScreenshotPoint,
): { x: number; y: number; width: number; height: number } {
  return {
    x: Math.min(start.x, end.x),
    y: Math.min(start.y, end.y),
    width: Math.abs(end.x - start.x),
    height: Math.abs(end.y - start.y),
  }
}

export function estimateDataUrlBytes(dataUrl: string): number {
  const index = dataUrl.indexOf(',')
  if (index < 0) return BufferByteLength(dataUrl)
  const payload = dataUrl.slice(index + 1)
  const padding = payload.endsWith('==') ? 2 : payload.endsWith('=') ? 1 : 0
  return Math.max(0, Math.floor((payload.length * 3) / 4) - padding)
}

function BufferByteLength(value: string): number {
  // 不依赖 Node Buffer，便于渲染进程与测试直接调用。
  return new TextEncoder().encode(value).length
}

export function validateScreenshotImages(
  images: { dataUrl: string; bytes?: number; width?: number; height?: number }[],
  limits: ScreenshotLimits = SCREENSHOT_LIMITS,
): { ok: boolean; errors: string[] } {
  const errors: string[] = []
  if (images.length === 0) errors.push('no_images')
  if (images.length > limits.maxImages) errors.push('too_many_images')
  let total = 0
  for (const image of images) {
    const dataUrl = typeof image.dataUrl === 'string' ? image.dataUrl : ''
    if (!dataUrl.startsWith('data:image/')) {
      errors.push('invalid_image_data')
      continue
    }
    const bytes = typeof image.bytes === 'number' ? image.bytes : estimateDataUrlBytes(dataUrl)
    if (!Number.isFinite(bytes) || bytes <= 0) errors.push('empty_image')
    if (bytes > limits.maxImageBytes) errors.push('image_too_large')
    total += Math.max(0, bytes)
    if (typeof image.width === 'number' && image.width > limits.maxWidth) errors.push('image_width_exceeded')
    if (typeof image.height === 'number' && image.height > limits.maxHeight) errors.push('image_height_exceeded')
  }
  if (total > limits.maxTotalBytes) errors.push('total_size_exceeded')
  return { ok: errors.length === 0, errors: [...new Set(errors)] }
}

/** 截图相关错误码到用户可读提示（不记录图片内容/密钥）。 */
export function screenshotErrorMessage(code: string): string {
  const messages: Record<string, string> = {
    cancelled: '已取消截图',
    timeout: '截图超时，请重试',
    no_display: '未检测到可用显示器',
    capture_source_missing: '无法获取目标显示器画面，请检查系统屏幕录制权限',
    empty_capture: '截图内容为空，请重试',
    invalid_region: '框选区域无效，请拖拽选择至少 8×8 的区域',
    image_too_large: '图片超过大小限制，请缩小框选区域或降低分辨率',
    total_size_exceeded: '截图总大小超过限制，请使用当前显示器或框选区域截图',
    capture_busy: '截图任务正在进行中，请稍候',
    temp_store_failed: '截图临时文件保存失败，请检查磁盘空间',
    permission_denied: '无屏幕截图权限，请在系统设置中允许后重试',
    core_unavailable: 'Core 服务未连接，截图已保存在本地，可稍后重试',
    core_service_error: 'Core 服务异常，请稍后重试',
    screenshot_busy: '同时进行的截图任务已达上限，请稍后再试',
    answer_runtime_unavailable: '回答模型未配置，请先配置 DeepSeek API Key',
    ocr_not_configured: '本地 OCR 未启用，请安装本地 OCR 引擎或配置视觉模型',
    ocr_failed: '本地 OCR 识别失败，请重试或配置视觉模型补充识别',
    vision_not_configured: '视觉模型未配置，已尝试使用本地 OCR',
    vision_timeout: '视觉识别超时，请稍后重试',
    invalid_response: '视觉模型返回内容无法解析，请检查识别结果或重试',
    no_content: '图片中没有可识别的内容，请重新截图',
    question_required: '请输入追问内容',
    screenshot_failed: '截图问答失败，请稍后重试',
    capture_failed: '截图失败，请重试',
  }
  return messages[code] ?? `截图失败：${code}`
}

/** 截图任务模式：三种采集方式 + 基于同一截图上下文的追问。 */
export type ScreenshotTaskMode = ScreenshotMode | 'follow_up'

/** Core → 渲染进程的 screenshot.* 协议事件（类型来自协议 Schema 生成产物）。 */
export type ScreenshotCoreEvent = EventOf<
  | 'screenshot.started'
  | 'screenshot.state'
  | 'screenshot.recognition'
  | 'screenshot.delta'
  | 'screenshot.completed'
  | 'screenshot.cancelled'
  | 'screenshot.failed'
>

/** 通过 copilot:screenshot-event 转发的联合事件。 */
export type ScreenshotBridgeEvent = ScreenshotDesktopEvent | ScreenshotCoreEvent

/** 主进程 → 渲染进程的截图采集事件。 */
export type ScreenshotDesktopEvent =
  | { type: 'capture.started'; requestId: string; mode: ScreenshotMode; ts: number }
  | { type: 'capture.state'; requestId: string; state: ScreenshotState; ts: number }
  | {
      type: 'capture.completed'
      requestId: string
      mode: ScreenshotMode
      capture: ScreenshotCapture
      ts: number
    }
  | { type: 'capture.cancelled'; requestId: string; reason: string; ts: number }
  | { type: 'capture.failed'; requestId: string; code: string; message: string; ts: number }
