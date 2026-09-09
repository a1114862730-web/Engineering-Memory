"""Stdlib-only conformance runner for EMH platform evidence bundles."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
from platform_probe import (  # noqa: E402
    CAPABILITY_IDS,
    EVIDENCE_LEVELS,
    SCHEMA_VERSION,
    STATUSES,
    collect_bundle,
    sensitive_text_category,
)


TOP_LEVEL_FIELDS = {
    "schema_version", "observation_id", "observed_at", "evidence_level",
    "platform", "runtime", "environment", "capabilities", "git",
    "filesystem", "service_manager", "limitations", "warnings",
}
CAPABILITY_FIELDS = {
    "id", "status", "provider", "observed_value", "evidence", "errors",
    "reason_code", "errno_class",
}
FORBIDDEN_KEYS = {"username", "user_name", "token", "password", "credential", "secret", "ssh"}
VERSION_TEXT = re.compile(
    r"(?:REDACTED_METADATA|UNKNOWN|"
    r"(?:(?:Windows|Linux|Darwin|git version) )?"
    r"[0-9][A-Za-z0-9._+~-]*|"
    r"#[0-9]+(?: +(?:[A-Z][A-Z0-9_]*|[A-Z][a-z]{2}|"
    r"[0-9][0-9:+-]*))*)")
MACHINE_CODE = re.compile(r"[A-Z][A-Z0-9_]*")


class ConformanceError(ValueError):
    pass


def _fail(code):
    raise ConformanceError(code)


def _exact_mapping(value, fields, code):
    if not isinstance(value, dict) or set(value) != set(fields):
        _fail(code)


def _string_list(value, code):
    if (not isinstance(value, list) or any(not isinstance(item, str) for item in value)
            or any(not MACHINE_CODE.fullmatch(item) for item in value)
            or len(value) != len(set(value))):
        _fail(code)


def _version_text(value, code):
    if not isinstance(value, str) or not VERSION_TEXT.fullmatch(value):
        _fail(code)


def _machine_code(value, code):
    if not isinstance(value, str) or not MACHINE_CODE.fullmatch(value):
        _fail(code)


def _walk_sensitive(value, actual_home):
    if isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in FORBIDDEN_KEYS:
                _fail("SENSITIVE_KEY_FORBIDDEN")
            _walk_sensitive(item, actual_home)
    elif isinstance(value, list):
        for item in value:
            _walk_sensitive(item, actual_home)
    elif isinstance(value, str):
        category = sensitive_text_category(value, actual_home=actual_home)
        if category:
            _fail(category)


def validate_bundle(bundle):
    _exact_mapping(bundle, TOP_LEVEL_FIELDS, "TOP_LEVEL_FIELDS_INVALID")
    if bundle["schema_version"] != SCHEMA_VERSION:
        _fail("SCHEMA_VERSION_INVALID")
    if not re.fullmatch(r"PLATFORM-[A-F0-9]{32}", bundle["observation_id"]):
        _fail("OBSERVATION_ID_INVALID")
    try:
        observed = datetime.fromisoformat(bundle["observed_at"].replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        _fail("OBSERVED_AT_INVALID")
    if observed.tzinfo is None or bundle["evidence_level"] not in EVIDENCE_LEVELS:
        _fail("OBSERVATION_CONTEXT_INVALID")

    _exact_mapping(bundle["platform"], {"os", "version", "release", "architecture"},
                   "PLATFORM_FIELDS_INVALID")
    _exact_mapping(bundle["runtime"], {"python", "implementation"},
                   "RUNTIME_FIELDS_INVALID")
    _exact_mapping(bundle["environment"], {"home", "temp", "cwd", "path_separator"},
                   "ENVIRONMENT_FIELDS_INVALID")
    for value in (*bundle["platform"].values(), *bundle["runtime"].values(),
                  *bundle["environment"].values()):
        if not isinstance(value, str) or not value:
            _fail("IDENTITY_VALUE_INVALID")
    _version_text(bundle["platform"]["version"], "PLATFORM_VERSION_INVALID")
    _version_text(bundle["platform"]["release"], "PLATFORM_RELEASE_INVALID")
    _version_text(bundle["runtime"]["python"], "PYTHON_VERSION_INVALID")
    for key in ("home", "temp", "cwd"):
        allowed = {
            "home": r"<HOME>(?:/[^/]+)*",
            "temp": r"<TEMP>(?:/[^/]+)*",
            "cwd": r"<(?:HOME|TEMP|WORKSPACE|SYSTEM|EXTERNAL)>(?:/[^/]+)*",
        }[key]
        if not re.fullmatch(allowed, bundle["environment"][key]):
            _fail("PATH_NOT_SANITIZED")
    if len(bundle["environment"]["path_separator"]) != 1:
        _fail("PATH_SEPARATOR_INVALID")

    capabilities = bundle["capabilities"]
    if not isinstance(capabilities, list) or len(capabilities) != len(CAPABILITY_IDS):
        _fail("CAPABILITY_SET_INVALID")
    identifiers = []
    for capability in capabilities:
        _exact_mapping(capability, CAPABILITY_FIELDS, "CAPABILITY_FIELDS_INVALID")
        identifiers.append(capability["id"])
        if capability["status"] not in STATUSES:
            _fail("CAPABILITY_STATUS_INVALID")
        _machine_code(capability["provider"], "CAPABILITY_PROVIDER_INVALID")
        if not isinstance(capability["observed_value"], (str, bool, int, float, type(None))):
            _fail("CAPABILITY_OBSERVED_VALUE_INVALID")
        _string_list(capability["evidence"], "CAPABILITY_EVIDENCE_INVALID")
        _string_list(capability["errors"], "CAPABILITY_ERRORS_INVALID")
        for field in ("reason_code", "errno_class"):
            if capability[field] is not None:
                _machine_code(capability[field], "CAPABILITY_REASON_INVALID")
        if (capability["status"] == "NOT_APPLICABLE"
                and "TARGET_PROFILE_EXCLUDES_CAPABILITY" not in capability["evidence"]):
            _fail("NOT_APPLICABLE_WITHOUT_TARGET_PROFILE")
    if tuple(identifiers) != CAPABILITY_IDS:
        _fail("CAPABILITY_ORDER_OR_ID_INVALID")
    by_id = {item["id"]: item for item in capabilities}
    if by_id["PLATFORM_IDENTITY"]["observed_value"] != bundle["platform"]["os"]:
        _fail("PLATFORM_IDENTITY_CONTRADICTION")
    if by_id["ARCHITECTURE"]["observed_value"] != bundle["platform"]["architecture"]:
        _fail("ARCHITECTURE_CONTRADICTION")

    _exact_mapping(bundle["git"],
                   {"executable", "version", "availability", "repository_state"},
                   "GIT_FIELDS_INVALID")
    git = bundle["git"]
    if git["availability"] not in STATUSES:
        _fail("GIT_AVAILABILITY_INVALID")
    if git["repository_state"] not in (
            "INSIDE_WORK_TREE", "BARE_REPOSITORY", "NOT_REPOSITORY", "UNKNOWN"):
        _fail("GIT_REPOSITORY_STATE_INVALID")
    if git["executable"] is not None and (
            not isinstance(git["executable"], str) or not git["executable"]):
        _fail("GIT_EXECUTABLE_INVALID")
    if git["version"] is not None:
        _version_text(git["version"], "GIT_VERSION_INVALID")
    if by_id["GIT_CAPABILITY"]["status"] != git["availability"]:
        _fail("GIT_CAPABILITY_CONTRADICTION")
    if git["availability"] == "UNAVAILABLE" and (
            git["executable"] is not None or git["repository_state"] != "UNKNOWN"):
        _fail("GIT_UNAVAILABLE_SEMANTICS_INVALID")
    if git["availability"] == "SATISFIED" and (
            not isinstance(git["executable"], str)
            or not isinstance(git["version"], str)
            or git["repository_state"] == "UNKNOWN"):
        _fail("GIT_SATISFIED_SEMANTICS_INVALID")
    if git["availability"] == "NOT_APPLICABLE":
        _fail("GIT_NOT_APPLICABLE_REQUIRES_EXTERNAL_TARGET_PROFILE")
    if git["availability"] in ("BROKEN", "UNKNOWN") and git["repository_state"] != "UNKNOWN":
        _fail("GIT_FAILURE_REPOSITORY_STATE_INVALID")

    _exact_mapping(bundle["filesystem"],
                   {"case_sensitive", "symlink", "writable_temp", "cleanup"},
                   "FILESYSTEM_FIELDS_INVALID")
    if (bundle["filesystem"]["case_sensitive"] is not None
            and type(bundle["filesystem"]["case_sensitive"]) is not bool):
        _fail("CASE_SENSITIVITY_INVALID")
    if bundle["filesystem"]["symlink"] not in STATUSES:
        _fail("SYMLINK_STATUS_INVALID")
    if not isinstance(bundle["filesystem"]["writable_temp"], bool):
        _fail("WRITABLE_TEMP_INVALID")
    cleanup = bundle["filesystem"]["cleanup"]
    _exact_mapping(cleanup, {"status", "reason_code"}, "CLEANUP_FIELDS_INVALID")
    if cleanup["status"] not in ("SATISFIED", "FAILED"):
        _fail("CLEANUP_STATUS_INVALID")
    if cleanup["status"] == "SATISFIED" and cleanup["reason_code"] is not None:
        _fail("CLEANUP_SUCCESS_REASON_INVALID")
    if cleanup["status"] == "FAILED" and (
            not isinstance(cleanup["reason_code"], str) or not cleanup["reason_code"]):
        _fail("CLEANUP_FAILURE_REASON_INVALID")
    _exact_mapping(bundle["service_manager"], {"observed"},
                   "SERVICE_MANAGER_FIELDS_INVALID")
    if (not isinstance(bundle["service_manager"]["observed"], str)
            or not bundle["service_manager"]["observed"]):
        _fail("SERVICE_MANAGER_VALUE_INVALID")
    _string_list(bundle["limitations"], "LIMITATIONS_INVALID")
    _string_list(bundle["warnings"], "WARNINGS_INVALID")

    _walk_sensitive(bundle, str(Path.home().resolve(strict=False)))
    return True


def _load_input(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConformanceError("INPUT_BUNDLE_INVALID_%s" % type(exc).__name__.upper()) from None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate EMH platform conformance")
    parser.add_argument("--input", help="validate a platform_probe JSON bundle")
    parser.add_argument("--evidence-level", choices=EVIDENCE_LEVELS,
                        default="L0_STATIC")
    parser.add_argument("--json", action="store_true", help="write conformed JSON to stdout")
    parser.add_argument("--output", help="write conformed JSON to an existing directory")
    args = parser.parse_args(argv)
    try:
        bundle = _load_input(args.input) if args.input else collect_bundle(args.evidence_level)
        validate_bundle(bundle)
        encoded = json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.output:
            Path(args.output).write_text(encoded, encoding="utf-8", newline="\n")
        if args.json or not args.output:
            sys.stdout.write(encoded)
        return 0
    except ConformanceError as exc:
        sys.stderr.write(json.dumps({
            "status": "HARNESS_FAILURE", "reason_code": str(exc)
        }, sort_keys=True) + "\n")
        return 2
    except (OSError, UnicodeError) as exc:
        sys.stderr.write(json.dumps({
            "status": "HARNESS_FAILURE",
            "reason_code": "HARNESS_IO_FAILURE_%s" % type(exc).__name__.upper(),
        }, sort_keys=True) + "\n")
        return 2
    except Exception as exc:
        sys.stderr.write(json.dumps({
            "status": "HARNESS_FAILURE",
            "reason_code": "HARNESS_EXECUTION_FAILURE",
            "category": type(exc).__name__.upper(),
            "errno": getattr(exc, "errno", None),
        }, sort_keys=True) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
