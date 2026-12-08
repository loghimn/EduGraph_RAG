import asyncio
import json
from unittest.mock import AsyncMock
import diskcache
import pytest
from app.concept_extraction import difficulty as service


def payload():
    return {"all_concepts": [
        {"id": "a", "key": "array", "name": "Array", "language": "en"},
        {"id": "b", "key": "tree", "name": "Tree", "language": "en", "difficulty": 4},
        {"id": "c", "key": "class", "name": "Class", "language": "en"},
        {"id": "d", "key": "other", "name": "Unrelated", "language": "en"}],
        "chunks": [{"id": "chunk", "text": "An array stores objects."}],
        "mentions": [{"concept_key": "array", "chunk_id": "chunk"}],
        "edges": [{"source_id": "b", "target_id": "a"}, {"source_id": "c", "target_id": "a"}]}


@pytest.fixture
def provider(monkeypatch, tmp_path):
    isolated_cache = diskcache.Cache(str(tmp_path / "difficulty-cache"))
    monkeypatch.setattr(service, "cache", isolated_cache)
    monkeypatch.setattr(service.token_limiter, "tpm_limit", 100000)
    async def propose(prompt, version, inputs, json_mode):
        return {"concepts": [{"id": c["id"], "proposed_difficulty": 2,
                              "difficulty_reason": "Estimated learning demands", "difficulty_estimated": False}
                             for c in inputs]}
    mock = AsyncMock(side_effect=propose)
    monkeypatch.setattr(service.llm_client, "generate", mock)
    yield mock
    isolated_cache.close()


@pytest.fixture
def cached_client(monkeypatch, tmp_path):
    from app.core import llm
    isolated_cache = diskcache.Cache(str(tmp_path / "llm-cache"))
    monkeypatch.setattr(llm, "cache", isolated_cache)
    monkeypatch.setattr(service, "cache", isolated_cache)
    monkeypatch.setattr(service.settings, "MODEL_MAIN", "difficulty-test-primary")
    monkeypatch.setattr(service.settings, "MODEL_FALLBACK", "difficulty-test-fallback")
    monkeypatch.setattr(service.token_limiter, "tpm_limit", 100000)
    client = llm.LLMClient.__new__(llm.LLMClient)
    client.semaphore = asyncio.Semaphore(1)
    client.openai_client = object()
    client.gemini_clients = []
    client._call_provider = AsyncMock()
    monkeypatch.setattr(service, "llm_client", client)
    yield client._call_provider, isolated_cache
    isolated_cache.close()


@pytest.mark.asyncio
async def test_processing_retry_calls_provider_again_after_two_incomplete_cached_responses(cached_client):
    provider, stored = cached_client
    async def respond(client, model, prompt, json_mode):
        inputs = json.loads(prompt.split("\nINPUT:\n", 1)[1])
        concepts = [] if provider.await_count <= 2 else [
            {"id": item["id"], "proposed_difficulty": 2, "difficulty_reason": "Direct application"}
            for item in inputs]
        return json.dumps({"concepts": concepts}), model
    provider.side_effect = respond
    with pytest.raises(ValueError, match="every concept"):
        await service.complete_difficulty_proposals(payload())
    assert provider.await_count == 2
    assert len(stored) == 0
    fresh = payload()
    await service.complete_difficulty_proposals(fresh)
    assert provider.await_count == 3
    assert fresh["all_concepts"][0]["proposed_difficulty"] == 2
    # Successful assessment is still reused on a later run with identical inputs.
    await service.complete_difficulty_proposals(payload())
    assert provider.await_count == 3 and len(stored) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cached_model", ["MODEL_MAIN", "MODEL_FALLBACK"])
@pytest.mark.parametrize("rejected", [{"concepts": []}, {"result": []},
    {"concepts": [{"id": "a", "proposed_difficulty": True, "difficulty_reason": "Invalid"}]}])
async def test_rejected_cached_assessments_are_evicted_for_either_provider(cached_client, cached_model, rejected):
    provider, stored = cached_client
    data = [{"id": "a", "name": "Array", "language": "en", "context": []}]
    version = "document-difficulty-v1-attempt-0"
    key = service.generate_cache_key(getattr(service.settings, cached_model), version, data)
    stored.set(key, rejected)
    await service.request_ratings(data, 0)
    assert key not in stored
    provider.assert_not_awaited()
    provider.return_value = (json.dumps({"concepts": [{"id": "a", "proposed_difficulty": 2,
                                                       "difficulty_reason": "Direct application"}]}), service.settings.MODEL_MAIN)
    result = await service.request_ratings(data, 0)
    assert result[0]["proposed_difficulty"] == 2
    provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_complete_batches_remain_cached_when_another_batch_is_incomplete(cached_client):
    provider, _ = cached_client
    data = [{"id": "a", "name": "Array", "language": "en", "context": []},
            {"id": "c", "name": "Class", "language": "en", "context": []}]
    async def respond(client, model, prompt, json_mode):
        inputs = json.loads(prompt.split("\nINPUT:\n", 1)[1])
        # The mixed batch is incomplete; the singleton repair is complete.
        return json.dumps({"concepts": [{"id": inputs[0]["id"], "proposed_difficulty": 2,
                                         "difficulty_reason": "Direct application"}]}), model
    provider.side_effect = respond
    await service.request_ratings(data, 0)
    await service.request_ratings(data[1:], 1)
    assert provider.await_count == 2
    await service.request_ratings(data, 0)
    await service.request_ratings(data[1:], 1)
    assert provider.await_count == 3


