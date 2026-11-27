import { useState } from "react";
import type { Overview } from "./api";
import { AgentDock } from "./AgentDock";
import { Failure } from "./components";
import { useLoad, useRoute } from "./hooks";
import { AgentPage } from "./pages/AgentPage";
import { Book, SymbolPage } from "./pages/Book";
import { Desk } from "./pages/Desk";
import { Hypotheses, HypothesisPage } from "./pages/Hypotheses";
import { Signals } from "./pages/Signals";

const PLACES = [
  { path: "", label: "Desk" },
  { path: "hypotheses", label: "Hypotheses" },
  { path: "signals", label: "Signals" },
  { path: "book", label: "The book" },
  { path: "agent", label: "Agent" },
];

export function App() {
  const route = useRoute();
  const overview = useLoad<Overview>("/api/overview", 20);
  const [dockOpen, setDockOpen] = useState(false);
  const [section = "", id, extra] = route;
  const needs = overview.data?.requests.length ?? 0;

  let page;
  if (section === "hypotheses" && id) page = <HypothesisPage id={id} onChange={overview.refresh} />;
  else if (section === "hypotheses") page = <Hypotheses overview={overview} />;
  else if (section === "signals") page = <Signals />;
  else if (section === "book") page = <Book overview={overview} />;
  else if (section === "symbol" && id) page = <SymbolPage symbol={id} betId={extra} />;
  else if (section === "agent") page = <AgentPage />;
  else if (section === "") page = <Desk overview={overview} />;
  else page = <Failure message="There is no page at this address." />;

  return (
    <div className={dockOpen ? "shell dock-open" : "shell"}>
      <nav className="rail" aria-label="Sections">
        <a className="mark" href="#/">
          gobrrr
        </a>
        <ul>
          {PLACES.map((place) => {
            const here = place.path === section || (place.path === "book" && section === "symbol");
            return (
              <li key={place.path}>
                <a href={`#/${place.path}`} aria-current={here ? "page" : undefined}>
                  {place.label}
                  {place.path === "" && needs > 0 && (
                    <span className="badge" aria-label={`${needs} waiting for you`}>
                      {needs}
                    </span>
                  )}
                </a>
              </li>
            );
          })}
        </ul>
        <p className="rail-note">Simulated bets only. Research, not advice.</p>
        <button type="button" className="dock-toggle" onClick={() => setDockOpen(!dockOpen)}>
          {dockOpen ? "Back to the page" : "Talk to the agent"}
        </button>
      </nav>
      <main className="page" id="main">
        {page}
      </main>
      <AgentDock />
    </div>
  );
}
