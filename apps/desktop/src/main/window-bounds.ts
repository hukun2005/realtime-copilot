/** V2.1：悬浮窗位置持久化与多显示器/DPI 变化后的越界恢复（纯函数，可单测）。 */

import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'

export interface Rect {
  x: number
  y: number
  width: number
  height: number
}

export interface DisplayArea {
  x: number
  y: number
  width: number
  height: number
}

export const OVERLAY_DEFAULT_WIDTH = 430
export const OVERLAY_DEFAULT_HEIGHT = 620
export const OVERLAY_MIN_WIDTH = 360
export const OVERLAY_MIN_HEIGHT = 340
/** 至少要有这么大面积落在某个显示器工作区内，才认为保存的位置仍然可用。 */
export const MIN_VISIBLE_WIDTH = 80
export const MIN_VISIBLE_HEIGHT = 40

function finite(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

function intersection(a: Rect, b: DisplayArea): { width: number; height: number } {
  const left = Math.max(a.x, b.x)
  const top = Math.max(a.y, b.y)
  const right = Math.min(a.x + a.width, b.x + b.width)
  const bottom = Math.min(a.y + a.height, b.y + b.height)
  return { width: Math.max(0, right - left), height: Math.max(0, bottom - top) }
}

function clamp(value: number, min: number, max: number): number {
  if (max < min) return min
  return Math.min(max, Math.max(min, value))
}

/** 默认位置：主显示器右上角（与历史行为一致）。 */
export function defaultOverlayBounds(displays: DisplayArea[], primaryIndex = 0): Rect {
  const primary = displays[Math.min(Math.max(0, primaryIndex), Math.max(0, displays.length - 1))] ?? {
    x: 0,
    y: 0,
    width: 1280,
    height: 720,
  }
  const width = Math.min(OVERLAY_DEFAULT_WIDTH, Math.max(OVERLAY_MIN_WIDTH, primary.width))
  const height = Math.min(OVERLAY_DEFAULT_HEIGHT, Math.max(OVERLAY_MIN_HEIGHT, primary.height))
  return {
    width,
    height,
    x: Math.max(primary.x + 20, primary.x + primary.width - width - 30),
    y: primary.y + 40,
  }
}

/**
 * 恢复保存的窗口位置：
 * - 没有保存或字段非法 → 默认位置；
 * - 保存位置仍与某个显示器工作区有足够交集 → 保留位置，但尺寸/位置夹到该显示器内；
 * - 保存位置已不可见（显示器被拔掉/分辨率变化）→ 收回主显示器工作区内。
 */
export function restoreOverlayBounds(
  saved: Partial<Rect> | null | undefined,
  displays: DisplayArea[],
  primaryIndex = 0,
): Rect {
  const areas = displays.length > 0 ? displays : [{ x: 0, y: 0, width: 1280, height: 720 }]
  const fallback = defaultOverlayBounds(areas, primaryIndex)
  if (
    !saved ||
    !finite(saved.x) ||
    !finite(saved.y) ||
    !finite(saved.width) ||
    !finite(saved.height)
  ) {
    return fallback
  }

  const width = Math.max(OVERLAY_MIN_WIDTH, Math.round(saved.width))
  const height = Math.max(OVERLAY_MIN_HEIGHT, Math.round(saved.height))
  const candidate: Rect = { x: Math.round(saved.x), y: Math.round(saved.y), width, height }

  let bestIndex = -1
  let bestArea = 0
  for (let index = 0; index < areas.length; index += 1) {
    const display = areas[index]
    if (!display) continue
    const overlap = intersection(candidate, display)
    const area = overlap.width * overlap.height
    if (overlap.width >= MIN_VISIBLE_WIDTH && overlap.height >= MIN_VISIBLE_HEIGHT && area > bestArea) {
      bestArea = area
      bestIndex = index
    }
  }

  const primaryArea: DisplayArea =
    areas[Math.min(Math.max(0, primaryIndex), areas.length - 1)] ?? { x: 0, y: 0, width: 1280, height: 720 }
  const target: DisplayArea = bestIndex >= 0 ? (areas[bestIndex] ?? primaryArea) : primaryArea
  const clampedWidth = Math.min(Math.max(OVERLAY_MIN_WIDTH, width), Math.max(OVERLAY_MIN_WIDTH, target.width))
  const clampedHeight = Math.min(Math.max(OVERLAY_MIN_HEIGHT, height), Math.max(OVERLAY_MIN_HEIGHT, target.height))
  return {
    width: clampedWidth,
    height: clampedHeight,
    x: clamp(candidate.x, target.x, target.x + target.width - clampedWidth),
    y: clamp(candidate.y, target.y, target.y + target.height - clampedHeight),
  }
}

export interface BoundsStore {
  load(): Partial<Rect> | null
  save(bounds: Rect): void
}

/** 悬浮窗位置持久化（userData/overlay-window.json，不含任何敏感信息）。 */
export function createBoundsStore(filePath: string): BoundsStore {
  return {
    load: () => {
      try {
        const parsed: unknown = JSON.parse(readFileSync(filePath, 'utf8'))
        if (!parsed || typeof parsed !== 'object') return null
        return parsed as Partial<Rect>
      } catch {
        return null
      }
    },
    save: (bounds: Rect) => {
      try {
        mkdirSync(dirname(filePath), { recursive: true })
        const temporary = `${filePath}.tmp`
        writeFileSync(temporary, JSON.stringify(bounds, null, 2), 'utf8')
        renameSync(temporary, filePath)
      } catch {
        // 位置持久化失败不应影响窗口正常运行
      }
    },
  }
}
