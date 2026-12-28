/** V2 阶段五：悬浮窗设置与快捷键（主进程 / preload / 渲染进程共享，纯函数便于测试）。 */

import { isScreenshotMode, type ScreenshotMode } from './screenshot'

export type AnswerStyleKey = 'natural' | 'concise' | 'detailed' | 'technical' | 'plain' | 'star'

export interface AnswerStyleOption {
  key: AnswerStyleKey
  label: string
}

export const ANSWER_STYLES: AnswerStyleOption[] = [
  { key: 'natural', label: '自然口语' },
  { key: 'concise', label: '简短' },
  { key: 'detailed', label: '详细' },
  { key: 'technical', label: '专业技术' },
  { key: 'plain', label: '通俗易懂' },
  { key: 'star', label: 'STAR 行为' },
]

export const ANSWER_STYLE_KEYS = ANSWER_STYLES.map((item) => item.key)

export type OverlayAction =
  | 'toggle'
  | 'toggle-capture'
  | 'cancel'
  | 'regenerate'
  | 'cycle-style'
  | 'shorter'
  | 'detailed'
  | 'screenshot'

export const OVERLAY_ACTIONS: OverlayAction[] = [
  'toggle',
  'toggle-capture',
  'cancel',
  'regenerate',
  'cycle-style',
  'shorter',
  'detailed',
  'screenshot',
]

export type ShortcutMap = Record<OverlayAction, string>

export interface OverlaySettings {
  visible: boolean
  /** 窗口不透明度 0.4–1.0 */
  opacity: number
  /** 字体缩放 0.8–1.6 */
  fontScale: number
  /** 屏幕共享/录屏内容保护（Windows 上使用 SetWindowDisplayAffinity） */
  contentProtection: boolean
  answerStyle: AnswerStyleKey
  /** V2.2：截图问答默认采集方式（全屏 / 当前显示器 / 框选区域）。 */
  screenshotMode: ScreenshotMode
  shortcuts: ShortcutMap
}

export const OPACITY_MIN = 0.4
export const OPACITY_MAX = 1
export const FONT_SCALE_MIN = 0.8
export const FONT_SCALE_MAX = 1.6

/** 默认快捷键：统一使用 Ctrl+Alt 组合，避开常见会议软件快捷键（静音/开关麦/共享等）。 */
export const DEFAULT_SHORTCUTS: ShortcutMap = {
  toggle: 'CommandOrControl+Alt+O',
  'toggle-capture': 'CommandOrControl+Alt+P',
  cancel: 'CommandOrControl+Alt+X',
  regenerate: 'CommandOrControl+Alt+R',
  'cycle-style': 'CommandOrControl+Alt+S',
  shorter: 'CommandOrControl+Alt+[',
  detailed: 'CommandOrControl+Alt+]',
  screenshot: 'CommandOrControl+Shift+Q',
}

export const DEFAULT_OVERLAY_SETTINGS: OverlaySettings = {
  visible: false,
  opacity: 0.94,
  fontScale: 1,
  contentProtection: true,
  answerStyle: 'natural',
  screenshotMode: 'region',
  shortcuts: { ...DEFAULT_SHORTCUTS },
}

export type OverlayCommand =
  | { kind: 'action'; action: OverlayAction }
  | { kind: 'shortcut-failed'; failed: { action: OverlayAction; accelerator: string }[] }

const SHORTCUT_PATTERN =
  /^(?:(?:CommandOrControl|Command|Control|Alt|Shift)\+){1,4}(?:[A-Z0-9]|F[1-9]|F1[0-2]|[\[\]\-=\/,.;'`])$/i

export function isValidShortcut(accelerator: string): boolean {
  if (typeof accelerator !== 'string') return false
  const trimmed = accelerator.trim()
  if (!trimmed || trimmed.length > 64) return false
  return SHORTCUT_PATTERN.test(trimmed)
}

export function clampNumber(value: unknown, min: number, max: number, fallback: number): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) return fallback
  return Math.min(max, Math.max(min, Math.round(value * 100) / 100))
}

export function isAnswerStyle(value: unknown): value is AnswerStyleKey {
  return typeof value === 'string' && (ANSWER_STYLE_KEYS as string[]).includes(value)
}

export function nextAnswerStyle(current: AnswerStyleKey, direction = 1): AnswerStyleKey {
  const index = ANSWER_STYLE_KEYS.indexOf(current)
  const base = index < 0 ? 0 : index
  const next = (base + direction + ANSWER_STYLE_KEYS.length) % ANSWER_STYLE_KEYS.length
  return ANSWER_STYLE_KEYS[next] ?? 'natural'
}

export function answerStyleLabel(key: AnswerStyleKey): string {
  return ANSWER_STYLES.find((item) => item.key === key)?.label ?? key
}

/** 清洗外部输入（损坏的 settings.json / IPC 参数）：越界钳制、非法值回退默认，不允许重复快捷键。 */
export function sanitizeOverlaySettings(
  raw: unknown,
  defaults: OverlaySettings = DEFAULT_OVERLAY_SETTINGS,
): OverlaySettings {
  const input = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const rawShortcuts =
    input.shortcuts && typeof input.shortcuts === 'object'
      ? (input.shortcuts as Record<string, unknown>)
      : {}
  const used = new Set<string>()
  const shortcuts = {} as ShortcutMap
  for (const action of OVERLAY_ACTIONS) {
    const candidate = typeof rawShortcuts[action] === 'string' ? (rawShortcuts[action] as string).trim() : ''
    const fallback = defaults.shortcuts[action]
    const chosen = isValidShortcut(candidate) && !used.has(candidate.toLowerCase()) ? candidate : fallback
    if (isValidShortcut(chosen) && !used.has(chosen.toLowerCase())) {
      shortcuts[action] = chosen
      used.add(chosen.toLowerCase())
    } else {
      shortcuts[action] = ''
    }
  }
  return {
    visible: typeof input.visible === 'boolean' ? input.visible : defaults.visible,
    opacity: clampNumber(input.opacity, OPACITY_MIN, OPACITY_MAX, defaults.opacity),
    fontScale: clampNumber(input.fontScale, FONT_SCALE_MIN, FONT_SCALE_MAX, defaults.fontScale),
    contentProtection:
      typeof input.contentProtection === 'boolean' ? input.contentProtection : defaults.contentProtection,
    answerStyle: isAnswerStyle(input.answerStyle) ? input.answerStyle : defaults.answerStyle,
    screenshotMode: isScreenshotMode(input.screenshotMode) ? input.screenshotMode : defaults.screenshotMode,
    shortcuts,
  }
}
