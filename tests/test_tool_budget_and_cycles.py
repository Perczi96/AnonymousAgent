from types import SimpleNamespace
from app.nemo_session import new_task_tool_budget, consume_task_tool_budget, record_task_tool_result
from app.self_healing import record_tool_error, is_loop_detected, should_allow_retry


def test_tool_budget_clamps_config_and_stops_at_limit():
    budget = new_task_tool_budget({'max_tool_calls_per_task': 12})
    assert {k: budget[k] for k in ('tool_calls', 'max_tool_calls', 'recent_tools')} == { 'tool_calls': 0, 'max_tool_calls': 12, 'recent_tools': [] }
    ledger = budget['task_ledger']
    assert ledger['tools'] == {} and ledger['sources'] == []
    assert ledger['workspace_files'] == {'read': [], 'written': []}
    assert ledger['subagents'] == {'tools': {}, 'sources': [], 'source_keys': set(), 'search_calls': 0}
    assert all(consume_task_tool_budget(budget) for _ in range(12))
    assert not consume_task_tool_budget(budget)
    assert budget['tool_calls'] == 12
    assert new_task_tool_budget({'max_tool_calls_per_task': 999})['max_tool_calls'] == 200
    assert new_task_tool_budget({'max_tool_calls_per_task': 200})['max_tool_calls'] == 200
    budget_200 = new_task_tool_budget({'max_tool_calls_per_task': 200})
    assert all(consume_task_tool_budget(budget_200) for _ in range(200))
    assert not consume_task_tool_budget(budget_200)
    assert budget_200['tool_calls'] == 200
    assert new_task_tool_budget({'max_tool_calls_per_task': 1})['max_tool_calls'] == 10


def test_alternating_tool_error_cycle_is_detected_across_turns():
    session = SimpleNamespace()
    record_tool_error(session, 'tool_A', {'x':1}, 'timeout')
    record_tool_error(session, 'tool_B', {'y':2}, 'timeout')
    record_tool_error(session, 'tool_A', {'x':1}, 'timeout')
    assert is_loop_detected(session, 'tool_B', {'y':2})
    allowed, reason = should_allow_retry(session, 'tool_B', {'y':2})
    assert not allowed and 'naprzemienną pętlę' in reason


def test_budget_exhaustion_is_wired_to_resume_ui_and_setting():
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    ui=(root/'app/ui.html').read_text()
    server=(root/'app/server.py').read_text()
    assert 'id="maxToolCallsPerTask"' in ui
    assert "tool_budget_exhausted" in ui and "updateResumeBar(d.plan||[],!!d.interrupted)" in ui
    assert "continueTask" in ui and 'max_tool_calls_per_task' in server


def test_budget_exhaustion_is_wired_to_resume_ui_and_setting():
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    ui=(root/'app/ui.html').read_text()
    server=(root/'app/server.py').read_text()
    assert 'id="maxToolCallsPerTask"' in ui
    assert "tool_budget_exhausted" in ui and "updateResumeBar(d.plan||[],!!d.interrupted)" in ui
    assert "continueTask" in ui and 'max_tool_calls_per_task' in server


def test_budget_summary_keeps_only_last_five_tool_results():
    budget=new_task_tool_budget({'max_tool_calls_per_task':10})
    for i in range(7): record_task_tool_result(budget,f'tool_{i}',i%2==0)
    assert len(budget['recent_tools'])==5
    assert budget['recent_tools'][0]['name']=='tool_2'
    assert budget['recent_tools'][-1]['name']=='tool_6'
