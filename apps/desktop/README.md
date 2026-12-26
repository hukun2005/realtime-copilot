# 桌面端（Electron + Vue 3）

连接 Core、展示连接状态、管理简历、实时采集/转写/回答事件，并提供**面试悬浮窗**（V2 阶段五）。

## 悬浮窗（V2 阶段五）

- 独立无边框置顶窗口 `overlay.html`（四区：运行状态 / 面试问题 / AI 回答 / 操作区），`showInactive()` 不抢会议软件焦点。
- 操作：开始/暂停采集、重新生成、简短回答、详细回答、取消生成、切换回答风格（natural / concise / detailed / technical / plain / star）、历史问题切换。
- 设置：不透明度（0.4–1.0）、字号缩放（0.8–1.6）、内容保护（`setContentProtection`，同时作用于主窗口与悬浮窗）、自定义全局快捷键；设置持久化到 `userData/overlay-settings.json`。
- 默认快捷键：`Ctrl+Alt+O` 显隐、`Ctrl+Alt+P` 采集、`Ctrl+Alt+X` 取消、`Ctrl+Alt+R` 重新生成、`Ctrl+Alt+S` 切换风格、`Ctrl+Alt+[` 简短、`Ctrl+Alt+]` 详细；冲突项会提示且不影响其余快捷键。
- 隐私边界：内容保护在 Windows 上使用 `SetWindowDisplayAffinity`，**不同会议软件/录屏工具兼容性不一致**，需实机验证；不得宣称对所有屏幕共享软件都有效。
- 渲染进程仍只通过 preload 暴露的固定方法访问主进程；悬浮窗只读取设置与事件，不接触 token/密钥。

## 结构

```text
src/
├── main/           # 主进程（CommonJS，tsc 输出到 dist/main）
│   ├── main.ts             # 主窗口 + 悬浮窗、IPC、快捷键、smoke 模式
│   ├── core-connection.ts  # ws 客户端：hello、心跳、断线重连、答案事件门控
│   ├── core-state.ts       # 纯函数状态机（可单测，不依赖 Electron）
│   ├── overlay-settings.ts # 悬浮窗设置持久化
│   ├── shortcut-registry.ts# 全局快捷键注册/冲突/注销
│   └── runtime-file.ts     # 读 runtime.json
├── preload/        # contextBridge，只暴露固定白名单方法（无通用 invoke/send）
├── renderer/       # Vue 3 + Vite（index.html 主窗口 + overlay.html 悬浮窗）
└── shared/         # 主进程 / preload / 渲染进程共享的类型（含 overlay.ts 设置与快捷键）
```

## 开发

```bash
pnpm -C apps/desktop build     # 先构建 protocol（prebuild 自动执行）
pnpm -C apps/desktop start     # 需要 Core 已在运行
pnpm -C apps/desktop typecheck # tsc（主进程）+ vue-tsc（渲染进程）
pnpm -C apps/desktop test      # vitest：状态机与 runtime.json 解析
```

## 状态里的"音频进程"

主进程读取 Core 的 `/healthz` 的 `roles` 字段，`roles.audio > 0` 表示音频进程已连接。这是真实跨进程状态，不是模拟值。

## Smoke 模式

```bash
# Core 运行时；ELECTRON_RUN_AS_NODE 必须未设置
pnpm -C apps/desktop exec electron . --smoke
```

启动隐藏窗口，等待渲染进程加载完成且 Core 进入 `connected`，再从页面读取文本确认 Vue 已挂载（包含"Core 服务"与"已连接"），向 stdout 打印一行 JSON 后退出（0 成功 / 1 超时或未渲染）。CI 不运行 Electron，仅本地验证。

## 页面来源与 CSP

渲染进程通过自定义协议 `copilot://app/` 加载（`protocol.handle` 映射到 `dist/renderer`），而不是 `file://`。原因：`file://` 没有可用的 origin，`script-src 'self'` 会直接拦掉打包后的模块脚本；自定义标准协议让 CSP 真正生效，并且能对越界路径返回 403。

`index.html` 携带内容安全策略：`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; ...`，Electron 的 Insecure-CSP 警告因此消失。

## 安全

`contextIsolation` + `sandbox` 开启，`nodeIntegration` 关闭；preload 没有通用 `send`/`invoke`。见 [SECURITY.md](../../SECURITY.md)。
