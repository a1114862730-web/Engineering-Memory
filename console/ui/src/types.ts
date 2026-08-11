// EMH Console V1 — API 数据类型（与 console_runtime 契约对齐）

export interface HealthReport {
  canonical_root: string;
  canonical: {
    revision: string;
    sequence: number;
    state_digest: string;
    rooms: number;
    entities: Record<string, number>;
  };
  // 兼容两种形态：健康字符串（如 "CURRENT_AT_CHECKPOINT"）或异常对象 {health:"ERROR", error:...}
  sqlite: string | { health: string; [k: string]: unknown };
  fts: string | { health: string; [k: string]: unknown };
  read_model: { status: string; path?: string; room_count?: number };
  candidates: { total: number; by_status: Record<string, number>; needs_review: number; pending: number };
  candidate_queue: {
    needs_review: number;
    latest: { candidate_id: string; status: string; candidate_type: string; claim: string; created_at: string }[];
  };
  rejected_attempts: Record<string, number>;
  latest_failure: { ingestion_id: string; status: string; attempted_at?: string; error?: string } | null;
}

export interface ProjectInfo {
  project_id: string;
  title: string;
  directories: string[];
}

export interface RoomInfo {
  room_id: string;
  room_type: string;
  status: string;
  project_id?: string;
  title?: string;
  [k: string]: unknown;
}

export interface Entity {
  [k: string]: unknown;
  entity_id?: string;
}

export interface Candidate {
  candidate_contract_version: string;
  candidate_id: string;
  candidate_type: string;
  project_id: string;
  room_id: string;
  claim: string;
  claim_domain: string;
  evidence: {
    source_type: string;
    source_ref: string;
    source_revision?: string | null;
    content_hash: string;
    observation_time: string;
    source_filename?: string;
  };
  sensitivity_hint?: string | null;
  status: string;
  created_at: string;
  candidate_digest: string;
  review_packet_digest?: string;
  prepared_at?: string;
  approved_at?: string;
  rejected_at?: string;
  reject_reason?: string;
  stale_report?: unknown;
  canonical_refs?: {
    ingestion_id?: string;
    checkpoint_id?: string;
    canonical_revision?: string;
    memory_id?: string;
    provenance_id?: string;
    events_appended?: number;
  };
  errors?: string[];
  sensitivity?: { class?: string; [k: string]: unknown };
  admission?: { decision?: string; [k: string]: unknown };
  [k: string]: unknown;
}

export interface EvidenceText {
  candidate_id: string;
  source_ref: string;
  source_revision: string;
  source_type: string;
  content_hash: string;
  char_count: number;
  text: string;
}

export interface RecallPack {
  canonical_revision: string;
  project: { project_id: string; method: string };
  query: string;
  intent: string;
  scope: { rooms: { room_id: string; room_type?: string; status?: string }[]; [k: string]: unknown };
  included: {
    memories: Entity[];
    decisions: Entity[];
    incidents: Entity[];
    constraints: Entity[];
  };
  historical?: Entity[];
  excluded: {
    stale: Entity[];
    superseded: Entity[];
    closed_room: Entity[];
    wrong_project: Entity[];
    budget: Entity[];
  };
  provenance?: unknown;
  context_chars: number;
  generated_at: string;
}

export interface TimelineEvent {
  event_id: string;
  event_type: string;
  sequence: number;
  recorded_at: string;
  payload?: { [k: string]: unknown };
  [k: string]: unknown;
}

export interface LineageNode {
  decision_id: string;
  claim?: string;
  status?: string;
  relation_type?: string;
  direction?: string;
  depth?: number;
  [k: string]: unknown;
}
