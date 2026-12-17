import { useEffect, useState } from "react";
import { AlertTriangle, Braces, Clock, Copy, Cpu, FileStack, Gauge, MessagesSquare, Search } from "lucide-react";
import { api, query } from "../api.js";
import { Badge, Modal, PageHead, Pagination, RefreshButton, Spinner, fmtDateTime, useLoad, useToast } from "../components/ui.jsx";

// Agent names exactly as they are logged in llm_call_log; labels as shown on the tabs.
const AGENT_LABEL = {
  "Intake Agent": "Intake Agent", "Document Classifier": "Document Classifier", "PDF Analyst": "PDF Analyst",
  Validator: "Validator", "User Confirmation Agent": "User Confirmation", Publisher: "Publisher",
};
const SOURCES = [["", "All sources"], ["EMAIL", "Email"], ["FOLDER", "Folder"], ["MANUAL", "Manual"]];
const PAGE_SIZE = 20;

const today = () => new Date().toLocaleDateString("en-CA"); // YYYY-MM-DD in the browser's time zone
const blankFilters = () => ({ date_from: today(), date_to: today(), source: "", search: "" });
const num = (value) => Number(value || 0).toLocaleString("en-GB");
const seconds = (ms) => `${(Number(ms || 0) / 1000).toFixed(1)} s`;

function AgentTabs({ data, active, onChange }) {
  if (!data) return null;
  const tabs = [{ key: "", label: "All agents", tokens: data.tokens_today }, ...data.agents.map((a) => ({ key: a.agent, label: AGENT_LABEL[a.agent] || a.agent, tokens: a.tokens_today }))];
  return (
    <div className="tabs agent-tabs" role="tablist" aria-label="Agents">
      {tabs.map((t) => (
        <button key={t.key || "all"} role="tab" aria-selected={active === t.key} className={active === t.key ? "active" : ""} onClick={() => onChange(t.key)}
          title={`${num(t.tokens)} tokens today`}>
          {t.label}<span className="tab-count">{num(t.tokens)}</span>
        </button>
      ))}
    </div>
  );
}

