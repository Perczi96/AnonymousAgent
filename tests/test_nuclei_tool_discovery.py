import asyncio
import json

from app.tools import nuclei_tool as nt


def test_list_templates_searches_path_name_and_tags_not_arbitrary_description(tmp_path, monkeypatch):
    (tmp_path / "match.yaml").write_text(
        "id: example\ninfo:\n  name: WordPress plugin exposure\n  tags: wordpress,exposure\n  description: unrelated\n",
        encoding="utf-8",
    )
    (tmp_path / "noise.yaml").write_text(
        "id: noise\ninfo:\n  name: Tomcat issue\n  tags: tomcat,cve\n  description: Mentions wordpress in a long generic note\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(nt, "templates_dir", lambda: tmp_path)
    monkeypatch.setattr(nt.NucleiTool, "binary", lambda self: "/mock/nuclei")
    tool = nt.NucleiTool(workspace=tmp_path / "workspace", root=tmp_path)
    result = asyncio.run(tool.execute(action="list_templates", keyword="wordpress"))
    payload = json.loads(result.output)
    assert [item["path"] for item in payload["templates"]] == ["match.yaml"]
    assert "wordpress" in payload["templates"][0]["tags"]
