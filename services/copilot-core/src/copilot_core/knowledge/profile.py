"""V2：统一个人资料知识模型（简历 / 用户确认 / GitHub 代码推断 / 通用知识分层）。

所有条目都带 ``provenance`` 来源标记，回答 Prompt 可据此区分：
- RESUME：简历原文提取；
- USER_CONFIRMED：用户手动编辑或确认过的项目；
- CODE_INFERRED：从 GitHub 仓库/静态分析推断（不等于用户亲自完成）；
- TECHNICAL：通用技术知识（不进入个人资料）。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from enum import StrEnum

from ..github import GitHubStore
from ..resume import ResumeStore
from ..resume.parser import TECH_TERMS
from .text import overlap_score, query_terms

_BASIC_INFO_KEYWORDS = (
    "本科", "硕士", "博士", "研究生", "大学", "学院", "专业", "学历", "教育",
    "证书", "工作经历", "实习", "求职", "方向", "gpa", "电话", "邮箱", "技能",
)
_LINE_PREFIX = re.compile(r"^\[(page|para) \d+\]\s*")
_SKILL_SPLIT = re.compile(r"[,，、/|；;]+")


class Provenance(StrEnum):
    RESUME = "resume"
    USER_CONFIRMED = "user_confirmed"
    CODE_INFERRED = "code_inferred"
    TECHNICAL = "technical"


PROVENANCE_LABEL = {
    Provenance.RESUME: "简历",
    Provenance.USER_CONFIRMED: "用户确认",
    Provenance.CODE_INFERRED: "代码推断",
    Provenance.TECHNICAL: "通用知识",
}


@dataclass(frozen=True)
class ProfileEvidence:
    content: str
    provenance: Provenance
    project_id: str = ""
    project_name: str = ""
    source: str = ""
    confidence: float = 0.5

    def to_dict(self) -> dict[str, object]:
        return {
            "content": self.content,
            "provenance": self.provenance.value,
            "label": PROVENANCE_LABEL[self.provenance],
            "projectId": self.project_id,
            "projectName": self.project_name,
            "source": self.source,
            "confidence": self.confidence,
        }


@dataclass
class ProfileProject:
    id: str
    name: str
    role: str
    description: str
    tech_stack: list[str]
    achievements: list[str]
    github_urls: list[str]
    user_confirmed: bool
    confidence: float
    repositories: list[dict[str, object]] = field(default_factory=list)
    evidence: list[ProfileEvidence] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "role": self.role,
            "description": self.description,
            "techStack": self.tech_stack,
            "achievements": self.achievements,
            "githubUrls": self.github_urls,
            "userConfirmed": self.user_confirmed,
            "confidence": self.confidence,
            "repositories": self.repositories,
            "evidence": [item.to_dict() for item in self.evidence],
        }


@dataclass
class PersonalProfile:
    resume_id: str
    name: str
    skills: list[str]
    basic_info: list[str]
    projects: list[ProfileProject]
    evidence: list[ProfileEvidence]

    def summarize(self, *, max_chars: int = 600) -> str:
        parts = [f"姓名：{self.name}"]
        if self.skills:
            parts.append("技能：" + ", ".join(self.skills[:15]))
        if self.projects:
            projects = "；".join(
                f"{item.name}（{item.role or '角色未写明'}；{', '.join(item.tech_stack[:6]) or '技术栈未写明'}）"
                for item in self.projects[:5]
            )
            parts.append("项目：" + projects)
        return "；".join(parts)[:max_chars]

    def evidence_for(self, question_text: str, *, limit: int = 6) -> list[ProfileEvidence]:
        """按问题相关度挑选个人证据；无相关词时返回空（不硬塞全部资料）。"""
        terms = query_terms(question_text)
        lowered = question_text.lower()
        scored: list[tuple[int, float, int, ProfileEvidence]] = []
        for index, item in enumerate(self.evidence):
            haystack = f"{item.content} {item.project_name}".lower()
            score = overlap_score(terms, haystack)
            if item.project_name and item.project_name.lower() in lowered:
                score += 6
            if score <= 0:
                continue
            scored.append((score, item.confidence, -index, item))
        scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
        return [row[3] for row in scored[:limit]]

    def to_dict(self) -> dict[str, object]:
        return {
            "resumeId": self.resume_id,
            "name": self.name,
            "summary": self.summarize(),
            "skills": self.skills,
            "basicInfo": self.basic_info,
            "projects": [item.to_dict() for item in self.projects],
            "evidence": [item.to_dict() for item in self.evidence],
        }


def build_profile(connection: sqlite3.Connection) -> PersonalProfile | None:
    """从当前激活简历 + 项目 + GitHub 关联 + 分析知识块构建个人资料模型。"""
    resume = ResumeStore(connection).active()
    if resume is None:
        return None
    github = GitHubStore(connection)
    skills: list[str] = []
    evidence: list[ProfileEvidence] = []
    basic_info = _basic_info(resume.raw_text)
    for line in basic_info:
        evidence.append(
            ProfileEvidence(
                content=line,
                provenance=Provenance.RESUME,
                source=f"resume:{resume.id}",
                confidence=0.7,
            )
        )
    for skill in _skills(resume.raw_text, resume.projects):
        if skill not in skills:
            skills.append(skill)

    projects: list[ProfileProject] = []
    for project in resume.projects:
        provenance = Provenance.USER_CONFIRMED if project.user_confirmed else Provenance.RESUME
        repositories = github.links(project.id)
        parts = [f"项目：{project.project_name}"]
        if project.role:
            parts.append(f"角色：{project.role}")
        if project.tech_stack:
            parts.append("技术栈：" + ", ".join(project.tech_stack))
        if project.description:
            parts.append(f"描述：{project.description[:400]}")
        if project.achievements:
            parts.append("成果：" + "；".join(project.achievements)[:300])
        project_evidence: list[ProfileEvidence] = [
            ProfileEvidence(
                content="；".join(parts),
                provenance=provenance,
                project_id=project.id,
                project_name=project.project_name,
                source=f"resume:{resume.id}:{project.source_location}",
                confidence=project.confidence,
            )
        ]
        for repo in repositories:
            full_name = str(repo.get("full_name") or "")
            language = str(repo.get("language") or "未知语言")
            description = str(repo.get("description") or "")
            project_evidence.append(
                ProfileEvidence(
                    content=(
                        f"GitHub 仓库 {full_name}（{language}，关联状态 {repo.get('state')}）"
                        + (f"：{description[:200]}" if description else "")
                    ),
                    provenance=Provenance.CODE_INFERRED,
                    project_id=project.id,
                    project_name=project.project_name,
                    source=str(repo.get("html_url") or ""),
                    confidence=0.6,
                )
            )
        project_evidence.extend(_code_evidence(connection, project.id, project.project_name))
        evidence.extend(project_evidence)
        projects.append(
            ProfileProject(
                id=project.id,
                name=project.project_name,
                role=project.role,
                description=project.description,
                tech_stack=list(project.tech_stack),
                achievements=list(project.achievements),
                github_urls=list(project.github_urls),
                user_confirmed=project.user_confirmed,
                confidence=project.confidence,
                repositories=repositories,
                evidence=project_evidence,
            )
        )
    return PersonalProfile(
        resume_id=resume.id,
        name=resume.name,
        skills=skills,
        basic_info=basic_info,
        projects=projects,
        evidence=evidence,
    )


def _basic_info(raw_text: str) -> list[str]:
    lines: list[str] = []
    for raw in raw_text.splitlines():
        line = _LINE_PREFIX.sub("", raw).strip()
        if not line or len(line) > 140 or line in lines:
            continue
        lowered = line.lower()
        if any(keyword in lowered for keyword in _BASIC_INFO_KEYWORDS):
            lines.append(line)
        if len(lines) >= 10:
            break
    return lines


def _skills(raw_text: str, projects: list[object]) -> list[str]:
    skills: list[str] = []
    for project in projects:
        for item in getattr(project, "tech_stack", []):
            if item and item not in skills:
                skills.append(item)
    lowered = raw_text.lower()
    for term in TECH_TERMS:
        if term.lower() in lowered and term not in skills:
            skills.append(term)
    # “技能/专业技能” 段落里的逗号分隔词
    for raw in raw_text.splitlines():
        line = _LINE_PREFIX.sub("", raw).strip()
        if not any(keyword in line for keyword in ("技能", "技术栈", "skills")):
            continue
        for token in _SKILL_SPLIT.split(line):
            token = token.strip()
            if 2 <= len(token) <= 24 and token not in skills:
                skills.append(token)
    return skills[:40]


def _code_evidence(connection: sqlite3.Connection, project_id: str, project_name: str) -> list[ProfileEvidence]:
    rows = connection.execute(
        """
        SELECT file_path, symbol_name, start_line, end_line, content
        FROM knowledge_chunks
        WHERE project_id = ? AND source_type IN ('analysis', 'repository')
        ORDER BY start_line LIMIT 40
        """,
        (project_id,),
    ).fetchall()
    items: list[ProfileEvidence] = []
    for row in rows:
        location = f"{row['file_path']}:{row['start_line']}-{row['end_line']}"
        items.append(
            ProfileEvidence(
                content=f"[{location}] {row['symbol_name']}: {str(row['content'])[:400]}",
                provenance=Provenance.CODE_INFERRED,
                project_id=project_id,
                project_name=project_name,
                source=location,
                confidence=0.6,
            )
        )
    return items
