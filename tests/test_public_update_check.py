"""Offline checks of the public wheel's release notification path."""
import asyncio
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch

import httpx
import test_public_journey as journey

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "console"), str(ROOT), *sys.path]):
    import emh
    from console_runtime import update_check as updates


def release(version, **fields):
    return {
        "tag_name": f"v{version}", "draft": False,
        "prerelease": ".dev" in version or "rc" in version,
        "assets": [{"name": f"engineering_memory_hub-{version}-py3-none-any.whl",
                    "state": "uploaded"}],
        **fields,
    }


class PublicUpdateTests(unittest.TestCase):
    def test_numeric_order_channels_and_only_ready_wheels(self):
        rows = [release("0.40.0.dev10"), release("0.40.0.dev9"),
                release("0.41.0.dev1", draft=True), release("0.42.0", assets=[]),
                release("0.43.0", assets=release("0.42.0")["assets"]),
                release("0.44.0", tag_name="v0.44.0\ninvalid"),
                release("0.45.0", prerelease="false"), {}, None]
        rows.append(release("0.46.0"))
        rows[-1]["assets"][0]["state"] = "starter"
        self.assertEqual(updates.latest_version("0.40.0.dev9", rows), "0.40.0.dev10")
        rows += [release("0.40.0"), release("0.40.0rc2"), release("0.41.0.dev1")]
        self.assertEqual(updates.latest_version("0.40.0.dev10", rows[:-1]), "0.40.0")
        self.assertEqual(updates.latest_version("0.40.0", rows), "0.40.0")
        self.assertEqual(updates.latest_version("0.40.0rc1", rows), "0.41.0.dev1")
        self.assertIsNone(updates.latest_version("0.40.0", [release("0.42.0.dev1", prerelease=False),
                                                             release("0.43.0", prerelease=True)]))

    def test_request_is_fixed_anonymous_and_does_not_forward_release_text_or_links(self):
        latest = release("0.40.0.dev34", body="external text", html_url="https://example.org")
        with patch.dict(os.environ, {"GITHUB_TOKEN": "sample-ignored"}), \
                patch.object(httpx, "stream", return_value=self.response([latest])) as stream:
            result = updates.check("0.40.0.dev33")
        self.assertEqual(result, {
            "status": "UPDATE_AVAILABLE", "installed": "0.40.0.dev33",
            "latest": "0.40.0.dev34",
            "release_url": "https://github.com/a1114862730-web/Engineering-Memory/releases/tag/v0.40.0.dev34",
        })
        self.assertEqual(stream.call_args.args, ("GET",
            "https://api.github.com/repos/a1114862730-web/Engineering-Memory/releases?per_page=100"))
        options = stream.call_args.kwargs
        self.assertFalse(options["trust_env"])
        self.assertFalse(options["follow_redirects"])
        self.assertLessEqual(options["timeout"], 5)
        self.assertEqual(set(options["headers"]), {"Accept", "User-Agent", "Accept-Encoding"})
        self.assertNotIn("dev33", str(options))
        self.assertNotIn("sample-ignored", str(options))

    @staticmethod
    def response(value, status=200):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        return closing(httpx.Response(status, stream=httpx.ByteStream(raw)))

    def test_network_and_format_failures_never_mean_current(self):
        for response in (self.response([], 403), self.response([], 302),
                         self.response(b"not json"), self.response({"message": "error"}),
                         self.response([]), self.response([release("0.41.0", assets=[])]),
                         self.response(b" " * updates.MAX_BYTES + b"[]")):
            with patch.object(httpx, "stream", return_value=response):
                self.assertEqual(updates.check("0.40.0")["status"], "UNAVAILABLE")
        with patch.object(httpx, "stream", side_effect=httpx.ReadTimeout("sample-private")):
            self.assertEqual(updates.check("0.40.0"), {"status": "UNAVAILABLE", "installed": "0.40.0"})

    def test_stays_running_after_outage_and_notifies_once_per_version(self):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = [False, False, False, True]
        monitor = updates.UpdateMonitor("0.40.0.dev33")
        with patch.object(updates, "fetch_releases", side_effect=[
                httpx.ConnectError("offline"), [release("0.40.0.dev34")],
                [release("0.40.0.dev34")], [release("0.40.0.dev35")]]) as fetch, \
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            monitor.run(stop)
            self.assertIn("dev35", monitor.notice)
            self.assertEqual(fetch.call_count, 4)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(len(stderr.getvalue().splitlines()), 2)
        self.assertEqual([call.args[0] for call in stop.wait.call_args_list],
                         [3600, 86400, 86400, 86400])

    def test_stop_during_fetch_does_not_report(self):
        stop = threading.Event()
        def fetch():
            stop.set()
            return [release("0.41.0")]
        monitor = updates.UpdateMonitor("0.40.0")
        with patch.object(updates, "fetch_releases", fetch), redirect_stderr(io.StringIO()) as stderr:
            monitor.run(stop)
        self.assertIsNone(monitor.notice)
        self.assertEqual(stderr.getvalue(), "")

    def test_outage_preserves_last_notice_but_withdrawn_release_clears_it(self):
        monitor = updates.UpdateMonitor("0.40.0.dev33")
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        with patch.object(updates, "fetch_releases", side_effect=[
                [release("0.40.0.dev34")], httpx.ConnectError("offline"),
                [release("0.40.0.dev33")]]), redirect_stderr(io.StringIO()):
            monitor.run(stop)
            monitor.run(stop)
            self.assertIn("dev34", monitor.notice)
            monitor.run(stop)
            self.assertIsNone(monitor.notice)

    def test_source_does_not_inherit_installed_wheel_and_disabled_is_offline(self):
        self.assertIsNone(updates.installed_version())
        with patch.dict(os.environ, {"EMH_UPDATE_CHECK": "0"}), \
                patch.object(updates, "installed_version", return_value="0.40.0.dev33"), \
                patch.object(updates, "fetch_releases") as fetch, redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(updates.automatic_monitor())
            self.assertEqual(emh.main(["update-check"]), 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "DISABLED")
            fetch.assert_not_called()

    def test_manual_check_has_one_json_result_without_workspace_or_credentials(self):
        for version, status in (("0.40.0.dev32", "UPDATE_AVAILABLE"), ("0.40.0.dev33", "UP_TO_DATE"),
                                ("0.40.0.dev34", "UP_TO_DATE")):
            with patch.dict(os.environ, {"EMH_UPDATE_CHECK": "1"}), \
                    patch.object(updates, "installed_version", return_value=version), \
                    patch.object(updates, "fetch_releases", return_value=[release("0.40.0.dev33")]), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(emh.main(["update-check"]), 0)
                self.assertEqual(json.loads(out.getvalue())["status"], status)


