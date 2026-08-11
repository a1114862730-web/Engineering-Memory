// System Health（§37）：健康结果全部来自 runtime
import { useEffect, useState } from "react";
import { get } from "../api";
import { HealthReport } from "../types";
import { Card, EmptyState, ErrorState, Loading, StatusBadge, timeFmt, JsonBlock, healthText } from "../components";

export function HealthPage() {
  const [health, setHealth] = useState<HealthReport | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = () => {
    setError(null);
    setHealth(null);
    get<HealthReport>("/api/health").then(setHealth).catch(setError);
  };
  useEffect(load, []);

  if (error) return <ErrorState error={error} onRetry={load} />;
  if (!health) return <Loading />;

  const sqlite = healthText(health.sqlite);
  const fts = healthText(health.fts);

  return (
    <div className="page">
      <h2>系统健康</h2>

      <Card title="规范库（Canonical）">
        <div className="stat-grid compact">
          <div className="stat"><div className="stat-label">规范根目录</div><div className="stat-value small mono">{health.canonical_root}</div></div>
          <div className="stat"><div className="stat-label">修订</div><div className="stat-value small mono">{health.canonical.revision}</div></div>
          <div className="stat"><div className="stat-label">序号</div><div className="stat-value">{health.canonical.sequence}</div></div>
          <div className="stat"><div className="stat-label">状态摘要</div><div className="stat-value small mono">{health.canonical.state_digest}</div></div>
        </div>
        <div className="entity-counts">
          {Object.entries(health.canonical.entities).map(([k, v]) => (
            <span key={k} className="pill">{k}: {v}</span>
          ))}
        </div>
      </Card>

      <div className="grid-3">
        <Card title="SQLite 投影">
          <StatusBadge status={sqlite} />
          {typeof health.sqlite === "object" && Object.entries(health.sqlite).filter(([k]) => k !== "health").map(([k, v]) => (
            <div key={k} className="kv-row"><dt>{k}</dt><dd className="mono small">{String(v)}</dd></div>
          ))}
        </Card>
        <Card title="FTS5 发现">
          <StatusBadge status={fts} />
          {typeof health.fts === "object" && Object.entries(health.fts).filter(([k]) => k !== "health").map(([k, v]) => (
            <div key={k} className="kv-row"><dt>{k}</dt><dd className="mono small">{String(v)}</dd></div>
          ))}
        </Card>
        <Card title="读模型">
          <StatusBadge status={health.read_model?.status ?? "—"} />
          {health.read_model && Object.entries(health.read_model).filter(([k]) => k !== "status").map(([k, v]) => (
            <div key={k} className="kv-row"><dt>{k}</dt><dd className="mono small">{String(v)}</dd></div>
          ))}
        </Card>
      </div>

      <div className="grid-2">
        <Card title="候选">
          <div className="stat-grid compact">
            <div className="stat"><div className="stat-label">总数</div><div className="stat-value">{health.candidates.total}</div></div>
            <div className="stat"><div className="stat-label">待审核</div><div className="stat-value">{health.candidates.needs_review}</div></div>
            <div className="stat"><div className="stat-label">待处理</div><div className="stat-value">{health.candidates.pending}</div></div>
          </div>
          <div className="entity-counts">
            {Object.entries(health.candidates.by_status).map(([k, v]) => (
              <span key={k} className="pill">{k}: {v}</span>
            ))}
          </div>
        </Card>
        <Card title="拒绝记录 / 最近失败">
          {Object.keys(health.rejected_attempts ?? {}).length === 0 && !health.latest_failure && (
            <EmptyState text="无拒绝记录 / 无失败" />
          )}
          <div className="entity-counts">
            {Object.entries(health.rejected_attempts ?? {}).map(([k, v]) => (
              <span key={k} className="pill warn">{k}: {v}</span>
            ))}
          </div>
          {health.latest_failure && (
            <div className="fail-box">
              <div><StatusBadge status={health.latest_failure.status} /> {health.latest_failure.ingestion_id}</div>
              <div className="muted">{health.latest_failure.error}</div>
              <div className="muted small">{timeFmt(health.latest_failure.attempted_at)}</div>
            </div>
          )}
        </Card>
      </div>

      <JsonBlock data={health} />
    </div>
  );
}
