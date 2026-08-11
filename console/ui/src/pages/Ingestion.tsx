// Ingestion Trace（§36）：完整链 Source→Adapter→Sensitivity→Room→Normalization→Review→Approval→Events→Checkpoint→Projection
import { useCallback, useEffect, useState } from "react";
import { get } from "../api";
import { Candidate } from "../types";
import { Card, EmptyState, ErrorState, Loading, StatusBadge, timeFmt } from "../components";
import { navigate } from "../router";

export function IngestionPage() {
  const [candidates, setCandidates] = useState<Candidate[] | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(() => {
    setError(null);
    get<{ candidates: Candidate[] }>("/api/candidates?limit=500")
      .then((r) => setCandidates([...r.candidates].reverse())).catch(setError);
  }, []);
  useEffect(load, [load]);

  if (error) return <ErrorState error={error} onRetry={load} />;
  if (!candidates) return <Loading />;

  const approved = candidates.filter((c) => c.status === "APPROVED");
  const others = candidates.filter((c) => c.status !== "APPROVED");

  return (
    <div className="page">
      <h2>摄入跟踪</h2>
      <div className="muted small">每条 Candidate 的完整摄入链路（trace 风格）。绿色 = 已完成的链节。</div>

      {approved.map((c) => <TraceCard key={c.candidate_id} candidate={c} />)}
      {others.map((c) => (
        <Card key={c.candidate_id} title={`${c.candidate_id} · ${c.candidate_type}`} actions={
          <StatusBadge status={c.status} />}>
          <div className="item-main"><span className="claim">{c.claim.slice(0, 120)}</span></div>
          <div className="item-sub muted">{c.project_id} · {timeFmt(c.created_at)}</div>
          <button className="btn link" onClick={() => navigate(`/inbox/${c.candidate_id}`)}>查看详情 →</button>
        </Card>
      ))}
      {candidates.length === 0 && <EmptyState text="暂无摄入记录" />}
    </div>
  );
}

function TraceCard({ candidate }: { candidate: Candidate }) {
  const refs = candidate.canonical_refs ?? {};
  const intakeSource = (candidate.intake_source ?? {}) as Record<string, unknown>;
  const normalize = (candidate.normalize_params ?? {}) as Record<string, unknown>;
  const chain: { name: string; ok: boolean; detail?: string }[] = [
    { name: "来源", ok: true, detail: candidate.evidence?.source_type },
    { name: "适配器", ok: true, detail: String(intakeSource.adapter_id ?? "—") },
    { name: "敏感度", ok: true, detail: candidate.sensitivity?.class ?? "—" },
    { name: "房间", ok: true, detail: candidate.room_id },
    { name: "规范化", ok: true, detail: String(normalize.memory_type ?? "—") },
    { name: "审核", ok: true, detail: candidate.review_packet_digest?.slice(0, 12) + "…" },
    { name: "批准", ok: true, detail: `事件=${refs.events_appended ?? "—"}` },
    { name: "事件", ok: true, detail: refs.ingestion_id },
    { name: "检查点", ok: true, detail: refs.checkpoint_id },
    { name: "投影", ok: true, detail: refs.canonical_revision?.slice(0, 16) + "…" },
  ];
  return (
    <Card title={`${candidate.candidate_id} · ${candidate.candidate_type} · ${candidate.status}`} actions={
      <button className="btn link" onClick={() => navigate(`/inbox/${candidate.candidate_id}`)}>详情 →</button>
    }>
      <div className="trace">
        {chain.map((s, i) => (
          <div key={s.name} className="trace-step">
            <div className={`trace-node ${s.ok ? "ok" : "pending"}`}>
              <div className="trace-name">{s.name}</div>
              {s.detail && <div className="trace-detail mono">{s.detail}</div>}
            </div>
            {i < chain.length - 1 && <div className="trace-arrow">↓</div>}
          </div>
        ))}
      </div>
      <div className="item-sub muted">
        <span className="claim">{candidate.claim}</span>
      </div>
    </Card>
  );
}
