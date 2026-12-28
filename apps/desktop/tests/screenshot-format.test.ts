import { describe, expect, it } from 'vitest'
import {
  escapeHtml,
  formatCaptureTime,
  highlightCode,
  parseAnswerBlocks,
  parseProgrammingAnswer,
} from '../src/renderer/services/screenshot-format'

const SAMPLE = `## 1. 题目理解
给定整数数组 nums 和目标值 target，返回两个下标。

## 2. 解题思路
使用哈希表记录已经遍历过的元素。

## 3. 完整代码
\`\`\`python
def two_sum(nums, target):
    seen = {}
    for i, num in enumerate(nums):
        if target - num in seen:
            return [seen[target - num], i]
        seen[num] = i
    return []
\`\`\`

## 4. 复杂度分析
时间复杂度 O(n)，空间复杂度 O(n)。

## 5. 测试用例
- nums = [2,7,11,15], target = 9 -> [0,1]
- 空输入

## 6. 代码解释
\`seen\` 保存值到下标映射。
`

describe('parseProgrammingAnswer (V2.2 PR5)', () => {
  it('parses all six sections and separates code blocks from prose', () => {
    const parsed = parseProgrammingAnswer(SAMPLE)
    expect(parsed.sections.map((section) => section.key)).toEqual([
      'understanding',
      'approach',
      'code',
      'complexity',
      'tests',
      'explanation',
    ])
    const codeSection = parsed.sections.find((section) => section.key === 'code')
    expect(codeSection?.blocks).toHaveLength(1)
    expect(codeSection?.blocks[0]).toMatchObject({ kind: 'code', language: 'python' })
    const code = codeSection?.blocks[0]
    expect(code?.kind === 'code' ? code.code : '').toContain('def two_sum(nums, target):')
  })

  it('falls back to a single answer section while streaming without headings', () => {
    const parsed = parseProgrammingAnswer('## 1. 题目理解\n正在分析…')
    expect(parsed.sections[0]?.key).toBe('understanding')
    const plain = parseProgrammingAnswer('先给结论：使用哈希表。')
    expect(plain.sections).toHaveLength(1)
    expect(plain.sections[0]?.key).toBe('answer')
  })

  it('keeps unclosed code fences while streaming', () => {
    const blocks = parseAnswerBlocks('说明\n```cpp\nint main() {\n  return 0;')
    expect(blocks[0]).toEqual({ kind: 'text', text: '说明' })
    expect(blocks[1]).toMatchObject({ kind: 'code', language: 'cpp' })
    const code = blocks[1]
    expect(code?.kind === 'code' ? code.code : '').toContain('int main()')
  })

  it('ignores empty answers', () => {
    expect(parseProgrammingAnswer('').sections).toEqual([])
    expect(parseAnswerBlocks('   \n  ')).toEqual([])
  })

  it('parses and highlights long code output without truncation (scenario G)', () => {
    const body = Array.from({ length: 400 }, (_, index) => `    total += ${index}  # line ${index}`).join('\n')
    const answer = `## 3. 完整代码\n\`\`\`python\ndef big():\n    total = 0\n${body}\n    return total\n\`\`\`\n`
    const parsed = parseProgrammingAnswer(answer)
    const code = parsed.sections[0]?.blocks[0]
    expect(code?.kind).toBe('code')
    if (code?.kind === 'code') {
      expect(code.code.split('\n')).toHaveLength(403)
      expect(code.code).toContain('total += 399')
      const html = highlightCode(code.code, code.language)
      expect(html).toContain('tok-number')
      expect(html).toContain('return')
      expect(html.length).toBeGreaterThan(code.code.length)
    }
  })
})

describe('highlightCode (V2.2 PR5)', () => {
  it('escapes html and highlights keywords, strings, comments and numbers', () => {
    const html = highlightCode('const x = "<script>1</script>" // note\nreturn x + 42', 'javascript')
    expect(html).toContain('&lt;script&gt;')
    expect(html).not.toContain('<script>')
    expect(html).toContain('<span class="tok-keyword">const</span>')
    expect(html).toContain('<span class="tok-string">')
    expect(html).toContain('<span class="tok-comment">')
    expect(html).toContain('<span class="tok-number">42</span>')
  })

  it('supports python, sql case-insensitive and unknown languages', () => {
    const py = highlightCode('def solve(x):\n    return None', 'python')
    expect(py).toContain('tok-keyword')
    const sql = highlightCode('select id from users where id = 1', 'sql')
    expect(sql).toContain('select')
    expect(sql).toContain('tok-keyword')
    const unknown = highlightCode('foo bar', 'brainfuck')
    expect(unknown).toBe('foo bar')
    expect(escapeHtml('&<>"\'')).toBe('&amp;&lt;&gt;&quot;&#39;')
  })
})

describe('formatCaptureTime', () => {
  it('formats valid timestamps and tolerates invalid input', () => {
    const formatted = formatCaptureTime(new Date(2026, 11, 28, 9, 5, 7).getTime())
    expect(formatted).toBe('09:05:07')
    expect(formatCaptureTime(null)).toBe('')
    expect(formatCaptureTime(undefined)).toBe('')
    expect(formatCaptureTime(0)).toBe('')
    expect(formatCaptureTime(Number.NaN)).toBe('')
  })
})
