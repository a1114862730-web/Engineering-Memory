"""Contract-visible Recall equality and independent-request freshness."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[2]),
                str(Path(__file__).resolve().parents[2] / "console")]

from runtime.fts5_discovery import Fts5DiscoveryIndex, FTS_HEALTH_UNAVAILABLE


def normalized(pack):
    return {key: value for key, value in pack.items() if key != "generated_at"}


@pytest.mark.parametrize("intent", ["CURRENT_CONTEXT", "HISTORY", "WHY", "DECISION",
                                    "INCIDENT", "EVIDENCE", "PROVENANCE", "TIMELINE"])
@pytest.mark.parametrize("budget", [1500, 8000])
def test_legacy_and_scoped_recall_have_identical_complete_semantics(recall_engine, intent, budget):
    request = {"query": "canonical", "project_id": "project:sandbox-alpha",
               "intent": intent, "budget": budget}
    def legacy(index, queries, **kw):
        return [index.search(query, **kw) for query in queries]
    with patch.object(Fts5DiscoveryIndex, "search_many", legacy):
        before = normalized(recall_engine.recall(request))
    after = normalized(recall_engine.recall(request))
    # Includes rankings, included/excluded, why_recalled/why_excluded, warnings,
    # canonical revision and the complete budget report, without field cherry-picking.
    assert before == after


def test_each_recall_revalidates_even_on_the_same_engine(recall_engine):
    original = Fts5DiscoveryIndex.health
    seen = []
    def health(index):
        seen.append(index)
        return original(index)
    with patch.object(Fts5DiscoveryIndex, "health", health):
        a = recall_engine.recall({"query": "canonical", "project_id": "project:sandbox-alpha"})
        b = recall_engine.recall({"query": "canonical", "project_id": "project:sandbox-alpha"})
    assert len(seen) == 2 and seen[0] is not seen[1]
    assert normalized(a) == normalized(b)


def test_failed_discovery_never_continues_alias_searches(recall_engine):
    with patch.object(Fts5DiscoveryIndex, "health", return_value=FTS_HEALTH_UNAVAILABLE) as health:
        with patch.object(Fts5DiscoveryIndex, "_room_context") as query_body:
            pack = recall_engine.recall({"query": "canonical", "project_id": "project:sandbox-alpha"})
    assert health.call_count == 1
    query_body.assert_not_called()
    assert not any(reason.get("fts") for reason in pack["why_recalled"].values())


def test_concurrent_recalls_share_no_validation_state(recall_engine):
    request = {"query": "canonical", "project_id": "project:sandbox-alpha"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(recall_engine.recall, request) for _ in range(2)]
        outputs = [normalized(f.result(timeout=30)) for f in futures]
    assert outputs[0] == outputs[1]
