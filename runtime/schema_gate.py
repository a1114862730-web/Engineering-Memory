"""G1 — Full Canonical Entity Schema Gate（Runtime Gate Closure）。

结构事实源 = 冻结文件 schema/v0.1/*.schema.json（draft 2020-12，$ref -> common/enums）。
runtime 不复制任何手写字段 schema：本模块用 jsonschema + referencing 直接加载
冻结文件并对实体做 FULL JSON Schema validation（required / enum / type /
additionalProperties / pattern / oneOf / $ref 全量生效）。

覆盖 7 类 event-sourced 实体：ROOM / MEMORY / DECISION / INCIDENT /
PROVENANCE / RELATION / PROMOTION。
SNAPSHOT 是 checkpoint-bound read context，不入事件流，因此不在 create-event gate。

校验失败抛 SchemaGateError（ValueError 子类），发生在任何 journal 写入之前
（CREATE 与 lifecycle resulting-state 均通过 CanonicalState.validate_payload 调用）。
"""
import json
import os
from pathlib import Path

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource

from .envelope import ENTITY_TYPES



def default_schema_dir():
    """Resolve immutable schemas from the explicit release resource root."""
    resource_root = os.environ.get("EMH_RESOURCE_ROOT")
    root = Path(resource_root) if resource_root else Path(__file__).resolve().parents[1]
    return root / "schema" / "v0.1"

# 7 类 event-sourced 实体 -> 冻结 schema 文件名（schema/v0.1 目录）
ENTITY_SCHEMA_FILES = {
    "ROOM": "room.schema.json",
    "MEMORY": "memory.schema.json",
    "DECISION": "decision.schema.json",
    "INCIDENT": "incident.schema.json",
    "PROVENANCE": "provenance.schema.json",
    "RELATION": "relation.schema.json",
    "PROMOTION": "promotion.schema.json",
}
# SNAPSHOT 不入事件流，不在 create-event gate（Snapshot Binding 契约保持不动）


class SchemaGateError(ValueError):
    """Full canonical schema validation 失败（写入前 REJECT）。"""


def _bind_leaf_properties(doc, registry):
    """Resolve simple field references once per immutable schema snapshot.

    Only replace a pure reference to a self-contained scalar definition.
    Relative references, nested scopes and sibling assertions must keep the
    original Draft 2020-12 resolver context. Never modify a registry resource.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("properties"), dict):
        return doc
    properties = dict(doc["properties"])
    resolver = registry.resolver(base_uri=doc.get("$id", ""))
    for name, spec in properties.items():
        if not isinstance(spec, dict) or set(spec) - {"$ref", "description", "title"}:
            continue
        ref = spec.get("$ref", "")
        if not ref.startswith(("common.schema.json#/$defs/", "enums.schema.json#/$defs/")):
            continue
        leaf = resolver.lookup(ref).contents
        if isinstance(leaf, dict) and leaf.keys() <= {
                "type", "enum", "const", "minLength", "maxLength", "pattern", "description", "title"}:
            properties[name] = leaf
    return {**doc, "properties": properties}


class SchemaGate:
    """加载冻结 schema/v0.1 并为每类实体构建 Draft 2020-12 validator。

    $ref（common.schema.json / enums.schema.json）通过 referencing Registry
    按文件名解析——字段定义永远来自冻结文件，不在此处重复声明。
    """

    def __init__(self, schema_dir=None):
        schema_dir = Path(schema_dir) if schema_dir is not None else default_schema_dir()
        if not schema_dir.is_dir():
            raise SchemaGateError("schema gate 无法定位冻结 schema 目录: %s" % schema_dir)
        self.schema_dir = schema_dir

        # One gate owns a coherent snapshot of the immutable release resources.
        # Previously every $ref re-read and decoded its file for every field of
        # every historical entity. Keep full validation, remove repeated IO.
        resources = {
            path.name: Resource.from_contents(json.loads(path.read_text(encoding="utf-8")))
            for path in sorted(schema_dir.glob("*.schema.json"))
        }

        def _retrieve(uri, registry=None):
            """按文件名解析 $ref（common.schema.json / enums.schema.json 等）。"""
            if uri in resources:
                return resources[uri]
            raise NoSuchResource(uri)

        self._registry = Registry(retrieve=_retrieve).with_resources(resources.items())
        self._validators = {}
        for entity_type in ENTITY_TYPES:
            path = schema_dir / ENTITY_SCHEMA_FILES[entity_type]
            if not path.is_file():
                raise SchemaGateError(
                    "schema gate 缺冻结实体 schema 文件: %s（%s）" % (path, entity_type))
            doc = resources[path.name].contents
            self._validators[entity_type] = Draft202012Validator(
                _bind_leaf_properties(doc, self._registry), registry=self._registry)

    def validate_entity(self, entity_type, entity):
        """对实体做 FULL JSON Schema validation；失败抛 SchemaGateError。

        不修改 entity；只读判定。错误取按路径排序的第一条（足够的 REJECT 依据）。
        """
        validator = self._validators.get(entity_type)
        if validator is None:
            raise SchemaGateError("schema gate: 未知实体类型 %r（不在 7 类 event-sourced 实体中）"
                                  % (entity_type,))
        errors = sorted(validator.iter_errors(entity),
                        key=lambda e: ".".join(str(p) for p in e.path))
        if not errors:
            return
        err = errors[0]
        loc = ".".join(str(p) for p in err.path) or "<root>"
        raise SchemaGateError(
            "schema gate REJECT %s@%s: %s" % (entity_type, loc, err.message))
