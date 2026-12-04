import { useState } from "react";
import RatingStars from "../ui/RatingStars";
import { askAssistant, askPhotosStream } from "../api/client";

const MODES = [
  ["photos", "Mes photos"],
  ["techniques", "Techniques"], ["usages", "Usages"],
  ["resultats", "Résultats"], ["problemes", "Problèmes"],
];

export default function AssistantPage() {
  const [mode, setMode] = useState("photos");
  const [draft, setDraft] = useState("");
  const [messages, setMessages] = useState([
    { role: "assistant", content: "Bonjour ! Posez une question sur vos photos (« As-tu une photo de girafes ? ») ou choisissez un autre mode." },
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
      if (mode === "photos") {
        // Photos first (~1 s), written answer when the local model is done.
        const pendingIndex = { value: null };
        const payload = await askPhotosStream(message, {
          onRetrieval: (retrieval) => setMessages((items) => {
            pendingIndex.value = items.length;
            return [...items, {
              role: "assistant",
              pending: true,
              content: retrieval.photos.length
                ? `${retrieval.photos.length} photo(s) retrouvée(s), rédaction de la réponse…`
                : "Aucune photo retrouvée, vérification…",
              citations: retrieval.photos,
            }];
          }),
        });
        setMessages((items) => [...items.filter((_, i) => i !== pendingIndex.value), {
          role: "assistant",
          content: payload.answer,
          citations: payload.found ? payload.citations : [],
          meta: payload.aggregation
            ? `calculé sur ${payload.aggregation.photos_counted} photo(s), sans LLM · ${Math.round(payload.latency_ms)} ms`
            : `${payload.model} · ${Math.round((payload.latency_ms + (payload.retrieval?.latency_ms || 0)) / 100) / 10} s`,
        }]);
      } else {
        const payload = await askAssistant(message, mode, history);
        setMessages((items) => [...items, { role: "assistant", content: payload.reply }]);
      }
    } catch (err) { setError(err.message || "Assistant local indisponible"); }
    finally { setLoading(false); }
  }

  return <div className="pageGrid">
    <div className="fullRow"><div className="welcome"><div className="welcomeTitle">Assistant IA local</div></div></div>
    <div className="leftCol"><div className="card">
      <div className="cardHeader"><div><div className="cardTitle">Chat</div><div className="cardSub">{mode === "photos" ? "Réponses fondées sur vos photos, avec citations vérifiées." : "Aucune donnée envoyée à un service externe."}</div></div></div>
      <div className="toggleRow"><div className="toggle">{MODES.map(([value, label]) =>
        <button key={value} type="button" className={`toggleBtn ${mode === value ? "on" : ""}`} onClick={() => setMode(value)}>{label}</button>
      )}</div></div>
      <div className="chatBox">
        {messages.map((item, index) => <div className={`chatBubble ${item.role === "assistant" ? "ai" : "user"}`} key={`${item.role}-${index}`}>
          {item.content}
          {item.citations?.length > 0 && <div className="citationRow">
            {item.citations.map((citation) => <a key={citation.photo_id} href={citation.url} target="_blank" rel="noreferrer" className="citationThumb" title={citation.original_filename || citation.label}>
              <img src={citation.url} alt={citation.original_filename || citation.label} loading="lazy" />
              <span>{citation.label}</span>
            </a>)}
          </div>}
          {item.meta && <div className="muted citationMeta">{item.meta}</div>}
        </div>)}
        {loading && !messages.at(-1)?.pending && <div className="chatBubble ai">Recherche en cours…</div>}
        {error && <div className="errorText" role="alert">{error}</div>}
        <form className="chatInputRow" onSubmit={send}>
          <input value={draft} onChange={(event) => setDraft(event.target.value)} placeholder="Posez une question…" maxLength={4000} />
          <button className="btn primary" disabled={!draft.trim() || loading}>Envoyer</button>
        </form>
      </div>
    </div><RatingStars featureName="Assistant" /></div>
    <div className="rightCol"><div className="card"><div className="cardTitle">Exemples</div><div className="muted">
      « As-tu une photo de girafes sous un arbre ? »<br />
      « Montre-moi la photo d'un chat sur un ordinateur. »<br />
      « Comment améliorer une recherche peu précise ? »<br />
      « Explique le score de pertinence. »<br />
      « Comment diagnostiquer une photo non indexée ? »
    </div></div></div>
  </div>;
}
