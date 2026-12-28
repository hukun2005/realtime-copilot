import { describe, expect, it } from 'vitest'
import {
  captureModeLabel,
  captureStateLabel,
  captureStateTone,
  describePrivacy,
  formatClock,
  formatDbfs,
  levelPercentFromDbfs,
  tencentStateLabel,
  tencentStateTone,
  type AudioSourcesSnapshot,
} from '../src/shared/audio'

function baseSnapshot(overrides: Partial<AudioSourcesSnapshot> = {}): AudioSourcesSnapshot {
  return {
    supported: true,
    platform: 'win32',
    windowsBuild: 26300,
    scannedAt: 1_700_000_000_000,
    durationMs: 120,
    processLoopback: {
      supported: true,
      minimumBuild: 20348,
      windowsBuild: 26300,
      apiPresent: true,
      mode: 'include_process_tree',
      reason: null,
    },
    devices: [],
    applications: [],
    audioSessions: [],
    tencentMeeting: {
      state: 'NOT_FOUND',
      appFound: false,
      sessionFound: false,
      audioActive: false,
      captureAvailable: false,
      capturing: false,
      dataReceived: false,
      processLoopbackSupported: true,
      processes: [],
      sessions: [],
    },
    browser: { detected: false, sessions: [] },
    warnings: [],
    discovery: { source: 'sidecar', cached: false, stale: false, durationMs: 120 },
    capture: { state: 'idle', framesReceived: 0, dataReceived: false, audio: {} },
    audio: {},
    selection: { policy: 'auto', requiresRestart: false },
    fallbackHistory: [],
    ...overrides,
  }
}

describe('audio helpers', () => {
  it('maps dBFS to bounded meter percentage', () => {
    expect(levelPercentFromDbfs(null)).toBe(0)
    expect(levelPercentFromDbfs(Number.NaN)).toBe(0)
    expect(levelPercentFromDbfs(-80)).toBe(0)
    expect(levelPercentFromDbfs(-60)).toBe(0)
    expect(levelPercentFromDbfs(-30)).toBe(50)
    expect(levelPercentFromDbfs(0)).toBe(100)
    expect(levelPercentFromDbfs(6)).toBe(100)
  })

  it('formats dBFS and clock values without faking data', () => {
    expect(formatDbfs(null)).toBe('—')
    expect(formatDbfs(-23.46)).toBe('-23.5 dB')
    expect(formatClock(null)).toBe('尚未收到')
    expect(formatClock(0)).toBe('尚未收到')
    expect(formatClock(Date.UTC(2026, 0, 1, 3, 4, 5))).toMatch(/^\d{2}:\d{2}:\d{2}$/)
  })

  it('labels tencent states and tones distinctly', () => {
    expect(tencentStateLabel('NOT_FOUND')).toBe('未发现腾讯会议')
    expect(tencentStateLabel('APP_FOUND')).toBe('已发现腾讯会议进程')
    expect(tencentStateLabel('DATA_RECEIVED')).toBe('已收到腾讯会议音频数据')
    expect(tencentStateLabel('FAILED')).toBe('腾讯会议独立采集失败')
    expect(tencentStateLabel('SOMETHING_ELSE')).toBe('SOMETHING_ELSE')
    expect(tencentStateLabel(null)).toBe('未知')
    expect(tencentStateTone('DATA_RECEIVED')).toBe('ok')
    expect(tencentStateTone('FAILED')).toBe('bad')
    expect(tencentStateTone('APP_FOUND')).toBe('warn')
    expect(tencentStateTone('NOT_FOUND')).toBe('muted')
  })

  it('labels capture state and mode', () => {
    expect(captureStateLabel('capturing')).toBe('采集中')
    expect(captureStateLabel(undefined)).toBe('未采集')
    expect(captureStateTone('capturing')).toBe('ok')
    expect(captureStateTone('error')).toBe('bad')
    expect(captureModeLabel('process_loopback')).toBe('进程级采集')
    expect(captureModeLabel('system_loopback')).toBe('系统回环')
    expect(captureModeLabel('browser_level')).toBe('浏览器级音频')
  })

  it('describes privacy scope only when capture is active', () => {
    const idle = describePrivacy(baseSnapshot())
    expect(idle.active).toBe(false)
    expect(idle.scope).toContain('未采集')

    const system = describePrivacy(
      baseSnapshot({
        capture: {
          state: 'capturing',
          mode: 'loopback',
          framesReceived: 10,
          dataReceived: true,
          audio: {},
          captureSource: {
            sourceId: 'device:abc',
            sourceType: 'system_loopback',
            captureMode: 'system_loopback',
            deviceId: 'abc',
            deviceName: '扬声器 (Realtek)',
            timestamp: 1,
            status: 'capturing',
          },
        },
      }),
    )
    expect(system.active).toBe(true)
    expect(system.scope).toContain('整个系统输出')
    expect(system.scope).toContain('扬声器 (Realtek)')

    const tencent = describePrivacy(
      baseSnapshot({
        capture: {
          state: 'capturing',
          mode: 'process',
          framesReceived: 10,
          dataReceived: true,
          audio: {},
          captureSource: {
            sourceId: 'tencent:4321',
            sourceType: 'process_loopback',
            captureMode: 'process_loopback',
            processId: 4321,
            processName: 'WeMeetApp.exe',
            timestamp: 1,
            status: 'capturing',
          },
        },
      }),
    )
    expect(tencent.scope).toContain('仅采集腾讯会议进程')
    expect(tencent.scope).not.toContain('整个系统输出')

    const browser = describePrivacy(
      baseSnapshot({
        capture: {
          state: 'capturing',
          mode: 'process',
          framesReceived: 10,
          dataReceived: true,
          audio: {},
          captureSource: {
            sourceId: 'app:777',
            sourceType: 'browser_level',
            captureMode: 'process_loopback',
            processId: 777,
            processName: 'msedge.exe',
            timestamp: 1,
            status: 'capturing',
          },
        },
      }),
    )
    expect(browser.scope).toContain('浏览器级')
    expect(browser.scope).not.toContain('腾讯会议')
  })
})
