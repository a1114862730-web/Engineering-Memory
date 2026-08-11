// Projects / Rooms（§25）：机械解析的项目与 Room 列表
import { useEffect, useState } from "react";
import { get } from "../api";
import { ProjectInfo, RoomInfo } from "../types";
import { Card, ErrorState, Loading, StatusBadge } from "../components";

export function RoomsPage() {
  const [projects, setProjects] = useState<ProjectInfo[] | null>(null);
  const [rooms, setRooms] = useState<RoomInfo[] | null>(null);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    Promise.all([
      get<{ projects: ProjectInfo[] }>("/api/projects"),
      get<{ rooms: RoomInfo[] }>("/api/rooms"),
    ]).then(([p, r]) => { setProjects(p.projects); setRooms(r.rooms); }).catch(setError);
  }, []);

  if (error) return <ErrorState error={error} />;
  if (!projects || !rooms) return <Loading />;

  const byType = (t: string) => rooms.filter((r) => r.room_type === t);
  const global = byType("GLOBAL");
  const projectRooms = byType("PROJECT");

  return (
    <div className="page">
      <h2>项目与房间</h2>
      <div className="grid-2">
        <Card title={`项目 (${projects.length})`}>
          <ul className="item-list">
            {projects.map((p) => (
              <li key={p.project_id}>
                <div className="item-main"><strong>{p.title}</strong></div>
                <div className="item-sub muted">{p.project_id}</div>
                {p.directories.map((d) => <div key={d} className="item-sub mono small">{d}</div>)}
              </li>
            ))}
          </ul>
        </Card>

        <Card title={`房间 (${rooms.length})`}>
          <ul className="item-list">
            {global.map((r) => (
              <li key={r.room_id}>
                <div className="item-main">{r.title ?? r.room_id} <StatusBadge status={r.status ?? "—"} /></div>
                <div className="item-sub muted mono">{r.room_id}</div>
              </li>
            ))}
            {projectRooms.map((r) => (
              <li key={r.room_id}>
                <div className="item-main">{r.title ?? r.room_id} <StatusBadge status={r.status ?? "—"} /></div>
                <div className="item-sub muted mono">{r.room_id}</div>
                <div className="item-sub muted">{r.project_id}</div>
              </li>
            ))}
          </ul>
        </Card>
      </div>
    </div>
  );
}
