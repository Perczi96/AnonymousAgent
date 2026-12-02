import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from app.tools.tools_manager import ToolsManager


def test_workspace_mode_cannot_install_local_file_from_outside_workspace():
    with TemporaryDirectory() as td:
        root = Path(td)
        workspace = root / "workspace" / "session-a"
        workspace.mkdir(parents=True)
        outside = root / "private.txt"
        outside.write_text("not for workspace tools", encoding="utf-8")
        manager = ToolsManager(root=root, workspace=workspace, full_access=False)
        result = asyncio.run(manager.execute(action="install", name="private-copy", source=str(outside), kind="script"))
        assert not result.ok
        assert not (root / "narzedzia" / "scripts" / "private-copy").exists()


def test_workspace_mode_can_install_file_from_its_workspace():
    with TemporaryDirectory() as td:
        root = Path(td)
        workspace = root / "workspace" / "session-a"
        workspace.mkdir(parents=True)
        source = workspace / "helper.py"
        source.write_text("print('ok')", encoding="utf-8")
        manager = ToolsManager(root=root, workspace=workspace, full_access=False)
        result = asyncio.run(manager.execute(action="install", name="helper", source=str(source), kind="script"))
        assert result.ok
        assert (root / "narzedzia" / "scripts" / "helper").is_file()
