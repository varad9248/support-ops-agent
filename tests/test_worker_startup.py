import pytest

from support_ops.agent import worker
from support_ops.config import get_settings


def test_worker_refuses_to_start_without_gemini_api_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            worker.main()
    finally:
        get_settings.cache_clear()
