"use client";

import { geoEqualEarth, geoPath } from "d3-geo";
import type { Feature, FeatureCollection, Geometry } from "geojson";
import { useMemo, useState } from "react";
import { feature } from "topojson-client";
import type { GeometryCollection, Topology } from "topojson-specification";
import world from "world-atlas/countries-110m.json";
import type { CountryRisk, Level } from "@/lib/api";

const WIDTH = 800;
const HEIGHT = 400;

// Backend country names -> Natural Earth names used by world-atlas.
const ALIASES: Record<string, string> = {
  "United States": "United States of America",
  USA: "United States of America",
  "Czech Republic": "Czechia",
};

const FILL: Record<Level, string> = {
  Low: "var(--low)",
  Medium: "var(--medium)",
  High: "var(--high)",
  Critical: "var(--critical)",
};

type CountryFeature = Feature<Geometry, { name: string }>;

export default function RiskMap({ countries }: { countries: CountryRisk[] }) {
  const [hover, setHover] = useState<CountryRisk | null>(null);

  const features = useMemo(() => {
    const topo = world as unknown as Topology<{ countries: GeometryCollection<{ name: string }> }>;
    const fc = feature(topo, topo.objects.countries) as FeatureCollection<Geometry, { name: string }>;
    return fc.features.filter((f) => f.properties.name !== "Antarctica") as CountryFeature[];
  }, []);

  const path = useMemo(() => {
    const projection = geoEqualEarth().fitSize([WIDTH, HEIGHT], { type: "FeatureCollection", features });
    return geoPath(projection);
  }, [features]);

  const byName = useMemo(() => {
    const m = new Map<string, CountryRisk>();
    for (const c of countries) m.set(ALIASES[c.country] ?? c.country, c);
    return m;
  }, [countries]);

  return (
    <div className="map">
      <svg viewBox={`0 0 ${WIDTH} ${HEIGHT}`} role="img" aria-label="Political and trade risk by manufacturing country">
        {features.map((f, i) => {
          const risk = byName.get(f.properties.name);
          return (
            <path
              key={i}
              d={path(f) ?? undefined}
              className={`country${risk ? " has-risk" : ""}`}
              fill={risk ? FILL[risk.level] : "var(--map-empty)"}
              onMouseEnter={() => setHover(risk ?? null)}
              onMouseLeave={() => setHover(null)}
            >
              <title>{risk ? `${risk.country}: ${risk.level} (score ${risk.score})` : f.properties.name}</title>
            </path>
          );
        })}
      </svg>
      <div className="legend">
        {(Object.keys(FILL) as Level[]).map((l) => (
          <span key={l} style={{ ["--swatch" as string]: FILL[l] }}>
            {l}
          </span>
        ))}
        <span style={{ ["--swatch" as string]: "var(--map-empty)" }}>not sourced</span>
      </div>
      <p className="small muted" style={{ minHeight: 40, marginBottom: 0 }}>
        {hover
          ? `${hover.country}: likelihood ${hover.likelihood}/5 × impact ${hover.impact}/5. ${hover.summary}`
          : "Hover a highlighted country for its assessment."}
      </p>
    </div>
  );
}
