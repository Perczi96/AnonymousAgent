from __future__ import annotations

import asyncio
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from nanomuse.schema import Message

from app import session_persist
from app.nemo_session import auto_complete_plan_on_clean_final


STAMP = datetime(2026, 12, 5, 2, 45, 12).timestamp()
NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d+)?$")


def test_clean_plan_completion_closes_pending_in_progress_and_retry_only():
    plan = [
        {"id": "1", "status": "pending"},
        {"id": "2", "status": "in_progress"},
        {"id": "3", "status": "retry"},
        {"id": "4", "status": "failed"},
        {"id": "5", "status": "skipped"},
        {"id": "6", "status": "done"},
    ]
    assert auto_complete_plan_on_clean_final(plan, "Gotowe.") is True
    assert [step["status"] for step in plan] == ["done", "done", "done", "failed", "skipped", "done"]


@pytest.mark.parametrize("flags", [
    {"interrupted": True},
    {"stopped": True},
    {"error": True},
    {"final_text": ""},
])
def test_plan_is_not_closed_after_interruption_stop_error_or_empty_final(flags):
    plan = [{"id": "1", "status": "in_progress"}]
    final_text = flags.pop("final_text", "Gotowe.")
    assert auto_complete_plan_on_clean_final(plan, final_text, **flags) is False
    assert plan[0]["status"] == "in_progress"


def test_text_and_successful_terminate_paths_both_finalize_plan_but_stop_does_not():
    src = Path("app/nemo_session.py").read_text(encoding="utf-8")
    assert "if auto_complete_plan_on_clean_final(self.plan, final_text, interrupted=self.interrupted, stopped=_cancelled())" in src
    terminate_block = src[src.index('if getattr(result, "stop", False) or name == "terminate":'):]
    terminate_block = terminate_block[:terminate_block.index("if replan_after_takeover:")]
    assert 'name == "terminate" and bool(getattr(result, "ok", False))' in terminate_block
    assert "auto_complete_plan_on_clean_final(self.plan, clean_text, interrupted=False, stopped=False)" in terminate_block
    cancel_block = src[src.index("if _cancelled():", src.index("for tc_index, tc in enumerate(tool_calls):")):]
    cancel_block = cancel_block[:cancel_block.index("name = getattr(tc, \"name\"")]
    assert "auto_complete_plan_on_clean_final" not in cancel_block


