import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import {
  ANSWER_STYLE_KEYS,
  DEFAULT_OVERLAY_SETTINGS,
  DEFAULT_SHORTCUTS,
  OVERLAY_ACTIONS,
  answerStyleLabel,
  isValidShortcut,
  nextAnswerStyle,
  sanitizeOverlaySettings,
} from '../src/shared/overlay'
import { OverlaySettingsStore } from '../src/main/overlay-settings'

const dirs: string[] = []
afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true })
})

describe('overlay settings sanitize', () => {
  it('falls back to defaults for garbage input', () => {
    expect(sanitizeOverlaySettings(null)).toEqual(DEFAULT_OVERLAY_SETTINGS)
    expect(sanitizeOverlaySettings('nope')).toEqual(DEFAULT_OVERLAY_SETTINGS)
    expect(sanitizeOverlaySettings({ opacity: Number.NaN, fontScale: 'x', answerStyle: 'unknown' })).toEqual(
      DEFAULT_OVERLAY_SETTINGS,
    )
  })

  it('clamps opacity and font scale', () => {
    const low = sanitizeOverlaySettings({ opacity: 0.05, fontScale: 0.1 })
    expect(low.opacity).toBe(0.4)
    expect(low.fontScale).toBe(0.8)
    const high = sanitizeOverlaySettings({ opacity: 9, fontScale: 9 })
    expect(high.opacity).toBe(1)
    expect(high.fontScale).toBe(1.6)
  })

  it('validates shortcuts and avoids duplicates', () => {
    expect(isValidShortcut('CommandOrControl+Alt+O')).toBe(true)
    expect(isValidShortcut('Alt+F4')).toBe(true)
    expect(isValidShortcut('O')).toBe(false)
    expect(isValidShortcut('CommandOrControl+')).toBe(false)
    expect(isValidShortcut('')).toBe(false)

    const sanitized = sanitizeOverlaySettings({
      shortcuts: {
        ...DEFAULT_SHORTCUTS,
        cancel: 'not a shortcut',
        regenerate: DEFAULT_SHORTCUTS.toggle, // 与 toggle 冲突
      },
    })
    // 非法值回退默认
    expect(sanitized.shortcuts.cancel).toBe(DEFAULT_SHORTCUTS.cancel)
    // 冲突项不能与已占用快捷键重复
    const values = OVERLAY_ACTIONS.map((action) => sanitized.shortcuts[action].toLowerCase()).filter(Boolean)
    expect(new Set(values).size).toBe(values.length)
    expect(sanitized.shortcuts.regenerate).not.toBe(DEFAULT_SHORTCUTS.toggle)
  })

  it('provides a dedicated screenshot shortcut and sanitizes screenshot mode', () => {
    expect(DEFAULT_SHORTCUTS.screenshot).toBe('CommandOrControl+Shift+Q')
    const values = OVERLAY_ACTIONS.map((action) => DEFAULT_SHORTCUTS[action].toLowerCase())
    expect(new Set(values).size).toBe(values.length)
    expect(sanitizeOverlaySettings({ screenshotMode: 'display' }).screenshotMode).toBe('display')
    expect(sanitizeOverlaySettings({ screenshotMode: 'fullscreen' }).screenshotMode).toBe('fullscreen')
    expect(sanitizeOverlaySettings({ screenshotMode: 'bogus' }).screenshotMode).toBe('region')
    expect(sanitizeOverlaySettings({ screenshotMode: 42 }).screenshotMode).toBe('region')
  })

  it('cycles answer styles and exposes labels', () => {
    let style = ANSWER_STYLE_KEYS[0]!
    for (let index = 0; index < ANSWER_STYLE_KEYS.length; index += 1) {
      style = nextAnswerStyle(style)
    }
    expect(style).toBe(ANSWER_STYLE_KEYS[0])
    expect(nextAnswerStyle('natural', -1)).toBe(ANSWER_STYLE_KEYS[ANSWER_STYLE_KEYS.length - 1])
    expect(answerStyleLabel('concise')).toBe('简短')
  })
})

describe('OverlaySettingsStore', () => {
  it('persists updates and survives a corrupted file', () => {
    const dir = mkdtempSync(join(tmpdir(), 'rtc-overlay-'))
    dirs.push(dir)
    const file = join(dir, 'overlay-settings.json')
    const store = new OverlaySettingsStore(file)
    expect(store.get()).toEqual(DEFAULT_OVERLAY_SETTINGS)

    const updated = store.update({ opacity: 0.7, fontScale: 1.2, visible: true, answerStyle: 'concise' })
    expect(updated.opacity).toBe(0.7)
    expect(updated.visible).toBe(true)
    expect(updated.answerStyle).toBe('concise')

    const reloaded = new OverlaySettingsStore(file)
    expect(reloaded.get().opacity).toBe(0.7)
    expect(reloaded.get().fontScale).toBe(1.2)
    expect(reloaded.get().answerStyle).toBe('concise')

    const partial = reloaded.update({ shortcuts: { ...DEFAULT_SHORTCUTS, cancel: 'CommandOrControl+Alt+C' } })
    expect(partial.shortcuts.cancel).toBe('CommandOrControl+Alt+C')
    expect(partial.shortcuts.toggle).toBe(DEFAULT_SHORTCUTS.toggle)

    writeFileSync(file, '{broken json', 'utf8')
    expect(new OverlaySettingsStore(file).get()).toEqual(DEFAULT_OVERLAY_SETTINGS)
  })
})
