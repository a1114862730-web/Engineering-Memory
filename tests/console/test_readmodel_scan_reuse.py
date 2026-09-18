"""Exact reuse may reduce repeated work, never change publication decisions."""
import re
import pytest
from runtime import readmodel_builder as module


def test_build_reuse_preserves_every_output_byte(tmp_path, monkeypatch):
    from tools.sqlite_restore_lab import freeze_seed
    from runtime.sqlite_projection import SQLiteProjection
    root = tmp_path / 'synthetic-scan-world'
    freeze_seed(root)
    projection = SQLiteProjection(str(root / 'canonical'))
    projection.open()
    monkeypatch.setattr(module, '_now_iso', lambda: '2026-09-19T00:00:00Z')
    try:
        builder = module.ReadModelBuilder(projection)
        uncached = module.ReadModelBuilder.build.__wrapped__(builder, commit=False)
        cached = builder.build(commit=False)
        assert cached == uncached
        assert module._BUILD_SCAN_CACHE.get() is None
    finally:
        projection.close()


def test_reuse_keeps_positive_negative_and_structured_scan_results(monkeypatch):
    values = [
        'Ordinary engineering fact',
        {'safe': 'token: true', 'credential': 'api_key="synthetic-fixture-secret-value"'},
        'ENGINEERING_FACT_RECEIPT_V1\nresulting_state={"path":"C:\\\\fixture\\\\private"}',
        ['中文', 'secret', 'Ordinary engineering fact'],
    ]
    expected = [module._scan_content(value) for value in values]
    calls = []
    original = module._scan_text
    def observed(value):
        calls.append(value)
        return original(value)
    monkeypatch.setattr(module, '_scan_text', observed)
    @module._reuse_build_scans
    def twice():
        first = [module._scan_content(value) for value in values]
        count = len(calls)
        second = [module._scan_content(value) for value in values]
        assert len(calls) == count
        # Callers cannot mutate the stored detection result.
        first[0][0].add('caller-local-marker')
        assert module._scan_content(values[0]) == expected[0]
        return second
    assert twice() == expected
    assert expected[1][0] and expected[2][0]
    assert not expected[0][0]
    assert module._BUILD_SCAN_CACHE.get() is None


def test_reuse_binds_current_rules_and_clears_after_exception(monkeypatch):
    marker = 'synthetic-rule-update-marker'
    @module._reuse_build_scans
    def change_rules():
        assert not module._scan_content(marker)[0]
        monkeypatch.setattr(module, 'HIGH_RISK_SECRET_PATTERNS',
                            module.HIGH_RISK_SECRET_PATTERNS + [re.compile(marker)])
        assert marker in module._scan_content(marker)[0]
        raise RuntimeError('owned test exception')
    with pytest.raises(RuntimeError, match='owned test exception'):
        change_rules()
    assert module._BUILD_SCAN_CACHE.get() is None


@pytest.mark.parametrize('limit', ['entries', 'characters'])
def test_full_reuse_cache_still_scans_new_values(limit):
    @module._reuse_build_scans
    def full_cache():
        module._scan_content('initialize rules')
        cache = module._BUILD_SCAN_CACHE.get()
        if limit == 'entries':
            cache['values'] = {str(index): (frozenset(), frozenset()) for index in range(32768)}
        else:
            cache['characters'] = 16_000_000
        count = len(cache['values'])
        result = module._scan_content('api_key="synthetic-overflow-secret-value"')
        assert result[0]
        assert len(cache['values']) == count
    full_cache()
    assert module._BUILD_SCAN_CACHE.get() is None


def test_indexed_dump_check_equals_complete_substring_search():
    import random
    from runtime.jcs import canonical_json
    rng = random.Random(20260919)
    dumps = [canonical_json({'authority_scope': 'ROOM', 'entity_id': str(index),
                             'claim': '中文 😀 ' + str(index)}) for index in range(30)]
    dumps += ['', '{}', 'aaaa', 'aaaaa', 'a' * 20, 'a' * 20 + 'b']
    contents = ['nothing disclosed', 'a' * 31, ''.join(dumps), '\\"escaped\\"']
    for _ in range(60):
        chosen = rng.sample(dumps, 5)
        contents.append('before|' + '|between|'.join(chosen) + '|after')
        contents.append('before|' + '|'.join(value[:-1] + 'X' for value in chosen) + '|after')
    for content in contents:
        starts = {}
        for dump in dumps:
            assert module._canonical_dump_present(content, dump, starts) == (dump in content)
