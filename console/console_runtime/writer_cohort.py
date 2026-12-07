"""Finite rollout cohort. Observations are evidence, never stop capabilities.

The OS adapter establishes launch provenance; this module requires every part
of that proof explicitly. Unknown candidates inside the bounded writer universe
remain blocking; unrelated processes and ingress are not writer observations.
"""
from dataclasses import dataclass
import hashlib
import json


IDENTITY_KEYS = frozenset(("pid", "creation_time", "executable", "owner_sid"))
LEGACY_CONSOLE = "LEGACY_TASK_BOUND_CONSOLE_WRITER"
WRITERS = frozenset(("CONSOLE", "GATEWAY", "RESTART_SOURCE", LEGACY_CONSOLE))
ROLES = WRITERS | {"UNKNOWN"}
PROOFS = ("task_bound", "instance_bound", "executable_bound", "source_bound",
          "store_bound", "listener_bound", "owner_bound")
LEGACY_PROOFS = ("task_bound", "instance_bound", "executable_bound", "listener_bound",
                 "owner_bound", "definition_security_valid", "declaration_bound",
                 "handle_bound", "carrier_shape_bound")
RETIREMENT_ONLY = {"trusted_source_carrier": False, "activation_eligible": False,
                  "future_launch_authority": False, "store_specific_identity_claim": False}


def identity_valid(value):
    return (isinstance(value, dict) and set(value) == IDENTITY_KEYS
            and type(value["pid"]) is int and value["pid"] > 0
            and type(value["creation_time"]) is int and value["creation_time"] > 0
            and all(isinstance(value[k], str) and value[k] for k in ("executable", "owner_sid")))


def same_identity(left, right):
    return identity_valid(left) and identity_valid(right) and left == right


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Member:
    pid: int
    role: str
    identity: dict | None
    binding: dict | None
    authoritative: bool
    reason: str

    @property
    def stoppable(self):
        return self.authoritative and self.role in WRITERS

    @property
    def blocking(self):
        return self.role in WRITERS or self.role == "UNKNOWN"

    def declaration(self):
        return {"identity": self.identity, "role": self.role, "binding": self.binding}


def classify(observation):
    identity = observation.get("identity")
    pid = observation.get("pid", 0)
    role = observation.get("role", "UNKNOWN")
    proof = observation.get("proof", {})
    required = LEGACY_PROOFS if role == LEGACY_CONSOLE else PROOFS
    binding = observation.get("binding")
    legacy_bound = (role != LEGACY_CONSOLE or isinstance(binding, dict)
        and binding.get("task") == "EMH-Console-Autostart"
        and binding.get("authority") == RETIREMENT_ONLY and binding.get("store") is None
        and all(isinstance(binding.get(key), str) and len(binding[key]) == 64
                for key in ("task_identity", "definition_identity")))
    authorized = (observation.get("authoritative") is True and legacy_bound
                  and identity_valid(identity) and identity["pid"] == pid
                  and isinstance(proof, dict) and all(proof.get(k) is True for k in required)
                  and isinstance(observation.get("binding"), dict))
    if role not in ROLES or role == "UNKNOWN" or not authorized:
        return Member(pid, "UNKNOWN", identity, None, False, "PROVENANCE_NOT_PROVEN")
    return Member(pid, role, identity, observation["binding"], True, "BOUND_LAUNCH")


def cohort(snapshot):
    if (not isinstance(snapshot, dict) or snapshot.get("complete") is not True
            or not isinstance(snapshot.get("observations"), list)):
        raise ValueError("WRITER_SCAN_INCOMPLETE")
    members = tuple(classify(row) for row in snapshot["observations"])
    if len({m.pid for m in members}) != len(members):
        raise ValueError("WRITER_SCAN_DUPLICATE_PID")
    return members


def validate_state(state, binding):
    if (not isinstance(state, dict) or set(state) != {"binding", "members", "signature"}
            or state["binding"] != binding or not isinstance(state["members"], list)):
        raise ValueError("WRITER_INTENT_INVALID")
    declarations = []
    for member in state["members"]:
        if (not isinstance(member, dict) or set(member) != {"declaration", "outcome"}
                or member["outcome"] not in ("PLANNED", "STOP_INTENT", "EXIT_OBSERVED")
                or not isinstance(member["declaration"], dict)
                or set(member["declaration"]) != {"identity", "role", "binding"}
                or not identity_valid(member["declaration"]["identity"])
                or member["declaration"]["role"] not in WRITERS
                or not isinstance(member["declaration"]["binding"], dict)):
            raise ValueError("WRITER_INTENT_INVALID")
        declarations.append(member["declaration"])
    if (state["signature"] != signature(declarations)
            or len({d["identity"]["pid"] for d in declarations}) != len(declarations)):
        raise ValueError("WRITER_INTENT_INVALID")
