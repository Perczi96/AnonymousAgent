from app.provider_models import normalize_model_id

GOOGLE = 'https://generativelanguage.googleapis.com/v1beta/openai'


def test_google_models_prefix_is_stripped():
    assert normalize_model_id(GOOGLE, 'models/gemini-3.5-flash-lite') == 'gemini-3.5-flash-lite'


def test_bare_google_model_unchanged():
    assert normalize_model_id(GOOGLE, 'gemini-3.5-flash-lite') == 'gemini-3.5-flash-lite'


def test_other_providers_unchanged():
    assert normalize_model_id('https://integrate.api.nvidia.com/v1', 'nvidia/nemotron-3-ultra-550b-a55b') == 'nvidia/nemotron-3-ultra-550b-a55b'
    assert normalize_model_id('https://example.com/v1', 'models/custom') == 'models/custom'


def test_google_openai_endpoint_uses_reasoning_effort():
    from app.reasoning_config import resolve_thinking
    payload = resolve_thinking('medium', 'gemini-3.5-flash-lite', 'openai', base_url=GOOGLE)
    assert payload == {'reasoning_effort': 'medium'}
