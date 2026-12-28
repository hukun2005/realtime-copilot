import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  IPC_EVENT_CHANNELS,
  IPC_INVOKE_CHANNELS,
  isAllowedEventChannel,
  isAllowedInvokeChannel,
} from '../src/shared/ipc'

const root = join(__dirname, '..')
const preloadSource = readFileSync(join(root, 'src/preload/preload.ts'), 'utf8')
const mainSource = readFileSync(join(root, 'src/main/main.ts'), 'utf8')

describe('preload IPC whitelist (V2.2)', () => {
  it('all channel literals in preload are declared in the whitelist', () => {
    const preloadChannels = [...preloadSource.matchAll(/'(copilot:[a-z0-9-]+)'/g)].map((match) => match[1]!)
    expect(preloadChannels.length).toBeGreaterThan(10)
    for (const channel of preloadChannels) {
      expect(isAllowedInvokeChannel(channel) || isAllowedEventChannel(channel)).toBe(true)
    }
    expect(preloadChannels).toContain('copilot:screenshot-capture')
    expect(preloadChannels).toContain('copilot:screenshot-cancel')
    expect(preloadChannels).toContain('copilot:screenshot-region-submit')
    expect(preloadChannels).toContain('copilot:screenshot-region-cancel')
    expect(preloadChannels).toContain('copilot:screenshot-event')
    expect(preloadChannels).toContain('copilot:screenshot-followup')
    expect(preloadChannels).toContain('copilot:screenshot-regenerate')
    expect(preloadChannels).toContain('copilot:screenshot-latency')
    expect(preloadChannels).toContain('copilot:screenshot-reanalyze')
    expect(preloadChannels).toContain('copilot:screenshot-forget')
    expect(preloadChannels).toContain('copilot:screenshot-save')
    expect(preloadChannels).toContain('copilot:screenshot-history-clear')
    expect(preloadChannels).toContain('copilot:audio-sources')
    expect(preloadChannels).toContain('copilot:audio-scan')
    expect(preloadChannels).toContain('copilot:audio-select')
    expect(preloadChannels).toContain('copilot:audio-status')
    expect(preloadChannels).toContain('copilot:audio-switch')
    // 双向一致：shared/ipc.ts 中每个通道都必须出现在 preload 内联白名单/桥接中。
    for (const channel of [...IPC_INVOKE_CHANNELS, ...IPC_EVENT_CHANNELS]) {
      expect(preloadChannels).toContain(channel)
    }
  })

  it('preload does not require local runtime modules (sandbox safety)', () => {
    // sandbox preload 只能 require('electron')，不能 require 本地相对模块。
    expect(preloadSource).toMatch(/import\s+type\s*\{[^}]*\}\s*from\s*'\.\.\/shared\/ipc'/)
    expect(preloadSource).not.toMatch(/import\s+\{[^}]*\}\s*from\s*'\.\.\/shared\/ipc'/)
    expect(preloadSource).toMatch(/const ALLOWED_INVOKE_CHANNELS: ReadonlySet<string> = new Set<string>\(\[/)
    expect(preloadSource).toMatch(/const ALLOWED_EVENT_CHANNELS: ReadonlySet<string> = new Set<string>\(\[/)
  })

  it('main process handlers only use whitelisted invoke channels', () => {
    const handlers = [...mainSource.matchAll(/ipcMain\.handle\(\s*'(copilot:[a-z0-9-]+)'/g)].map((match) => match[1]!)
    expect(handlers.length).toBeGreaterThan(10)
    for (const channel of handlers) {
      expect(isAllowedInvokeChannel(channel)).toBe(true)
    }
    expect(handlers).toContain('copilot:screenshot-capture')
    expect(handlers).toContain('copilot:screenshot-region-submit')
    expect(handlers).toContain('copilot:screenshot-reanalyze')
    expect(handlers).toContain('copilot:screenshot-forget')
    expect(handlers).toContain('copilot:screenshot-save')
    expect(handlers).toContain('copilot:screenshot-history-clear')
    expect(handlers).toContain('copilot:audio-sources')
    expect(handlers).toContain('copilot:audio-scan')
    expect(handlers).toContain('copilot:audio-select')
    expect(handlers).toContain('copilot:audio-status')
    expect(handlers).toContain('copilot:audio-switch')
  })

  it('does not expose generic send/invoke and keeps ipcRenderer behind helpers', () => {
    expect(preloadSource).toContain('contextBridge.exposeInMainWorld(\'copilot\', bridge)')
    expect(preloadSource).not.toMatch(/exposeInMainWorld\([^)]*ipcRenderer/)
    expect(preloadSource).not.toMatch(/^\s*(invoke|send)\s*:/m)
    expect(preloadSource).not.toMatch(/ipcRenderer\.send\(/)
    expect(preloadSource).toMatch(/isAllowedInvokeChannel\(channel\)/)
    expect(preloadSource).toMatch(/isAllowedEventChannel\(channel\)/)
    // ipcRenderer.invoke / on 只在白名单 helper 内部出现
    expect([...preloadSource.matchAll(/ipcRenderer\.invoke\(/g)]).toHaveLength(1)
    expect([...preloadSource.matchAll(/ipcRenderer\.on\(/g)]).toHaveLength(1)
  })

  it('rejects unlisted channels at runtime', () => {
    expect(isAllowedInvokeChannel('copilot:arbitrary')).toBe(false)
    expect(isAllowedInvokeChannel('copilot:snapshot')).toBe(true)
    expect(isAllowedEventChannel('copilot:answer-event')).toBe(true)
    expect(isAllowedEventChannel('copilot:nope')).toBe(false)
    expect(IPC_INVOKE_CHANNELS.every((channel) => channel.startsWith('copilot:'))).toBe(true)
    expect(IPC_EVENT_CHANNELS.every((channel) => channel.startsWith('copilot:'))).toBe(true)
  })
})