@pytest.mark.asyncio
async def test_rejecting_primary_cache_preserves_a_complete_fallback_result(cached_client):
    provider, stored = cached_client
    data = [{"id": "a", "name": "Array", "language": "en", "context": []}]
    version = "document-difficulty-v1-attempt-0"
    primary_key = service.generate_cache_key(service.settings.MODEL_MAIN, version, data)
    fallback_key = service.generate_cache_key(service.settings.MODEL_FALLBACK, version, data)
    valid = {"concepts": [{"id": "a", "proposed_difficulty": 2, "difficulty_reason": "Direct application"}]}
    stored.set(primary_key, {"concepts": []})
    stored.set(fallback_key, valid)
    await service.request_ratings(data, 0)
    assert primary_key not in stored and stored[fallback_key] == valid
    assert await service.request_ratings(data, 0) == valid["concepts"]
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_every_visible_unrated_concept_gets_a_proposal_without_overwriting_existing_points(provider):
    data = payload()
    await service.complete_difficulty_proposals(data)
    a, b, c, d = data["all_concepts"]
    assert a["proposed_difficulty"] == c["proposed_difficulty"] == 2
    assert a["difficulty_estimated"] is False
    assert c["difficulty_estimated"] is True  # No local context: always disclose the estimate.
    assert b["difficulty"] == 4 and "proposed_difficulty" not in b
    assert "proposed_difficulty" not in d and "difficulty" not in a
    assert [item["id"] for item in provider.await_args.args[2]] == ["a", "c"]


@pytest.mark.asyncio
async def test_valid_primary_proposals_do_not_trigger_extra_ai_requests(provider):
    data = payload()
    for c in data["all_concepts"]:
        c.update(proposed_difficulty=4, difficulty_reason="Complex analysis", difficulty_estimated=False)
    await service.complete_difficulty_proposals(data)
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_response_is_repaired_only_for_remaining_concepts(provider):
    provider.side_effect = [
        {"concepts": [{"id": "a", "proposed_difficulty": 1, "difficulty_reason": "Recall"},
                      {"id": "c", "proposed_difficulty": True, "difficulty_reason": "Bad value"},
                      {"id": "invented", "proposed_difficulty": 5, "difficulty_reason": "Unknown id"}]},
        {"concepts": [{"id": "c", "proposed_difficulty": 3, "difficulty_reason": "Limited context: estimated abstraction"}]},
    ]
    data = payload()
    await service.complete_difficulty_proposals(data)
    assert data["all_concepts"][0]["proposed_difficulty"] == 1
    assert data["all_concepts"][2]["proposed_difficulty"] == 3
    assert [c["id"] for c in provider.await_args_list[1].args[2]] == ["c"]
    assert provider.await_args_list[0].args[1] != provider.await_args_list[1].args[1]


@pytest.mark.asyncio
async def test_persistent_missing_ratings_fail_instead_of_silently_assigning_three(provider):
    provider.side_effect = None
    provider.return_value = {"concepts": []}
    data = payload()
    with pytest.raises(ValueError, match="every concept"):
        await service.complete_difficulty_proposals(data)
    assert provider.await_count == 2
    assert all("proposed_difficulty" not in c for c in data["all_concepts"])


@pytest.mark.asyncio
async def test_reconciliation_reuses_valid_proposals_for_same_key_and_name(provider):
    previous = payload()
    await service.complete_difficulty_proposals(previous)
    provider.reset_mock()
    rebuilt = payload()
    await service.complete_difficulty_proposals(rebuilt, previous=previous)
    provider.assert_not_awaited()
    assert rebuilt["all_concepts"][0]["proposed_difficulty"] == 2
    rebuilt = payload(); rebuilt["all_concepts"][0]["name"] = "Renamed array"
    await service.complete_difficulty_proposals(rebuilt, previous=previous)
    assert [c["id"] for c in provider.await_args.args[2]] == ["a"]


@pytest.mark.asyncio
async def test_large_batches_split_before_exceeding_token_budget(provider, monkeypatch):
    monkeypatch.setattr(service, "estimate_request_tokens", lambda prompt, json_mode: 1000 if '"id": "a"' in prompt and '"id": "c"' in prompt else 100)
    monkeypatch.setattr(service.token_limiter, "tpm_limit", 500)
    await service.complete_difficulty_proposals(payload())
    assert provider.await_count == 2


@pytest.mark.asyncio
async def test_impossible_budget_fails_without_sending_request(provider, monkeypatch):
    monkeypatch.setattr(service.token_limiter, "tpm_limit", 1)
    with pytest.raises(ValueError, match="token budget"):
        await service.complete_difficulty_proposals(payload())
    provider.assert_not_awaited()
