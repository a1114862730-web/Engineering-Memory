"""Real 8/300/1000-item history; intentionally included in the official full suite."""
import gc
import json
import time

import pytest

from persisted_chain_helpers import corpus, recover, fresh_recover


@pytest.mark.parametrize("count", [8, 300, 1000], ids=["small", "medium", "large"])
def test_real_persisted_chain_and_new_os_process(tmp_path, count):
    root = tmp_path / "store"
    started = time.perf_counter_ns()
    result, task = corpus(root, count)
    expected = recover(root, result["receipt_id"], task)
    assert expected["state"]["canonical_revision"] == result["canonical_revision"]
    # Freeze data, not objects. Child starts from an unrelated cwd with no PYTHONPATH.
    frozen = json.loads(json.dumps(expected["state"]))
    del expected
    gc.collect()
    fresh = fresh_recover(root, result["receipt_id"], task, tmp_path)
    assert fresh["state"] == frozen
    print(json.dumps({"corpus_size": count, "duration_ms":
        (time.perf_counter_ns() - started) // 1000000,
        "state": {key: value for key, value in frozen.items() if key != "projection"},
        "fresh_process_calls": fresh["calls"], "revisions_consistent": True}))
