// App 骨架：Layout（左侧导航 + Header + Settings token） + 路由
import { useState } from "react";
import { useHashRoute, navigate } from "./router";
import { getToken, setToken, clearToken } from "./api";
import { OverviewPage } from "./pages/Overview";
import { InboxPage, CandidateDetailPage } from "./pages/Inbox";
import { ExplorerPage } from "./pages/Explorer";
import { DecisionsPage } from "./pages/Decisions";
import { TimelinePage } from "./pages/Timeline";
import { RecallPage } from "./pages/Recall";
import { IngestionPage } from "./pages/Ingestion";
import { RoomsPage } from "./pages/Rooms";
import { HealthPage } from "./pages/Health";

const NAV = [
  { path: "/overview", label: "总览" },
  { path: "/inbox", label: "收件箱" },
  { path: "/explorer", label: "记忆浏览" },
  { path: "/decisions", label: "决策" },
  { path: "/timeline", label: "时间线" },
  { path: "/recall", label: "回忆检视" },
  { path: "/ingestion", label: "摄入跟踪" },
  { path: "/rooms", label: "项目与房间" },
  { path: "/health", label: "系统健康" },
];

function SettingsModal({ onClose }: { onClose: () => void }) {
  const [token, setTokenState] = useState(getToken());
  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h3>设置 — 写入令牌</h3>
        <p className="muted small">
          令牌位于 <span className="mono">console/run/write_token</span>（服务启动时生成）。
          粘贴后仅保存在本浏览器 localStorage，绝不写入日志/报告/候选。
        </p>
        <input className="token-input" type="password" value={token}
               onChange={(e) => setTokenState(e.target.value)}
               placeholder="64 位 hex 令牌" />
        <div className="action-row">
          <button className="btn primary" onClick={() => { setToken(token); onClose(); }}>保存</button>
          <button className="btn" onClick={() => { clearToken(); setTokenState(""); onClose(); }}>清除</button>
          <button className="btn link" onClick={onClose}>取消</button>
        </div>
      </div>
    </div>
  );
}

export default function App() {
  const route = useHashRoute();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const hasToken = getToken().length > 0;

  const render = () => {
    if (route.startsWith("/inbox/")) {
      return <CandidateDetailPage candidateId={route.slice("/inbox/".length)} />;
    }
    switch (route) {
      case "/overview": return <OverviewPage />;
      case "/inbox": return <InboxPage />;
      case "/explorer": return <ExplorerPage />;
      case "/decisions": return <DecisionsPage />;
      case "/timeline": return <TimelinePage />;
      case "/recall": return <RecallPage />;
      case "/ingestion": return <IngestionPage />;
      case "/rooms": return <RoomsPage />;
      case "/health": return <HealthPage />;
      default: return <OverviewPage />;
    }
  };

  return (
    <div className="layout">
      <aside className="sidebar">
        <div className="brand">
          <strong>EMH 控制台</strong>
          <div className="muted small">V1 · 本地</div>
        </div>
        <nav>
          {NAV.map((n) => (
            <button key={n.path}
                    className={`nav-item${route === n.path || (n.path === "/inbox" && route.startsWith("/inbox/")) ? " active" : ""}`}
                    onClick={() => navigate(n.path)}>
              {n.label}
            </button>
          ))}
        </nav>
      </aside>
      <div className="main">
        <header className="topbar">
          <div className="topbar-title muted small">工程记忆控制台 · 交互运行时 V1</div>
          <div className="topbar-right">
            <span className={`pill ${hasToken ? "" : "warn"}`} title={hasToken ? "已配置写入令牌" : "未配置写入令牌"}>
              {hasToken ? "令牌 ✓" : "令牌 ✗"}
            </span>
            <button className="btn" onClick={() => setSettingsOpen(true)}>设置</button>
          </div>
        </header>
        <main className="content">{render()}</main>
      </div>
      {settingsOpen && <SettingsModal onClose={() => setSettingsOpen(false)} />}
    </div>
  );
}
