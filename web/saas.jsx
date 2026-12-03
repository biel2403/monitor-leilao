import React, { useEffect, useRef, useState } from "react";

export function Login({ api, options, initialMessage, onLogin }) {
  const code = new URLSearchParams(window.location.hash.slice(1));
  const [mode, setMode] = useState(code.has("verify") ? "verify" : code.has("reset") ? "reset" : "login");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(initialMessage);
  const switchMode = (next) => { setMode(next); setMessage(""); };
  const titles = {
    login: "Entrar no monitor", admin: "Acesso administrativo", register: "Criar conta",
    recover: "Recuperar senha", verify: "Confirmar e-mail", reset: "Criar nova senha",
  };
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setMessage("");
    const data = Object.fromEntries(new FormData(event.currentTarget));
    if (mode === "verify" || mode === "reset") data.code = code.get(mode);
    try {
      const result = await api(`/api/auth/${mode === "admin" ? "login" : mode}`, data);
      if (mode === "login" || mode === "admin") return onLogin(result.role);
      if (mode === "verify" || mode === "reset") window.history.replaceState(null, "", window.location.pathname);
      setMode("login");
      setMessage({
        register: "Se o cadastro estiver pendente, você receberá um link de confirmação por e-mail.",
        recover: "Se o e-mail estiver cadastrado, você receberá um link por e-mail.",
        verify: "E-mail confirmado. Entre com sua senha.",
        reset: "Senha atualizada. Entre com a nova senha.",
      }[mode]);
    } catch (error) {
      setMessage(error.message);
    } finally {
      setBusy(false);
    }
  };
  return <main className="auth-screen"><form className="auth-panel" onSubmit={submit} key={mode}>
    <h1>{titles[mode]}</h1>
    {["login", "register", "recover"].includes(mode) && <>
      <label htmlFor="email">E-mail</label><input id="email" name="email" type="email" autoComplete="email" required />
    </>}
    {["login", "register", "reset"].includes(mode) && <>
      <label htmlFor="password">Senha</label>
      <input id="password" name="password" type="password" minLength={mode === "login" ? 1 : 12} maxLength={128} autoComplete={mode === "login" ? "current-password" : "new-password"} required />
      {mode !== "login" && <small>Use pelo menos 12 caracteres.</small>}
    </>}
    {mode === "admin" && <><label htmlFor="token">Token de acesso</label><input id="token" name="token" type="password" autoComplete="current-password" required /></>}
    <button className="refresh-button" disabled={busy}>{busy ? "Aguarde…" : mode === "recover" ? "Enviar link" : mode === "admin" ? "Entrar" : titles[mode]}</button>
    {message && <p role="status">{message}</p>}
    <div className="inline-actions">
      {mode !== "login" && <button type="button" className="text-action" onClick={() => switchMode("login")}>Voltar ao login</button>}
      {mode === "login" && options.registration && <button type="button" className="text-action" onClick={() => switchMode("register")}>Criar conta</button>}
      {mode === "login" && options.recovery && <button type="button" className="text-action" onClick={() => switchMode("recover")}>Recuperar senha</button>}
      {mode === "login" && options.configured && <button type="button" className="text-action" onClick={() => switchMode("admin")}>Administração</button>}
    </div>
  </form></main>;
}

