"""检索/证据匹配用的轻量文本工具（无外部依赖、确定性）。"""

from __future__ import annotations

import re
import unicodedata

_LATIN = re.compile(r"[a-z0-9][a-z0-9_+#.\-]*")
_CJK = re.compile(r"[\u4e00-\u9fff]+")

STOPWORDS = frozenset(
    {
        "的", "了", "吗", "呢", "啊", "吧", "和", "与", "及", "或", "是", "在", "有",
        "我", "你", "他", "她", "它", "我们", "你们", "他们", "这个", "那个", "这些",
        "那些", "什么", "怎么", "如何", "为什么", "为何", "哪个", "哪些", "是否",
        "可以", "能不能", "请", "请问", "介绍", "一下", "说说", "谈谈", "讲讲",
        "解释", "描述", "项目", "使用", "用的", "一个", "以及", "如果", "那么",
        "但是", "因为", "所以", "关于", "对于", "进行", "需要", "应该", "怎样",
        "多少", "区别", "是什么", "有哪些", "主要", "具体", "展开",
        "what", "how", "why", "when", "where", "which", "who", "is", "are", "was",
        "were", "the", "a", "an", "of", "to", "in", "on", "for", "and", "or",
        "with", "about", "between", "can", "could", "would", "should", "do",
        "does", "did", "you", "your", "me", "my", "we", "our", "it", "this", "that",
        "please", "explain", "describe", "tell", "difference", "compare",
        "introduce", "talk", "walk", "through", "have", "has",
    }
)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def query_terms(text: str, *, max_terms: int = 24) -> list[str]:
    """把问题切成检索词：Latin 词 + 中文二元组（整段 <=4 字时保留整段）；去停用词与重复。"""
    lowered = normalize(text)
    terms: list[str] = []

    def add(term: str) -> None:
        term = term.strip(".-_")
        if len(term) < 2 or term in STOPWORDS or term in terms:
            return
        terms.append(term)

    for match in _LATIN.findall(lowered):
        token = match.strip(".-_")
        if len(token) >= 2 and not token.isdigit():
            add(token)
    for run in _CJK.findall(lowered):
        # V2.1：标记停用词在句子中的位置，跳过跨停用词边界的噪声二元组（如“为什/么项/目使/得了”）。
        masked = [False] * len(run)
        for stop in STOPWORDS:
            if not stop or not _CJK.fullmatch(stop):
                continue
            start = 0
            while True:
                index = run.find(stop, start)
                if index < 0:
                    break
                for position in range(index, index + len(stop)):
                    masked[position] = True
                start = index + 1
        if len(run) <= 4 and run not in STOPWORDS:
            add(run)
        if len(run) >= 2:
            for index in range(len(run) - 1):
                if masked[index] or masked[index + 1]:
                    continue
                add(run[index : index + 2])
        if len(terms) >= max_terms:
            break
    return terms[:max_terms]


def overlap_score(terms: list[str], text: str) -> int:
    """返回命中词数（加权：更长的词略权重大）。"""
    haystack = normalize(text)
    score = 0
    for term in terms:
        if term in haystack:
            score += 2 if len(term) >= 4 else 1
    return score


def cjk_bigrams(text: str) -> set[str]:
    lowered = normalize(text)
    grams: set[str] = set()
    for run in _CJK.findall(lowered):
        for index in range(len(run) - 1):
            grams.add(run[index : index + 2])
    return grams
