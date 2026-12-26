from __future__ import annotations

import asyncio

from app.nemo_session import (
    new_task_tool_budget, record_task_tool_attempt, record_task_tool_execution,
    record_task_tool_result, task_research_audit, apply_research_audit, record_subagent_ledger,
)
from app.tools.nemo_tools import NemoFiles, MemoryTool


def test_task_ledger_counts_only_successful_nonempty_results_and_dedupes_sources():
    budget = new_task_tool_budget({})
    record_task_tool_attempt(budget, "web_search")
    record_task_tool_execution(budget, "web_search")
    record_task_tool_result(budget, "web_search", True, "SNIPPETS ONLY\nResult", {"query": "q"})
    record_task_tool_attempt(budget, "web_search")
    record_task_tool_execution(budget, "web_search")
    record_task_tool_result(budget, "web_search", True, "SNIPPETS ONLY\nResult 2", {"query": "q2"})
    for url in ("https://Example.com/a?utm_source=x", "https://example.com/a"):
        record_task_tool_attempt(budget, "web_fetch")
        record_task_tool_execution(budget, "web_fetch")
        record_task_tool_result(budget, "web_fetch", True, "CONTENT READ: https://example.com/a | chars: 220\n" + ("Nonempty article body. " * 12), {"url": url})
    record_task_tool_attempt(budget, "browser_open_tab")
    record_task_tool_execution(budget, "browser_open_tab")
    record_task_tool_result(budget, "browser_open_tab", True, "Otwarto kartę\nURL: https://not-read.example")
    record_task_tool_attempt(budget, "browser_read_page")
    record_task_tool_execution(budget, "browser_read_page")
    record_task_tool_result(budget, "browser_read_page", True, "CONTENT READ: chrome-error://chromewebdata | chars: 2", {})
    record_task_tool_attempt(budget, "document_read")
    record_task_tool_execution(budget, "document_read")
    record_task_tool_result(budget, "document_read", True, "Document content", {"path": "workspace/report.pdf"})
    assert task_research_audit(budget) == (2, 2)
    assert budget["task_ledger"]["workspace_files"]["read"] == ["workspace/report.pdf"]
    assert budget["task_ledger"]["tools"]["browser_open_tab"]["succeeded"] == 1
    assert budget["task_ledger"]["tools"]["browser_read_page"]["succeeded"] == 1


def test_blocked_and_empty_calls_are_not_successful():
    budget = new_task_tool_budget({})
    record_task_tool_attempt(budget, "web_search")
    record_task_tool_result(budget, "web_search", True, "   ", blocked=True)
    row = budget["task_ledger"]["tools"]["web_search"]
    assert row == {"attempted": 1, "executed": 0, "succeeded": 0, "failed": 0, "blocked": 1}
    assert task_research_audit(budget) == (0, 0)


def test_research_audit_replaces_model_counts_and_respects_append_gate():
    budget = new_task_tool_budget({})
    record_task_tool_attempt(budget, "web_search")
    record_task_tool_execution(budget, "web_search")
    record_task_tool_result(budget, "web_search", True, "result")
    assert "SEARCH_CALLS=1 | SOURCES_OPENED=0" in apply_research_audit("Answer\nResearch audit: SEARCH_CALLS=999 | SOURCES_OPENED=999", budget, allow_append=True)
    assert apply_research_audit("Normal answer", budget, allow_append=False) == "Normal answer"
    assert "SEARCH_CALLS=1" in apply_research_audit("Research answer", budget, allow_append=True)


def test_subagent_ledger_adapter_is_ready_for_stage_two():
    budget = new_task_tool_budget({})
    record_subagent_ledger(budget, {"web_search": {"attempted": 2, "executed": 2, "succeeded": 1}}, ["https://example.com/x"])
    assert budget["task_ledger"]["subagents"]["tools"]["web_search"]["attempted"] == 2
    assert len(budget["task_ledger"]["subagents"]["sources"]) == 1


def test_files_read_offset_limit_tail_and_metrics(tmp_path):
    tool = NemoFiles(workspace=tmp_path)
    path = tmp_path / "sample.txt"
    path.write_text("one two\nthree four\nfive six", encoding="utf-8")
    read = asyncio.run(tool.execute(action="read", path="sample.txt", offset=4, limit=9))
    assert read.ok and "chars 5–13 of 27" in read.output and "two\nthree" in read.output
    tail = asyncio.run(tool.execute(action="read", path="sample.txt", tail=8))
    assert tail.ok and "chars 20–27 of 27" in tail.output and tail.output.endswith("five six")
    wrote = asyncio.run(tool.execute(action="write", path="metrics.txt", content="one two\nthree"))
    assert wrote.ok and "file total: words 3, lines 2, chars 13" in wrote.output
    appended = asyncio.run(tool.execute(action="append", path="metrics.txt", content="four"))
    assert appended.ok and "words 4" in appended.output and "lines 3" in appended.output
    invalid = asyncio.run(tool.execute(action="read", path="sample.txt", offset=0, bogus=1))
    assert not invalid.ok and "Dozwolone" in invalid.error


def test_memory_rejects_long_single_entry_with_files_hint(tmp_path):
    tool = MemoryTool(root=tmp_path)
    result = asyncio.run(tool.execute(action="save", text="x" * 1001))
    assert not result.ok and "1000 znaków" in result.error and "files" in result.error
