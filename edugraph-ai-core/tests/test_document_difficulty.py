from unittest.mock import AsyncMock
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
def provider(monkeypatch):
    monkeypatch.setattr(service.token_limiter, "tpm_limit", 100000)
    async def propose(prompt, version, inputs, json_mode):
        return {"concepts": [{"id": c["id"], "proposed_difficulty": 2,
                              "difficulty_reason": "Estimated learning demands", "difficulty_estimated": False}
                             for c in inputs]}
    mock = AsyncMock(side_effect=propose)
    monkeypatch.setattr(service.llm_client, "generate", mock)
    return mock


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
