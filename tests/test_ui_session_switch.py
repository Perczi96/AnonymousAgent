from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_open_session_stops_previous_session_before_switching_id():
    ui = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    start = ui.index("async function openSession(id){")
    end = ui.index("async function newSession(){", start)
    fn = ui[start:end]
    assert fn.index("const previousSessionId=sessionId") < fn.index("stopAndDetachActiveRun(previousSessionId)") < fn.index("sessionId=id")


def test_old_sse_run_is_ignored_after_session_switch():
    ui = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "if(myRunEpoch!==activeRunEpoch)continue;" in ui
    assert "if(myRunEpoch===activeRunEpoch)flushStreamFrame();" in ui
    assert "activeRunEpoch++;" in ui[ui.index("async function stopAndDetachActiveRun"):ui.index("async function _sendNow")]
