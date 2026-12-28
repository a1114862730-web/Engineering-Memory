"""Run with the project's dependencies installed: python -B tests/test_public_journey.py

Add --installed to exercise the current interpreter's installed emh console script.
All state, credentials and discovery data belong to one disposable workspace.
"""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from importlib.util import find_spec
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


PROJECT = "project:demo"
ACTOR = "LOCAL_OWNER"
SUBMIT = "emh_submit_engineering_receipt"
SOURCE_CLI = Path(__file__).resolve().parents[1] / "console" / "emh.py"
USE_INSTALLED = not SOURCE_CLI.is_file()


@asynccontextmanager
async def session(url, credential):
    headers = {"Authorization": f"Bearer {credential}"} if credential else {}
    async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=60) as http:
        async with streamable_http_client(url, http_client=http) as (reader, writer, _):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                yield client


async def call(client, tool, **arguments):
    reply = await client.call_tool(tool, arguments)
    if reply.isError or not isinstance(reply.structuredContent, dict):
        raise AssertionError(f"{tool} did not return a structured result")
    return reply.structuredContent


def private_windows_acl(path):
    # Python may express mkdtemp's owner grant as OWNER RIGHTS. Give this fresh
    # directory the same private grant with the actual current logon SID.
    import win32api
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    try:
        sid = security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()
    owner = security.ConvertSidToStringSid(sid)
    descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{owner})", 1)
    security.SetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT,
        security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, descriptor.GetSecurityDescriptorDacl(), None)


