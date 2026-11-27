import { useState } from "react";
import RatingStars from "../ui/RatingStars";
import { askAssistant } from "../api/client";

const MODES = [
  ["techniques", "Techniques"], ["usages", "Usages"],
  ["resultats", "Résultats"], ["problemes", "Problèmes"],
];

export default function AssistantPage() {
  const [mode, setMode] = useState("techniques");
  const [draft, setDraft] = useState("");
  const [messages, setMessages] = useState([
    { role: "assistant", content: "Bonjour ! Je fonctionne avec le modèle local. Que voulez-vous faire ?" },
  ]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function send(event) {
    event.preventDefault();
    const message = draft.trim();
    if (!message || loading) return;
    const history = messages.slice(-10);
    setMessages((items) => [...items, { role: "user", content: message }]);
    setDraft(""); setLoading(true); setError("");
    try {
      const payload = await askAssistant(message, mode, history);
      setMessages((items) => [...items, { role: "assistant", content: payload.reply }]);
    } catch (err) { setError(err.message || "Assistant local indisponible"); }
    finally { setLoading(false); }
  }

  return <div className="pageGrid">
    <div className="fullRow"><div className="welcome"><div className="welcomeTitle">Assistant IA local</div></div></div>
    <div className="leftCol"><div className="card">
      <div className="cardHeader"><div><div className="cardTitle">Chat</div><div className="cardSub">Aucune donnée envoyée à un service externe.</div></div></div>
      <div className="toggleRow"><div className="toggle">{MODES.map(([value, label]) =>
        <button key={value} type="button" className={`toggleBtn ${mode === value ? "on" : ""}`} onClick={() => setMode(value)}>{label}</button>
      )}</div></div>
      <div className="chatBox">
        {messages.map((item, index) => <div className={`chatBubble ${item.role === "assistant" ? "ai" : "user"}`} key={`${item.role}-${index}`}>{item.content}</div>)}
        {loading && <div className="chatBubble ai">Réflexion en cours…</div>}
        {error && <div className="errorText" role="alert">{error}</div>}
        <form className="chatInputRow" onSubmit={send}>
          <input value={draft} onChange={(event) => setDraft(event.target.value)} placeholder="Posez une question…" maxLength={4000} />
          <button className="btn primary" disabled={!draft.trim() || loading}>Envoyer</button>
        </form>
      </div>
    </div><RatingStars featureName="Assistant" /></div>
    <div className="rightCol"><div className="card"><div className="cardTitle">Exemples</div><div className="muted">
      « Comment améliorer une recherche peu précise ? »<br />
      « Explique le score de pertinence. »<br />
      « Comment diagnostiquer une photo non indexée ? »
    </div></div></div>
  </div>;
}
