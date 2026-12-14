import sys
import os
import pytest

os.environ["INTERNAL_API_KEY"] = "test-internal-api-key"
os.environ["OPENAI_API_KEY"] = "test-openai-api-key"
os.environ["OPENAI_ADMIN_KEY"] = ""
os.environ["OPENAI_USAGE_PROJECT_ID"] = ""
# The fixture below also resets pricing after Pydantic merges .env values.
os.environ["AI_USAGE_PRICES"] = "null"
# Keep optional provider credentials deterministic; never inherit real keys from .env.
os.environ["GEMINI_API_KEY"] = ""
os.environ["GEMINI_API_KEYS"] = ""
# Response-cache scenarios enable caching explicitly with isolated storage.
os.environ["CHAT_ANSWER_CACHE_TTL_SECONDS"] = "0"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def default_usage_prices(monkeypatch):
    from app.config import settings
    # JSON null can fall back to a dict from .env during settings source merging.
    # Test bodies can still monkeypatch explicit rates after this reset.
    monkeypatch.setattr(settings, "AI_USAGE_PRICES", None)


@pytest.fixture(autouse=True)
def isolated_test_storage(request, monkeypatch, tmp_path):
    if request.node.get_closest_marker("integration"):
        return
    from app.config import settings
    # Unit/API tests must never write usage events or documents to deployment storage.
    monkeypatch.setattr(settings, "RAW_DATA_DIR", str(tmp_path / "raw"))