function Filters({ draft, setDraft, onApply, onReset }) {
  const set = (key) => (e) => setDraft({ ...draft, [key]: e.target.value });
  return (
    <form className="toolbar" onSubmit={(e) => { e.preventDefault(); onApply(); }}>
      <label className="row muted">From <input type="date" aria-label="From date" value={draft.date_from} max={draft.date_to || undefined} onChange={set("date_from")} /></label>
      <label className="row muted">To <input type="date" aria-label="To date" value={draft.date_to} min={draft.date_from || undefined} onChange={set("date_to")} /></label>
      <select aria-label="Source" value={draft.source} onChange={set("source")}>{SOURCES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select>
      <label className="search-box"><Search size={15} /><input placeholder="Order no, mail subject or file name…" aria-label="Search" value={draft.search} onChange={set("search")} /></label>
      <div className="row">
        <button type="button" className="btn" onClick={onReset}>Reset</button>
        <button type="submit" className="btn primary">Apply</button>
      </div>
    </form>
  );
}

function SummaryCards({ summary }) {
  if (!summary) return <Spinner />;
  const cards = [
    { label: "Total tokens", value: num(summary.total_tokens), sub: `${num(summary.prompt_tokens)} in · ${num(summary.completion_tokens)} out`, icon: Cpu, tone: "blue" },
    { label: "LLM requests", value: num(summary.requests), icon: MessagesSquare, tone: "slate" },
    { label: "Avg tokens / request", value: num(summary.avg_tokens_per_request), icon: Gauge, tone: "teal" },
    { label: "Avg tokens / document or mail", value: num(summary.avg_tokens_per_item), sub: `${num(summary.work_items)} item(s)`, icon: FileStack, tone: "green" },
    { label: "Avg duration", value: seconds(summary.avg_duration_ms), icon: Clock, tone: "amber" },
    { label: "Errors", value: num(summary.errors), sub: `${num(summary.rate_limited)} rate limit (429)`, icon: AlertTriangle, tone: "red" },
  ];
  return (
    <div className="stats">
      {cards.map((c) => (
        <div key={c.label} className={`stat ${c.tone}`}><c.icon size={20} /><div><strong>{c.value}</strong><span>{c.label}</span>{c.sub && <small className="stat-sub">{c.sub}</small>}</div></div>
      ))}
    </div>
  );
}

function FullJson({ callId, onClose }) {
  const toast = useToast();
  const [data] = useLoad(() => api.get(`/token-usage/calls/${callId}`), [callId]);
  const text = data ? JSON.stringify(data, null, 2) : "";
  const copy = async () => {
    try { await navigator.clipboard.writeText(text); toast("JSON copied."); } catch { toast("Could not copy. Select the text instead.", "err"); }
  };
  return (
    <Modal title={`LLM call #${callId}`} extraWide onClose={onClose}>
      {!data ? <Spinner /> : (
        <div className="stack">
          <div className="row wrap">
            <Badge value={data.status} /><b>{data.agent}</b><span className="muted">turn {data.turn} · {data.model} · {num(data.total_tokens)} tokens · {seconds(data.duration_ms)}</span>
            <span className="spacer" />
            <button className="btn small" onClick={copy}><Copy size={14} />Copy JSON</button>
          </div>
          <pre className="json-view">{text}</pre>
        </div>
      )}
    </Modal>
  );
}

function CallsGrid({ data, onPage, onOpen }) {
  if (!data) return <Spinner />;
  return (
    <>
      <div className="table-wrap">
        <table className="token-grid">
          <thead><tr><th>Call</th><th>Request</th><th>Tools offered</th><th>Tool chosen</th><th>Response</th><th>Tokens</th><th>Time</th><th>Full JSON</th></tr></thead>
          <tbody>
            {data.items.map((c) => (
              <tr key={c.id}>
                <td className="call-cell">
                  <div className="row wrap"><b>{c.agent}</b><span className="muted">turn {c.turn}</span>{c.status !== "OK" && <Badge value={c.status} />}</div>
                  <small className="muted">#{c.id} · {fmtDateTime(c.created_at)}</small>
                  <small title={c.mail_subject || c.source_label || ""}>{c.source_type && <Badge value={c.source_type} tone="slate" />} {c.order_no ? `Order ${c.order_no} · ` : ""}{c.mail_subject || c.source_label || "—"}</small>
                </td>
                <td className="text-cell"><small className="muted">{c.request.kind}</small><span>{c.request.text || "—"}</span></td>
                <td title={(c.tools_offered || []).join(", ")}><b>{(c.tools_offered || []).length}</b> <small className="muted">{(c.tools_offered || []).filter((t) => t !== "submit_answer").join(", ")}</small></td>
                <td>{c.tool_chosen.length ? <div className="chips">{c.tool_chosen.map((t, i) => <code key={i} className={`chip ${t === "submit_answer" ? "final" : ""}`}>{t}</code>)}</div> : <span className="muted">—</span>}</td>
                <td className="text-cell">{c.status === "ERROR" ? <span className="bad-text">{c.error}</span> : <span>{c.response_text || "—"}</span>}</td>
                <td className="nowrap"><b className="mono">{num(c.total_tokens)}</b><small className="muted block">{num(c.prompt_tokens)} in · {num(c.completion_tokens)} out</small></td>
                <td className="nowrap mono">{seconds(c.duration_ms)}</td>
                <td><button className="btn icon" title="View the full request and response JSON" aria-label={`View JSON of call ${c.id}`} onClick={() => onOpen(c.id)}><Braces size={16} /></button></td>
              </tr>
            ))}
            {data.items.length === 0 && <tr><td colSpan="8" className="empty">No LLM calls match these filters.</td></tr>}
          </tbody>
        </table>
      </div>
      <Pagination page={data.page} size={data.size} total={data.total} onChange={onPage} />
    </>
  );
}

export default function TokenUsage() {
  const [agent, setAgent] = useState("");
  const [draft, setDraft] = useState(blankFilters);
  const [filters, setFilters] = useState(blankFilters);
  const [page, setPage] = useState(1);
  const [opened, setOpened] = useState(null);
  const params = { agent, ...filters };

  const [agents, reloadAgents] = useLoad(() => api.get("/token-usage/agents"), []);
  const [summary, reloadSummary] = useLoad(() => api.get(`/token-usage/summary${query(params)}`), [agent, filters]);
  const [calls, reloadCalls] = useLoad(() => api.get(`/token-usage/calls${query({ ...params, page, size: PAGE_SIZE })}`), [agent, filters, page]);

  useEffect(() => { setPage(1); }, [agent, filters]);
  const reload = () => { reloadAgents(); reloadSummary(); reloadCalls(); };
  const apply = () => setFilters({ ...draft });
  const reset = () => { const fresh = blankFilters(); setDraft(fresh); setFilters(fresh); };

  return (
    <>
      <PageHead title="Token Usage" subtitle="Every LLM request and response made by the agents, with the tools offered and chosen, tokens and time.">
        <RefreshButton onRefresh={reload} />
      </PageHead>
      <section className="card">
        <AgentTabs data={agents} active={agent} onChange={setAgent} />
        <Filters draft={draft} setDraft={setDraft} onApply={apply} onReset={reset} />
      </section>
      <SummaryCards summary={summary} />
      <section className="card">
        <div className="card-head"><h2>LLM calls{agent ? ` · ${AGENT_LABEL[agent] || agent}` : ""}</h2><span className="muted">Newest first. "Request" is what was sent on that turn: the task, or the result of the tool the model asked for.</span></div>
        <CallsGrid data={calls} onPage={setPage} onOpen={setOpened} />
      </section>
      {opened && <FullJson callId={opened} onClose={() => setOpened(null)} />}
    </>
  );
}