def test_plan_title_renderer_does_not_duplicate_plan_prefix():
    src = Path("app/static/nemo_addons.js").read_text(encoding="utf-8")
    match = re.search(r"function formatPlanHeading\(value\)\s*\{.*?\n  \}", src, re.S)
    assert match, "formatPlanHeading helper missing"
    js = match.group(0) + "\nconsole.log(JSON.stringify(['Plan','Plan: Plan','','Strona WWW','Plan: Strona WWW'].map(formatPlanHeading)));"
    result = subprocess.run(["node", "-e", js], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == ["Plan", "Plan", "Plan", "Plan: Strona WWW", "Plan: Strona WWW"]
    assert "$('#nemo-plan-title').textContent = formatPlanHeading(state.plan.title);" in src


def test_workspace_names_are_local_timestamp_safe_and_collision_resistant(tmp_path):
    first = session_persist.resolve_workspace_path(tmp_path, "session-a", create=True, allocate=True, created_at=STAMP)
    second = session_persist.resolve_workspace_path(tmp_path, "session-b", create=True, allocate=True, created_at=STAMP)
    assert NAME_RE.fullmatch(first.name)
    assert NAME_RE.fullmatch(second.name)
    assert ":" not in first.name + second.name
    assert first.name == "2026-12-05_02-45-12"
    assert second.name == "2026-12-05_02-45-12_2"
    assert first != second
    assert first.parent == second.parent == (tmp_path / "workspace" / "sessions").resolve()


def test_workspace_name_is_persisted_and_old_session_without_field_keeps_hash_folder(tmp_path):
    workspace = session_persist.resolve_workspace_path(tmp_path, "persist-session", create=True, allocate=True, created_at=STAMP)
    session = SimpleNamespace(
        session_id="persist-session", workspace=workspace, workspace_dir_name=workspace.name,
        created_at=STAMP, updated_at=STAMP, messages=[], archived_messages=[],
        title="Test", plan=[], attachments=[], app_settings={}, llm_config={},
    )
    session_persist.save_session(tmp_path, session)
    data = session_persist.load_session_data(tmp_path, "persist-session")
    assert data["workspace_dir_name"] == workspace.name
    assert session_persist.resolve_workspace_path(tmp_path, "persist-session", data["workspace_dir_name"]) == workspace

    legacy_id = "56eebe29d94c"
    legacy = tmp_path / "workspace" / "sessions" / legacy_id
    legacy.mkdir(parents=True)
    (tmp_path / "data" / "sessions" / f"{legacy_id}.json").write_text(json.dumps({"id": legacy_id, "created_at": STAMP}), encoding="utf-8")
    legacy_data = session_persist.load_session_data(tmp_path, legacy_id)
    assert "workspace_dir_name" not in legacy_data
    assert session_persist.resolve_workspace_path(tmp_path, legacy_id, legacy_data.get("workspace_dir_name"), create=True) == legacy
    assert legacy.exists()  # legacy directory was not renamed or copied



def test_nemo_session_constructor_allocates_new_name_and_restores_legacy_path(tmp_path, monkeypatch):
    from app.nemo_session import NemoSession
    monkeypatch.setattr(NemoSession, "_build", lambda self, restore=False: None)
    fresh = NemoSession(tmp_path, {"ui_language": "pl"}, "fresh-session", "workspace", load_existing=False)
    assert NAME_RE.fullmatch(fresh.workspace_dir_name)
    fresh_data = session_persist.load_session_data(tmp_path, "fresh-session")
    assert fresh_data["workspace_dir_name"] == fresh.workspace_dir_name

    legacy_id = "oldhash123456"
    legacy_dir = tmp_path / "workspace" / "sessions" / legacy_id
    legacy_dir.mkdir(parents=True)
    legacy_meta = tmp_path / "data" / "sessions" / f"{legacy_id}.json"
    legacy_meta.parent.mkdir(parents=True, exist_ok=True)
    legacy_meta.write_text(json.dumps({"id": legacy_id, "created_at": STAMP, "messages": []}), encoding="utf-8")
    restored = NemoSession(tmp_path, {"ui_language": "pl"}, legacy_id, "workspace", load_existing=True)
    assert restored.workspace == legacy_dir
    assert restored.workspace_dir_name == legacy_id
    assert "workspace_dir_name" not in json.loads(legacy_meta.read_text(encoding="utf-8"))

def test_workspace_resolver_rejects_path_traversal_and_nested_paths(tmp_path):
    for unsafe in ("../outside", "a/b", "..", "2026-12-05_02-45-12/../../outside"):
        with pytest.raises(ValueError):
            session_persist.resolve_workspace_path(tmp_path, "safe-session", unsafe, create=True)


def test_upload_files_tool_and_download_endpoint_use_timestamp_workspace(tmp_path, monkeypatch):
    from app.attachments import prepare_upload
    from nanomuse.tools import Files
    import app.server as server

    sid = "upload-session"
    workspace = session_persist.resolve_workspace_path(tmp_path, sid, create=True, allocate=True, created_at=STAMP)
    attachment = prepare_upload(tmp_path, sid, "logo.svg", b"<svg>logo</svg>", "image/svg+xml", workspace.name)
    uploaded = workspace / "uploads" / "logo.svg"
    assert Path(attachment["path"]) == uploaded and uploaded.read_bytes() == b"<svg>logo</svg>"
    read_result = asyncio.run(Files(workspace=workspace).execute(action="read", path="uploads/logo.svg"))
    assert read_result.ok and "<svg>logo</svg>" in read_result.output

    fake = SimpleNamespace(workspace=workspace, workspace_dir_name=workspace.name, attachments=[], save=lambda touch=False: True)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "get_or_create_session", lambda _sid: (_sid, fake))
    client = TestClient(server.create_app())
    upload_response = client.post("/api/attachments/upload", data={"session_id": sid}, files=[("files", ("route.txt", b"via endpoint", "text/plain"))])
    assert upload_response.status_code == 200 and upload_response.json()["ok"]
    assert (workspace / "uploads" / "route.txt").read_bytes() == b"via endpoint"

    (workspace / "index.html").write_text("<h1>download</h1>", encoding="utf-8")
    response = client.get(
        f"/api/sessions/{sid}/workspace/download", params={"path": "index.html"}
    )
    assert response.status_code == 200 and response.content == b"<h1>download</h1>"


