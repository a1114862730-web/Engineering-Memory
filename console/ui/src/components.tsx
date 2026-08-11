// 通用 UI 组件：badge / card / loading / empty / error / key-value 明细
import { ReactNode } from "react";

export function Badge({ tone, children }: { tone: string; children: ReactNode }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

// 状态/实体类型 -> 中文标签（契约值保留原文于 title 提示）
const STATUS_ZH: Record<string, string> = {
  DETECTED: "已检测", PREPARED: "已准备", READY_FOR_REVIEW: "待审核",
  APPROVED: "已批准", REJECTED: "已拒绝", STALE: "已过期", FAILED: "失败",
  CURRENT: "现行", HISTORICAL: "历史", SUPERSEDED: "已取代", DISPUTED: "有争议",
  ACTIVE: "活动", ALWAYS: "常驻", CLOSED: "已关闭",
  OK: "正常", CURRENT_AT_CHECKPOINT: "与检查点一致", CURRENT_AT_PROJECTION: "与投影一致",
  EMPTY: "空", ERROR: "错误", MISSING: "缺失", PARTIAL: "部分", CORRUPT: "损坏",
  LAGGING: "滞后", FRESH: "新鲜", ADMITTED: "已接纳", NOT_COMMITTED: "未提交",
  MEMORY: "记忆", DECISION: "决策", INCIDENT: "事件", RELATION: "关系",
  PROVENANCE: "溯源", ROOM: "房间", PROMOTION: "晋升", SNAPSHOT: "快照", EVENT: "事件",
};

export function statusZh(status: string): string {
  const s = String(status || "").toUpperCase();
  return STATUS_ZH[s] ?? status;
}

export function healthText(v: string | { health?: string; [k: string]: unknown } | undefined | null): string {
  if (v === undefined || v === null) return "—";
  return typeof v === "string" ? v : (v.health ?? "—");
}

export function statusTone(status: string): string {
  const s = String(status || "").toUpperCase();
  if (s.includes("APPROVED") || s.includes("COMMITTED") || s === "ACTIVE" || s === "OK"
    || s === "CURRENT_AT_CHECKPOINT" || s === "FRESH" || s === "ADMITTED"
    || s === "NOT_COMMITTED" || s === "ALWAYS") return "ok";
  if (s.includes("REJECT") || s.includes("FAILED") || s === "ERROR" || s === "CORRUPT"
    || s.includes("DENIED") || s.includes("BLOCKED") || s === "MISSING") return "bad";
  if (s.includes("STALE") || s.includes("SUPERSEDED") || s.includes("DISPUTED")
    || s.includes("REVIEW") || s === "PARTIAL") return "warn";
  if (s.includes("DETECTED") || s.includes("PREPARED") || s.includes("LAGGING")) return "info";
  return "neutral";
}

export function StatusBadge({ status }: { status: string }) {
  return <span title={String(status)}><Badge tone={statusTone(status)}>{statusZh(status)}</Badge></span>;
}

export function Loading({ label = "加载中…" }: { label?: string }) {
  return <div className="state-box"><div className="spinner" /> {label}</div>;
}

export function EmptyState({ text }: { text: string }) {
  return <div className="state-box muted">{text}</div>;
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const msg = error instanceof Error ? error.message : String(error);
  return (
    <div className="state-box error">
      <div>加载失败：{msg}</div>
      {onRetry && <button className="btn" onClick={onRetry}>重试</button>}
    </div>
  );
}

export function Card({ title, actions, children }: {
  title?: ReactNode; actions?: ReactNode; children: ReactNode;
}) {
  return (
    <section className="card">
      {(title || actions) && (
        <header className="card-head">
          <h3>{title}</h3>
          {actions && <div className="card-actions">{actions}</div>}
        </header>
      )}
      <div className="card-body">{children}</div>
    </section>
  );
}

export function KV({ rows }: { rows: [string, ReactNode][] }) {
  return (
    <dl className="kv">
      {rows.map(([k, v]) => (
        <div key={k} className="kv-row">
          <dt>{k}</dt>
          <dd>{v ?? <span className="muted">—</span>}</dd>
        </div>
      ))}
    </dl>
  );
}

export function JsonBlock({ data }: { data: unknown }) {
  return (
    <details className="json-block">
      <summary>原始 Canonical / 高级 JSON</summary>
      <pre>{JSON.stringify(data, null, 2)}</pre>
    </details>
  );
}

export function timeFmt(iso?: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString("zh-CN", { hour12: false });
}
