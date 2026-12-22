// Typed client for the RiskWise FastAPI backend.
//
// In production the site and the API share an origin (CloudFront sends /api/* to the
// load balancer), so API_BASE is "". In development set NEXT_PUBLIC_API_BASE to
// http://localhost:8080 (the default below when running on localhost:3000).

export type Level = "Low" | "Medium" | "High" | "Critical";

export interface ReportItem {
  id: string;
  project_id: string;
  name: string;
  manufacturer: string;
  manufacturing_country: string;
  criticality: number;
  required_on_site: string;
  expected_delivery: string;
  variance_days: number;
  delay_probability: number;
  category: string;
  schedule_score: number;
  political_score: number | null;
  overall_score: number;
  overall_level: Level;
}

export interface CountryRisk {
  country: string;
  equipment: string[];
  likelihood: number;
  impact: number;
  score: number;
  level: Level;
  drivers: string[];
  summary: string;
  citation_ids: number[];
  method: string;
  trend: "rising" | "easing" | "stable" | null;
}

export interface Citation {
  id: number;
  title: string;
  url: string;
  source: string;
  published: string;
}

export interface Report {
  report_id: string;
  kind: "full" | "schedule";
  title: string;
  as_of: string;
  scope: string;
  summary: string;
  actions: string[];
  counts: { items: number; Critical: number; High: number; Medium: number; Low: number; countries_high: number };
  items: ReportItem[];
  countries: CountryRisk[];
  citations: Citation[];
  created_at?: string;
}

export interface ReportSummary {
  id: string;
  kind: "full" | "schedule";
  title: string;
  scope: string;
  counts: Report["counts"];
  summary: string;
  created_at: string;
}

export interface TraceEvent {
  agent: string;
  ms: number;
  [key: string]: unknown;
}

export interface ChatResult {
  session_id: string;
  intent: string;
  answer: string;
  report_id: string | null;
  trace: TraceEvent[];
}

export type WsEvent =
  | { type: "agent_start"; agent: string }
  | { type: "agent_update"; agent: string; trace: TraceEvent[] }
  | ({ type: "final" } & ChatResult)
  | { type: "error"; detail: string };

function defaultBase(): string {
  if (process.env.NEXT_PUBLIC_API_BASE !== undefined) return process.env.NEXT_PUBLIC_API_BASE;
  if (typeof window !== "undefined" && window.location.port === "3000") return "http://localhost:8080";
  return "";
}

export const API_BASE = defaultBase();

export function apiUrl(path: string): string {
  return `${API_BASE}${path}`;
}

export function wsUrl(path: string): string {
  const base = API_BASE || window.location.origin;
  return base.replace(/^http/, "ws") + path;
}

export function docxUrl(reportId: string): string {
  return apiUrl(`/api/reports/${reportId}/docx`);
}

/** Fired whenever the API answers 401. AuthGate then shows the sign-in screen. */
export const SIGNED_OUT = "riskwise:signed-out";

export interface Me {
  email: string;
  auth: boolean;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  // "include" sends the session cookie in development too, where the API is on another port.
  const res = await fetch(apiUrl(path), { ...init, credentials: "include", headers: { "Content-Type": "application/json", ...init?.headers } });
  if (!res.ok) {
    if (res.status === 401) window.dispatchEvent(new Event(SIGNED_OUT));
    const err = new Error(`${res.status} ${res.statusText}`) as Error & { status: number };
    err.status = res.status;
    throw err;
  }
  return res.json() as Promise<T>;
}

export const api = {
  dashboard: () => request<Report>("/api/dashboard"),
  scan: () => request<{ report: Report; escalations: { id: string; from: string | null; to: string }[] }>("/api/scan", { method: "POST" }),
  reports: () => request<ReportSummary[]>("/api/reports?limit=50"),
  report: (id: string) => request<Report>(`/api/reports/${id}`),
  status: () => request<{ llm: string; news: string; embeddings: string }>("/api/status"),
  me: () => request<Me>("/api/auth/me"),
  logout: () => request<{ logout_url: string | null }>("/api/auth/logout", { method: "POST" }),
};
