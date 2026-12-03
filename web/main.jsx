import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { AccountPanel, Dialog, Login, exportCsv } from "./saas.jsx";

const money = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });
const navigation = [
  { id: "opportunities", label: "Oportunidades", icon: "signal" },
  { id: "lots", label: "Todos os lotes", icon: "grid" },
  { id: "config", label: "Configurações", icon: "sliders" },
];

async function api(path, options = {}) {
  const response = await fetch(path, { credentials: "same-origin", ...options });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(body.error || body.errors?.join(", ") || `Erro ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return body;
}

const asMoney = (value) => value == null ? "Não informado" : money.format(Number(value));
const asDate = (value) => value ? new Date(value).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" }) : "Não informado";
const locationText = (item) => item.city && item.state ? `${item.city}/${item.state}` : item.city || item.state || "Local não informado";
const brandFromTitle = (title) => String(title || "").replace(/^(?:I|IMP)\//, "").trim().split(/[\s,/]/)[0].toUpperCase();
const normalizedText = (value) => String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toUpperCase();
const classificationGroup = (item) => {
  const classification = normalizedText(item.detail?.classification);
  if (classification.includes("PEQUENA MONTA")) return "small_damage";
  if (classification.includes("MEDIA MONTA")) return "medium_damage";
  if (classification.includes("FINANCEIRA")) return "financial";
  return "other";
};

function cost(item) {
  const bid = item.current_bid ?? item.initial_value;
  const detail = item.detail;
  if (bid == null) return { total: null, note: "Lance não informado" };
  if (!detail?.fees_confirmed || detail.commission_percent == null || detail.fixed_fees == null) return { total: null, note: "Taxas indisponíveis" };
  const commission = Number(bid) * Number(detail.commission_percent) / 100;
  return { total: Number(bid) + commission + Number(detail.fixed_fees), note: `Taxas conhecidas ${asMoney(commission + Number(detail.fixed_fees))}` };
}

function Icon({ name, size = 16 }) {
  const paths = {
    signal: <><path d="M3 17v-2" /><path d="M7 17v-5" /><path d="M11 17V8" /><path d="M15 17V4" /></>,
    grid: <><rect x="3" y="3" width="5" height="5" /><rect x="12" y="3" width="5" height="5" /><rect x="3" y="12" width="5" height="5" /><rect x="12" y="12" width="5" height="5" /></>,
    sliders: <><path d="M4 5h16" /><path d="M4 12h16" /><path d="M4 19h16" /><circle cx="9" cy="5" r="2" /><circle cx="15" cy="12" r="2" /><circle cx="11" cy="19" r="2" /></>,
    refresh: <><path d="M20 11a8 8 0 0 0-14.7-4L3 10" /><path d="M3 5v5h5" /><path d="M4 13a8 8 0 0 0 14.7 4L21 14" /><path d="M21 19v-5h-5" /></>,
    search: <><circle cx="11" cy="11" r="6.5" /><path d="m16 16 4 4" /></>,
  };
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name]}</svg>;
}

function StatusPill({ children, tone = "neutral" }) {
  return <span className={`status-pill status-${tone}`}><span className="status-pill-dot" />{children}</span>;
}

function VehicleIdentity({ item }) {
  const image = item.images?.[0] || item.detail?.image_urls?.[0];
  return <div className="vehicle-identity">
    {image ? <img src={image} alt="" loading="lazy" /> : <span className="vehicle-placeholder" aria-hidden="true">N/D</span>}
    <div className="vehicle-copy"><a href={item.url} target="_blank" rel="noreferrer" title={item.title}>{item.title}</a><small>{[item.year, item.mileage ? `${Number(item.mileage).toLocaleString("pt-BR")} km` : null, locationText(item)].filter(Boolean).join(" · ")}</small></div>
  </div>;
}

function CandidateRow({ item, onReport }) {
  const current = item.current_bid ?? item.initial_value;
  const maxBid = item.financial?.max_bid;
  const room = maxBid != null && current != null ? Number(maxBid) - Number(current) : null;
  return <tr>
    <td className="vehicle-cell"><VehicleIdentity item={item} /><span className="row-classification">{item.detail?.classification || "Classificação não informada"}</span></td>
    <td className="money-cell"><strong>{asMoney(current)}</strong><small>lance atual</small></td>
    <td className="money-cell"><strong>{asMoney(item.known_total)}</strong><small>{item.detail?.commission_percent != null ? `${item.detail.commission_percent}% + ${asMoney(item.detail.fixed_fees)}` : "taxas não informadas"}</small></td>
    <td className="money-cell"><strong>{asMoney(item.financial?.fipe_value || item.financial?.reference?.fipe_value)}</strong><small>teto {asMoney(maxBid)}</small></td>
    <td className="money-cell"><strong className={room != null && room >= 0 ? "positive" : "warning"}>{room == null ? "—" : asMoney(room)}</strong><small>folga até o teto</small></td>
    <td className="analysis-cell"><StatusPill tone="good">Bom negócio</StatusPill><small title={item.ai_analysis?.summary}>{item.ai_analysis?.summary || "Aprovado pela régua"}</small><button className="text-action" onClick={onReport}>Ver análise</button></td>
    <td className="date-cell">{asDate(item.closes_at)}</td>
  </tr>;
}

function LotCard({ item, admin, onAction, busy, comparable }) {
  const estimate = cost(item);
  const current = item.current_bid ?? item.initial_value;
  const reference = item.fipe_reference;
  const image = item.images?.[0] || item.detail?.image_urls?.[0];
  const meta = [item.year, item.mileage ? Number(item.mileage).toLocaleString("pt-BR") + " km" : null, locationText(item)].filter(Boolean).join(" · ");
  return <article className="lot-card">
    <div className="lot-card-image">
      {image ? <img src={image} alt="" loading="lazy" /> : <span>Imagem indisponível</span>}
      <span className={`lot-card-badge ${!item.stale && item.status === "ABERTO PARA LANCES" ? "badge-good" : "badge-neutral"}`}>
        {item.no_longer_listed ? "Fora da listagem atual" : item.stale ? "Dados desatualizados" : item.status || "Status não informado"}
      </span>
    </div>
    <div className="lot-card-body">
      <div className="lot-card-topline"><span>{item.source_site}</span><span>{item.detail?.classification || "Sem classificação"}</span></div>
      <div className="lot-card-title"><a href={item.url} target="_blank" rel="noreferrer">{item.title}</a><small>{meta}</small></div>
      <div className="lot-card-finance">
        <div className="lot-value"><span>{item.current_bid == null ? "Lance inicial" : "Lance atual"}</span><strong>{current == null ? "—" : asMoney(current)}</strong></div>
        <div className="lot-value lot-value-emphasis"><span>Custo conhecido</span><strong>{estimate.total == null ? "—" : asMoney(estimate.total)}</strong><small>{item.fees_stale ? "Taxas desatualizadas" : estimate.note}</small></div>
        <div className="lot-value"><span>FIPE</span><strong>{reference ? asMoney(reference.fipe_value) : "—"}</strong><small>{reference ? (reference.match_exact ? reference.reference_month : "Versão a confirmar") : "Sem referência"}</small></div>
      </div>
      <div className="lot-card-footer">
        <div className="lot-card-status"><span className="analysis-pending">{item.analysis_status === "bom_negocio" ? "Bom negócio" : item.analysis_outdated ? "Análise desatualizada" : item.ai_analysis ? "Análise disponível" : "Análise pendente"}</span><small>Encerra {asDate(item.closes_at)}</small></div>
        {item.analysis_supported && <button className="analyze-button" disabled={busy} onClick={() => onAction(item.ai_analysis ? "report" : "analyze", item)}>
          {busy ? "Em análise…" : item.ai_analysis ? "Ver análise" : "Analisar com IA"}
        </button>}
      </div>
      <div className="lot-actions">
        {!admin && <button type="button" className="text-action" aria-pressed={item.favorite} onClick={() => onAction("favorite", item)}>{item.favorite ? "Remover favorito" : "Favoritar"}</button>}
        <button type="button" className="text-action" aria-pressed={comparable} onClick={() => onAction("compare", item)}>{comparable ? "Remover da comparação" : "Comparar"}</button>
        <button type="button" className="text-action" onClick={() => onAction("history", item)}>Histórico</button>
      </div>
    </div>
  </article>;
}

function Report({ item, onClose }) {
  const report = item.ai_analysis;
  const groups = [
    ["Critérios aplicados", report.criteria_applied],
    ["Pontos positivos", report.strengths],
    ["Riscos", report.risks],
    ["Informações pendentes", report.missing_information],
  ];
  const decision = ({ potencial: "Potencial de revenda", investigar: "Investigar", descartar: "Descartar" })[report.decision] || report.decision;
  const finance = [
    ["Lance", asMoney(item.current_bid ?? item.initial_value)],
    ["Custo conhecido", asMoney(cost(item).total)],
    ["FIPE", asMoney(item.fipe_reference?.fipe_value)],
    ["Lance máximo", asMoney(item.financial?.max_bid)],
    ["Mediana de mercado", asMoney(item.market?.median)],
  ];
  return <Dialog title={item.title} onClose={onClose} print>
    <p>{decision} · Confiança {report.confidence || "não informada"}</p>
    <p>{report.summary}</p>
    <dl className="report-finance">{finance.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    {item.market?.sample_count != null && <p>{item.market.sample_count} anúncios de {item.market.trim}. Consulta em {asDate(item.market.collected_at)}. Os valores são preços anunciados.</p>}
    {item.fipe_reference && !item.fipe_reference.match_exact && <p>Confirme a versão antes de usar esta referência da FIPE.</p>}
    <div className="analysis-dialog-grid">{groups.map(([label, values]) => <section key={label}><h3>{label}</h3>{values?.length ? <ul>{values.map((value, index) => <li key={index}>{value}</li>)}</ul> : <p>Sem informações registradas.</p>}</section>)}</div>
    <div className="inline-actions no-print">
      <button className="button-secondary" onClick={() => window.print()}>Imprimir / salvar PDF</button>
      <button className="button-secondary" onClick={() => exportCsv("analise-lote-" + item.id, [["Campo", "Valor"], ["Lote", item.title], ["Avaliação", decision], ["Resumo", report.summary], ...finance, ...groups.map(([label, values]) => [label, (values || []).join(" | ")])])}>Exportar CSV para Excel</button>
    </div>
  </Dialog>;
}

const cleanFilter = { query: "", brand: "", result: "all", classification: "all", alerts: false };
const pageSize = 36;
const post = (path, payload = {}) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
const storedDate = (value) => value ? asDate(value.replace(" ", "T") + "Z") : "Ainda não concluída";
const wait = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

function App() {
  const [tab, setTab] = useState("opportunities");
  const [auth, setAuth] = useState(null);
  const [data, setData] = useState({ lots: [], candidates: [], sources: [], ai: null, collection: {} });
  const [selectedSource, setSelectedSource] = useState("");
  const [filters, setFilters] = useState(cleanFilter);
  const [count, setCount] = useState(pageSize);
  const [busyId, setBusyId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  const [criteria, setCriteria] = useState("");
  const [comparison, setComparison] = useState([]);
  const [modal, setModal] = useState(null);
  const sessionVersion = useRef(0);

  const admin = auth?.role === "admin";
  const logout = () => {
    sessionVersion.current += 1;
    setModal(null);
    setData({ lots: [], candidates: [], sources: [], ai: null, collection: {} });
    setComparison([]);
    setFilters(cleanFilter);
    setBusyId(null);
    setTab("opportunities");
    setAuth((current) => ({ ...current, role: null, authenticated: false }));
  };
  const handleError = (error) => {
    if (error.status === 401) logout();
    setMessage(error.message);
  };
  const load = async (initialize = false) => {
    const version = sessionVersion.current;
    const [lots, candidates, sources, ai] = await Promise.all([api("/api/lots"), api("/api/candidates"), api("/api/sources"), api("/api/ai/status")]);
    if (version !== sessionVersion.current) return null;
    const next = { lots: lots.items, candidates: candidates.items, sources: sources.items, ai, collection: lots.collection || {} };
    setData(next);
    if (initialize) {
      setSelectedSource(sources.selected);
      setCriteria(ai.criteria || "");
      if (!admin) {
        const account = await api("/api/account");
        if (version !== sessionVersion.current) return null;
        if (account.saved_filter) setFilters({ ...cleanFilter, ...account.saved_filter });
      }
      if (new URLSearchParams(window.location.search).has("billing")) {
        setTab("account");
        window.history.replaceState(null, "", window.location.pathname);
      }
    }
    return next;
  };
  useEffect(() => {
    api("/api/auth/status").then(setAuth).catch((error) => setAuth({ authenticated: false, error: error.message }));
  }, []);
  useEffect(() => {
    if (!auth?.authenticated) return;
    setLoading(true);
    load(true).catch(handleError).finally(() => setLoading(false));
  }, [auth?.authenticated]);
  useEffect(() => {
    if (!auth?.authenticated || !["lots", "opportunities"].includes(tab)) return undefined;
    const timer = window.setInterval(async () => {
      if (document.hidden || loading) return;
      try {
        const collection = await api("/api/collection");
        if (collection.running || collection.finished_at !== data.collection.finished_at || collection.started_at !== data.collection.started_at) await load();
      } catch (error) { handleError(error); }
    }, 15000);
    return () => window.clearInterval(timer);
  }, [auth?.authenticated, tab, data.collection, loading]);

  const brands = useMemo(() => [...new Set(data.lots.map((item) => brandFromTitle(item.title)).filter(Boolean))].sort((a, b) => a.localeCompare(b, "pt-BR")), [data.lots]);
  const visible = useMemo(() => data.lots.filter((item) => {
    if (item.no_longer_listed && !["favorites", "archived"].includes(filters.result)) return false;
    const titleAndPlace = normalizedText(item.title + " " + locationText(item));
    if (!titleAndPlace.includes(normalizedText(filters.query).trim())) return false;
    if (filters.brand && brandFromTitle(item.title) !== filters.brand) return false;
    if (filters.classification !== "all" && classificationGroup(item) !== filters.classification) return false;
    return { pending: !item.ai_analysis, analyzed: !!item.ai_analysis, cost: cost(item).total != null, favorites: item.favorite, archived: item.no_longer_listed, all: true }[filters.result] ?? true;
  }), [data.lots, filters]);
  const compared = data.lots.filter((item) => comparison.includes(item.id));

  const updateFilter = (field, value) => {
    setFilters((previous) => ({ ...previous, [field]: value }));
    setCount(pageSize);
  };

  const finishJob = async (id, original) => {
    const version = sessionVersion.current;
    for (let tries = 0; tries < 150; tries += 1) {
      if (version !== sessionVersion.current) return;
      const job = await api("/api/analysis-jobs/" + id);
      if (version !== sessionVersion.current) return;
      if (job.status === "failed") throw new Error(job.error);
      if (job.status === "done") {
        const next = await load();
        if (!next || version !== sessionVersion.current) return;
        const item = next.lots.find((lot) => lot.id === job.lot_id) || original;
        setModal({ kind: "report", item: { ...item, ...job.result.snapshot, ai_analysis: job.result.analysis } });
        setMessage(job.result.cached ? "Análise reaproveitada sem gastar crédito." : "Análise concluída.");
        return;
      }
      await wait(2000);
    }
    throw new Error("A análise continua na fila. Você pode acompanhar a solicitação em Conta e consumo.");
  };

  const action = async (kind, item) => {
    try {
      if (kind === "report") setModal({ kind, item });
      if (kind === "compare") {
        if (!comparison.includes(item.id) && comparison.length >= 4) {
          setMessage("Compare até quatro lotes por vez.");
          return;
        }
        setComparison((ids) => ids.includes(item.id) ? ids.filter((id) => id !== item.id) : [...ids, item.id]);
      }
      if (kind === "favorite") {
        await post("/api/lots/" + item.id + "/favorite", { favorite: !item.favorite });
        setData((previous) => ({ ...previous, lots: previous.lots.map((lot) => lot.id === item.id ? { ...lot, favorite: !item.favorite } : lot) }));
      }
      if (kind === "history") setModal({ kind, item, history: await api("/api/lots/" + item.id + "/history") });
      if (kind === "analyze" && busyId === null) {
        setBusyId(item.id);
        setMessage("Consultando anúncio, FIPE e IA…");
        try {
          const { job_id: id } = await post("/api/lots/" + item.id + "/analyze");
          await finishJob(id, item);
        } finally {
          setBusyId(null);
        }
      }
    } catch (error) { handleError(error); }
  };

  if (!auth) return <main className="auth-screen"><p role="status">Verificando acesso…</p></main>;
  if (!auth.authenticated) return <Login api={post} options={auth} initialMessage={auth.error || message} onLogin={(role) => {
    setMessage("");
    setAuth((previous) => ({ ...previous, authenticated: true, role }));
  }} />;

  const changeSource = async (source) => {
    try {
      await post("/api/source", { source });
      setSelectedSource(source);
      setComparison([]);
      setCount(pageSize);
      await load();
    } catch (error) { handleError(error); }
  };
  const refresh = async () => {
    setLoading(true);
    try {
      if (admin) await post("/api/run");
      await load();
      setMessage(admin ? "Coleta solicitada. O catálogo será atualizado conforme os dados chegarem." : "Catálogo atualizado.");
    } catch (error) { handleError(error); }
    finally { setLoading(false); }
  };
  const close = () => setModal(null);
  const currentPage = navigation.find((page) => page.id === tab)?.label || (admin ? "Administração" : "Conta e consumo");
  const classifications = [["all", "Todas"], ["financial", "Financeira"], ["small_damage", "Pequena monta"], ["medium_damage", "Média monta"]];
  const comparisonFields = [
    ["Ano e local", (item) => [item.year, locationText(item)].filter(Boolean).join(" · ")],
    ["Classificação", (item) => item.detail?.classification || "Não informada"],
    ["Lance", (item) => asMoney(item.current_bid ?? item.initial_value)],
    ["Custo conhecido", (item) => asMoney(cost(item).total)],
    ["FIPE", (item) => asMoney(item.fipe_reference?.fipe_value)],
    ["Teto de lance", (item) => asMoney(item.financial?.max_bid)],
    ["Encerra", (item) => asDate(item.closes_at)],
  ];
  return <div className="app-frame">
    <aside className="sidebar">
      <div className="sidebar-brand"><span className="brand-mark" /><div><strong>LEILÃO</strong><small>INTELLIGENCE DESK</small></div></div>
      <nav className="side-nav" aria-label="Navegação principal">
        {[...navigation, { id: "account", label: admin ? "Administração" : "Conta e consumo", icon: "sliders" }].map((page) => <button key={page.id} className={tab === page.id ? "is-active" : ""} aria-current={tab === page.id ? "page" : undefined} onClick={() => { setMessage(""); setTab(page.id); }}><Icon name={page.icon} /><strong>{page.label}</strong></button>)}
      </nav>
      <div className="sidebar-footer"><button className="button-secondary" onClick={() => post("/api/auth/logout").then(logout).catch(handleError)}>Sair</button></div>
    </aside>
    <div className="workspace">
      <header className="workspace-header"><div className="header-title"><h1>{currentPage}</h1></div>
        <div className="header-actions">
          <label className="source-control">Fonte<select aria-label="Fonte do leilão" value={selectedSource} onChange={(event) => changeSource(event.target.value)}>{data.sources.map((source) => <option key={source.key} value={source.key}>{source.name}</option>)}</select></label>
          <button className="refresh-button" onClick={refresh} disabled={loading}><Icon name="refresh" size={15} />{admin ? "Solicitar coleta" : "Atualizar catálogo"}</button>
        </div>
      </header>
      <div className="workspace-status" role="status">{loading ? "Carregando dados…" : message || (data.collection.running ? "Coleta em andamento" : data.collection.errors ? "Última coleta com falha · " + storedDate(data.collection.last_success_at) : "Última coleta concluída: " + storedDate(data.collection.last_success_at))}</div>
      <main className="main">
        {tab === "opportunities" && <section className="view">
          <div className="page-head"><div><h2>Bons negócios</h2><p className="lead">Lotes aprovados pela IA dentro do teto de revenda.</p></div><div className="count-block"><strong>{data.candidates.length}</strong><span>aprovados</span></div></div>
          {data.candidates.length ? <div className="table-scroll"><table className="market-table opportunities-table"><thead><tr><th>Veículo e condição</th><th>Lance atual</th><th>Custo conhecido</th><th>Referência FIPE</th><th>Folga até o teto</th><th>Análise</th><th>Encerra</th></tr></thead><tbody>{data.candidates.map((item) => <CandidateRow key={item.id} item={item} onReport={() => action("report", item)} />)}</tbody></table></div> :
            <div className="empty-state"><strong>Nenhuma oportunidade aprovada</strong><small>Solicite uma análise no catálogo para verificar se um lote cabe na sua régua de revenda.</small><button className="text-action" onClick={() => setTab("lots")}>Consultar catálogo</button></div>}
        </section>}
        {tab === "lots" && <section className="view">
          <div className="page-head"><div><h2>Catálogo de veículos</h2><p className="lead">O custo conhecido inclui o lance, a comissão e as despesas publicadas.</p></div><div className="count-block"><strong>{visible.length}</strong><span>resultados</span></div></div>
          <div className="catalog-summary"><span><strong>{data.lots.filter((lot) => !lot.no_longer_listed).length}</strong> na listagem atual</span><span><strong>{data.lots.filter((lot) => !lot.no_longer_listed && cost(lot).total != null).length}</strong> com custo conhecido</span>{data.collection.detail_errors > 0 && <span>{data.collection.detail_errors} lotes sem atualização de detalhes</span>}</div>
          <div className="search-panel">
            <div className="search-main"><label htmlFor="lotSearch"><Icon name="search" size={14} /> Buscar veículo ou local</label><input id="lotSearch" type="search" value={filters.query} onChange={(event) => updateFilter("query", event.target.value)} placeholder="Marca, modelo ou cidade" /></div>
            <label>Marca<select value={filters.brand} onChange={(event) => updateFilter("brand", event.target.value)}><option value="">Todas as marcas</option>{brands.map((brand) => <option key={brand}>{brand}</option>)}</select></label>
            <label>Mostrar<select value={filters.result} onChange={(event) => updateFilter("result", event.target.value)}><option value="all">Todos da listagem atual</option><option value="pending">Análise pendente</option><option value="analyzed">Já analisados</option><option value="cost">Com custo conhecido</option><option value="archived">Fora da listagem atual</option>{!admin && <option value="favorites">Favoritos</option>}</select></label>
            <div className="classification-filter"><span>Classificação</span><div className="choice-buttons" role="group" aria-label="Filtrar por classificação">
              {classifications.map(([key, label]) => <button key={key} type="button" className={filters.classification === key ? "is-selected" : ""} aria-pressed={filters.classification === key} onClick={() => updateFilter("classification", key)}>{label}</button>)}
            </div></div>
          </div>
          <div className="inline-actions catalog-actions">
            <button className="button-secondary" onClick={() => { setFilters(cleanFilter); setCount(pageSize); }}>Limpar filtros</button>
            {!admin && <><label><input type="checkbox" checked={filters.alerts} onChange={(event) => updateFilter("alerts", event.target.checked)} /> Alertas de novos lotes</label>
              <button className="button-secondary" onClick={() => post("/api/account/filter", filters).then(() => setMessage("Filtro salvo na conta.")).catch(handleError)}>Salvar filtro</button></>}
            {compared.length > 0 && <button className="button-secondary" disabled={compared.length < 2} onClick={() => setModal({ kind: "comparison" })}>Comparar selecionados ({compared.length})</button>}
          </div>
          <div className="lot-card-grid">{visible.slice(0, count).map((item) => <LotCard key={item.id} item={item} admin={admin} onAction={action} busy={busyId === item.id} comparable={comparison.includes(item.id)} />)}</div>
          {!visible.length && <div className="empty-state">Nenhum lote encontrado.</div>}
          {count < visible.length && <button className="button-secondary show-more" onClick={() => setCount((value) => value + pageSize)}>Mostrar mais lotes ({Math.min(count, visible.length)} de {visible.length})</button>}
        </section>}
        {tab === "config" && <section className="account-console"><section><h2>Régua de revenda</h2><form onSubmit={(event) => {
          event.preventDefault();
          post("/api/review-criteria", { criteria }).then(() => { setMessage("Critérios salvos."); return load(); }).catch(handleError);
        }}><label htmlFor="criteria">Critérios enviados com os dados do anúncio</label><textarea id="criteria" value={criteria} minLength={20} maxLength={4000} onChange={(event) => setCriteria(event.target.value)} rows="7" required />
          <button className="button-secondary" type="submit">Salvar critérios</button>
        </form></section><section><h2>Análise sob demanda</h2><p>Gemini {data.ai?.configured ? "configurado" : "pendente de configuração"} · {data.ai?.remaining_today ?? "—"} análises disponíveis hoje</p></section></section>}
        {tab === "account" && <AccountPanel api={api} post={post} role={auth.role} formatDate={storedDate} reportError={setMessage} onLogout={logout} onJob={async (job) => {
          try {
            const result = await api("/api/analysis-jobs/" + job.id);
            const lot = data.lots.find((item) => item.id === result.lot_id);
            if (result.status === "done") setModal({ kind: "report", item: { ...(lot || { id: result.lot_id, title: job.title }), ...result.result.snapshot, ai_analysis: result.result.analysis } });
            else setMessage(result.error || "A análise está na fila. Atualize o histórico para acompanhar.");
          } catch (error) { handleError(error); }
        }} />}
      </main>
    </div>
    {modal?.kind === "report" && <Report item={modal.item} onClose={close} />}
    {modal?.kind === "comparison" && <Dialog title="Comparar veículos" onClose={close}><div className="table-scroll"><table className="market-table comparison-table">
      <thead><tr><th>Dados do lote</th>{compared.map((lot) => <th key={lot.id}><a href={lot.url} target="_blank" rel="noreferrer">{lot.title}</a></th>)}</tr></thead>
      <tbody>{comparisonFields.map(([label, value]) => <tr key={label}><th scope="row">{label}</th>{compared.map((lot) => <td key={lot.id}>{value(lot)}</td>)}</tr>)}</tbody></table></div></Dialog>}
    {modal?.kind === "history" && <Dialog title={modal.item.title} onClose={close}><h3>Histórico de lances</h3><div className="table-scroll"><table className="market-table"><thead><tr><th>Data</th><th>Lance</th><th>Quantidade</th></tr></thead><tbody>
      {modal.history.bids.map((bid, index) => <tr key={index}><td>{storedDate(bid.captured_at)}</td><td>{asMoney(bid.current_bid)}</td><td>{bid.bid_count ?? "—"}</td></tr>)}
    </tbody></table></div><h3>Mudanças no anúncio</h3>
      {modal.history.changes.length ? <ul className="alert-list">{modal.history.changes.map((change, index) => <li key={index}><strong>{({ current_bid: "Lance atual", initial_value: "Lance inicial", status: "Status", closes_at: "Encerramento", bid_count: "Quantidade de lances", title: "Título", images: "Imagens" })[change.field_name] || change.field_name}</strong><span>{storedDate(change.changed_at)}</span></li>)}</ul> : <p>Nenhuma mudança registrada.</p>}
    </Dialog>}
  </div>;
}

createRoot(document.getElementById("root")).render(<App />);
