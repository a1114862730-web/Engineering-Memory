// Decisions（§31/§32）：当前/历史/Superseded/Disputed + Lineage（只展示 Canonical Relation）
import { useCallback, useEffect, useState } from "react";
import { get } from "../api";
import { Entity, LineageNode } from "../types";
import { Card, EmptyState, ErrorState, Loading, StatusBadge, KV, JsonBlock, timeFmt } from "../components";

export function DecisionsPage() {
  const [entities, setEntities] = useState<Entity[] | null>(null);
  const [selected, setSelected] = useState<Entity | null>(null);
  const [lineage, setLineage] = useState<LineageNode[] | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(() => {
    setError(null);
    get<{ entities: Entity[] }>("/api/decisions?limit=500")
      .then((r) => setEntities(r.entities)).catch(setError);
  }, []);
  useEffect(load, [load]);

  const loadLineage = (decisionId: string) => {
    setLineage(null);
    get<LineageNode[]>(`/api/decisions/${decisionId}/lineage`)
      .then(setLineage).catch(() => setLineage([]));
  };

  const pick = (e: Entity) => {
    setSelected(e);
    loadLineage(String(e.decision_id ?? e.entity_id));
  };

  if (error) return <ErrorState error={error} onRetry={load} />;
  if (!entities) return <Loading />;

  const bucket = (s: string) => entities.filter((e) => e.decision_status === s || e.status === s);
  const current = bucket("CURRENT");
  const historical = bucket("HISTORICAL");
  const superseded = bucket("SUPERSEDED");
  const disputed = bucket("DISPUTED");
  const others = entities.filter((e) => !["CURRENT", "HISTORICAL", "SUPERSEDED", "DISPUTED"]
    .includes(String(e.decision_status ?? e.status)));

  return (
    <div className="page">
      <h2>决策</h2>
      <div className="explorer-grid">
        <div>
          <DecisionGroup title="现行" list={current} onPick={pick} />
          <DecisionGroup title="历史" list={historical} onPick={pick} />
          <DecisionGroup title="已取代" list={superseded} onPick={pick} />
          <DecisionGroup title="有争议" list={disputed} onPick={pick} />
          {others.length > 0 && <DecisionGroup title="其他" list={others} onPick={pick} />}
        </div>
        <Card title="详情 / 谱系">
          {selected === null ? <EmptyState text="选择左侧决策" /> : (
            <>
              <div className="big-claim">{String(selected.decision ?? selected.claim ?? "")}</div>
              <KV rows={[
                ["决策 ID", String(selected.decision_id ?? selected.entity_id ?? "")],
                ["状态", <StatusBadge status={String(selected.decision_status ?? selected.status ?? "—")} />],
                ["房间", String(selected.room_id ?? "")],
                ["记录时间", timeFmt(String(selected.recorded_at ?? ""))],
                ["主张域", String(selected.claim_domain ?? "")],
                ["权限", String(selected.authority_level ?? "")],
                ["敏感度", String(selected.sensitivity ?? "—")],
              ]} />
              <LineageView nodes={lineage} currentId={String(selected.decision_id ?? selected.entity_id)} />
              <JsonBlock data={selected} />
            </>
          )}
        </Card>
      </div>
    </div>
  );
}

function DecisionGroup({ title, list, onPick }: {
  title: string; list: Entity[]; onPick: (e: Entity) => void;
}) {
  if (list.length === 0) return null;
  return (
    <Card title={`${title} (${list.length})`}>
      <ul className="item-list">
        {list.map((e) => (
          <li key={String(e.decision_id ?? e.entity_id)} className="clickable"
              onClick={() => onPick(e)}>
            <div className="item-main"><span className="claim">{String(e.decision ?? e.claim ?? "").slice(0, 80)}</span></div>
            <div className="item-sub muted mono small">{String(e.decision_id ?? e.entity_id)}</div>
          </li>
        ))}
      </ul>
    </Card>
  );
}

function LineageView({ nodes, currentId }: { nodes: LineageNode[] | null; currentId: string }) {
  if (nodes === null) return <div className="muted">加载谱系…</div>;
  if (nodes.length === 0) return <div className="muted">无 Canonical 关系（界面不自行推导取代关系）</div>;
  const steps = [...nodes].sort((a, b) => (a.depth ?? 0) - (b.depth ?? 0));
  return (
    <div className="lineage">
      <h4 className="sub-title">谱系（Canonical SUPERSEDES）</h4>
      {steps.map((n, i) => (
        <div key={`${n.decision_id}-${i}`} className="lineage-step">
          {i > 0 && <div className="lineage-arrow">▼ 取代</div>}
          <div className={`lineage-node${n.decision_id === currentId ? " current" : ""}`}>
            <span className="mono small">{n.decision_id}</span>
            <div>{String(n.claim ?? n.decision ?? "")}</div>
          </div>
        </div>
      ))}
    </div>
  );
}