class PublicJourney(unittest.TestCase):
    def setUp(self):
        # The standalone authority checks Windows directory ACLs up to the root.
        # A child of the user's profile also works on hosts with a shared TEMP.
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="emh-journey-", dir=Path.home())))
        if os.name == "nt":
            private_windows_acl(self.root)
        for directory in ("install", "resource", "profile", "config", "tmp"):
            (self.root / directory).mkdir()
        self.env = {name: os.environ[name] for name in (
            "PATH", "SystemRoot", "SystemDrive", "WINDIR", "COMSPEC", "PATHEXT",
            "LANG", "LC_ALL",
        ) if name in os.environ}
        for key in ("HOME", "USERPROFILE"):
            self.env[key] = str(self.root / "profile")
        for key in ("XDG_CONFIG_HOME", "LOCALAPPDATA", "APPDATA"):
            self.env[key] = str(self.root / "config")
        for key in ("TEMP", "TMP", "TMPDIR"):
            self.env[key] = str(self.root / "tmp")
        self.env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", EMH_UPDATE_CHECK="0",
                        PYTHONIOENCODING="utf-8", PYTHON_COLORS="0", NO_COLOR="1")
        if USE_INSTALLED:
            name = "emh.exe" if os.name == "nt" else "emh"
            self.cli = [str(Path(sysconfig.get_path("scripts")) / name)]
        else:
            self.cli = [sys.executable, "-B", str(SOURCE_CLI)]
        self.roots = ["--state-root", str(self.root / "state"),
                      "--install-root", str(self.root / "install"),
                      "--resource-root", str(self.root / "resource")]
        self.token = secrets.token_urlsafe(32)

    def cli_run(self, *args, stdin=None):
        result = subprocess.run([*self.cli, *args], input=stdin, capture_output=True,
                                text=True, encoding="utf-8", cwd=self.root,
                                env=self.env, timeout=90)
        # Never include the credential in test output (even on a product regression).
        if self.token in result.stdout or self.token in result.stderr:
            self.fail("CLI exposed the disposable credential")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def check_status(self):
        result = json.loads(self.cli_run("setup", "status", *self.roots).stdout)
        self.assertEqual(result["state_class"], "RECOGNIZED_COMPLETE_EMH")
        self.assertEqual(result["status"], "OK")

    @contextmanager
    def gateway(self):
        # Choose a free loopback port independently for each launch.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"
        run = self.root / "state" / "run"
        locator = run / "discovery.json"
        stop = run / "gateway-stop.request"
        args = [*self.cli, "mcp-serve", *self.roots, "--host", "127.0.0.1",
                "--port", str(port), "--delegation-mode", "DELEGATED",
                "--standalone-local-writes"]
        process = subprocess.Popen(args, cwd=self.root, env=self.env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    _, error = process.communicate()
                    self.fail("Gateway exited during startup: " +
                              error.decode("utf-8", "replace").replace(self.token, "[redacted]"))
                if locator.is_file() and json.loads(locator.read_bytes())["gateway"] == url:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=1):
                            break
                    except (ConnectionRefusedError, TimeoutError):
                        pass
                time.sleep(0.1)
            else:
                self.fail("Timed out waiting for the disposable loopback gateway")
            record = json.loads(self.cli_run("discover", "--state-root",
                                             str(self.root / "state")).stdout)
            self.assertEqual(record["gateway"], url)
            entry = Path(record["cli_entry"])
            self.assertTrue(entry.is_absolute() and entry.is_file())
            self.assertEqual(entry.name, "emh.py")
            expected = Path(find_spec("emh").origin) if USE_INSTALLED else SOURCE_CLI
            self.assertTrue(entry.samefile(expected))
            yield url
        finally:
            try:
                if process.poll() is None:
                    stop.write_text("{}", encoding="utf-8")
                process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                self.fail("Gateway did not stop after its stop-file request")
            finally:
                process.stderr.close()
        self.assertEqual(process.returncode, 0, "Graceful shutdown failed")

    async def write(self, url, receipt):
        async with session(url, None) as client:
            denial = await call(client, "emh_actor_context")
        self.assertEqual(denial["status"], "ACTOR_CREDENTIAL_REQUIRED")
        async with session(url, self.token) as client:
            contract = await call(client, "emh_write_contract")
            self.assertEqual(contract["actor"]["actor_id"], ACTOR)
            admission = contract["result"]["write_admission"]
            self.assertIs(admission["writable"], True)
            self.assertEqual(admission["write_authority_source"], "STANDALONE_LOCAL_WORKSPACE")
            self.assertIn(SUBMIT, admission["admitted_write_tools"])
            committed = await call(client, SUBMIT, receipt=receipt)
        self.assertEqual(committed.get("canonical_effect"), "CANONICAL_COMMITTED",
                         committed.get("reason_code") or committed.get("status"))
        self.assertTrue(committed["receipt_id"].startswith("EFR-"))
        self.assertTrue(committed["candidate_id"].startswith("CAND-"))
        return committed

    async def check_response_examples(self, url, receipt, committed):
        # Backup and migration journeys share write(). Keep this exercise
        # separate so those tests send only their own planned requests.
        async with session(url, self.token) as client:
            contract = await call(client, "emh_write_contract")
            section = contract["result"]["primary_receipt_route"]["response_examples_section"]
            self.assertEqual(section, "RECEIPT_PRODUCER")
            details = await call(client, "emh_write_contract", section=section)
            producer = details["result"]["receipt_producer"]
            self.assertIs(producer["response_handling"]["resubmit_while_unknown"], False)
            examples = producer["response_examples"]
            template = producer["request_shape"]["receipt"]
            self.assertEqual(set(template), set(producer["required_fields"]) | {"submission_key"})
            shape = producer["first_write"]
            self.assertEqual(shape["baseline_starting_state"], {"type": "object", "required": False})
            self.assertEqual(set(shape["arrays"]), {k for k, v in template.items() if isinstance(v, list)})
            self.assertTrue(all(template[k] == [] for k in shape["arrays"] if k != "facts"))
            self.assertIn("outcome.result", shape["strings"])
            wrong = dict(receipt, submission_key=receipt["submission_key"] + "-baseline",
                         baseline_starting_state="SYNTHETIC_WRONG_TYPE")
            for check in (False, True):
                response = await client.call_tool(SUBMIT, {"receipt": wrong, "status_only": check})
                self.assertFalse(response.isError)
                wire = response.structuredContent
                if check:
                    self.assertEqual(wire["query_status"], "RESOLVED")
                error = wire["result"] if check else wire
                self.assertEqual(error["reason_code"], "INVALID_PRODUCER_INPUT")
                self.assertIs(error["candidate_created"], False)
                self.assertEqual(error["canonical_effect"], "NONE")
                self.assertNotIn("SYNTHETIC_WRONG_TYPE", json.dumps(wire))
                detail = error["diagnostic"]
                self.assertEqual(detail["field_path"], "baseline_starting_state")
                self.assertEqual(detail["rule_id"], "BASELINE_STARTING_STATE_OBJECT")
                self.assertEqual(detail["expected_type"], "object")
                self.assertIs(detail["optional"], True)
                self.assertIs(detail["automatic_retry"], False)
                self.assertIn("omit", detail["guidance"].lower())
                visible = json.loads(response.content[0].text)
                self.assertEqual((visible["result"] if check else visible)["diagnostic"], detail)
                self.assertNotIn("SYNTHETIC_WRONG_TYPE", response.content[0].text)

            def check_excerpt(actual, excerpt):
                for field, value in excerpt.items():
                    if isinstance(value, dict):
                        check_excerpt(actual[field], value)
                    else:
                        self.assertEqual(actual[field], value, field)

            # Distinct synthetic inputs. A resolved query can also return a refusal.
            unseen = dict(receipt, submission_key=receipt["submission_key"] + "-unseen")
            pending = await call(client, SUBMIT, receipt=unseen, status_only=True)
            check_excerpt(pending, examples["status_only_pending"])
            self.assertEqual(pending["query_status"], "PENDING")
            invalid = dict(receipt, submission_key=receipt["submission_key"] + "-invalid", undeclared=True)
            rejected = await call(client, SUBMIT, receipt=invalid)
            self.assertNotIn("result", rejected)
            check_excerpt(rejected, examples["submit_rejected"])
            refusal = await call(client, SUBMIT, receipt=invalid, status_only=True)
            check_excerpt(refusal, examples["status_only_resolved_rejection"])
            self.assertEqual(refusal["query_status"], "RESOLVED")
            self.assertEqual(refusal["result"]["canonical_effect"], "NONE")
            self.assertNotIn("result", committed)
            check_excerpt(committed, examples["submit_accepted"])
            resolved = await call(client, SUBMIT, receipt=receipt, status_only=True)
            check_excerpt(resolved, examples["status_only_resolved"])
            self.assertEqual(resolved["result"]["receipt_id"], committed["receipt_id"])

    async def recall(self, url, search_term, fact, receipt_id, *, actor=ACTOR):
        # Only the search term and project identify the record on the wire.
        async with session(url, self.token) as client:
            response = await call(client, "emh_recall", query=search_term,
                                  project_id=PROJECT, intent="CURRENT_CONTEXT",
                                  include_history=True, include_provenance=True)
        self.assertEqual(response["status"], "OK")
        self.assertEqual(response["actor"]["actor_id"], actor)
        result = response["result"]
        self.assertTrue(any(fact in item.get("claim", "")
                            for item in result["included"]["memories"]),
                        "Fresh session did not return the observed command, exit code and stdout")
        self.assertTrue(any(source.get("source_ref") == f"agent-report://{actor}/{receipt_id}"
                            and source.get("source_revision") == receipt_id
                            for source in result["provenance"]),
                        "Fresh session did not return provenance for the committed receipt")

    async def confirm(self, url, receipt, committed, expected_effect):
        async with session(url, self.token) as client:
            response = await call(client, SUBMIT, receipt=receipt, status_only=True)
        self.assertEqual(response["query_status"], "RESOLVED")
        self.assertEqual(response["result"]["canonical_effect"], expected_effect)
        for key in ("receipt_id", "candidate_id", "canonical_revision"):
            self.assertEqual(response["result"][key], committed[key], key)

    def test_first_write_with_custom_actor(self):
        # Exercise both complete argument examples at the maximum actor length.
        actor = "FIRST_CLIENT_" + "TEST_" * 8 + "ID_" + secrets.token_hex(4).upper()
        self.assertEqual(len(actor), 64)
        self.cli_run("setup", "init", *self.roots, "--project-id", PROJECT,
                     "--actor-id", actor, "--actor-role", "OWNER",
                     "--enable-standalone-local-writes", "--credential-stdin",
                     stdin=self.token + "\n")
        self.check_status()
        term = "setupcheck" + secrets.token_hex(5)
        fact = f"{term} initialized a disposable workspace and verified setup status."
        unknown = "UNREGISTERED_CLIENT"

        async def examples(client, expected):
            samples = {}
            for section in ("RECEIPT_PRODUCER", "RECEIPT_FIRST", "FULL"):
                contract = await call(client, "emh_write_contract", section=section)
                self.assertEqual(contract["status"], "OK", section)
                result = contract["result"]
                if section != "RECEIPT_FIRST":
                    producer = result["receipt_producer"]["request_shape"]["receipt"]
                    with self.subTest(section=section, expected=expected, field="executor.actor"):
                        self.assertEqual(producer["executor"]["actor"], expected)
                    if section == "RECEIPT_PRODUCER":
                        part = result["receipt_producer"]
                        submit = part["request_shape"]
                        check = part["result_confirmation"]["request"]
                        self.assertEqual(set(submit), {"receipt"})
                        self.assertEqual(check, {**submit, "status_only": True})
                        self.assertIs(check["status_only"], True)
                        guide = part["first_write"]["instructions"]
                        self.assertIn("result_confirmation.request", guide)
                        self.assertNotIn("request_shape.receipt", guide)
                        samples["producer"] = producer
                        samples["submit"] = submit
                        samples["check"] = check
                        samples["version"] = part["result_confirmation"]["version"]
                if section != "RECEIPT_PRODUCER":
                    full = result["receipt_first"]["request_shape"]["receipt"]
                    with self.subTest(section=section, expected=expected, field="actor"):
                        self.assertEqual(full["actor"], expected)
                    if section == "RECEIPT_FIRST":
                        samples["full"] = full
            return samples

        async def exercise(url):
            async with session(url, None) as client:
                await examples(client, "YOUR_ACTOR_ID")
            async with session(url, self.token) as client:
                context = await call(client, "emh_actor_context")
                identity = context["result"]["actor"]
                self.assertEqual(identity["actor_id"], actor)
                self.assertIs(identity["registered"], True)
                self.assertEqual(identity["onboarding_status"], "ENABLED")
                contract = await call(client, "emh_write_contract")
                self.assertIn(SUBMIT, contract["result"]["write_admission"]["admitted_write_tools"])
                samples = await examples(client, actor)
                # These two common misreadings must fail at the tool boundary.
                for malformed in (samples["producer"],
                                  {"version": samples["version"], "request": samples["check"]}):
                    rejected = await client.call_tool(SUBMIT, malformed)
                    self.assertTrue(rejected.isError)
                    self.assertFalse(rejected.structuredContent)
                producer = dict(samples["producer"], project_id=PROJECT, task_id="TASK-SETUP",
                                goal_id="GOAL-FIRST-RECALL", facts=[{"fact": fact}],
                                outcome={"result": "PASS", "resulting_state": {"initialized": True}},
                                constraints=[], next_actions=[])
                bad = dict(producer, executor={"actor": unknown, "actor_role": "CONSTRUCTOR"})
                bad.pop("submission_key")
                full = dict(samples["full"], project_id=PROJECT, actor=unknown)
                for kind, data, field in (
                    ("keyed", dict(bad, submission_key=term + "-invalid"), "executor.actor"),
                    ("unkeyed", bad, "executor.actor"),
                    ("full", full, "actor"),
                ):
                    result = await call(client, SUBMIT, receipt=data)
                    self.assertEqual(result["reason_code"], "ACTOR_NOT_REGISTERED")
                    self.assertIs(result["candidate_created"], False)
                    self.assertEqual(result["canonical_effect"], "NONE")
                    with self.subTest(input_kind=kind):
                        self.assertFalse(unknown in json.dumps(result), "Invalid actor echoed")
                        diagnostic = result.get("diagnostic") or {}
                        self.assertEqual(diagnostic.get("field_path"), field)
                        self.assertEqual(diagnostic.get("suggested_tool"), "emh_actor_context")
                        self.assertIs(diagnostic.get("automatic_retry"), False)

                # These were distinct, definitive refusals. Attribute this new
                # operation to the actual initializer, never a model display name.
                context = await call(client, "emh_actor_context")
                executor = context["result"]["actor"]["actor_id"]
                self.assertEqual(executor, actor)
                receipt = dict(producer, submission_key=term,
                               executor={"actor": executor, "actor_role": "CONSTRUCTOR"})
                committed = await call(client, SUBMIT, **dict(samples["submit"], receipt=receipt))
                self.assertEqual(committed.get("canonical_effect"), "CANONICAL_COMMITTED",
                                 committed.get("reason_code") or committed.get("status"))
                self.assertEqual(committed["receipt_executor"], receipt["executor"])
                checked = await call(client, SUBMIT, **dict(samples["check"], receipt=receipt))
                self.assertEqual(checked["query_status"], "RESOLVED")
                self.assertEqual(checked["result"]["receipt_id"], committed["receipt_id"])
            await self.confirm(url, receipt, committed, "CANONICAL_COMMITTED")
            await self.recall(url, term, fact, committed["receipt_id"], actor=actor)

        with self.gateway() as url:
            asyncio.run(exercise(url))

    def test_first_recall_and_restart(self):
        help_result = self.cli_run("--help")
        line = help_result.stdout.splitlines()[0].strip()
        self.assertIn("emh", line)
        search_term = "firstcheck" + secrets.token_hex(5)
        fact = f"{search_term} ran emh --help, exit {help_result.returncode}, stdout: {line}"
        receipt = {
            "producer_input_version": "EMH_RECEIPT_PRODUCER_INPUT_V1",
            "project_id": PROJECT, "goal_id": "GOAL-FIRST-RECALL", "task_id": "TASK-HELP",
            "executor": {"actor": ACTOR, "actor_role": "READ_ONLY_REVIEWER"},
            "receipt_type": "VERIFICATION", "submission_key": search_term,
            "git_evidence_mode": "NOT_APPLICABLE",
            "outcome": {"result": "PASS", "resulting_state": {"cli_help_available": True}},
            "facts": [{"fact": fact}], "decisions": [], "friction": [],
            "verification": [{"command": "emh --help", "exit_code": help_result.returncode}],
            "evidence": [{"source": "emh --help stdout", "line": line}],
            "unresolved": [], "next_actions": [], "constraints": [],
            "extensions": {"observation": {
                "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "target": "emh --help", "target_revision": None,
            }},
        }
        init = self.cli_run("setup", "init", *self.roots, "--project-id", PROJECT,
                            "--actor-id", ACTOR, "--actor-role", "OWNER",
                            "--enable-standalone-local-writes", "--credential-stdin",
                            stdin=self.token + "\n")
        self.assertIs(json.loads(init.stdout)["standalone_local_writes_enabled"], True)
        self.check_status()
        with self.gateway() as url:
            committed = asyncio.run(self.write(url, receipt))
            asyncio.run(self.check_response_examples(url, receipt, committed))
            asyncio.run(self.recall(url, search_term, fact, committed["receipt_id"]))
            asyncio.run(self.confirm(url, receipt, committed, "CANONICAL_COMMITTED"))
        self.check_status()
        with self.gateway() as url:
            asyncio.run(self.recall(url, search_term, fact, committed["receipt_id"]))
            asyncio.run(self.confirm(url, receipt, committed, "EXISTING_CANONICAL"))
        self.check_status()


if __name__ == "__main__":
    if "--installed" in sys.argv:
        USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
