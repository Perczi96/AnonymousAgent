import asyncio
import json
import os
from pathlib import Path

import pytest

from app.tools import nuclei_tool as nt


def test_binary_autodetection_prefers_configured_executable(tmp_path, monkeypatch):
    binary = tmp_path / "nuclei"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr(nt.shutil, "which", lambda _name: "/fallback/nuclei")
    assert nt.find_binary(tmp_path, str(binary)) == str(binary)


def test_json_output_flag_matches_detected_major_version():
    assert nt.json_flag_for_version("Nuclei Engine Version: v3.11.1") == "-jsonl"
    assert nt.json_flag_for_version("Nuclei Engine Version: v2.9.0") == "-json"


def test_parse_jsonl_sorts_by_severity_and_ignores_noise():
    raw = "\n".join([
        "not-json",
        json.dumps({"template-id":"low-one","info":{"name":"Low","severity":"low"},"matched-at":"https://a.test"}),
        json.dumps({"template-id":"crit-one","info":{"name":"Critical","severity":"critical"},"matched-at":"https://b.test"}),
        json.dumps({"template-id":"high-one","info":{"name":"High","severity":"high"},"matched-at":"https://c.test"}),
    ])
    result = nt.parse_findings(raw)
    assert [x["severity"] for x in result] == ["critical", "high", "low"]


def test_run_argv_uses_exec_without_shell_and_process_group(monkeypatch):
    class Stream:
        async def read(self, _size):
            return b""
    class Proc:
        pid = 12345
        returncode = 0
        stdout = Stream()
        stderr = Stream()
        async def wait(self):
            return 0
    seen = {}
    async def fake_exec(*argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return Proc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    code, out, err = asyncio.run(nt.run_argv(["/nuclei", "-version"], 2))
    assert code == 0 and out == "" and err == ""
    assert seen["argv"] == ("/nuclei", "-version")
    assert seen["kwargs"]["start_new_session"] is True
    assert "shell" not in seen["kwargs"]


def test_opt_in_tool_changes_schema_only_when_enabled(tmp_path):
    from app.nemo_session import NemoSession
    disabled = NemoSession(tmp_path, {}, "nuclei-disabled", "workspace", load_existing=False)
    base = [tool.name for tool in disabled.tools]
    assert len(base) == 36
    assert "nuclei" not in base
    base_params = disabled._get_kv_tool_params()
    base_bytes = json.dumps(base_params, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    cfg = tmp_path / "data" / "nuclei_config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    params = disabled._get_kv_tool_params()
    assert "nuclei" in [tool.name for tool in disabled.tools]
    assert len(params) == 37
    enabled_base_bytes = json.dumps(params[:36], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert enabled_base_bytes == base_bytes
    cfg.write_text(json.dumps({"enabled": False}), encoding="utf-8")
    disabled_params = disabled._get_kv_tool_params()
    assert "nuclei" not in [tool.name for tool in disabled.tools]
    assert len(disabled.tools) == 36
    assert json.dumps(disabled_params, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") == base_bytes
    desktop_cfg = tmp_path / "data" / "virtual_desktop.json"
    desktop_cfg.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    desktop_session = NemoSession(tmp_path, {}, "nuclei-desktop-enabled", "workspace", load_existing=False)
    desktop_params = desktop_session._get_kv_tool_params()
    assert len(desktop_params) == 37
    assert desktop_params[:36] == base_params
    assert desktop_params[-1]["function"]["name"] == "virtual_desktop"
    cfg.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    both_session = NemoSession(tmp_path, {}, "nuclei-and-desktop-enabled", "workspace", load_existing=False)
    both_params = both_session._get_kv_tool_params()
    assert len(both_params) == 38
    assert both_params[:36] == base_params
    assert [item["function"]["name"] for item in both_params[36:]] == ["nuclei", "virtual_desktop"]


@pytest.mark.parametrize("profile", ["readonly", "research", "staging_files"])
def test_nuclei_never_enters_restricted_subagent_profiles(tmp_path, profile):
    from app.nemo_session import NemoSession
    cfg = tmp_path / "data" / "nuclei_config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    session = NemoSession(tmp_path, {}, "nuclei-restricted-" + profile, profile, load_existing=False)
    session._get_kv_tool_params()
    assert "nuclei" not in [tool.name for tool in session.tools]


@pytest.mark.parametrize("requested", [["wordpress"], "wordpress", ["wordpress", "cve"], "wordpress, cve"])
def test_list_templates_filters_actual_tags(tmp_path, monkeypatch, requested):
    templates = tmp_path / "templates"
    samples = {
        "http/wordpress/wp-detect.yaml": "id: wp-detect\ninfo:\n  name: WP detect\n  tags: wordpress, cms\n",
        "http/cve/wp-cve.yaml": "id: wp-cve\ninfo:\n  name: WP CVE\n  tags: wordpress,cve\n",
        "ssl/mismatched-ssl-certificate.yaml": "id: ssl-mismatch\ninfo:\n  name: SSL mismatch\n  tags: ssl, misconfig\n",
        "workflows/glpi-workflow.yaml": "id: glpi-flow\ninfo:\n  name: GLPI workflow\n  tags: workflow, glpi\n",
    }
    for rel, content in samples.items():
        path = templates / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(nt, "templates_dir", lambda: templates)
    monkeypatch.setattr(nt.NucleiTool, "binary", lambda self: "/mock/nuclei")
    tool = nt.NucleiTool(workspace=tmp_path / "workspace", root=tmp_path)
    result = asyncio.run(tool.execute(action="list_templates", tags=requested))
    data = json.loads(result.output)
    paths = {item["path"] for item in data["templates"]}
    assert paths
    assert paths <= {"http/wordpress/wp-detect.yaml", "http/cve/wp-cve.yaml"}
    assert "ssl/mismatched-ssl-certificate.yaml" not in paths
    assert "workflows/glpi-workflow.yaml" not in paths


def test_scan_nonzero_exit_preserves_sigill_head_and_reports_execution_error(tmp_path, monkeypatch):
    binary = tmp_path / "nuclei"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    tool = nt.NucleiTool(workspace=tmp_path / "workspace", root=tmp_path)
    monkeypatch.setattr(nt.NucleiTool, "binary", lambda self: str(binary))
    async def fake_run_argv(argv, timeout, limit=8 * 1024 * 1024):
        if "-version" in argv:
            return 0, "Nuclei Engine Version: v3.11.1", ""
        return 2, "", "SIGILL: illegal instruction\ngoroutine 1 [running]:\n" + ("register dump\n" * 1200)
    monkeypatch.setattr(nt, "run_argv", fake_run_argv)
    result = asyncio.run(tool.execute(action="scan", target="http://127.0.0.1:8766", save_report=True))
    data = json.loads(result.output)
    assert data["exit_code"] == 2
    assert data["ok"] is False
    assert data["execution_error"] is True
    assert data["status"] == "execution_error"
    assert data["stderr"].startswith("SIGILL: illegal instruction")
    report = (tmp_path / "workspace" / data["report_markdown"]).read_text(encoding="utf-8")
    assert "BŁĄD WYKONANIA" in report
    assert "SIGILL: illegal instruction" in report


def test_stderr_excerpt_keeps_head_and_tail():
    text = "SIGILL: illegal instruction\n" + ("middle\n" * 2000) + "final diagnostic"
    excerpt = nt.stderr_excerpt(text, 300)
    assert excerpt.startswith("SIGILL: illegal instruction")
    assert "final diagnostic" in excerpt
    assert len(excerpt) <= 340
