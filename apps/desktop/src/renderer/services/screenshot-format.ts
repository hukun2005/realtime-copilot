/**
 * V2.2 PR5：截图编程题回答的纯函数格式化工具（解析六段结构、代码块高亮、复制与时间显示）。
 *
 * 纯函数便于单元测试；所有高亮输出均先做 HTML 转义，避免把模型输出当作原始 HTML 注入。
 */

export type ScreenshotSectionKey =
  | 'understanding'
  | 'approach'
  | 'code'
  | 'complexity'
  | 'tests'
  | 'explanation'
  | 'answer'

export interface ParsedTextBlock {
  kind: 'text'
  text: string
}

export interface ParsedCodeBlock {
  kind: 'code'
  language: string | null
  code: string
}

export type ParsedAnswerBlock = ParsedTextBlock | ParsedCodeBlock

export interface ScreenshotAnswerSection {
  key: ScreenshotSectionKey
  title: string
  blocks: ParsedAnswerBlock[]
}

export interface ScreenshotAnswerSections {
  sections: ScreenshotAnswerSection[]
}

const SECTION_TITLES: Record<Exclude<ScreenshotSectionKey, 'answer'>, string> = {
  understanding: '题目理解',
  approach: '解题思路',
  code: '完整代码',
  complexity: '复杂度分析',
  tests: '测试用例',
  explanation: '代码解释',
}

const SECTION_MATCHERS: { key: Exclude<ScreenshotSectionKey, 'answer'>; pattern: RegExp }[] = [
  { key: 'understanding', pattern: /题目理解|题目要求|题意理解/ },
  { key: 'approach', pattern: /解题思路|算法思路|思路分析|解题方案/ },
  { key: 'code', pattern: /完整代码|代码实现|参考代码|示例代码/ },
  { key: 'complexity', pattern: /复杂度|时空分析/ },
  { key: 'tests', pattern: /测试用例|边界用例|测试样例/ },
  { key: 'explanation', pattern: /代码解释|代码说明|实现说明/ },
]

function matchSectionKey(title: string): Exclude<ScreenshotSectionKey, 'answer'> | null {
  const cleaned = title.replace(/^[一二三四五六七八九十\d]+[.、:：)\s]*/, '').trim()
  for (const matcher of SECTION_MATCHERS) {
    if (matcher.pattern.test(cleaned)) return matcher.key
  }
  return null
}

/** 把回答文本解析为六段结构；每段内部再把围栏代码块与普通说明文本拆开。 */
export function parseAnswerBlocks(text: string): ParsedAnswerBlock[] {
  const blocks: ParsedAnswerBlock[] = []
  const lines = (text ?? '').replace(/\r\n?/g, '\n').split('\n')
  let textBuffer: string[] = []
  let codeBuffer: string[] = []
  let codeLanguage: string | null = null
  let inCode = false

  const flushText = (): void => {
    const joined = textBuffer.join('\n').trim()
    if (joined) blocks.push({ kind: 'text', text: joined })
    textBuffer = []
  }

  for (const line of lines) {
    const fence = line.trim().match(/^```\s*([A-Za-z0-9_+#.-]*)\s*$/)
    if (fence) {
      if (inCode) {
        blocks.push({ kind: 'code', language: codeLanguage, code: codeBuffer.join('\n').replace(/\s+$/, '') })
        codeBuffer = []
        codeLanguage = null
        inCode = false
      } else {
        flushText()
        inCode = true
        codeLanguage = fence[1] ? fence[1] : null
      }
      continue
    }
    if (inCode) {
      codeBuffer.push(line)
    } else {
      textBuffer.push(line)
    }
  }
  if (inCode) {
    // 流式输出时代码块可能尚未闭合，保留已接收内容。
    blocks.push({ kind: 'code', language: codeLanguage, code: codeBuffer.join('\n').replace(/\s+$/, '') })
  } else {
    flushText()
  }
  return blocks
}

/** 把完整/流式回答解析成最多六段结构，便于悬浮窗独立滚动与分区展示。 */
export function parseProgrammingAnswer(text: string): ScreenshotAnswerSections {
  const raw = (text ?? '').replace(/\r\n?/g, '\n')
  if (!raw.trim()) return { sections: [] }
  const lines = raw.split('\n')
  const sections: ScreenshotAnswerSection[] = []
  let current: { key: ScreenshotSectionKey; title: string; lines: string[] } | null = null
  let inCode = false
  const preamble: string[] = []

  const flush = (): void => {
    if (!current) return
    const blocks = parseAnswerBlocks(current.lines.join('\n'))
    if (blocks.length > 0) {
      sections.push({ key: current.key, title: current.title, blocks })
    }
    current = null
  }

  for (const line of lines) {
    if (line.trim().startsWith('```')) {
      inCode = !inCode
    }
    if (!inCode) {
      const heading = line.trim().match(/^#{1,6}\s+(.+?)\s*#*$/)
      if (heading) {
        const key = matchSectionKey(heading[1] ?? '')
        if (key) {
          flush()
          current = { key, title: SECTION_TITLES[key], lines: [] }
          continue
        }
      }
    }
    if (current) {
      current.lines.push(line)
    } else if (!inCode) {
      preamble.push(line)
    }
  }
  flush()

  if (sections.length === 0) {
    const blocks = parseAnswerBlocks(raw)
    return blocks.length > 0 ? { sections: [{ key: 'answer', title: '回答', blocks }] } : { sections: [] }
  }
  const preambleText = preamble.join('\n').trim()
  if (preambleText) {
    const blocks = parseAnswerBlocks(preambleText)
    if (blocks.length > 0) {
      sections.unshift({ key: 'answer', title: '概览', blocks })
    }
  }
  return { sections }
}

const HTML_ESCAPES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}

