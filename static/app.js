// Catálogo e carrinho do app dos barbeiros
const brl = v => v.toLocaleString("pt-BR", {style: "currency", currency: "BRL"});
const $ = id => document.getElementById(id);
let cart = {};
try {
  const c = JSON.parse(localStorage.getItem("app_cart") || "{}");
  for (const k in c) if (DISP[k] && c[k] > 0) cart[k] = Math.min(c[k], DISP[k].max);
} catch (e) { cart = {}; }
(REPETIR || []).forEach(r => { if (DISP[r.id]) cart[r.id] = Math.min((cart[r.id] || 0) + r.qtd, DISP[r.id].max); });
const salvar = () => { try { localStorage.setItem("app_cart", JSON.stringify(cart)); } catch (e) {} };
function totais() { let q = 0, t = 0; for (const k in cart) { q += cart[k]; t += cart[k] * DISP[k].preco; } return {q, t}; }
function mudar(id, d) {
  const n = Math.min(Math.max((cart[id] || 0) + d, 0), DISP[id].max);
  if (n) cart[id] = n; else delete cart[id];
  render();
}
function render() {
  document.querySelectorAll("article.pc").forEach(a => {
    const n = cart[a.dataset.id] || 0; a.querySelector(".n").textContent = n; a.classList.toggle("sel", n > 0);
  });
  const {q, t} = totais();
  $("barra").hidden = !q; $("qtd").textContent = q; $("tot").textContent = brl(t); $("tot2").textContent = brl(t);
  document.querySelectorAll("[data-badge]").forEach(b => { b.textContent = q; b.hidden = !q; });
  const box = $("lista"); box.textContent = "";
  Object.keys(cart).forEach(id => {
    const row = document.createElement("div"); row.className = "li";
    const n = document.createElement("span"); n.textContent = DISP[id].nome;
    const qd = document.createElement("span"); qd.className = "q";
    const m = document.createElement("button"); m.type = "button"; m.textContent = "−"; m.onclick = () => mudar(id, -1);
    const p = document.createElement("button"); p.type = "button"; p.textContent = "+"; p.onclick = () => mudar(id, 1);
    qd.append(m, " " + cart[id] + " ", p);
    const v = document.createElement("b"); v.textContent = brl(cart[id] * DISP[id].preco);
    row.append(n, qd, v); box.append(row);
  });
  if (!q) $("dlg").open && $("dlg").close();
  const f = $("minimo-aviso"); if (f) f.hidden = !(MINIMO > 0 && t < MINIMO);
  salvar();
}
document.querySelectorAll("article.pc").forEach(a => {
  a.querySelector(".mais").onclick = () => mudar(a.dataset.id, 1);
  a.querySelector(".menos").onclick = () => mudar(a.dataset.id, -1);
});
function abrir() { if (Object.keys(cart).length) $("dlg").showModal(); }
$("abrir").onclick = abrir; $("fechar").onclick = () => $("dlg").close();
if (location.hash === "#carrinho" || (REPETIR || []).length) { setTimeout(abrir, 150); history.replaceState(null, "", location.pathname + (location.search.replace(/[?&]repetir=\d+/, "") || "")); }
document.querySelectorAll("input[name=entrega]").forEach(r => r.onchange = () => { $("campo-end").hidden = document.querySelector("input[name=entrega]:checked").value !== "entrega"; });
function aviso(t) { const m = $("msg"); m.textContent = t; m.hidden = false; }
$("enviar").onclick = async () => {
  const {t} = totais();
  if (!Object.keys(cart).length) return aviso("Seu pedido está vazio.");
  if (MINIMO > 0 && t < MINIMO) return aviso("O pedido mínimo é " + brl(MINIMO) + ".");
  $("enviar").disabled = true; $("msg").hidden = true;
  try {
    const r = await fetch("/app/pedido", {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF": CSRF},
      body: JSON.stringify({entrega: document.querySelector("input[name=entrega]:checked").value, endereco: $("endereco").value,
        pagamento: $("pagamento").value, obs: $("obs").value, itens: Object.keys(cart).map(id => ({id: +id, qtd: cart[id]}))})});
    const d = await r.json();
    if (!r.ok) throw new Error(d.erro || "Não foi possível enviar o pedido.");
    cart = {}; salvar();
    window.location.href = "/app/pedidos/" + d.id + "?novo=1";
  } catch (err) { aviso(err.message); $("enviar").disabled = false; }
};
render();