def test_branch_allocates_its_own_timestamp_workspace_and_copies_small_workspace(tmp_path, monkeypatch):
    import app.server as server

    parent_id, child_id = "parent-session", "branch-session"
    parent_ws = session_persist.resolve_workspace_path(tmp_path, parent_id, create=True, allocate=True, created_at=STAMP)
    (parent_ws / "index.html").write_text("<h1>parent</h1>", encoding="utf-8")
    (parent_ws / "uploads").mkdir()
    (parent_ws / "uploads" / "logo.png").write_bytes(b"branch-logo")
    parent_attachment = {"name": "logo.png", "kind": "image", "path": str(parent_ws / "uploads" / "logo.png"), "workspace_path": str(parent_ws / "uploads" / "logo.png"), "workspace_rel_path": "uploads/logo.png", "owner_session_id": parent_id}
    parent = SimpleNamespace(
        session_id=parent_id, access_mode="workspace", messages=[Message.user("branch from here")],
        workspace=parent_ws, attachments=[parent_attachment], plan=[], _plan_title="Plan", pending_plan=None,
        plan_first=False, exact_mode=False, title="Parent", branch_meta=None,
    )
    child_ws = session_persist.resolve_workspace_path(tmp_path, child_id, create=True, allocate=True, created_at=STAMP)
    child = SimpleNamespace(
        session_id=child_id, access_mode="workspace", messages=[], archived_messages=[], user_msg_count=0,
        workspace=child_ws, workspace_dir_name=child_ws.name, attachments=[], plan=[], _plan_title="Plan",
        pending_plan=None, plan_first=False, exact_mode=False, title="Branch", branch_meta=None,
        save=lambda touch=True: True,
    )
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "SESSIONS", {parent_id: parent})
    monkeypatch.setattr(server, "ACTIVE_CHATS", {})
    monkeypatch.setattr(server, "new_session_id", lambda: child_id)
    monkeypatch.setattr(server, "get_or_create_session", lambda sid, access_mode=None: (sid, child))
    monkeypatch.setattr(server.session_persist, "load_session_data", lambda _root, sid: {"id": sid, "access_mode": "workspace"} if sid == parent_id else None)

    response = TestClient(server.create_app()).post(
        f"/api/sessions/{parent_id}/branch", json={"message_index": 0}
    )
    assert response.status_code == 200 and response.json()["ok"]
    assert response.json()["workspace_dir_name"] == child_ws.name
    assert NAME_RE.fullmatch(child_ws.name) and child_ws != parent_ws
    assert (child_ws / "index.html").read_text(encoding="utf-8") == "<h1>parent</h1>"
    assert (child_ws / "uploads" / "logo.png").read_bytes() == b"branch-logo"
    assert child.attachments[0]["path"] == str(child_ws / "uploads" / "logo.png")
    assert child.attachments[0]["owner_session_id"] == child_id


