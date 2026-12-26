"""V2：GitHub 仓库静态分析编排。

流程：仓库元数据 → commit sha → git tree → 安全文件筛选 → 读取文本 → 静态符号分析
→ 保存快照/报告 → 写入知识库（旧仓库知识块先清理）→ 关联状态 READY。

边界：只读公开仓库元数据与文件文本，不执行代码、不下载敏感文件；返回结果显式区分
「代码事实」「模型/规则推断」「需要用户确认的个人贡献」，不把仓库代码默认当作用户本人完成。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..codeintel import CodeIntelStore, analyze_repository, select_files
from .client import GitHubClient, parse_github_url
from .store import GitHubStore


def parse_target(*, full_name: str | None = None, repo_url: str | None = None) -> tuple[str, str] | None:
    """从 ``fullName`` 或 GitHub URL 解析 ``(owner, repo)``。"""
    if full_name:
        parts = full_name.strip().strip("/").split("/")
        if len(parts) == 2 and all(parts):
            return parts[0], parts[1].removesuffix(".git")
    if repo_url:
        return parse_github_url(repo_url)
    return None


def project_exists(connection: sqlite3.Connection, project_id: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM resume_projects WHERE id = ?", (project_id,)
    ).fetchone()
    return row is not None


async def analyze_github_repository(
    *,
    client: GitHubClient,
    connection: sqlite3.Connection,
    project_id: str,
    full_name: str | None = None,
    repo_url: str | None = None,
    ref: str | None = None,
    max_files: int = 60,
    max_total_bytes: int = 2_000_000,
) -> dict[str, Any]:
    """分析一个 GitHub 仓库并把代码证据写入知识库。"""
    # 延迟导入：knowledge.profile 依赖 github.store，避免模块级循环导入。
    from ..knowledge import KnowledgeStore, analysis_summary_chunk, chunks_from_report

    target = parse_target(full_name=full_name, repo_url=repo_url)
    if target is None:
        raise ValueError("invalid_repository")
    if not project_exists(connection, project_id):
        raise LookupError("project_not_found")
    owner, name = target
    repository = await client.get_repo(owner, name)
    revision = ref or repository.default_branch
    commit_sha = await client.get_commit_sha(owner, name, revision)
    tree, tree_truncated = await client.get_tree(owner, name, commit_sha)
    scan = select_files(tree, tree_truncated=tree_truncated)

    files: dict[str, str] = {}
    total_bytes = 0
    for item in scan.files[:max_files]:
        text = await client.get_file_text(owner, name, item.path, commit_sha)
        if text is None:
            continue
        encoded = len(text.encode("utf-8"))
        if total_bytes + encoded > max_total_bytes:
            break
        total_bytes += encoded
        files[item.path] = text

    report = analyze_repository(
        repository=repository.full_name,
        commit_sha=commit_sha,
        files=files,
        partial=scan.truncated or len(files) < len(scan.files),
    )

    codeintel = CodeIntelStore(connection)
    github_store = GitHubStore(connection)
    repo_id = github_store.upsert_repository(repository)
    github_store.set_commit_sha(repo_id, commit_sha)
    codeintel.save_snapshot(
        repository_id=repo_id,
        commit_sha=commit_sha,
        partial=report.partial,
        file_count=len(files),
    )
    report_id = codeintel.save_report(repository_id=repo_id, report=report)
    github_store.link(
        project_id=project_id,
        repository_id=repo_id,
        score=1.0,
        reason="manual_analysis",
        state="READY",
    )

    knowledge = KnowledgeStore(connection)
    removed = knowledge.delete_by_repository(repo_id)
    chunks = [
        *chunks_from_report(report, project_id=project_id, repository_id=repo_id),
        analysis_summary_chunk(report, project_id=project_id, repository_id=repo_id),
    ]
    added = sum(1 for chunk in chunks if knowledge.add(chunk))

    facts: dict[str, Any] = {
        "repository": report.repository,
        "commitSha": commit_sha,
        "techStack": report.tech_stack,
        "fileCount": len(files),
        "symbolCount": len(report.symbols),
        "apiRouteCount": len(report.api_routes),
        "modelCount": len(report.models),
        "structure": report.structure[:20],
        "apiRoutes": report.api_routes[:30],
    }
    inferences: dict[str, str] = {
        "overview": report.overview,
        "architecture": report.sections.get("architecture", "UNKNOWN"),
        "interviewQuestions": report.sections.get("interview_questions", "UNKNOWN"),
        "choices": report.sections.get("choices", "INFERENCE"),
    }
    return {
        "repositoryId": repo_id,
        "reportId": report_id,
        "fullName": report.repository,
        "commitSha": commit_sha,
        "partial": report.partial,
        "facts": facts,
        "inferences": inferences,
        "needsUserConfirmation": ["个人职责与贡献", "技术选型原因", "性能数据与成果"],
        "limitations": report.limitations,
        "knowledge": {"added": added, "removedOld": removed},
    }
