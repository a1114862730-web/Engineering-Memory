// Inbox（§28/§13/§14）：Candidate 队列、Review Packet、Approval Binding、Reject
import { useCallback, useEffect, useState } from "react";
import { get, post, ApiError } from "../api";
import { Candidate, EvidenceText } from "../types";
import { Card, EmptyState, ErrorState, Loading, StatusBadge, KV, JsonBlock, timeFmt } from "../components";
import { navigate } from "../router";

const TYPE_FILTERS: [string, string][] = [
  ["", "全部类型"], ["DECISION", "决策"], ["INCIDENT", "事件"],
  ["RUNTIME_OBSERVATION", "运行时观察"], ["TASK_CLOSEOUT", "任务收尾"], ["EXPLICIT_REMEMBER", "显式记忆"],
];
const STATUS_FILTERS: [string, string][] = [
  ["", "全部状态"], ["DETECTED", "已检测"], ["READY_FOR_REVIEW", "待审核"],
  ["APPROVED", "已批准"], ["REJECTED", "已拒绝"], ["STALE", "已过期"], ["FAILED", "失败"],
];

export function InboxPage() {
  const [candidates, setCandidates] = useState<Candidate[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [status, setStatus] = useState("");
  const [ctype, setCtype] = useState("");

  const load = useCallback(() => {
    setError(null);
    const qs = new URLSearchParams();
    if (status) qs.set("status", status);
    if (ctype) qs.set("candidate_type", ctype);
    get<{ candidates: Candidate[] }>(`/api/candidates?${qs.toString()}`)
      .then((r) => setCandidates(r.candidates)).catch(setError);
  }, [status, ctype]);
  useEffect(load, [load]);

  if (error) return <ErrorState error={error} onRetry={load} />;
  if (!candidates) return <Loading />;

  return (
    <div className="page">
      <h2>收件箱</h2>
      <div className="toolbar">
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          {STATUS_FILTERS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
        </select>
        <select value={ctype} onChange={(e) => setCtype(e.target.value)}>
          {TYPE_FILTERS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
        </select>
        <button className="btn" onClick={load}>刷新</button>
      </div>

      {candidates.length === 0 ? <EmptyState text="没有候选（改变过滤条件或投递新证据）" /> : (
        <ul className="item-list">
          {candidates.map((c) => (
            <li key={c.candidate_id} className="candidate-row clickable" onClick={() => navigate(`/inbox/${c.candidate_id}`)}>
              <div className="item-main">
                <StatusBadge status={c.status} />
                <span className="pill">{c.candidate_type}</span>
                <span className="claim">{c.claim.slice(0, 100)}</span>
              </div>
              <div className="item-sub muted">
                {c.project_id} · {c.room_id} · {c.evidence?.source_type} · {timeFmt(c.created_at)}
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function CandidateDetailPage({ candidateId }: { candidateId: string }) {
  const [candidate, setCandidate] = useState<Candidate | null>(null);
  const [evidence, setEvidence] = useState<EvidenceText | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ tone: string; text: string } | null>(null);

  const load = useCallback(() => {
    setError(null);
    get<Candidate>(`/api/candidates/${candidateId}`).then(setCandidate).catch(setError);
  }, [candidateId]);
  useEffect(load, [load]);

  if (error) return <ErrorState error={error} onRetry={load} />;
  if (!candidate) return <Loading />;

  const act = async (name: string, fn: () => Promise<unknown>) => {
    setBusy(name);
    setNotice(null);
    try {
      await fn();
      const fresh = await get<Candidate>(`/api/candidates/${candidateId}`);
      setCandidate(fresh);
      setNotice({ tone: "ok", text: `${name} 成功` });
    } catch (e) {
      const msg = e instanceof ApiError ? `${e.status}: ${e.message}` : String(e);
      setNotice({ tone: "bad", text: `${name} 失败 — ${msg}` });
    } finally {
      setBusy(null);
    }
  };

  const viewEvidence = async () => {
    setNotice(null);
    setBusy("evidence");
    try {
      setEvidence(await get<EvidenceText>(`/api/candidates/${candidateId}/evidence`));
    } catch (e) {
      setNotice({ tone: "bad", text: `证据读取失败 — ${e instanceof Error ? e.message : e}` });
    } finally {
      setBusy(null);
    }
  };

  const readyForReview = candidate.status === "READY_FOR_REVIEW";

  return (
    <div className="page">
      <button className="btn link" onClick={() => navigate("/inbox")}>← 收件箱</button>
      <h2>候选 {candidate.candidate_id}</h2>

      {notice && <div className={`notice notice-${notice.tone}`}>{notice.text}</div>}

      <Card title="主张">
        <div className="big-claim">{candidate.claim}</div>
        <KV rows={[
          ["状态", <StatusBadge status={candidate.status} />],
          ["类型", candidate.candidate_type],
          ["项目", candidate.project_id],
          ["房间", candidate.room_id],
          ["主张域", candidate.claim_domain],
          ["创建时间", timeFmt(candidate.created_at)],
          ["准备时间", timeFmt(candidate.prepared_at)],
          ["批准时间", timeFmt(candidate.approved_at)],
          ["敏感度", candidate.sensitivity?.class ?? candidate.sensitivity_hint ?? "—"],
          ["接纳", candidate.admission?.decision ?? "—"],
        ]} />
      </Card>

      <div className="grid-2">
        <Card title="证据">
          <KV rows={[
            ["来源类型", candidate.evidence?.source_type],
            ["来源引用", <span className="mono small">{candidate.evidence?.source_ref}</span>],
            ["修订", <span className="mono small">{candidate.evidence?.source_revision}</span>],
            ["内容哈希", <span className="mono small">{candidate.evidence?.content_hash}</span>],
            ["观察时间", timeFmt(candidate.evidence?.observation_time)],
            ["文件名", candidate.evidence?.source_filename],
          ]} />
          <button className="btn" onClick={viewEvidence} disabled={busy === "evidence"}>
            {busy === "evidence" ? "读取中…" : "查看证据"}
          </button>
          {evidence && (
            <pre className="evidence-pre">{evidence.text}</pre>
          )}
        </Card>

        <Card title="审核包">
          {candidate.status === "DETECTED" || candidate.status === "FAILED" ? (
            <div className="muted">尚未生成审核包（需先执行准备做全链校验）。</div>
          ) : (
            <>
              <KV rows={[
                ["审核包摘要", <span className="mono small">{candidate.review_packet_digest}</span>],
                ["候选摘要", <span className="mono small">{candidate.candidate_digest}</span>],
                ["敏感度", candidate.sensitivity?.class],
                ["接纳", candidate.admission?.decision],
                ["权限提议", typeof candidate.authority_proposal === "string" ? candidate.authority_proposal : JSON.stringify(candidate.authority_proposal ?? "—")],
              ]} />
              {candidate.errors && candidate.errors.length > 0 && (
                <div className="fail-box">{candidate.errors.join("；")}</div>
              )}
              {candidate.canonical_refs && (
                <>
                  <h4 className="sub-title">规范提交</h4>
                  <KV rows={[
                    ["修订", <span className="mono small">{candidate.canonical_refs.canonical_revision}</span>],
                    ["检查点", candidate.canonical_refs.checkpoint_id],
                    ["记忆", candidate.canonical_refs.memory_id],
                    ["溯源", candidate.canonical_refs.provenance_id],
                    ["事件数", String(candidate.canonical_refs.events_appended ?? 0)],
                  ]} />
                </>
              )}
            </>
          )}
        </Card>
      </div>

      <Card title="操作">
        <div className="action-row">
          <button className="btn" onClick={() => act("准备", () => post(`/api/candidates/${candidateId}/prepare`))}
                  disabled={busy !== null || !["DETECTED", "FAILED", "STALE"].includes(candidate.status)}>
            准备
          </button>
          <button className="btn primary" onClick={() => act("批准", () => post(`/api/candidates/${candidateId}/approve`, {
            candidate_digest: candidate.candidate_digest,
            review_packet_digest: candidate.review_packet_digest,
            approved_by: "console-ui",
          }))} disabled={busy !== null || !readyForReview} title="批准将触发规范提交（三重绑定确认）">
            批准
          </button>
          <RejectButton candidateId={candidateId} disabled={busy !== null || !readyForReview}
                        onDone={load} onBusy={(b) => setBusy(b)} onNotice={setNotice} />
        </div>
        {!readyForReview && candidate.status !== "APPROVED" && (
          <div className="muted small">批准 / 拒绝仅在待审核状态可用（必须先执行准备）。</div>
        )}
      </Card>

      <JsonBlock data={candidate} />
    </div>
  );
}

function RejectButton({ candidateId, disabled, onDone, onBusy, onNotice }: {
  candidateId: string; disabled: boolean; onDone: () => void;
  onBusy: (b: string | null) => void; onNotice: (n: { tone: string; text: string } | null) => void;
}) {
  const [reason, setReason] = useState("");
  const [open, setOpen] = useState(false);
  return (
    <>
      <button className="btn danger" disabled={disabled} onClick={() => setOpen(!open)}>拒绝</button>
      {open && (
        <div className="inline-form">
          <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="拒绝原因（必填）" />
          <button className="btn danger" disabled={!reason.trim()}
                  onClick={async () => {
                    onBusy("reject");
                    try {
                      await post(`/api/candidates/${candidateId}/reject`, { reason: reason.trim() });
                      onNotice({ tone: "ok", text: "拒绝成功" });
                      setOpen(false);
                      onDone();
                    } catch (e) {
                      onNotice({ tone: "bad", text: `拒绝失败 — ${e instanceof Error ? e.message : e}` });
                    } finally {
                      onBusy(null);
                    }
                  }}>确认拒绝</button>
        </div>
      )}
    </>
  );
}