def test_server_and_ui_expose_workspace_name_for_download_chips_and_session_reload():
    server = Path("app/server.py").read_text(encoding="utf-8")
    ui = Path("app/ui.html").read_text(encoding="utf-8")
    assert '"workspace_dir_name": getattr(sess, "workspace_dir_name", sid)' in server
    assert '"workspace_dir_name":getattr(sess,"workspace_dir_name",sid)' in server
    assert "workspaceDirName=d.workspace_dir_name||d.session_id" in ui
    assert "workspaceDirName=d.workspace_dir_name||d.session_id" in ui
    assert "function workspacePathRegex()" in ui
    assert "const found=workspaceFileRefs(raw)" in ui
    assert "const files=workspaceFileRefs(output)" in ui
    matcher = re.search(r"function workspacePathRegex\(\)\s*\{.*?\n\}", ui, re.S)
    assert matcher
    js = "let workspaceDirName='2026-12-05_02-45-12_2';let sessionId='randomhash';\n" + matcher.group(0) + "\nconsole.log(workspacePathRegex().test('/home/nemo/workspace/sessions/2026-12-05_02-45-12_2/index.html'));"
    result = subprocess.run(["node", "-e", js], check=True, capture_output=True, text=True)
    assert result.stdout.strip() == "true"


def test_plan_update_ad_hoc_guidance_is_in_static_tool_description_without_schema_change():
    from app.plan import PlanUpdateTool
    tool = PlanUpdateTool(on_update=lambda _title, _steps: None)
    description = tool.description
    assert "Do not create a new ad-hoc plan" in description
    assert "unless Plan mode is enabled" in description
    assert "primarily update an approved plan" in description


def test_new_session_api_returns_and_persists_timestamp_workspace_name(tmp_path, monkeypatch):
    from collections import OrderedDict
    import app.server as server
    from app.nemo_session import NemoSession

    monkeypatch.setattr(NemoSession, "_build", lambda self, restore=False: None)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "SESSIONS", OrderedDict())
    monkeypatch.setattr(server, "ACTIVE_CHATS", {})
    monkeypatch.setattr(server, "new_session_id", lambda: "api-new-session")
    client = TestClient(server.create_app())
    created = client.post("/api/session/new", json={})
    assert created.status_code == 200 and created.json()["ok"]
    sid = created.json()["session_id"]
    name = created.json()["workspace_dir_name"]
    assert sid == "api-new-session" and NAME_RE.fullmatch(name)
    meta = session_persist.load_session_data(tmp_path, sid)
    assert meta["workspace_dir_name"] == name
    assert (tmp_path / "workspace" / "sessions" / name).is_dir()
    opened = client.get(f"/api/session/{sid}")
    assert opened.status_code == 200 and opened.json()["workspace_dir_name"] == name


def test_ad_hoc_plan_created_with_plan_first_off_closes_on_text_and_terminate():
    from app.plan import PlanUpdateTool
    from nanomuse.tools import Terminate

    def new_ad_hoc_plan():
        current = []
        session_state = SimpleNamespace(plan_first=False)
        tool = PlanUpdateTool(on_update=lambda _title, steps: current.__setitem__(slice(None), steps), get_plan=lambda: current)
        created = asyncio.run(tool.execute(
            title="Plan: Plan", action="create",
            steps=[{"id": "1", "text": "Wykonaj stronę"}, {"id": "2", "text": "Zweryfikuj HTML"}],
        ))
        assert created.ok and session_state.plan_first is False
        return current

    text_plan = new_ad_hoc_plan()
    assert auto_complete_plan_on_clean_final(text_plan, "Strona została utworzona i zweryfikowana.")
    assert [step["status"] for step in text_plan] == ["done", "done"]

    terminate_plan = new_ad_hoc_plan()
    terminate_result = asyncio.run(Terminate().execute(status="success", summary="Strona gotowa."))
    assert terminate_result.ok and terminate_result.stop
    assert auto_complete_plan_on_clean_final(terminate_plan, terminate_result.output, interrupted=False, stopped=False)
    assert [step["status"] for step in terminate_plan] == ["done", "done"]

    stopped_plan = new_ad_hoc_plan()
    assert not auto_complete_plan_on_clean_final(stopped_plan, "Zatrzymano.", interrupted=True, stopped=True)
    assert [step["status"] for step in stopped_plan] == ["pending", "pending"]
