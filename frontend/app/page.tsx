"use client";

import { useCallback, useEffect, useState } from "react";
import LevelBadge from "@/components/LevelBadge";
import RiskMap from "@/components/RiskMap";
import RiskTable from "@/components/RiskTable";
import { api, docxUrl, type Report } from "@/lib/api";

const TREND: Record<string, string> = { rising: "↑ rising", easing: "↓ easing", stable: "→ stable" };

export default function Dashboard() {
  const [report, setReport] = useState<Report | null>(null);
  const [state, setState] = useState<"loading" | "empty" | "ready" | "error">("loading");
  const [scanning, setScanning] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setReport(await api.dashboard());
      setState("ready");
    } catch (e) {
      setState((e as { status?: number }).status === 404 ? "empty" : "error");
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  async function scan() {
    setScanning(true);
    setMessage(null);
    try {
      const res = await api.scan();
      setReport(res.report);
      setState("ready");
      setMessage(
        res.escalations.length
          ? `${res.escalations.length} item(s) escalated: ${res.escalations.map((e) => `${e.id} → ${e.to}`).join(", ")}`
          : "Scan complete. No new escalations since the previous scan.",
      );
    } catch (e) {
      setMessage(
        (e as { status?: number }).status === 429
          ? "You've reached the hourly scan limit. Please try again later."
          : "The scan failed. Check that the API is running.",
      );
    } finally {
      setScanning(false);
    }
  }

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Portfolio risk overview</h1>
          <p>
            {report
              ? `Last scan ${new Date(report.created_at ?? report.as_of).toLocaleString()} · ${report.counts.items} equipment items`
              : "Schedule, political and trade risk across all projects"}
          </p>
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          {report && (
            <a className="btn" href={docxUrl(report.report_id)}>
              Download Word report
            </a>
          )}
          <button className="btn btn-primary" onClick={scan} disabled={scanning}>
            {scanning ? "Agents working…" : "Run new scan"}
          </button>
        </div>
      </div>

      {message && <p className="card small" style={{ marginTop: 0 }}>{message}</p>}
      {state === "loading" && <div className="card empty">Loading…</div>}
      {state === "error" && <div className="error">Can't reach the RiskWise API. Is the backend running on port 8080?</div>}
      {state === "empty" && (
        <div className="card empty">
          <h2>No portfolio scan yet</h2>
          <p>Run the first scan. The four agents will analyse every project and build the risk register.</p>
        </div>
      )}

      {state === "ready" && report && (
        <div className="stack">
          <div className="grid kpis">
            <Kpi label="Critical items" value={report.counts.Critical} sub="score 15–25" color="var(--critical)" />
            <Kpi label="High items" value={report.counts.High} sub="score 10–14" color="var(--high)" />
            <Kpi label="Countries at High+" value={report.counts.countries_high} sub={`of ${report.countries.length} assessed`} />
            <Kpi label="Equipment tracked" value={report.counts.items} sub={`${report.counts.Medium} medium · ${report.counts.Low} low`} />
          </div>

          <div className="grid two-col">
            <div className="card">
              <h2>Political & trade risk by manufacturing country</h2>
              <RiskMap countries={report.countries} />
            </div>
            <div className="card">
              <h2>Executive summary</h2>
              <p>{report.summary}</p>
              {report.actions.length > 0 && (
                <>
                  <h3>Recommended actions</h3>
                  <ol className="actions-list small">
                    {report.actions.map((a, i) => (
                      <li key={i}>{a}</li>
                    ))}
                  </ol>
                </>
              )}
            </div>
          </div>

          <div className="card">
            <h2>Country assessments</h2>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Country</th>
                    <th className="num">Likelihood</th>
                    <th className="num">Impact</th>
                    <th>Level</th>
                    <th>Trend</th>
                    <th>Drivers</th>
                    <th>Sources</th>
                  </tr>
                </thead>
                <tbody>
                  {report.countries.map((c) => (
                    <tr key={c.country}>
                      <td>{c.country}</td>
                      <td className="num">{c.likelihood}</td>
                      <td className="num">{c.impact}</td>
                      <td>
                        <LevelBadge level={c.level} score={c.score} />
                      </td>
                      <td>{c.trend ? TREND[c.trend] : <span className="muted">new</span>}</td>
                      <td className="small">{c.drivers.join(", ") || <span className="muted">none identified</span>}</td>
                      <td className="small">
                        {c.citation_ids.map((id) => {
                          const cite = report.citations.find((x) => x.id === id);
                          return cite ? (
                            <a key={id} href={cite.url} target="_blank" rel="noreferrer noopener" title={cite.title} style={{ marginRight: 6 }}>
                              [{id}]
                            </a>
                          ) : null;
                        })}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="card">
            <h2>Equipment risk register</h2>
            <RiskTable items={report.items} />
          </div>
        </div>
      )}
    </>
  );
}

function Kpi({ label, value, sub, color }: { label: string; value: number; sub: string; color?: string }) {
  return (
    <div className="card">
      <div className="kpi-label">{label}</div>
      <div className="kpi-value" style={color && value > 0 ? { color } : undefined}>
        {value}
      </div>
      <div className="kpi-sub">{sub}</div>
    </div>
  );
}