class PublicUpdateGateway(unittest.TestCase):
    cli_run = journey.PublicJourney.cli_run
    gateway = journey.PublicJourney.gateway

    def test_real_gateway_only_exposes_cached_notice_after_authentication(self):
        journey.PublicJourney.setUp(self)
        self.cli_run("setup", "init", *self.roots, "--project-id", journey.PROJECT,
                     "--actor-id", journey.ACTOR, "--actor-role", "OWNER",
                     "--credential-stdin", stdin=self.token + "\n")
        self.env.pop("EMH_UPDATE_CHECK")
        # Substitute the remote boundary, keeping the actual CLI, worker,
        # transport, authentication, and stop-file lifecycle in the test.
        bootstrap = "import sys\n"
        if not journey.USE_INSTALLED:
            bootstrap += f"sys.path[:0] = {[str(ROOT / 'console'), str(ROOT)]!r}\n"
        bootstrap += "import emh\nfrom console_runtime import update_check as u\n"
        if not journey.USE_INSTALLED:
            bootstrap += "u.installed_version = lambda: '0.40.0.dev33'\n"
        bootstrap += f"u.fetch_releases = lambda: {[release('99.0.0')]!r}\n"
        bootstrap += "raise SystemExit(emh.main())"
        self.cli = [sys.executable, "-B", "-c", bootstrap]

        async def verify(url):
            async with journey.session(url, self.token) as client:
                for _ in range(30):
                    identity = await journey.call(client, "emh_actor_context")
                    self.assertEqual(identity["status"], "OK")
                    if any("99.0.0" in text for text in identity["warnings"]):
                        break
                    await asyncio.sleep(0.1)
                else:
                    self.fail("No update warning on authenticated identity")
                self.assertEqual(identity["result"]["identity_semantics"], "IDENTITY_ONLY")
                contract = await journey.call(client, "emh_write_contract")
                self.assertNotIn("99.0.0", json.dumps(contract))
            async with journey.session(url, None) as client:
                denied = await journey.call(client, "emh_actor_context")
                self.assertEqual(denied["status"], "ACTOR_CREDENTIAL_REQUIRED")
                self.assertNotIn("99.0.0", json.dumps(denied))

        with self.gateway() as url:
            asyncio.run(verify(url))
