"use client";

import { useEffect, useRef, useState } from "react";
import Markdown from "@/components/Markdown";
import { api, wsUrl, type WsEvent } from "@/lib/api";

type Message = { role: "user" | "assistant"; content: string };
type StepState = "idle" | "active" | "done" | "skipped";

const STEPS = [
  { id: "router", label: "Router", hint: "picks the agent path" },
  { id: "assistant_agent", label: "Assistant agent", hint: "answers & memory search" },
  { id: "scheduler_agent", label: "Scheduler agent", hint: "delivery variance & delay risk" },
  { id: "political_risk_agent", label: "Political risk agent", hint: "news-grounded country risk" },
  { id: "reporting_agent", label: "Reporting agent", hint: "risk matrix & Word report" },
];

const SUGGESTIONS = [
  "Which deliveries are delayed on PRJ-1001?",
  "What's the political and tariff risk for PRJ-1002?",
  "Run a full risk report for all projects",
  "What did we find about South Korea before?",
];

const idleSteps = () => Object.fromEntries(STEPS.map((s) => [s.id, "idle"])) as Record<string, StepState>;

export default function ChatPage() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [steps, setSteps] = useState<Record<string, StepState>>(idleSteps);
  const [timings, setTimings] = useState<Record<string, number>>({});
  const sessionId = useRef<string | null>(null);
  const socket = useRef<WebSocket | null>(null);
  const bottom = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, busy]);

  useEffect(() => () => socket.current?.close(), []);

  function connect(): Promise<WebSocket> {
    const existing = socket.current;
    if (existing && existing.readyState === WebSocket.OPEN) return Promise.resolve(existing);
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(wsUrl("/api/ws/chat"));
      ws.onopen = () => resolve(ws);
      ws.onerror = () => reject(new Error("WebSocket connection failed"));
      ws.onclose = () => {
        if (socket.current !== ws) return;
        socket.current = null;
        // The server closes the socket when the session ends, so don't leave a question hanging.
        setBusy((waiting) => {
          if (waiting) setError("The connection closed before the answer arrived. Please try again.");
          return false;
        });
        api.me().catch(() => undefined); // a 401 brings up the sign-in screen
      };
      ws.onmessage = (e) => handleEvent(JSON.parse(e.data) as WsEvent);
      socket.current = ws;
    });
  }

  function handleEvent(evt: WsEvent) {
    if (evt.type === "agent_start") {
      setSteps((s) => ({ ...s, [evt.agent]: "active" }));
    } else if (evt.type === "agent_update") {
      setSteps((s) => ({ ...s, [evt.agent]: "done" }));
      const t = evt.trace[0];
      if (t) setTimings((m) => ({ ...m, [evt.agent]: t.ms }));
    } else if (evt.type === "final") {
      sessionId.current = evt.session_id;
      setSteps((s) => Object.fromEntries(Object.entries(s).map(([k, v]) => [k, v === "idle" ? "skipped" : v])) as Record<string, StepState>);
      setMessages((m) => [...m, { role: "assistant", content: evt.answer }]);
      setBusy(false);
    } else if (evt.type === "error") {
      setError(evt.detail);
      setBusy(false);
    }
  }

  async function send(text: string) {
    const message = text.trim();
    if (!message || busy) return;
    setInput("");
    setError(null);
    setBusy(true);
    setSteps(idleSteps());
    setTimings({});
    setMessages((m) => [...m, { role: "user", content: message }]);
    try {
      const ws = await connect();
      ws.send(JSON.stringify({ message, session_id: sessionId.current }));
    } catch {
      setError("Can't connect to the RiskWise API. Is the backend running?");
      setBusy(false);
    }
  }

  return (
    <div className="chat-layout">
      <section className="card chat-panel">
        <div className="messages">
          {messages.length === 0 && (
            <div className="empty">
              <h2>Ask RiskWise</h2>
              <p>Ask about delivery delays, country and tariff risk, or past findings. Watch the agents work on the right.</p>
            </div>
          )}
          {messages.map((m, i) => (
            <div key={i} className={`msg msg-${m.role}`}>
              {m.role === "assistant" ? <Markdown>{m.content}</Markdown> : m.content}
            </div>
          ))}
          {busy && <div className="msg msg-assistant muted">Agents are working…</div>}
          {error && <div className="error">{error}</div>}
          <div ref={bottom} />
        </div>
        {messages.length === 0 && (
          <div className="suggestions">
            {SUGGESTIONS.map((s) => (
              <button key={s} className="chip" onClick={() => send(s)}>
                {s}
              </button>
            ))}
          </div>
        )}
        <form
          className="composer"
          onSubmit={(e) => {
            e.preventDefault();
            send(input);
          }}
        >
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="e.g. Which deliveries are at risk on PRJ-1002?"
            maxLength={4000}
            aria-label="Message"
          />
          <button className="btn btn-primary" type="submit" disabled={busy || !input.trim()}>
            Send
          </button>
        </form>
      </section>

      <aside className="card">
        <h2>Agent pipeline</h2>
        <p className="small muted">Live progress, streamed over WebSocket.</p>
        <ul className="pipeline">
          {STEPS.map((s) => (
            <li key={s.id}>
              <span className={`dot ${steps[s.id]}`} />
              <div>
                <div style={{ fontWeight: 600, opacity: steps[s.id] === "skipped" ? 0.45 : 1 }}>{s.label}</div>
                <div className="small muted">{steps[s.id] === "skipped" ? "not needed for this question" : s.hint}</div>
              </div>
              <span className="ms">{timings[s.id] !== undefined ? `${timings[s.id]} ms` : ""}</span>
            </li>
          ))}
        </ul>
      </aside>
    </div>
  );
}
