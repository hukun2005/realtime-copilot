/** 悬浮窗设置持久化：写入 userData/overlay-settings.json（不含任何密钥/面试内容）。 */

import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'
import {
  DEFAULT_OVERLAY_SETTINGS,
  sanitizeOverlaySettings,
  type OverlaySettings,
} from '../shared/overlay'

function clone(settings: OverlaySettings): OverlaySettings {
  return { ...settings, shortcuts: { ...settings.shortcuts } }
}

export class OverlaySettingsStore {
  private current: OverlaySettings

  constructor(private readonly filePath: string) {
    this.current = this.load()
  }

  get(): OverlaySettings {
    return clone(this.current)
  }

  update(patch: Partial<OverlaySettings>): OverlaySettings {
    const input = patch && typeof patch === 'object' ? patch : {}
    const merged = sanitizeOverlaySettings({
      ...this.current,
      ...input,
      shortcuts: { ...this.current.shortcuts, ...(input.shortcuts ?? {}) },
    })
    this.current = merged
    this.save()
    return clone(merged)
  }

  private load(): OverlaySettings {
    try {
      const parsed: unknown = JSON.parse(readFileSync(this.filePath, 'utf8'))
      return sanitizeOverlaySettings(parsed, DEFAULT_OVERLAY_SETTINGS)
    } catch {
      return sanitizeOverlaySettings(null, DEFAULT_OVERLAY_SETTINGS)
    }
  }

  private save(): void {
    mkdirSync(dirname(this.filePath), { recursive: true })
    const temporary = `${this.filePath}.tmp`
    writeFileSync(temporary, JSON.stringify(this.current, null, 2), 'utf8')
    renameSync(temporary, this.filePath)
  }
}
