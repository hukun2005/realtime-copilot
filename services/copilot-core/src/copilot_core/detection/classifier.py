"""P4.2 / V2：可解释的本地规则问题检测与细粒度主题分类（不接在线 LLM）。

QuestionType 保持协议兼容的 7 类；额外用 ``QuestionTopic`` 给出面试主题细分，
并用 ``topic_confidence`` / ``language`` 表达置信度与语言，供回答策略选择使用。
分类错误不会丢弃原始问题：文本始终原样保留在 ``Detection.text``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .transcript import normalize_text


class QuestionType(StrEnum):
    TECHNICAL = "technical"
    PROJECT = "project"
    BEHAVIORAL = "behavioral"
    SCENARIO = "scenario"
    FOLLOW_UP = "follow_up"
    GENERAL = "general"
    STATEMENT = "statement"


class QuestionTopic(StrEnum):
    """面试问题主题（细粒度，不进入协议枚举）。"""

    TECHNICAL_KNOWLEDGE = "technical_knowledge"
    PROJECT_EXPERIENCE = "project_experience"
    PROJECT_ARCHITECTURE = "project_architecture"
    CODE_IMPLEMENTATION = "code_implementation"
    SYSTEM_DESIGN = "system_design"
    ALGORITHM = "algorithm"
    DATABASE = "database"
    NETWORK = "network"
    OPERATING_SYSTEM = "operating_system"
    HR = "hr"
    BEHAVIORAL = "behavioral"
    SCENARIO = "scenario"
    ENGLISH = "english"
    FOLLOW_UP = "follow_up"
    GENERAL = "general"


@dataclass(frozen=True)
class Detection:
    is_question: bool
    question_type: QuestionType
    confidence: float
    text: str
    normalized_text: str
    reason: str
    source: str
    segment_id: str
    topic: QuestionTopic = QuestionTopic.GENERAL
    topic_confidence: float = 0.0
    language: str = "zh"


TECHNICAL_TERMS = (
    "闭包", "事件循环", "响应式", "虚拟dom", "原型链", "垃圾回收", "内存泄漏",
    "性能", "缓存", "索引", "事务", "死锁", "线程", "进程", "幂等", "分布式",
    "微服务", "算法", "数据结构", "vue", "react", "typescript", "javascript",
    "python", "sql", "http", "tcp", "api", "pinia", "proxy", "跨域", "鉴权", "dom",
    "promise", "async", "await", "hooks", "组件", "状态管理", "webpack", "vite",
    "electron", "fastapi", "websocket", "redis", "mysql", "docker", "kubernetes",
    "java", "spring", "hashmap", "concurrenthashmap", "gil", "postgres", "postgresql",
    "mongodb", "node.js", "nodejs", "jvm", "gc", "线程池", "乐观锁", "悲观锁",
)
PROJECT_TERMS = (
    "项目", "实习", "经历", "负责", "技术选型", "架构", "难点", "挑战", "上线",
    "团队", "需求", "迭代", "业务", "系统设计",
)
BEHAVIOR_TERMS = (
    "冲突", "压力", "沟通", "失败", "缺点", "优点", "职业规划", "离职", "加班",
    "同事", "领导", "复盘", "成长", "学习", "批评", "激励", "冒险", "离开",
)
HR_TERMS = (
    "自我介绍", "自我评价", "为什么选择我们", "为什么应聘", "薪资", "期望薪资",
    "离职原因", "入职时间", "职业规划", "职业目标", "优点和缺点", "最大的缺点",
    "最大的优点", "兴趣爱好", "你还有什么问题", "为什么离开", "为什么离职",
    "对我们公司",
)
SCENARIO_MARKERS = ("如果", "假如", "让你", "设计一个", "你会怎么做", "如何设计", "怎么设计")
FOLLOWUP_MARKERS = (
    "那如果", "那", "然后呢", "还有呢", "还有", "具体", "展开", "刚才", "你说的",
    "它和", "这个",
)
QUESTION_MARKERS = ("?", "？", "吗", "呢", "什么", "如何", "怎么", "为什么", "哪", "是否", "能不能", "可不可以")
IMPERATIVE = (
    "请介绍", "介绍一下", "解释", "说说", "谈谈", "讲一下", "描述", "展开说说",
    "具体说说", "手写", "写一个", "实现一个", "手撕", "实现一下",
    "请分享", "分享一下", "分享一次", "分享一个", "举个例子", "举例说明", "讲讲", "说一下",
)
QUESTION_MARKERS_EN = re.compile(
    r"\b(what|how|why|when|where|which|who|whom|whose|can|could|would|should|do|does|did|"
    r"is|are|was|were|will|have|has|explain|describe|tell\s+me|tell\s+us|walk\s+me\s+through|"
    r"talk\s+about|introduce|compare|difference|define)\b",
    re.I,
)

TOPIC_TERMS: tuple[tuple[QuestionTopic, tuple[str, ...]], ...] = (
    (
        QuestionTopic.SYSTEM_DESIGN,
        (
            "系统设计", "架构设计", "高并发", "高可用", "秒杀", "限流", "熔断",
            "负载均衡", "消息队列", "缓存一致性", "如何设计一个", "如何设计", "怎么设计",
            "设计一个", "分布式系统", "微服务架构", "cap", "一致性哈希",
        ),
    ),
    (
        QuestionTopic.ALGORITHM,
        (
            "算法", "时间复杂度", "空间复杂度", "排序", "二分", "动态规划", "链表",
            "二叉树", "哈希表", "图论", "递归", "回溯", "贪心", "leetcode", "快排",
            "归并", "堆排序", "广度优先", "深度优先", "滑动窗口", "双指针",
        ),
    ),
    (
        QuestionTopic.DATABASE,
        (
            "数据库", "索引", "事务", "隔离级别", "慢查询", "分库分表", "mysql",
            "redis", "sql", "mongodb", "postgres", "sqlite", "主从复制", "持久化",
            "缓存穿透", "缓存雪崩", "缓存击穿", "mvcc", "脏读", "幻读", "b+树",
        ),
    ),
    (
        QuestionTopic.NETWORK,
        (
            "网络", "tcp", "udp", "http", "https", "三次握手", "四次挥手", "跨域",
            "dns", "cdn", "websocket", "socket", "tls", "ssl", "keep-alive",
            "长连接", "短连接", "restful", "grpc",
        ),
    ),
    (
        QuestionTopic.OPERATING_SYSTEM,
        (
            "操作系统", "进程", "线程", "协程", "死锁", "虚拟内存", "内存管理",
            "页面置换", "调度算法", "文件系统", "linux", "上下文切换", "用户态", "内核态",
        ),
    ),
    (
        QuestionTopic.CODE_IMPLEMENTATION,
        (
            "手写", "代码实现", "写一个", "实现一个", "深拷贝", "浅拷贝", "防抖",
            "节流", "promise", "闭包", "函数实现", "代码", "手撕", "实现一下",
        ),
    ),
    (
        QuestionTopic.PROJECT_ARCHITECTURE,
        (
            "项目架构", "整体架构", "架构", "模块划分", "分层", "技术选型",
            "状态管理", "数据流", "目录结构", "整体设计", "模块设计",
        ),
    ),
    (
        QuestionTopic.HR,
        HR_TERMS,
    ),
    (
        QuestionTopic.BEHAVIORAL,
        BEHAVIOR_TERMS,
    ),
)


def normalize_for_detection(text: str) -> str:
    return re.sub(r"\s+", " ", normalize_text(text)).strip()


def _has_any(text: str, terms: tuple[str, ...]) -> str | None:
    for term in terms:
        if term in text:
            return term
    return None


def detect_language(text: str) -> str:
    """粗略判断问题语言：以拉丁字母为主视为英文，中英混合保留中文。"""
    cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
    latin = sum(1 for char in text if char.isascii() and char.isalpha())
    if latin >= 2 and cjk == 0:
        return "en"
    if latin >= 6 and latin > cjk * 2:
        return "en"
    return "zh"


def _topic_match(normalized: str) -> tuple[QuestionTopic, str | None]:
    for topic, terms in TOPIC_TERMS:
        matched = _has_any(normalized, terms)
        if matched is not None:
            return topic, matched
    return QuestionTopic.GENERAL, None


def detect_question(
    *,
    text: str,
    source: str,
    segment_id: str,
    has_context: bool = False,
) -> Detection:
    normalized = normalize_for_detection(text)
    language = detect_language(text)
    if not normalized:
        return Detection(
            False,
            QuestionType.STATEMENT,
            0.0,
            text,
            normalized,
            "empty text",
            source,
            segment_id,
            QuestionTopic.GENERAL,
            0.0,
            language,
        )

    question_mark = "?" in text or "？" in text
    marker = _has_any(normalized, QUESTION_MARKERS)
    imperative = _has_any(normalized, IMPERATIVE)
    english_match = QUESTION_MARKERS_EN.search(text) if language == "en" else None
    follow_marker = _has_any(normalized, FOLLOWUP_MARKERS) if has_context else None
    technical = _has_any(normalized, TECHNICAL_TERMS)
    project = _has_any(normalized, PROJECT_TERMS)
    behavioral = _has_any(normalized, BEHAVIOR_TERMS)
    hr = _has_any(normalized, HR_TERMS)
    scenario = _has_any(normalized, SCENARIO_MARKERS)
    topic, topic_term = _topic_match(normalized)

    is_question = bool(question_mark or marker or imperative or english_match)
    if not is_question:
        return Detection(
            False,
            QuestionType.STATEMENT,
            0.15,
            text,
            normalized,
            "no question marker or interrogative",
            source,
            segment_id,
            QuestionTopic.GENERAL,
            0.0,
            language,
        )

    if follow_marker and has_context:
        qtype = QuestionType.FOLLOW_UP
        topic = QuestionTopic.FOLLOW_UP
        reason = f"follow-up marker: {follow_marker}"
        topic_confidence = 0.85
    elif scenario or topic is QuestionTopic.SYSTEM_DESIGN:
        qtype = QuestionType.SCENARIO
        if topic is QuestionTopic.GENERAL:
            topic = QuestionTopic.SYSTEM_DESIGN
        reason = f"scenario marker: {scenario or topic_term}"
        topic_confidence = 0.85
    elif hr or topic is QuestionTopic.HR or behavioral:
        qtype = QuestionType.BEHAVIORAL
        if topic is QuestionTopic.GENERAL:
            topic = QuestionTopic.HR if hr else QuestionTopic.BEHAVIORAL
        reason = f"behavioral term: {hr or behavioral or topic_term}"
        topic_confidence = 0.85
    elif project or topic in (QuestionTopic.PROJECT_ARCHITECTURE, QuestionTopic.PROJECT_EXPERIENCE):
        qtype = QuestionType.PROJECT
        if project:
            # 明确提到“项目/实习/负责”等经历词时，主题归为项目经历/架构，而不是被技术词抢走。
            topic = (
                QuestionTopic.PROJECT_ARCHITECTURE
                if _has_any(normalized, ("架构", "技术选型", "模块", "分层", "数据流")) is not None
                else QuestionTopic.PROJECT_EXPERIENCE
            )
        elif topic is QuestionTopic.GENERAL:
            topic = QuestionTopic.PROJECT_EXPERIENCE
        reason = f"project term: {project or topic_term}"
        topic_confidence = 0.85
    elif technical or topic is not QuestionTopic.GENERAL:
        qtype = QuestionType.TECHNICAL
        if topic is QuestionTopic.GENERAL:
            topic = QuestionTopic.TECHNICAL_KNOWLEDGE
        reason = f"technical term: {technical or topic_term}"
        topic_confidence = 0.85 if topic_term else 0.7
    else:
        qtype = QuestionType.GENERAL
        reason = "question marker without domain term"
        topic_confidence = 0.4

    confidence = 0.62
    if question_mark:
        confidence += 0.15
    if marker:
        confidence += 0.1
    if imperative:
        confidence += 0.08
    if english_match:
        confidence += 0.1
    if technical or project or behavioral or scenario or hr or topic is not QuestionTopic.GENERAL:
        confidence += 0.05
    return Detection(
        True,
        qtype,
        round(min(confidence, 0.98), 2),
        text,
        normalized,
        reason,
        source,
        segment_id,
        topic,
        round(topic_confidence, 2),
        language,
    )
