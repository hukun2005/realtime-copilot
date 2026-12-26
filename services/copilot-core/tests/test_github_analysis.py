"""V2 阶段四：GitHub 仓库静态分析 → 知识库 → 个人资料代码证据 + REST API。"""

from __future__ import annotations

import base64
import json
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from copilot_core.github import (
    GitHubClient,
    GitHubError,
    GitHubStore,
    analyze_github_repository,
    parse_target,
)
from copilot_core.knowledge import KnowledgeStore, Provenance, build_profile
from copilot_core.resume import ResumeProject, ResumeStore
from copilot_core.storage import close, open_database

FILES: dict[str, str] = {
    "package.json": json.dumps({"dependencies": {"vue": "^3.4.0", "pinia": "^2.1.0"}}),
    "src/store/user.ts": "defineStore('user', {})\nexport function login() {}\n",
    "README.md": "# AI ERP\n基于 Vue3 + FastAPI 的进销存系统\n",
    ".env": "SECRET=should-never-be-fetched",
}
TREE = [
    {"type": "blob", "path": "README.md", "size": 100},
    {"type": "blob", "path": "package.json", "size": 100},
    {"type": "blob", "path": "src/store/user.ts", "size": 100},
    {"type": "blob", "path": ".env", "size": 10},
]


def handler(sha: str, files: dict[str, str], *, forbidden_paths: list[str] | None = None):
    forbidden = forbidden_paths if forbidden_paths is not None else []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/alice/erp":
            return httpx.Response(
                200,
                json={
                    "full_name": "alice/erp",
                    "private": False,
                    "description": "AI 进销存",
                    "language": "TypeScript",
                    "html_url": "https://github.com/alice/erp",
                    "default_branch": "main",
                    "pushed_at": "2026-11-01T00:00:00Z",
                    "stargazers_count": 2,
                },
            )
        if path == "/repos/alice/erp/commits/main":
            return httpx.Response(200, json={"sha": sha})
        if path == f"/repos/alice/erp/git/trees/{sha}":
            return httpx.Response(200, json={"tree": TREE, "truncated": False})
        if path.startswith("/repos/alice/erp/contents/"):
            relative = path.removeprefix("/repos/alice/erp/contents/")
            forbidden.append(relative)
            if relative not in files:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "size": len(files[relative]),
                    "content": base64.b64encode(files[relative].encode()).decode(),
                },
            )
        return httpx.Response(404)

    return respond


def seed_project(tmp_path: Path) -> tuple[Any, str]:
    connection = open_database(tmp_path / "gh.db")
    resumes = ResumeStore(connection)
    resume = resumes.create(name="张三", file_name="cv.docx", file_hash="h", raw_text="张三\n项目经历\nAI ERP")
    project = ResumeProject(
        id="rp_erp",
        resume_id=resume.id,
        project_name="AI ERP",
        description="AI 进销存系统",
        role="后端开发",
        tech_stack=["Vue3", "FastAPI"],
        source_location="L3",
    )
    resumes.add_project(resume.id, project)
    resumes.set_active(resume.id)
    return connection, project.id


def test_parse_target_variants() -> None:
    assert parse_target(full_name="alice/erp") == ("alice", "erp")
    assert parse_target(repo_url="https://github.com/alice/erp.git") == ("alice", "erp")
    assert parse_target(full_name="bad", repo_url="https://gitlab.com/a/b") is None


async def test_analyze_ingests_knowledge_and_profile_marks_code_inferred(tmp_path: Path) -> None:
    connection, project_id = seed_project(tmp_path)
    try:
        fetched: list[str] = []
        client = GitHubClient(transport=httpx.MockTransport(handler("sha1", FILES, forbidden_paths=fetched)))
        try:
            result = await analyze_github_repository(
                client=client,
                connection=connection,
                project_id=project_id,
                repo_url="https://github.com/alice/erp",
            )
        finally:
            await client.close()

        assert result["fullName"] == "alice/erp"
        assert result["commitSha"] == "sha1"
        assert result["partial"] is False
        assert result["facts"]["fileCount"] == 3
        assert {"TypeScript", "pinia", "vue"} <= set(result["facts"]["techStack"])
        assert result["facts"]["symbolCount"] >= 2
        assert "个人职责与贡献" in result["needsUserConfirmation"]
        assert result["knowledge"]["added"] >= 3
        assert ".env" not in fetched  # 敏感文件不下载

        links = GitHubStore(connection).links(project_id)
        assert links and links[0]["state"] == "READY"
        assert links[0]["commit_sha"] == "sha1"

        store = KnowledgeStore(connection)
        hits = store.search_hybrid("user store login", limit=5)
        assert any(hit["file_path"] == "src/store/user.ts" and hit["source_type"] == "analysis" for hit in hits)
        summary = [hit for hit in store.search_hybrid("AI ERP 技术栈", limit=10) if hit["symbol_name"] == "repository_overview"]
        assert summary and "技术栈" in str(summary[0]["content"])

        profile = build_profile(connection)
        assert profile is not None
        code_items = [item for item in profile.projects[0].evidence if item.provenance is Provenance.CODE_INFERRED]
        assert any("GitHub 仓库 alice/erp" in item.content for item in code_items)
        assert any("src/store/user.ts" in item.content for item in code_items)
    finally:
        close(connection)


