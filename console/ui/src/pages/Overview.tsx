// Overview（§27）：Canonical Revision / Health / 队列 / 最近事实
import { useEffect, useState } from "react";
import { get } from "../api";
import { HealthReport, Candidate, Entity, RoomInfo, ProjectInfo } from "../types";
import { Card, EmptyState, ErrorState, Loading, StatusBadge, timeFmt, healthText } from "../components";
import { navigate } from "../router";

export function OverviewPage() {
  const [health, setHealth] = useState<HealthReport | null>(null);
  const [candidates, setCandidates] = useState<Candidate[] | null>(null);
  const [rooms, setRooms] = useState<RoomInfo[] | null>(null);
  const [projects, setProjects] = useState<ProjectInfo[] | null>(null);
  const [memories, setMemories] = useState<Entity[] | null>(null);
  const [decisions, setDecisions] = useState<Entity[] | null>(null);
  const [incidents, setIncidents] = useState<Entity[] | null>(null);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    Promise.all([
      get<HealthReport>("/api/health"),
      get<{ candidates: Candidate[] }>("/api/candidates"),
      get<{ rooms: RoomInfo[] }>("/api/rooms"),
      get<{ projects: ProjectInfo[] }>("/api/projects"),
      get<{ entities: Entity[] }>("/api/memories?limit=6"),
      get<{ entities: Entity[] }>("/api/decisions?limit=6"),
      get<{ entities: Entity[] }>("/api/incidents?limit=6"),
    ]).then(([h, c, r, p, m, d, i]) => {
      setHealth(h);
      setCandidates(c.candidates);
      setRooms(r.rooms);
      setProjects(p.projects);
      setMemories(m.entities);
      setDecisions(d.entities);
      setIncidents(i.entities);
    }).catch(setError);
  }, []);

  if (error) return <ErrorState error={error} />;
  if (!health || !candidates || !rooms || !projects) return <Loading />;

  const needsReview = candidates.filter((c) => c.status === "READY_FOR_REVIEW");
  const activeRooms = rooms.filter((r) => r.status === "ACTIVE" || r.status === "ALWAYS");

  return (
    <div className="page">
      <h2>总览</h2>

      <div className="stat-grid">
        <Stat label="规范修订" value={health.canonical.revision} mono small />
        <Stat label="序号" value={String(health.canonical.sequence)} />
        <Stat label="状态摘要" value={health.canonical.state_digest} mono small />
        <Stat label="实体数" value={String(Object.values(health.canonical.entities).reduce((a, b) => a + b, 0))} />
        <Stat label="SQLite 投影" value={healthText(health.sqlite)} />
        <Stat label="FTS 发现" value={healthText(health.fts)} />
        <Stat label="读模型" value={health.read_model?.status ?? "—"} />
        <Stat label="待处理候选" value={String(health.candidates.pending)} />
      </div>

      <div className="grid-2">
        <Card title="待审核候选" actions={
          <button className="btn" onClick={() => navigate("/inbox")}>收件箱 →</button>
        }>
          {needsReview.length === 0 ? (
            <EmptyState text="没有等待审核的候选" />
          ) : (
            <ul className="item-list">
              {needsReview.slice(0, 5).map((c) => (
                <li key={c.candidate_id} className="clickable" onClick={() => navigate(`/inbox/${c.candidate_id}`)}>
                  <div className="item-main">
                    <StatusBadge status={c.status} />
                    <span className="claim">{c.claim.slice(0, 90)}</span>
                  </div>
                  <div className="item-sub muted">{c.candidate_type} · {c.project_id}</div>
                </li>
              ))}
            </ul>
          )}
        </Card>

        <Card title="活跃项目与房间">
          <ul className="item-list">
            {projects.map((p) => (
              <li key={p.project_id}>
                <div className="item-main"><strong>{p.title}</strong></div>
                <div className="item-sub muted">{p.project_id}</div>
              </li>
            ))}
            {activeRooms.map((r) => (
              <li key={r.room_id}>
                <div className="item-main">{r.room_type} · {r.title ?? r.room_id}</div>
                <div className="item-sub muted">{r.room_id} · {r.status}</div>
              </li>
            ))}
          </ul>
        </Card>

        <Card title="最近记忆" actions={
          <button className="btn link" onClick={() => navigate("/explorer?type=MEMORY")}>浏览 →</button>
        }>
          <RecentList entities={memories ?? []} />
        </Card>

        <Card title="最近决策" actions={
          <button className="btn link" onClick={() => navigate("/decisions")}>决策 →</button>
        }>
          <RecentList entities={decisions ?? []} />
        </Card>

        <Card title="最近事件">
          <RecentList entities={incidents ?? []} />
        </Card>

        <Card title="最近摄入">
          <ul className="item-list">
            {(health.candidate_queue.latest ?? []).map((c) => (
              <li key={c.candidate_id} className="clickable" onClick={() => navigate(`/inbox/${c.candidate_id}`)}>
                <div className="item-main"><StatusBadge status={c.status} /> <span className="claim">{c.claim.slice(0, 70)}</span></div>
                <div className="item-sub muted">{c.candidate_type} · {timeFmt(c.created_at)}</div>
              </li>
            ))}
          </ul>
        </Card>
      </div>
    </div>
  );
}

function Stat({ label, value, mono, small }: { label: string; value: string; mono?: boolean; small?: boolean }) {
  return (
    <div className="stat">
      <div className="stat-label">{label}</div>
      <div className={`stat-value${mono ? " mono" : ""}${small ? " small" : ""}`} title={value}>{value}</div>
    </div>
  );
}

function RecentList({ entities }: { entities: Entity[] }) {
  if (entities.length === 0) return <EmptyState text="暂无数据" />;
  return (
    <ul className="item-list">
      {entities.map((e) => (
        <li key={String(e.entity_id)}>
          <div className="item-main"><span className="claim">{String(e.claim ?? e.title ?? e.memory_id ?? e.decision_id ?? "")}</span></div>
          <div className="item-sub muted">{String(e.status ?? "")} · {timeFmt(String(e.recorded_at ?? e.occurred_at ?? ""))}</div>
        </li>
      ))}
    </ul>
  );
}
