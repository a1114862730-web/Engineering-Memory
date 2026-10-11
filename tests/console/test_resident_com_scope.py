"""Real Windows COM thread lifecycle; no tasks are created or changed."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console')]
from console_runtime.windows_installation import com_thread_scope, Scheduler
from console_runtime.mcp_server import _GatewayExecution

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows COM contract')


def test_uninitialized_worker_and_balanced_scope_real_com():
    import pythoncom  # Deliberately import on main thread before worker starts.
    def observe():
        return Scheduler().observe('EMH-ISOLATED-NONEXISTENT-COM-PROBE')
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(Exception) as missing:
            pool.submit(observe).result()
        assert missing.value.hresult == -2147221008
        def scoped():
            with com_thread_scope():
                assert observe() is None
                with com_thread_scope():  # S_FALSE still owns one balancing call.
                    assert observe() is None
                assert observe() is None
        pool.submit(scoped).result()
        with pytest.raises(Exception) as balanced:
            pool.submit(observe).result()
        assert balanced.value.hresult == -2147221008


def test_apartment_conflict_does_not_enter_or_uninitialize_owner():
    import pythoncom
    def probe():
        pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
        try:
            with pytest.raises(OSError) as conflict:
                with com_thread_scope():
                    pytest.fail('incompatible apartment was admitted')
            assert conflict.value.winerror == -2147417850
            assert Scheduler().observe('EMH-ISOLATED-NONEXISTENT-COM-PROBE') is None
        finally:
            pythoncom.CoUninitialize()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(probe).result()


def test_actual_gateway_execution_worker_owns_com_context():
    import pythoncom
    async def probe():
        execution = _GatewayExecution()
        for _ in range(3):
            assert await execution.run()(lambda: Scheduler().observe(
                'EMH-ISOLATED-NONEXISTENT-COM-PROBE'))() is None
    asyncio.run(probe())
