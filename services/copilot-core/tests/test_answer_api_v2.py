"""V2：个人资料 / 回答控制 REST API 与简历删除级联清理。"""

from __future__ import annotations

import hashlib
from io import BytesIO
from pathlib import Path

from copilot_core.knowledge import KnowledgeChunk, KnowledgeStore
from docx import Document
from fastapi.testclient import TestClient


def docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("张三")
    document.add_paragraph("本科 计算机科学")
    document.add_heading("项目经历", level=1)
    document.add_paragraph("智能面试助手 2025.01-2025.06")
    document.add_paragraph("- 使用 Vue3、TypeScript 开发")
    document.add_paragraph("- GitHub: https://github.com/example/repo")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def upload(client: TestClient, token: str, raw: bytes | None = None) -> dict:
    # V2.1：允许调用方传入同一份字节，避免重复生成 docx 时 ZIP 时间戳不同导致内容哈希不一致（CI 偶发失败）。
    payload = raw if raw is not None else docx_bytes()
    response = client.post(
        "/api/resumes",
        headers={"X-Copilot-Token": token},
        files={
            "file": (
                "resume.docx",
                payload,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_profile_api_and_user_confirmation(client: TestClient, token: str) -> None:
    headers = {"X-Copilot-Token": token}
    assert client.get("/api/profile", headers=headers).status_code == 404

    resume = upload(client, token)
    assert client.post(f"/api/resumes/{resume['id']}/activate", headers=headers).status_code == 200
    profile = client.get("/api/profile", headers=headers)
    assert profile.status_code == 200
    body = profile.json()
    assert body["name"] == "张三"
    assert body["projects"] and body["projects"][0]["userConfirmed"] is False
    assert any(item["provenance"] == "resume" for item in body["evidence"])

    project_id = resume["projects"][0]["id"]
    confirmed = client.post(f"/api/resume-projects/{project_id}/confirm", headers=headers)
    assert confirmed.status_code == 200
    assert confirmed.json()["user_confirmed"] is True
    assert client.post("/api/resume-projects/rp_missing/confirm", headers=headers).status_code == 404

    profile = client.get("/api/profile", headers=headers).json()
    provenances = {item["provenance"] for item in profile["projects"][0]["evidence"]}
    assert "user_confirmed" in provenances


def test_delete_resume_cascades_knowledge_and_file(
    client: TestClient, token: str, data_dir: Path
) -> None:
    headers = {"X-Copilot-Token": token}
    raw = docx_bytes()
    resume = upload(client, token, raw)
    project_id = resume["projects"][0]["id"]
    KnowledgeStore(client.app.state.db).add(  # type: ignore[attr-defined]
        KnowledgeChunk(
            chunk_id="kc_resume_1",
            project_id=project_id,
            repository_id="",
            commit_sha="",
            source_type="resume",
            file_path="",
            language="zh",
            symbol_name="",
            start_line=0,
            end_line=0,
            content="智能面试助手：使用 Vue3、TypeScript 开发。",
        )
    )
    directory = data_dir / "resumes"
    uploaded = directory / f"{hashlib.sha256(raw).hexdigest()[:16]}_resume.docx"
    assert uploaded.is_file()

    assert client.delete(f"/api/resumes/{resume['id']}", headers=headers).json() == {"deleted": True}
    rows = client.app.state.db.execute(  # type: ignore[attr-defined]
        "SELECT chunk_id FROM knowledge_chunks WHERE chunk_id = 'kc_resume_1'"
    ).fetchall()
    assert rows == []
    assert not uploaded.exists()
    assert list(directory.iterdir()) == []


def test_answer_apis_require_runtime_and_wire_stub(client: TestClient, token: str) -> None:
    headers = {"X-Copilot-Token": token}
    assert client.get("/api/answers", headers=headers).status_code == 503
    assert client.get("/api/answers/req_1", headers=headers).status_code == 503
    assert client.get("/api/answers/req_1", headers={}).status_code == 401

    class StubRuntime:
        def __init__(self) -> None:
            self.cancelled: list[str] = []
            self.regenerated: list[tuple[str, str | None]] = []

        def status(self, request_id: str):
            if request_id == "req_1":
                return {"requestId": "req_1", "state": "running", "quality": None}
            return None

        def history(self, session_id: str, *, limit: int = 10):
            return [{"requestId": "req_1", "question": "什么是闭包？", "answer": ""}][:limit]

        async def cancel(self, request_id: str) -> bool:
            self.cancelled.append(request_id)
            return True

        async def regenerate(self, request_id: str, *, answer_style: str | None = None):
            if request_id != "req_1":
                return None
            self.regenerated.append((request_id, answer_style))
            return "req_2"

    stub = StubRuntime()
    client.app.state.answer_runtime = stub  # type: ignore[attr-defined]
    assert client.get("/api/answers/req_1", headers=headers).json()["state"] == "running"
    assert client.get("/api/answers/req_missing", headers=headers).status_code == 404
    assert client.post("/api/answers/req_1/cancel", headers=headers).json() == {"cancelled": True}
    assert stub.cancelled == ["req_1"]
    assert client.post("/api/answers/req_missing/cancel", headers=headers).status_code == 404

    regenerated = client.post(
        "/api/answers/req_1/regenerate", headers=headers, json={"style": "concise"}
    )
    assert regenerated.status_code == 200
    assert regenerated.json() == {"requestId": "req_2"}
    assert stub.regenerated == [("req_1", "concise")]
    assert (
        client.post("/api/answers/req_1/regenerate", headers=headers, json={"style": "nope"}).status_code
        == 400
    )
    assert client.post("/api/answers/req_missing/regenerate", headers=headers).status_code == 404

    history = client.get("/api/answers", params={"sessionId": "s1"}, headers=headers)
    assert history.status_code == 200
    assert history.json()["items"][0]["requestId"] == "req_1"
