/** 全局快捷键注册：可测试、可重注册、返回冲突项，不抛异常。 */

import {
  OVERLAY_ACTIONS,
  type OverlayAction,
  type ShortcutMap,
} from '../shared/overlay'

export interface GlobalShortcutLike {
  register(accelerator: string, callback: () => void): boolean
  unregister(accelerator: string): void
}

export interface ShortcutFailure {
  action: OverlayAction
  accelerator: string
}

export interface ShortcutRegistration {
  registered: OverlayAction[]
  failed: ShortcutFailure[]
  dispose: () => void
}

/**
 * 注册悬浮窗快捷键。返回 dispose 用于注销本次注册的所有快捷键。
 * 若某个快捷键被系统/其他软件占用，register 返回 false，记入 failed，不影响其余快捷键。
 */
export function registerOverlayShortcuts(
  shortcut: GlobalShortcutLike,
  shortcuts: ShortcutMap,
  handlers: Record<OverlayAction, () => void>,
): ShortcutRegistration {
  const registered: OverlayAction[] = []
  const failed: ShortcutFailure[] = []
  const accelerators: string[] = []
  for (const action of OVERLAY_ACTIONS) {
    const accelerator = (shortcuts[action] ?? '').trim()
    if (!accelerator) {
      failed.push({ action, accelerator })
      continue
    }
    let ok = false
    try {
      ok = shortcut.register(accelerator, () => {
        handlers[action]()
      })
    } catch {
      ok = false
    }
    if (ok) {
      registered.push(action)
      accelerators.push(accelerator)
    } else {
      failed.push({ action, accelerator })
    }
  }
  let disposed = false
  return {
    registered,
    failed,
    dispose: () => {
      if (disposed) return
      disposed = true
      for (const accelerator of accelerators) {
        try {
          shortcut.unregister(accelerator)
        } catch {
          // 忽略注销失败：退出流程不应被快捷键清理阻断
        }
      }
    },
  }
}
