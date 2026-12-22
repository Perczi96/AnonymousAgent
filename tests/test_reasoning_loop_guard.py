from app.loop_guard import StreamingLoopGuard


ZAP_BLOCK = (
    "Muszę ustalić, czy etykieta żądanie oznacza kartę Requester. "
    "Na ekranie widać mały napis, więc najpierw sprawdzę jego położenie "
    "i wybiorę właściwą zakładkę zamiast zgadywać. "
    "Jeśli OCR zwróciło niejednoznaczny wynik, użyję dokładnego wyszukiwania."
)


def test_zap_reasoning_repetition_is_detected_across_stream_chunks():
    guard = StreamingLoopGuard()
    stream = (ZAP_BLOCK + "\n") * 4
    result = None
    for start in range(0, len(stream), 37):
        result = guard.feed_reasoning(stream[start:start + 37])
        if result.detected:
            break
    assert result and result.detected
    assert result.channel == "reasoning"
    assert result.repeated_len >= 120
    assert result.repeats == 3
    assert result.sample


def test_long_coherent_reasoning_is_not_flagged():
    guard = StreamingLoopGuard()
    paragraphs = [
        f"Etap {i}: sprawdzam inny aspekt interfejsu i zapisuję odrębny wniosek "
        f"dotyczący elementu numer {i}, aby uniknąć pomylenia zakładek."
        for i in range(12)
    ]
    for chunk in paragraphs:
        assert not guard.feed_reasoning(chunk).detected


def test_repeated_code_html_css_and_markdown_table_are_ignored():
    fence = chr(96) * 3
    code = fence + "html\n" + ("<div class='card'><span>Item</span></div>\n" * 8) + fence
    guard = StreamingLoopGuard()
    assert not guard.feed_content(code).detected

    css = ".card { display: grid; color: #333; }\n" * 12
    guard = StreamingLoopGuard()
    assert not guard.feed_content(css).detected

    table = "| Name | Value |\n| --- | --- |\n" + ("| Item | 123 |\n" * 12)
    guard = StreamingLoopGuard()
    assert not guard.feed_content(table).detected


def test_repeated_prose_content_uses_higher_threshold():
    guard = StreamingLoopGuard()
    block = "This is a sufficiently long plain prose block explaining a distinct action and its reason. " * 3
    result = guard.feed_content((block + "\n") * 3)
    assert result.detected
    assert result.channel == "content"
    assert result.repeated_len >= 180


def test_guard_window_is_bounded():
    guard = StreamingLoopGuard(window_chars=1200)
    for i in range(1000):
        guard.feed_reasoning(f"Unique stream fragment number {i}. ")
    assert len(guard._buffers["reasoning"]) <= 1200

def test_one_recovery_claim_and_temporary_temperature_do_not_mutate_base_settings():
    from nanomuse.config import LLMSettings
    from app.loop_guard import LoopRecoveryBudget, build_recovery_settings

    budget = LoopRecoveryBudget()
    assert budget.claim() is True
    assert budget.claim() is False

    base = LLMSettings(model="nvidia/nemotron-3.5-super", provider="openai", temperature=0.2, extra_body={"reasoning_effort": "medium"})
    retry = build_recovery_settings(base, "medium", "nvidia/nemotron-3.5-super", "openai", 4096)
    assert retry.temperature == 0.6
    assert base.temperature == 0.2
    assert base.extra_body == {"reasoning_effort": "medium"}
    assert retry is not base


def test_detected_loop_interrupts_stream_before_repeated_text_is_forwarded():
    import asyncio
    from app.nemo_session import StreamingLoopDetected
    from app.loop_guard import LoopRecoveryBudget

    async def run():
        guard = StreamingLoopGuard()
        budget = LoopRecoveryBudget()
        forwarded = []
        closed = []
        async def chunks():
            try:
                for _ in range(5):
                    yield ZAP_BLOCK
            finally:
                closed.append(True)
        stream = chunks()
        try:
            async for chunk in stream:
                detection = guard.feed_reasoning(chunk)
                if detection.detected:
                    raise StreamingLoopDetected(detection)
                forwarded.append(chunk)
        except StreamingLoopDetected:
            pass
        finally:
            await stream.aclose()
        assert budget.claim() is True
        assert budget.claim() is False
        assert closed == [True]
        assert len(forwarded) < 5

    asyncio.run(run())
