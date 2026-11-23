import type { ReportItem } from "@/lib/api";
import LevelBadge from "./LevelBadge";

// A logistic model never reaches certainty, so don't display it as if it did.
export function formatProbability(pct: number): string {
  if (pct > 99) return ">99%";
  if (pct > 0 && pct < 1) return "<1%";
  return `${Math.round(pct)}%`;
}

export default function RiskTable({ items }: { items: ReportItem[] }) {
  if (items.length === 0) return <p className="muted">No equipment in scope.</p>;
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>ID</th>
            <th>Equipment</th>
            <th>Project</th>
            <th>Made in</th>
            <th>Required</th>
            <th className="num">Variance (d)</th>
            <th className="num">Delay prob.</th>
            <th>Status</th>
            <th className="num">Sched.</th>
            <th className="num">Political</th>
            <th>Overall</th>
          </tr>
        </thead>
        <tbody>
          {items.map((r) => (
            <tr key={r.id}>
              <td>{r.id}</td>
              <td>
                {r.name}
                <div className="small muted">{r.manufacturer}</div>
              </td>
              <td>{r.project_id}</td>
              <td>{r.manufacturing_country}</td>
              <td>{r.required_on_site}</td>
              <td className="num">{r.variance_days > 0 ? `+${r.variance_days}` : r.variance_days}</td>
              <td className="num">{formatProbability(r.delay_probability)}</td>
              <td>{r.category}</td>
              <td className="num">{r.schedule_score}</td>
              <td className="num">{r.political_score ?? "–"}</td>
              <td>
                <LevelBadge level={r.overall_level} score={r.overall_score} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
