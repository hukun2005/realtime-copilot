/** preload IPC 白名单：渲染进程只能调用这里声明的固定通道，没有通用 send/invoke。 */

export const IPC_INVOKE_CHANNELS = [
  'copilot:snapshot',
  'copilot:audio',
  'copilot:reconnect',
  'copilot:resumes',
  'copilot:resume-upload',
  'copilot:resume-activate',
  'copilot:resume-delete',
  'copilot:resume-project-update',
  'copilot:capture-start',
  'copilot:capture-stop',
  'copilot:audio-sources',
  'copilot:audio-scan',
  'copilot:audio-select',
  'copilot:audio-status',
  'copilot:audio-switch',
  'copilot:answer-cancel',
  'copilot:overlay-settings',
  'copilot:overlay-settings-update',
  'copilot:answer-regenerate',
  'copilot:answer-latency',
  'copilot:screenshot-capture',
  'copilot:screenshot-cancel',
  'copilot:screenshot-region-submit',
  'copilot:screenshot-region-cancel',
  'copilot:screenshot-save',
  'copilot:screenshot-clear',
  'copilot:screenshot-history-clear',
  'copilot:screenshot-analyze',
  'copilot:screenshot-followup',
  'copilot:screenshot-regenerate',
  'copilot:screenshot-reanalyze',
  'copilot:screenshot-forget',
  'copilot:screenshot-latency',
] as const

export const IPC_EVENT_CHANNELS = [
  'copilot:overlay-command',
  'copilot:overlay-settings',
  'copilot:transcript-event',
  'copilot:answer-event',
  'copilot:core-status',
  'copilot:screenshot-event',
] as const

export type IpcInvokeChannel = (typeof IPC_INVOKE_CHANNELS)[number]
export type IpcEventChannel = (typeof IPC_EVENT_CHANNELS)[number]

const invokeSet = new Set<string>(IPC_INVOKE_CHANNELS)
const eventSet = new Set<string>(IPC_EVENT_CHANNELS)

export function isAllowedInvokeChannel(channel: string): channel is IpcInvokeChannel {
  return invokeSet.has(channel)
}

export function isAllowedEventChannel(channel: string): channel is IpcEventChannel {
  return eventSet.has(channel)
}
