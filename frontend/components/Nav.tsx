"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { api, type Me } from "@/lib/api";

const LINKS = [
  { href: "/", label: "Dashboard" },
  { href: "/chat/", label: "Ask RiskWise" },
  { href: "/reports/", label: "Reports" },
];

export default function Nav({ me }: { me: Me }) {
  const pathname = usePathname();
  const [status, setStatus] = useState("connecting…");

  useEffect(() => {
    api
      .status()
      .then((h) => setStatus(`LLM: ${h.llm} · news: ${h.news} · memory: ${h.embeddings}`))
      .catch(() => setStatus("API offline"));
  }, []);

  async function signOut() {
    const { logout_url } = await api.logout();
    window.location.href = logout_url ?? "/";
  }

  return (
    <nav className="nav">
      <Link href="/" className="brand">
        <span className="brand-mark" aria-hidden /> RiskWise
      </Link>
      <div className="nav-links">
        {LINKS.map((l) => {
          const active = l.href === "/" ? pathname === "/" : pathname?.startsWith(l.href.replace(/\/$/, ""));
          return (
            <Link key={l.href} href={l.href} className={active ? "active" : undefined}>
              {l.label}
            </Link>
          );
        })}
      </div>
      <span className="nav-status">{status}</span>
      {me.auth && (
        <span className="nav-user">
          <span title={me.email}>{me.email}</span>
          <button className="btn" onClick={signOut}>
            Sign out
          </button>
        </span>
      )}
    </nav>
  );
}