export function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (char) => HTML_ESCAPES[char] ?? char)
}

const LANGUAGE_KEYWORDS: Record<string, string[]> = {
  python: [
    'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break', 'class', 'continue',
    'def', 'del', 'elif', 'else', 'except', 'finally', 'for', 'from', 'global', 'if', 'import', 'in',
    'is', 'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return', 'try', 'while', 'with', 'yield',
  ],
  javascript: [
    'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue', 'debugger', 'default',
    'delete', 'do', 'else', 'export', 'extends', 'finally', 'for', 'from', 'function', 'if', 'import',
    'in', 'instanceof', 'let', 'new', 'of', 'return', 'static', 'super', 'switch', 'this', 'throw',
    'try', 'typeof', 'undefined', 'var', 'void', 'while', 'yield', 'null', 'true', 'false',
  ],
  java: [
    'abstract', 'assert', 'boolean', 'break', 'byte', 'case', 'catch', 'char', 'class', 'continue',
    'default', 'do', 'double', 'else', 'enum', 'extends', 'final', 'finally', 'float', 'for', 'if',
    'implements', 'import', 'instanceof', 'int', 'interface', 'long', 'native', 'new', 'package',
    'private', 'protected', 'public', 'return', 'short', 'static', 'super', 'switch', 'synchronized',
    'this', 'throw', 'throws', 'try', 'void', 'volatile', 'while', 'true', 'false', 'null',
  ],
  cpp: [
    'auto', 'bool', 'break', 'case', 'catch', 'char', 'class', 'const', 'continue', 'default', 'delete',
    'do', 'double', 'else', 'enum', 'explicit', 'extern', 'false', 'float', 'for', 'friend', 'if',
    'inline', 'int', 'long', 'namespace', 'new', 'nullptr', 'operator', 'private', 'protected',
    'public', 'return', 'short', 'sizeof', 'static', 'struct', 'switch', 'template', 'this', 'throw',
    'true', 'try', 'typedef', 'typename', 'using', 'virtual', 'void', 'while',
  ],
  csharp: [
    'abstract', 'as', 'async', 'await', 'base', 'bool', 'break', 'case', 'catch', 'char', 'class',
    'const', 'continue', 'decimal', 'default', 'delegate', 'do', 'double', 'else', 'enum', 'event',
    'explicit', 'false', 'finally', 'fixed', 'float', 'for', 'foreach', 'if', 'implicit', 'in', 'int',
    'interface', 'internal', 'is', 'lock', 'long', 'namespace', 'new', 'null', 'object', 'operator',
    'out', 'override', 'params', 'private', 'protected', 'public', 'readonly', 'ref', 'return', 'sbyte',
    'sealed', 'short', 'sizeof', 'static', 'string', 'struct', 'switch', 'this', 'throw', 'true', 'try',
    'typeof', 'uint', 'ulong', 'using', 'var', 'virtual', 'void', 'while',
  ],
  go: [
    'break', 'case', 'chan', 'const', 'continue', 'default', 'defer', 'else', 'fallthrough', 'for',
    'func', 'go', 'goto', 'if', 'import', 'interface', 'map', 'package', 'range', 'return', 'select',
    'struct', 'switch', 'type', 'var', 'nil', 'true', 'false',
  ],
  sql: [
    'SELECT', 'FROM', 'WHERE', 'JOIN', 'LEFT', 'RIGHT', 'INNER', 'OUTER', 'ON', 'AS', 'GROUP', 'BY',
    'ORDER', 'HAVING', 'LIMIT', 'OFFSET', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET', 'DELETE',
    'CREATE', 'TABLE', 'INDEX', 'VIEW', 'PRIMARY', 'KEY', 'FOREIGN', 'REFERENCES', 'DISTINCT',
    'COUNT', 'SUM', 'AVG', 'MAX', 'MIN', 'AND', 'OR', 'NOT', 'NULL', 'IS', 'IN', 'LIKE', 'BETWEEN',
    'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'UNION', 'ALL', 'WITH', 'ASC', 'DESC',
  ],
}

