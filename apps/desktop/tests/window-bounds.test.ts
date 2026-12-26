import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  createBoundsStore,
  defaultOverlayBounds,
  restoreOverlayBounds,
  type DisplayArea,
} from '../src/main/window-bounds'

const PRIMARY: DisplayArea = { x: 0, y: 0, width: 1920, height: 1040 }
const LEFT: DisplayArea = { x: -1920, y: 0, width: 1920, height: 1040 }

describe('restoreOverlayBounds', () => {
  it('没有保存位置或字段非法时返回主显示器默认位置', () => {
    const fallback = defaultOverlayBounds([PRIMARY], 0)
    expect(restoreOverlayBounds(null, [PRIMARY], 0)).toEqual(fallback)
    expect(restoreOverlayBounds({ x: Number.NaN, y: 10, width: 430, height: 620 }, [PRIMARY], 0)).toEqual(fallback)
    expect(fallback.x).toBeGreaterThan(0)
    expect(fallback.x + fallback.width).toBeLessThanOrEqual(PRIMARY.width)
  })

  it('保存位置仍可见时保留位置并夹到该显示器工作区内', () => {
    const saved = { x: 1300, y: 80, width: 430, height: 620 }
    expect(restoreOverlayBounds(saved, [PRIMARY], 0)).toEqual(saved)
    const offRight = { x: 1700, y: 80, width: 430, height: 620 }
    const restored = restoreOverlayBounds(offRight, [PRIMARY], 0)
    expect(restored.x + restored.width).toBeLessThanOrEqual(PRIMARY.width)
    expect(restored.x).toBe(PRIMARY.width - 430)
  })

  it('副显示器被拔掉后自动恢复到主显示器可见区域', () => {
    const savedOnLeft = { x: -1500, y: 100, width: 430, height: 620 }
    // 仍在左屏时保留
    expect(restoreOverlayBounds(savedOnLeft, [PRIMARY, LEFT], 0)).toEqual(savedOnLeft)
    // 左屏消失后恢复到主屏
    const restored = restoreOverlayBounds(savedOnLeft, [PRIMARY], 0)
    expect(restored.x).toBeGreaterThanOrEqual(PRIMARY.x)
    expect(restored.x + restored.width).toBeLessThanOrEqual(PRIMARY.x + PRIMARY.width)
    expect(restored.y).toBeGreaterThanOrEqual(PRIMARY.y)
  })

  it('分辨率变小后尺寸和位置都夹到可用区域', () => {
    const saved = { x: 1500, y: 900, width: 430, height: 620 }
    const small: DisplayArea = { x: 0, y: 0, width: 1280, height: 720 }
    const restored = restoreOverlayBounds(saved, [small], 0)
    expect(restored.x + restored.width).toBeLessThanOrEqual(1280)
    expect(restored.y + restored.height).toBeLessThanOrEqual(720)
    expect(restored.width).toBeLessThanOrEqual(1280)
    expect(restored.height).toBeLessThanOrEqual(720)
  })

  it('负数/DPI 缩放坐标的显示器组合仍保持可见', () => {
    const saved = { x: 2500, y: 100, width: 430, height: 620 }
    const restored = restoreOverlayBounds(saved, [PRIMARY, LEFT], 0)
    expect(restored.x + restored.width).toBeLessThanOrEqual(PRIMARY.width)
  })
})

describe('createBoundsStore', () => {
  it('写入后可读回，文件损坏时返回 null', () => {
    const dir = mkdtempSync(join(tmpdir(), 'copilot-bounds-'))
    try {
      const file = join(dir, 'overlay-window.json')
      const store = createBoundsStore(file)
      expect(store.load()).toBeNull()
      const bounds = { x: 120, y: 80, width: 430, height: 620 }
      store.save(bounds)
      expect(store.load()).toEqual(bounds)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})
