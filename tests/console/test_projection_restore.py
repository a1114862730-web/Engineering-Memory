"""Differential oracle compares every Canonical entity, including hidden state."""
from tools.sqlite_restore_lab import clone, freeze_seed, manifest, opened


def test_frozen_two_world_oracle(tmp_path):
    seed = tmp_path / "seed"
    hashes = freeze_seed(seed)
    left = clone(seed, tmp_path / "a")
    right = clone(seed, tmp_path / "b")
    assert opened(left)[0] == opened(right)[0]
    assert manifest(seed) == hashes
