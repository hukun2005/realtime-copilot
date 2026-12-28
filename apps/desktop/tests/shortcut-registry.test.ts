import { describe, expect, it } from 'vitest'
import { registerOverlayShortcuts, type GlobalShortcutLike } from '../src/main/shortcut-registry'
import { DEFAULT_SHORTCUTS, OVERLAY_ACTIONS, type OverlayAction } from '../src/shared/overlay'

class FakeShortcut implements GlobalShortcutLike {
  readonly callbacks = new Map<string, () => void>()
  readonly unregistered: string[] = []
  conflict = new Set<string>()

  register(accelerator: string, callback: () => void): boolean {
    if (this.conflict.has(accelerator) || this.callbacks.has(accelerator)) return false
    this.callbacks.set(accelerator, callback)
    return true
  }

  unregister(accelerator: string): void {
    this.unregistered.push(accelerator)
    this.callbacks.delete(accelerator)
  }
}

function handlers(called: OverlayAction[]) {
  const record = {} as Record<OverlayAction, () => void>
  for (const action of OVERLAY_ACTIONS) {
    record[action] = () => {
      called.push(action)
    }
  }
  return record
}

describe('registerOverlayShortcuts', () => {
  it('registers every configured shortcut and invokes the matching handler', () => {
    const shortcut = new FakeShortcut()
    const called: OverlayAction[] = []
    const registration = registerOverlayShortcuts(shortcut, DEFAULT_SHORTCUTS, handlers(called))
    expect(registration.failed).toEqual([])
    expect(registration.registered).toEqual(OVERLAY_ACTIONS)
    expect(shortcut.callbacks.size).toBe(OVERLAY_ACTIONS.length)

    shortcut.callbacks.get(DEFAULT_SHORTCUTS['toggle-capture'])!()
    shortcut.callbacks.get(DEFAULT_SHORTCUTS.shorter)!()
    expect(called).toEqual(['toggle-capture', 'shorter'])
  })

  it('reports conflicts without blocking other shortcuts and unregisters on dispose', () => {
    const shortcut = new FakeShortcut()
    shortcut.conflict.add(DEFAULT_SHORTCUTS.cancel)
    const called: OverlayAction[] = []
    const registration = registerOverlayShortcuts(shortcut, DEFAULT_SHORTCUTS, handlers(called))
    expect(registration.failed).toEqual([{ action: 'cancel', accelerator: DEFAULT_SHORTCUTS.cancel }])
    expect(registration.registered).not.toContain('cancel')
    expect(registration.registered.length).toBe(OVERLAY_ACTIONS.length - 1)

    registration.dispose()
    expect(shortcut.callbacks.size).toBe(0)
    expect(shortcut.unregistered).toHaveLength(OVERLAY_ACTIONS.length - 1)
    registration.dispose()
    expect(shortcut.unregistered).toHaveLength(OVERLAY_ACTIONS.length - 1)
  })

  it('detects screenshot shortcut conflicts without affecting existing shortcuts', () => {
    const shortcut = new FakeShortcut()
    shortcut.conflict.add(DEFAULT_SHORTCUTS.screenshot)
    const called: OverlayAction[] = []
    const registration = registerOverlayShortcuts(shortcut, DEFAULT_SHORTCUTS, handlers(called))
    expect(registration.failed).toEqual([{ action: 'screenshot', accelerator: DEFAULT_SHORTCUTS.screenshot }])
    expect(registration.registered).not.toContain('screenshot')
    expect(registration.registered).toContain('toggle-capture')
    shortcut.callbacks.get(DEFAULT_SHORTCUTS['toggle-capture'])!()
    expect(called).toEqual(['toggle-capture'])
  })

  it('treats empty accelerators as failures', () => {
    const shortcut = new FakeShortcut()
    const registration = registerOverlayShortcuts(
      shortcut,
      { ...DEFAULT_SHORTCUTS, regenerate: '' },
      handlers([]),
    )
    expect(registration.failed).toEqual([{ action: 'regenerate', accelerator: '' }])
    expect(registration.registered).not.toContain('regenerate')
  })
})