const GENERIC_KEYWORDS = [
  'break', 'case', 'catch', 'class', 'const', 'continue', 'default', 'def', 'else', 'export', 'extends',
  'false', 'finally', 'for', 'from', 'function', 'if', 'import', 'in', 'interface', 'let', 'new', 'nil',
  'null', 'None', 'True', 'False', 'private', 'public', 'return', 'static', 'struct', 'switch', 'this',
  'throw', 'true', 'try', 'type', 'var', 'void', 'while', 'yield', 'async', 'await', 'SELECT', 'FROM',
  'WHERE', 'JOIN', 'GROUP', 'ORDER', 'LIMIT', 'INSERT', 'UPDATE', 'DELETE',
]

function normalizeLanguage(language: string | null): string {
  const value = (language ?? '').trim().toLowerCase()
  if (['js', 'jsx', 'javascript', 'node'].includes(value)) return 'javascript'
  if (['ts', 'tsx', 'typescript'].includes(value)) return 'javascript'
  if (['py', 'python', 'python3'].includes(value)) return 'python'
  if (['c++', 'cpp', 'cc', 'cxx', 'c'].includes(value)) return 'cpp'
  if (['cs', 'c#', 'csharp'].includes(value)) return 'csharp'
  if (['golang', 'go'].includes(value)) return 'go'
  if (['sql', 'mysql', 'postgresql', 'sqlite'].includes(value)) return 'sql'
  return value
}

export function highlightCode(code: string, language: string | null = null): string {
  const normalized = normalizeLanguage(language)
  const keywords = new Set(LANGUAGE_KEYWORDS[normalized] ?? GENERIC_KEYWORDS)
  const caseInsensitive = normalized === 'sql'
  const keywordLookup = (word: string): boolean =>
    caseInsensitive ? keywords.has(word.toUpperCase()) : keywords.has(word)
  const tokenRe = /(\/\/[^\n]*|#[^\n]*|--[^\n]*|\/\*[\s\S]*?\*\/)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|(\b\d+(?:\.\d+)?\b)|(\b[A-Za-z_][A-Za-z0-9_]*\b)/g
  let result = ''
  let lastIndex = 0
  for (const match of code.matchAll(tokenRe)) {
    const index = match.index ?? 0
    result += escapeHtml(code.slice(lastIndex, index))
    const [full, comment, stringLiteral, number, identifier] = match
    if (comment) {
      result += `<span class="tok-comment">${escapeHtml(comment)}</span>`
    } else if (stringLiteral) {
      result += `<span class="tok-string">${escapeHtml(stringLiteral)}</span>`
    } else if (number) {
      result += `<span class="tok-number">${escapeHtml(number)}</span>`
    } else if (identifier && keywordLookup(identifier)) {
      result += `<span class="tok-keyword">${escapeHtml(identifier)}</span>`
    } else {
      result += escapeHtml(full)
    }
    lastIndex = index + full.length
  }
  result += escapeHtml(code.slice(lastIndex))
  return result
}

/** 本地时间 HH:MM:SS；无效时间返回空字符串。 */
export function formatCaptureTime(timestampMs: number | null | undefined): string {
  if (typeof timestampMs !== 'number' || !Number.isFinite(timestampMs) || timestampMs <= 0) return ''
  const date = new Date(timestampMs)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (value: number): string => String(value).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/** 复制文本到剪贴板；优先 Clipboard API，降级到临时 textarea。 */
export async function copyTextToClipboard(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 继续尝试降级方案
  }
  try {
    if (typeof document === 'undefined') return false
    const textarea = document.createElement('textarea')
    textarea.value = text
    textarea.setAttribute('readonly', 'true')
    textarea.style.position = 'fixed'
    textarea.style.opacity = '0'
    document.body.appendChild(textarea)
    textarea.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(textarea)
    return ok
  } catch {
    return false
  }
}
