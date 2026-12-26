"""V2：技术术语词汇表与上下文/置信度感知的转写修订。

原则：
- 只修正常见、低歧义的技术术语拼写/空格/同音误识别，不做整句改写；
- 纯空格/大小写规范化（如 ``type script`` → ``TypeScript``）可直接应用；
- 同音别名（如 ``瑞迪斯`` → ``Redis``）受置信度门槛约束；
- 有歧义的别名（如 ``视图三`` → ``Vue3``）必须同时满足上下文关键词与置信度门槛；
- 原始文本与修订结果都保留（``GlossaryResult.raw`` / ``.text``），便于审计与回看。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .numbers import normalize_numbers


@dataclass(frozen=True)
class GlossaryEntry:
    term: str
    aliases: tuple[str, ...]
    context: tuple[str, ...] = ()
    min_confidence: float = 0.0


@dataclass(frozen=True)
class Correction:
    term: str
    matched: str
    start: int
    end: int
    kind: str = "term"  # term | number
    replacement: str = ""


@dataclass(frozen=True)
class GlossaryResult:
    raw: str
    text: str
    corrections: tuple[Correction, ...] = ()
    confidence: float | None = None

    @property
    def changed(self) -> bool:
        return self.text != self.raw

    @property
    def terms(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.term for item in self.corrections if item.kind == "term"))

    @property
    def number_changes(self) -> tuple[Correction, ...]:
        return tuple(item for item in self.corrections if item.kind == "number")


# 空格/连写/大小写规范化（低歧义，默认总是应用）
DEFAULT_ENTRIES: tuple[GlossaryEntry, ...] = (
    GlossaryEntry("Vue3", ("vue 3", "vue三")),
    GlossaryEntry("Vue2", ("vue 2", "vue二")),
    GlossaryEntry("Vue", ("维尤",), min_confidence=0.7),
    GlossaryEntry("TypeScript", ("type script", "typescript")),
    GlossaryEntry("JavaScript", ("java script",)),
    GlossaryEntry("Node.js", ("node js", "nodejs")),
    GlossaryEntry("Spring Boot", ("springboot", "spring boot框架")),
    GlossaryEntry("React", ("react js", "reactjs")),
    GlossaryEntry("WebSocket", ("web socket", "web sockets")),
    GlossaryEntry("FastAPI", ("fast api",)),
    GlossaryEntry("Electron", ("electron js",)),
    GlossaryEntry("DeepSeek", ("deep seek",)),
    GlossaryEntry("GitHub", ("git hub", "get hub")),
    GlossaryEntry("PostgreSQL", ("postgres sql", "post gres", "postgres")),
    GlossaryEntry("SQLite", ("sql lite",)),
    GlossaryEntry("MySQL", ("my sql",)),
    GlossaryEntry("MongoDB", ("mongo db",)),
    GlossaryEntry("Docker", ("多克尔", "道克尔"), min_confidence=0.7),
    GlossaryEntry("Kubernetes", ("k8s", "k 8 s", "库伯内特斯"), min_confidence=0.6),
    GlossaryEntry("Linux", ("利纳克斯", "林纳克斯"), min_confidence=0.7),
    GlossaryEntry("HTTP", ("h t t p",)),
    GlossaryEntry("HTTPS", ("h t t p s",)),
    GlossaryEntry("TCP", ("t c p",)),
    GlossaryEntry("UDP", ("u d p",)),
    GlossaryEntry("API", ("a p i",)),
    GlossaryEntry("SSE", ("s s e",)),
    GlossaryEntry("RAG", ("r a g",)),
    GlossaryEntry("LLM", ("l l m",)),
    GlossaryEntry("ASR", ("a s r",)),
    # 中文同音/音译误识别：需要较高置信度
    GlossaryEntry("Redis", ("瑞迪斯", "雷迪斯"), min_confidence=0.7),
    GlossaryEntry("MySQL", ("麦斯口", "买斯口"), min_confidence=0.7),
    GlossaryEntry("Python", ("拍森", "派森"), min_confidence=0.7),
    GlossaryEntry("Java", ("加瓦", "佳瓦"), min_confidence=0.7),
    GlossaryEntry("Pinia", ("皮尼亚",), min_confidence=0.7),
    # 歧义别名：必须同时具备上下文与置信度
    GlossaryEntry(
        "Vue3",
        ("视图三", "视图 3"),
        context=("前端", "vue", "框架", "组件", "响应式", "页面", "开发"),
        min_confidence=0.6,
    ),
)


def _alias_pattern(alias: str) -> re.Pattern[str]:
    escaped = re.escape(alias)
    if alias.isascii():
        # Latin 别名要求词边界，避免替换到更长的单词内部。
        return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.IGNORECASE)
    return re.compile(escaped)


class Glossary:
    """技术术语表：对单条转写文本做确定性的术语修订。"""

    def __init__(self, entries: Sequence[GlossaryEntry] | None = None) -> None:
        self._entries = tuple(entries) if entries is not None else DEFAULT_ENTRIES
        pairs: list[tuple[str, GlossaryEntry]] = []
        for entry in self._entries:
            for alias in entry.aliases:
                if alias.lower() == entry.term.lower():
                    continue
                pairs.append((alias, entry))
        # 长别名优先，避免短别名先替换破坏长别名匹配。
        pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
        self._patterns = [(alias, entry, _alias_pattern(alias)) for alias, entry in pairs]

    @classmethod
    def default(cls) -> Glossary:
        return cls(DEFAULT_ENTRIES)

    def normalize(self, text: str, *, confidence: float | None = None) -> GlossaryResult:
        if not text or not text.strip():
            return GlossaryResult(raw=text, text=text, confidence=confidence)
        # 先做数字/日期/时间/版本号规范化（保留原始文本），再做技术术语修订。
        numeric = normalize_numbers(text)
        current = numeric.text
        corrections: list[Correction] = [
            Correction(
                term="number",
                matched=change.matched,
                start=0,
                end=0,
                kind="number",
                replacement=change.replacement,
            )
            for change in numeric.changes
        ]
        lowered = current.lower()
        for _alias, entry, pattern in self._patterns:
            if confidence is not None and confidence < entry.min_confidence:
                continue
            if entry.context and not any(term in lowered for term in entry.context):
                continue
            if not pattern.search(current):
                continue
            replaced = False
            canonical = entry.term

            def _replace(match: re.Match[str], canonical: str = canonical) -> str:
                nonlocal replaced
                replaced = True
                corrections.append(
                    Correction(
                        term=canonical,
                        matched=match.group(0),
                        start=match.start(),
                        end=match.end(),
                        kind="term",
                        replacement=canonical,
                    )
                )
                return canonical

            updated = pattern.sub(_replace, current)
            if replaced:
                current = updated
        return GlossaryResult(
            raw=text,
            text=current,
            corrections=tuple(corrections),
            confidence=confidence,
        )
