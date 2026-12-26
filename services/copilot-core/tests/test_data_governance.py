"""V2 阶段八：用户数据导出与一键清空（安全与数据治理）。"""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

from copilot_core.knowledge import KnowledgeChunk, KnowledgeStore
from docx import Document
from fastapi.testclient import TestClient


def _docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("张三")
    document.add_paragraph("本科 计算机科学")
    document.add_heading("项目经历", level=1)
    document.add_paragraph("智能面试助手 2025.01-2025.06")
    document.add_paragraph("- 使用 Vue3、TypeScript 开发")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _upload(client: TestClient, token: str) -> dict:
    response = client.post(
        "/api/resumes",
        headers={"X-Copilot-Token": token},
        files={
            "file": (
                "resume.docx",
                _docx_bytes(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_data_endpoints_require_token(client: TestClient) -> None:
    assert client.get("/api/data/export").status_code == 401
    assert client.delete("/api/data").status_code == 401
    assert client.delete("/api/data?confirm=true").status_code == 401


def test_export_and_delete_all_user_data(client: TestClient, token: str, data_dir: Path) -> None:
    headers = {"X-Copilot-Token": token}
    resume = _upload(client, token)
    assert client.post(f"/api/resumes/{resume['id']}/activate", headers=headers).status_code == 200
    project_id = resume["projects"][0]["id"]
    KnowledgeStore(client.app.state.db).add(
        KnowledgeChunk(
            chunk_id="kc_gov",
            project_id=project_id,
            repository_id="repo_gov",
            commit_sha="abc",
            source_type="resume",
            file_path="cv.docx",
            language="zh",
            symbol_name="project",
            start_line=1,
            end_line=2,
            content="智能面试助手 使用 Vue3 和 TypeScript 开发",
        )
    )

    # 导出：包含个人数据，不含任何密钥字段
    exported = client.get("/api/data/export", headers=headers)
    assert exported.status_code == 200
    body = exported.json()
    assert body["version"] == 1
    assert len(body["resumes"]) == 1 and body["resumes"][0]["name"] == "张三"
    assert any(item["chunk_id"] == "kc_gov" for item in body["knowledge"])
    assert body["profile"]["name"] == "张三"
    raw = json.dumps(body, ensure_ascii=False).lower()
    assert "apikey" not in raw and "api_key" not in raw and "deepseek_api_key" not in raw

    # 清空必须显式确认
    refused = client.delete("/api/data", headers=headers)
    assert refused.status_code == 400
    assert refused.json()["detail"] == "confirm_required"
    assert client.get("/api/data/export", headers=headers).json()["resumes"]

    cleared = client.delete("/api/data?confirm=true", headers=headers)
    assert cleared.status_code == 200, cleared.text
    result = cleared.json()
    assert result["deleted"]["resumes"] >= 1
    assert result["deleted"]["resume_projects"] >= 1
    assert result["deleted"]["knowledge_chunks"] >= 1
    assert result["filesRemoved"] >= 1
    assert list((data_dir / "resumes").glob("*")) == []

    after = client.get("/api/data/export", headers=headers).json()
    assert after["resumes"] == []
    assert after["knowledge"] == []
    assert after["profile"] is None
    assert client.get("/api/profile", headers=headers).status_code == 404
