import type { Level } from "@/lib/api";

export default function LevelBadge({ level, score }: { level: Level; score?: number }) {
  return (
    <span className={`badge lvl-${level}`}>
      {level}
      {score !== undefined ? ` · ${score}` : ""}
    </span>
  );
}
