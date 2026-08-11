// Recall Inspector（§34/§35）：输入 query -> scoped Context Pack + 解释（Why Recalled / Why Excluded）
import { useState } from "react";
import { post, ApiError } from "../api";
import { RecallPack } from "../types";
import { Card, KV, JsonBlock, StatusBadge } from "../components";
import { getToken } from "../api";

const INTENTS = ["CURRENT_CONTEXT", "HISTORY", "WHY", "DECISION", "INCIDENT", "EVIDENCE"];

export function RecallPage() {
  const [query, setQuery] = useState("");
  const [projectId, setProjectId] = useState("");
  const [intent, setIntent] = useState("CURRENT_CONTEXT");
  const [budget, setBudget] = useState("8000");
  const [includeHistory, setIncludeHistory] = useState(false);
  const [includeProvenance, setIncludeProvenance] = useState(false);
  const [pack, setPack] = useState<RecallPack | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      const body: Record<string, unknown> = {
        query, intent, budget: Number(budget) || 8000,
        include_history: includeHistory, include_provenance: includeProvenance,
      };
      if (projectId) body.project_id = projectId;
      const result = await post<RecallPack>("/api/recall/preview", body);
      setPack(result);
    } catch (e) {
      const msg = e instanceof ApiError ? `${e.status}: ${e.message}` : String(e);
      setError(msg);
      setPack(null);
    } finally {
      setBusy(false);
    }
  };

  const needToken = !getToken();

  return (
    <div className="page">
      <h2>回忆检视</h2>
      {needToken && <div className="notice notice-warn">尚未配置写入令牌：右上角设置中粘贴 console/run/write_token 内容后即可执行（回忆为读操作，但保持与写链一致的成本控制）。</div>}

      <Card title="EMH_RECALL_REQUEST_V1">
        <div className="form-grid">
          <label>查询
            <input value={query} onChange={(e) => setQuery(e.target.value)}
                   placeholder="例如：继续量化项目" />
          </label>
          <label>项目 ID（可选）
            <input value={projectId} onChange={(e) => setProjectId(e.target.value)}
                   placeholder="project:quant-research-workbench" />
          </label>
          <label>意图
            <select value={intent} onChange={(e) => setIntent(e.target.value)}>
              {INTENTS.map((i) => <option key={i} value={i}>{i}</option>)}
            </select>
          </label>
          <label>预算（字符）
            <input type="number" value={budget} onChange={(e) => setBudget(e.target.value)} />
          </label>
          <label className="check">
            <input type="checkbox" checked={includeHistory} onChange={(e) => setIncludeHistory(e.target.checked)} />
            包含历史（include_history）
          </label>
          <label className="check">
            <input type="checkbox" checked={includeProvenance} onChange={(e) => setIncludeProvenance(e.target.checked)} />
            包含溯源（include_provenance）
          </label>
        </div>
        <button className="btn primary" onClick={run} disabled={busy || !query.trim()}>
          {busy ? "回忆执行中…" : "执行回忆"}
        </button>
        {error && <div className="notice notice-bad">{error}</div>}
      </Card>

      {pack && <RecallResult pack={pack} />}
    </div>
  );
}

function RecallResult({ pack }: { pack: RecallPack }) {
  const includedTotal = pack.included.memories.length + pack.included.decisions.length
    + pack.included.incidents.length + pack.included.constraints.length;
  const excludedTotal = pack.excluded.stale.length + pack.excluded.superseded.length
    + pack.excluded.closed_room.length + pack.excluded.wrong_project.length + pack.excluded.budget.length;

  return (
    <>
      <Card title="范围">
        <KV rows={[
          ["规范修订", <span className="mono small">{pack.canonical_revision}</span>],
          ["项目", `${pack.project.project_id}（${pack.project.method}）`],
          ["查询", pack.query],
          ["意图", pack.intent],
          ["上下文字符数", String(pack.context_chars)],
          ["生成时间", pack.generated_at],
          ["范围房间", pack.scope.rooms.map((r) => `${r.room_id}(${r.room_type ?? r.status ?? ""})`).join(", ")],
        ]} />
      </Card>

      <div className="grid-2">
        <Card title={`已纳入 (${includedTotal})`}>
          <Bucket title="记忆" items={pack.included.memories} />
          <Bucket title="决策" items={pack.included.decisions} />
          <Bucket title="事件" items={pack.included.incidents} />
          <Bucket title="约束" items={pack.included.constraints} />
        </Card>

        <Card title={`已排除 (${excludedTotal}) — 为何排除`}>
          <Bucket title="已过期（默认排除；历史/为何意图才载入）" items={pack.excluded.stale} />
          <Bucket title="已取代（默认排除）" items={pack.excluded.superseded} />
          <Bucket title="已关闭房间详情（已关闭不等于不可见，但默认不消费详情）" items={pack.excluded.closed_room} />
          <Bucket title="错误项目" items={pack.excluded.wrong_project} />
          <Bucket title="预算截断" items={pack.excluded.budget} />
        </Card>
      </div>

      {pack.historical && pack.historical.length > 0 && (
        <Card title={`历史 (${pack.historical.length})`}>
          <Bucket title="" items={pack.historical} />
        </Card>
      )}

      <Card title="上下文包（EMH_CONTEXT_PACK_V1）">
        <pre className="context-pre">{JSON.stringify({ ...pack, provenance: undefined }, null, 2)}</pre>
        <JsonBlock data={pack} />
      </Card>
    </>
  );
}

function Bucket({ title, items }: { title: string; items: { [k: string]: unknown }[] }) {
  if (items.length === 0) return null;
  return (
    <div className="bucket">
      {title && <h4 className="sub-title">{title}</h4>}
      <ul className="item-list">
        {items.map((it) => (
          <li key={String(it.entity_id ?? it.memory_id ?? it.decision_id ?? "")}>
            <div className="item-main">
              <StatusBadge status={String(it.status ?? it.freshness_status ?? "—")} />
              <span className="claim">{String(it.claim ?? it.decision ?? it.title ?? "").slice(0, 110)}</span>
            </div>
            <div className="item-sub muted mono small">
              {String(it.entity_id ?? it.memory_id ?? it.decision_id ?? "")} · {String(it.room_id ?? "")}
              {it.provenance_refs ? ` · prov:${(it.provenance_refs as unknown[]).length}` : ""}
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
