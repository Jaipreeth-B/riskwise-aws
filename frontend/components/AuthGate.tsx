"use client";

import { useCallback, useEffect, useState, type ReactNode } from "react";
import Nav from "@/components/Nav";
import { api, apiUrl, SIGNED_OUT, type Me } from "@/lib/api";

type State = "loading" | "in" | "out" | "offline";

// Decides what to show. The API enforces access itself: hiding the pages is only for clarity.
export default function AuthGate({ children }: { children: ReactNode }) {
  const [state, setState] = useState<State>("loading");
  const [me, setMe] = useState<Me | null>(null);
  const [failed, setFailed] = useState(false);

  const check = useCallback(async () => {
    try {
      setMe(await api.me());
      setState("in");
    } catch (e) {
      setState((e as { status?: number }).status === 401 ? "out" : "offline");
    }
  }, []);

  useEffect(() => {
    setFailed(new URLSearchParams(window.location.search).get("login") === "failed");
    const onSignedOut = () => setState("out");
    window.addEventListener(SIGNED_OUT, onSignedOut);
    check();
    return () => window.removeEventListener(SIGNED_OUT, onSignedOut);
  }, [check]);

  if (state === "in" && me) {
    return (
      <>
        <Nav me={me} />
        <main>{children}</main>
      </>
    );
  }

  return (
    <main className="signin">
      <div className="card">
        <div className="brand">
          <span className="brand-mark" aria-hidden /> RiskWise
        </div>
        {state === "loading" && <p className="muted">Loading…</p>}
        {state === "out" && (
          <>
            <h1>Sign in</h1>
            <p className="muted">Supply chain risk reports are only available to invited users.</p>
            {failed && <div className="error">Sign-in didn&apos;t complete. Please try again.</div>}
            <a className="btn btn-primary" href={apiUrl("/api/auth/login")}>
              Sign in
            </a>
          </>
        )}
        {state === "offline" && (
          <>
            <h1>Can&apos;t reach RiskWise</h1>
            <p className="muted">The API isn&apos;t responding. If you&apos;re running it locally, check that it&apos;s up on port 8080.</p>
            <button className="btn" onClick={check}>
              Try again
            </button>
          </>
        )}
      </div>
    </main>
  );
}