export function Dialog({ title, children, onClose, print = false }) {
  const ref = useRef(null);
  useEffect(() => {
    const dialog = ref.current;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return <dialog ref={ref} className={`product-dialog ${print ? "printable-dialog" : ""}`} aria-labelledby="product-dialog-title" onCancel={(event) => { event.preventDefault(); onClose(); }}>
    <div className="product-dialog-title"><h2 id="product-dialog-title">{title}</h2><button className="button-secondary" onClick={onClose}>Fechar</button></div>
    {children}
  </dialog>;
}

const statusLabel = { queued: "Na fila", running: "Em análise", done: "Concluída", failed: "Falhou" };

export function AccountPanel({ api, post, role, reportError, onLogout, formatDate, onJob }) {
  const [data, setData] = useState(null);
  const [alerts, setAlerts] = useState([]);
  const [operations, setOperations] = useState(null);
  const [busy, setBusy] = useState(false);
  const load = async () => {
    const result = await api(role === "admin" ? "/api/admin/customers" : "/api/account");
    setData(result);
    if (role === "admin") setOperations(await api("/api/admin/operations"));
    else setAlerts((await api("/api/account/alerts")).items);
  };
  useEffect(() => { load().catch((error) => reportError(error.message)); }, [role]);
  const action = async (work) => {
    setBusy(true);
    try { await work(); }
    catch (error) { reportError(error.message); }
    finally { setBusy(false); }
  };
  if (!data) return <p role="status">Carregando conta…</p>;
  if (role === "admin") return <div className="account-console"><section>
    <div className="inline-actions"><h2>Operação</h2><button className="button-secondary" disabled={busy} onClick={() => action(load)}>Atualizar</button></div>
    <div className="account-numbers">
      <div><small>Última coleta Freitas</small><strong>{formatDate(operations?.collection?.last_success_at)}</strong></div>
      <div><small>Último sinal do worker</small><strong>{formatDate(operations?.worker?.last_seen_at)}</strong></div>
      <div><small>Análises na fila</small><strong>{operations ? (operations.queue?.queued ?? 0) : "—"}</strong></div>
    </div>
  </section><section>
    <h2>Clientes</h2>
    <div className="table-scroll"><table className="market-table"><thead><tr><th>E-mail</th><th>Plano</th><th>Assinatura</th><th>Cadastro</th><th>Piloto</th></tr></thead><tbody>
      {data.items.map((item) => <tr key={item.id}><td>{item.email}</td><td>{item.plan}</td><td>{item.subscription_status}</td><td>{item.verified ? "Confirmado" : "Pendente"}</td>
        <td>{["free", "pilot"].includes(item.plan) && item.verified === 1 && <button className="button-secondary" disabled={busy} onClick={() => action(async () => {
          await post(`/api/admin/customers/${item.id}/pilot`, { enabled: item.plan !== "pilot" });
          await load();
        })}>{item.plan === "pilot" ? "Encerrar piloto" : "Liberar piloto"}</button>}</td></tr>)}
    </tbody></table></div>
    {!data.items.length && <p>Nenhum cliente cadastrado.</p>}
  </section></div>;
  return <div className="account-console">
    <section><h2>Plano e consumo</h2><p>{data.email}</p><div className="account-numbers">
      <div><small>Plano atual</small><strong>{data.plan_label}</strong></div>
      <div><small>Análises disponíveis hoje</small><strong>{data.remaining_today}</strong></div>
      <div><small>Análises neste mês</small><strong>{data.usage.month} / {data.monthly_limit}</strong></div>
    </div>
    <p>Limite de até {data.daily_limit} análises por dia. O saldo mensal reinicia no primeiro dia do mês.</p>
    <div className="inline-actions">
      {data.portal_available && <button className="button-secondary" disabled={busy} onClick={() => action(async () => { const { url } = await post("/api/billing/portal"); window.location.assign(url); })}>Gerenciar assinatura</button>}
      {!data.has_subscription && data.plans.map((plan) => <button key={plan.key} className="button-secondary" disabled={busy} onClick={() => action(async () => {
        const { url } = await post("/api/billing/checkout", { plan: plan.key });
        window.location.assign(url);
      })}>{plan.name} · {plan.monthly_limit} análises/mês</button>)}
    </div></section>
    <section><div className="inline-actions"><h2>Histórico de consumo</h2><button className="button-secondary" disabled={busy} onClick={() => action(load)}>Atualizar</button></div>
      <div className="table-scroll"><table className="market-table"><thead><tr><th>Lote</th><th>Solicitada em</th><th>Estado</th><th>Crédito</th><th>Resultado</th></tr></thead><tbody>
        {data.jobs.map((job) => <tr key={job.id}><td>{job.title}</td><td>{formatDate(job.created_at)}</td><td>{statusLabel[job.status] || job.status}</td><td>{job.charged ? "1" : "—"}</td><td><button className="text-action" onClick={() => onJob(job)}>Ver solicitação</button></td></tr>)}
      </tbody></table></div>
      {!data.jobs.length && <p>Nenhuma análise solicitada.</p>}
    </section>
    <section><h2>Alertas de lotes</h2>
      {alerts.length ? <ul className="alert-list">{alerts.map((item) => <li key={item.lot_id}><a href={item.url} target="_blank" rel="noreferrer">{item.title}</a><span>{formatDate(item.created_at)}</span></li>)}</ul> : <p>Nenhum alerta registrado. Ative os alertas ao salvar um filtro do catálogo.</p>}
    </section>
    <section><h2>Privacidade da conta</h2><p>Usamos seu e-mail, preferências e histórico para operar a conta. Os critérios e os dados públicos do lote são enviados ao Gemini quando você solicita uma análise. A cobrança é processada pelo Stripe.</p>
      <div className="inline-actions"><a className="button-secondary" href="/api/account/export" download>Exportar meus dados</a>
        <details><summary>Excluir minha conta</summary><form className="inline-actions" onSubmit={(event) => {
          event.preventDefault();
          const { password } = Object.fromEntries(new FormData(event.currentTarget));
          action(async () => { await post("/api/account/delete", { password }); onLogout(); });
        }}><label htmlFor="delete-password">Confirme com sua senha</label><input id="delete-password" name="password" required type="password" autoComplete="current-password" /><button className="button-secondary" disabled={busy}>Excluir permanentemente</button></form></details>
      </div>
    </section>
  </div>;
}

export function exportCsv(title, rows) {
  const encode = (value) => {
    const text = String(value ?? "");
    return `"${(/^[\s]*[=+@-]|^[\x00-\x1f]/.test(text) ? "'" + text : text).replaceAll('"', '""')}"`;
  };
  const blob = new Blob(["\ufeff", rows.map((row) => row.map(encode).join(";")).join("\r\n")], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${title}.csv`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
