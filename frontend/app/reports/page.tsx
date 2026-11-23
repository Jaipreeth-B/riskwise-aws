"use client";

import { useEffect, useState } from "react";
import LevelBadge from "@/components/LevelBadge";
import RiskTable from "@/components/RiskTable";
import { api, docxUrl, type Report, type ReportSummary } from "@/lib/api";

export default function ReportsPage() {
  const [reports, setReports] = useState<ReportSummary[] | null>(null);
  const [error, setError] = useState(false);
  const [open, setOpen] = useState<Report | null>(null);

  useEffect(() => {
    api.reports().then(setReports).catch(() => setError(true));
  }, []);

  async function toggle(id: string) {
    if (open?.report_id === id) return setOpen(null);
    setOpen(await api.report(id));
  }

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Report history</h1>
          <p>Every analysis the agents have run, stored in RDS with its Word document in S3.</p>
        </div>
      </div>
      {error && <div className="error">Can't load reports. Is the API running?</div>}
      {reports && reports.length === 0 && <div className="card empty">No reports yet. Run a scan or ask a question in chat.</div>}
      {reports && reports.length > 0 && (
        <div className="card">
          {reports.map((r) => (
            <div key={r.id} className="report-item">
              <div className="report-row">
                <div style={{ minWidth: 0 }}>
                  <strong>{r.title}</strong>
                  <div className="small muted">
                    {new Date(r.created_at).toLocaleString()} · {r.kind === "full" ? "schedule + political" : "schedule only"}
                  </div>
                  <div className="counts">
                    {(["Critical", "High", "Medium", "Low"] as const).map((l) =>
                      r.counts[l] ? <LevelBadge key={l} level={l} score={r.counts[l]} /> : null,
                    )}
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8, flex: "none" }}>
                  <button className="btn" onClick={() => toggle(r.id)}>
                    {open?.report_id === r.id ? "Hide" : "Details"}
                  </button>
                  <a className="btn" href={docxUrl(r.id)}>
                    .docx
                  </a>
                </div>
              </div>
              {open?.report_id === r.id && (
                <div className="stack" style={{ margin: "12px 0" }}>
                  <p>{open.summary}</p>
                  <RiskTable items={open.items} />
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </>
  );
}
