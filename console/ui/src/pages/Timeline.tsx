// Timeline（§33）：观察/记忆/决策/事件/检查点；明确区分 recorded_at / occurred_at / observation_time
import { useEffect, useState } from "react";
import { get } from "../api";
import { TimelineEvent } from "../types";
import { Card, EmptyState, ErrorState, Loading, StatusBadge, timeFmt } from "../components";

export function TimelinePage() {
  const [events, setEvents] = useState<TimelineEvent[] | null>(null);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    get<{ events: TimelineEvent[] }>("/api/timeline?limit=500")
      .then((r) => setEvents(r.events)).catch(setError);
  }, []);

  if (error) return <ErrorState error={error} />;
  if (!events) return <Loading />;
  if (events.length === 0) return <EmptyState text="暂无事件" />;

  return (
    <div className="page">
      <h2>时间线</h2>
      <div className="muted small">recorded_at = 日志记录时间；occurred_at = 业务发生时间；observation_time = 证据观察时间。三者独立显示，不统一为“日期”。</div>
      <Card>
        <ul className="timeline">
          {[...events].reverse().map((ev) => {
            const payload = (ev.payload ?? {}) as Record<string, unknown>;
            const entityType = String(payload.entity_type ?? ev.event_type ?? "EVENT");
            const p = (payload.payload ?? payload) as Record<string, unknown>;
            const claim = String(p.claim ?? p.decision ?? p.title ?? p.description ?? "");
            const occ = String(p.occurred_at ?? "");
            const obs = String(p.observation_time ?? "");
            return (
              <li key={ev.event_id} className="timeline-item">
                <div className="timeline-time mono small">
                  {timeFmt(String(ev.recorded_at ?? ""))}
                  <div className="muted">序号 {ev.sequence}</div>
                </div>
                <div className="timeline-body">
                  <div className="item-main">
                    <StatusBadge status={entityType} />
                    <span className="mono small muted">{ev.event_id}</span>
                    {claim && <span className="claim">{claim.slice(0, 120)}</span>}
                  </div>
                  <div className="item-sub muted small">
                    {occ && <span className="time-tag">发生时间: {timeFmt(occ)}</span>}
                    {obs && <span className="time-tag">观察时间: {timeFmt(obs)}</span>}
                    {String(p.entity_id ?? p.memory_id ?? p.decision_id ?? "") && (
                      <span className="mono">{String(p.entity_id ?? p.memory_id ?? p.decision_id ?? "")}</span>
                    )}
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      </Card>
    </div>
  );
}
