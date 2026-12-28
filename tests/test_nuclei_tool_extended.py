import asyncio
import json
from pathlib import Path

from app.tools import nuclei_tool as nt


def test_validate_templates_invokes_local_validation_without_scan(tmp_path, monkeypatch):
    template_root = tmp_path / "templates"
    template_root.mkdir()
    monkeypatch.setattr(nt, "templates_dir", lambda: template_root)
    monkeypatch.setattr(nt.NucleiTool, "binary", lambda self: "/mock/nuclei")
    tool = nt.NucleiTool(workspace=tmp_path / "workspace", root=tmp_path)
    seen = {}
    async def fake_run(argv, timeout, limit=8 * 1024 * 1024):
        seen["argv"] = argv
        seen["timeout"] = timeout
        return 0, "Templates validated", ""
    monkeypatch.setattr(nt, "run_argv", fake_run)
    result = asyncio.run(tool.execute(action="validate_templates", templates=["http/misconfiguration/example.yaml"]))
    payload = json.loads(result.output)
    assert payload["valid"] is True
    assert "-validate" in seen["argv"]
    assert "-t" in seen["argv"]
    assert "-duc" in seen["argv"]
    assert "-u" not in seen["argv"] and "-l" not in seen["argv"]
    assert seen["timeout"] == 60


def test_validate_templates_rejects_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(nt, "templates_dir", lambda: tmp_path)
    tool = nt.NucleiTool(workspace=tmp_path / "workspace", root=tmp_path)
    result = asyncio.run(tool.execute(action="validate_templates", templates=["../outside.yaml"]))
    assert "Nieprawidłowa" in str(getattr(result, "error", "") or getattr(result, "output", "")) or not getattr(result, "ok", True)
