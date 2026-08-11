// Memory Explorer（§29/§30）：过滤 + 实体详情（默认人读视图，JSON 放 Advanced）
import { useCallback, useEffect, useState } from "react";
import { get } from "../api";
import { Entity } from "../types";
import { Card, EmptyState, ErrorState, Loading, StatusBadge, KV, JsonBlock } from "../components";

type EntityType = "MEMORY" | "DECISION" | "INCIDENT" | "RELATION" | "PROVENANCE" | "ROOM";

const TYPE_OPTIONS: { value: EntityType; label: string }[] = [
  { value: "MEMORY", label: "记忆" },
  { value: "DECISION", label: "决策" },
  { value: "INCIDENT", label: "事件" },
  { value: "RELATION", label: "关系" },
  { value: "PROVENANCE", label: "溯源" },
  { value: "ROOM", label: "房间" },
];

export function ExplorerPage() {
  const [type, setType] = useState<EntityType>("MEMORY");
  const [projectId, setProjectId] = useState("");
  const [memoryType, setMemoryType] = useState("");
  const [status, setStatus] = useState("");
  const [sourceType, setSourceType] = useState("");
  const [claimDomain, setClaimDomain] = useState("");
  const [entities, setEntities] = useState<Entity[] | null>(null);
  const [selected, setSelected] = useState<Entity | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(() => {
    setError(null);
    setEntities(null);
    const qs = new URLSearchParams({ limit: "500" });
    if (projectId) qs.set("project_id", projectId);
    if (memoryType) qs.set("memory_type", memoryType);
    if (status) qs.set("status", status);
    if (sourceType) qs.set("source_type", sourceType);
    if (claimDomain) qs.set("claim_domain", claimDomain);
    const ep = type === "MEMORY" ? "/api/memories" : type === "DECISION" ? "/api/decisions"
      : type === "INCIDENT" ? "/api/incidents" : type === "RELATION" ? "/api/relations"
      : type === "ROOM" ? "/api/rooms" : "/api/memories";
    const wrap = (data: { entities?: Entity[]; rooms?: Entity[] }) => {
      const list = (data.entities ?? data.rooms ?? []) as Entity[];
      setEntities(list);
      if (list.length > 0) setSelected(null);
    };
    if (type === "ROOM") get<{ rooms: Entity[] }>(`${ep}?${qs}`).then(wrap).catch(setError);
    else get<{ entities: Entity[] }>(`${ep}?${qs}`).then(wrap).catch(setError);
  }, [type, projectId, memoryType, status, sourceType, claimDomain]);
  useEffect(load, [load]);

  const title = (e: Entity): string => String(
    e.claim ?? e.title ?? e.decision ?? e.description ?? e.entity_id ?? "");
  const idOf = (e: Entity): string => String(
    e.entity_id ?? e.memory_id ?? e.decision_id ?? e.incident_id ?? e.relation_id ?? e.provenance_id ?? e.room_id ?? "");

  return (
    <div className="page">
      <h2>记忆浏览</h2>
      <div className="toolbar">
        <select value={type} onChange={(e) => setType(e.target.value as EntityType)}>
          {TYPE_OPTIONS.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
        </select>
        <input placeholder="项目 ID" value={projectId} onChange={(e) => setProjectId(e.target.value)} />
        {type === "MEMORY" && (
          <>
            <input placeholder="记忆类型" value={memoryType} onChange={(e) => setMemoryType(e.target.value)} />
            <input placeholder="主张域" value={claimDomain} onChange={(e) => setClaimDomain(e.target.value)} />
          </>
        )}
        {type === "DECISION" && (
          <input placeholder="决策状态" value={status} onChange={(e) => setStatus(e.target.value)} />
        )}
        {type !== "DECISION" && type !== "ROOM" && (
          <input placeholder="状态" value={status} onChange={(e) => setStatus(e.target.value)} />
        )}
        <input placeholder="来源类型" value={sourceType} onChange={(e) => setSourceType(e.target.value)} />
        <button className="btn" onClick={load}>查询</button>
      </div>

      {error ? <ErrorState error={error} onRetry={load} /> : !entities ? <Loading /> : (
        <div className="explorer-grid">
          <Card title={`${type} (${entities.length})`}>
            {entities.length === 0 ? <EmptyState text="无匹配实体" /> : (
              <ul className="item-list">
                {entities.map((e) => (
                  <li key={idOf(e)} className={`clickable${selected === e ? " selected" : ""}`}
                      onClick={() => setSelected(e)}>
                    <div className="item-main">
                      <StatusBadge status={String(e.status ?? "—")} />
                      <span className="claim">{title(e).slice(0, 90)}</span>
                    </div>
                    <div className="item-sub muted mono small">{idOf(e)}</div>
                  </li>
                ))}
              </ul>
            )}
          </Card>

          <Card title="详情">
            {selected === null ? <EmptyState text="选择左侧实体查看详情" /> : (
              <EntityDetail entity={selected} />
            )}
          </Card>
        </div>
      )}
    </div>
  );
}

export function EntityDetail({ entity }: { entity: Entity }) {
  const human: [string, unknown][] = [];
  for (const k of ["claim", "title", "description", "decision", "decision_status",
    "status", "memory_type", "room_id", "project_id", "claim_domain", "freshness_status",
    "valid_from", "valid_to", "stale_since", "authority_scope", "authority_level",
    "verification_status", "source_type", "source_ref", "source_revision",
    "recorded_at", "occurred_at", "observation_time", "relation_type",
    "from_entity_id", "to_entity_id", "sensitivity", "provenance_refs", "related_entity_ids"]) {
    if (entity[k] !== undefined && entity[k] !== null) human.push([k, entity[k]]);
  }
  return (
    <div>
      <div className="big-claim">{String(entity.claim ?? entity.title ?? entity.decision ?? "")}</div>
      <KV rows={human.map(([k, v]) => [k, Array.isArray(v) ? v.join(", ") : String(v)])} />
      <JsonBlock data={entity} />
    </div>
  );
}