async def test_reanalysis_replaces_old_commit_chunks(tmp_path: Path) -> None:
    connection, project_id = seed_project(tmp_path)
    try:
        first = GitHubClient(transport=httpx.MockTransport(handler("sha1", FILES)))
        try:
            await analyze_github_repository(
                client=first, connection=connection, project_id=project_id, full_name="alice/erp"
            )
        finally:
            await first.close()
        old_count = connection.execute(
            "SELECT COUNT(*) FROM knowledge_chunks WHERE source_type = 'analysis'"
        ).fetchone()[0]
        assert old_count > 0

        new_files = dict(FILES)
        new_files["src/store/user.ts"] = "defineStore('user', { state: () => ({ token: '' }) })\n"
        second = GitHubClient(transport=httpx.MockTransport(handler("sha2", new_files)))
        try:
            result = await analyze_github_repository(
                client=second, connection=connection, project_id=project_id, full_name="alice/erp"
            )
        finally:
            await second.close()

        assert result["knowledge"]["removedOld"] == old_count
        rows = connection.execute(
            "SELECT commit_sha FROM knowledge_chunks WHERE source_type = 'analysis'"
        ).fetchall()
        assert rows and {row["commit_sha"] for row in rows} == {"sha2"}
        links = GitHubStore(connection).links(project_id)
        assert links[0]["commit_sha"] == "sha2"
    finally:
        close(connection)


def docx_bytes() -> bytes:
    from docx import Document

    document = Document()
    document.add_paragraph("张三")
    document.add_heading("项目经历", level=1)
    document.add_paragraph("AI ERP 2025.01-2025.06")
    document.add_paragraph("- 使用 Vue3、FastAPI 开发")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_github_api_requires_token(client, token: str, monkeypatch) -> None:
    assert client.get("/api/github/links", params={"project_id": "rp_1"}).status_code == 401
    assert client.post("/api/github/analyze", json={}).status_code == 401
    monkeypatch.setattr(
        "copilot_core.app.GitHubClient",
        lambda token=None: GitHubClient(transport=httpx.MockTransport(handler("sha1", FILES))),
    )
    headers = {"X-Copilot-Token": token}
    response = client.post("/api/github/analyze", headers=headers, json={"projectId": "rp_1", "fullName": "alice/erp"})
    assert response.status_code == 404
    assert response.json()["detail"] == "project_not_found"
    assert (
        client.post("/api/github/analyze", headers=headers, json={"projectId": "rp_1", "repoUrl": "x"}).status_code
        == 400
    )
    assert client.get("/api/github/links", headers=headers, params={"project_id": "rp_1"}).json() == {"items": []}


def test_github_api_links_and_analyze_flow(client, token: str, monkeypatch) -> None:
    headers = {"X-Copilot-Token": token}
    upload = client.post(
        "/api/resumes",
        headers=headers,
        files={
            "file": (
                "resume.docx",
                docx_bytes(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert upload.status_code == 200, upload.text
    resume = upload.json()
    project_id = resume["projects"][0]["id"]

    monkeypatch.setattr(
        "copilot_core.app.GitHubClient",
        lambda token=None: GitHubClient(transport=httpx.MockTransport(handler("sha1", FILES))),
    )
    linked = client.post(
        "/api/github/links",
        headers=headers,
        json={"projectId": project_id, "repoUrl": "https://github.com/alice/erp"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["links"][0]["state"] == "DISCOVERED"

    analyzed = client.post(
        "/api/github/analyze",
        headers=headers,
        json={"projectId": project_id, "fullName": "alice/erp"},
    )
    assert analyzed.status_code == 200, analyzed.text
    body = analyzed.json()
    assert body["commitSha"] == "sha1"
    assert body["facts"]["techStack"]
    assert "个人职责与贡献" in body["needsUserConfirmation"]

    links = client.get("/api/github/links", headers=headers, params={"project_id": project_id}).json()["items"]
    assert links[0]["state"] == "READY"

    # GitHub 404 → 502 且返回错误码
    monkeypatch.setattr(
        "copilot_core.app.GitHubClient",
        lambda token=None: GitHubClient(transport=httpx.MockTransport(lambda _request: httpx.Response(404))),
    )
    failed = client.post(
        "/api/github/analyze",
        headers=headers,
        json={"projectId": project_id, "fullName": "alice/missing"},
    )
    assert failed.status_code == 502
    assert failed.json()["detail"] == "not_found"
    assert isinstance(GitHubError("not_found"), Exception)
