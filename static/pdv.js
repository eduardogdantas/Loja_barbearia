const brl = v => v.toLocaleString("pt-BR", {style: "currency", currency: "BRL"});
const num = s => { s = String(s || "").trim(); if (s.includes(",")) s = s.replace(/\./g, "").replace(",", "."); return parseFloat(s) || 0; };
const semZeros = s => String(s).replace(/^0+/, "");
let aba = "produtos", cart = [];
const $ = id => document.getElementById(id);

function renderCatalogo() {
  const q = $("busca").value.toLowerCase();
  const lista = CATALOGO[aba].filter(i => i.nome.toLowerCase().includes(q) || (i.codigo && i.codigo.includes(q)));
  $("catalogo").innerHTML = lista.map(i =>
    `<button type="button" class="item" data-id="${i.id}">
       <span>${i.nome}</span><strong>${brl(i.preco)}</strong>
       ${aba === "produtos" ? `<small>estoque: ${i.estoque}</small>` : ""}</button>`).join("")
    || "<p>Nada encontrado.</p>";
}

function totais() {
  const sub = cart.reduce((s, c) => s + c.preco * c.qtd, 0);
  const desc = Math.min(Math.max(num($("desconto").value), 0), sub);
  return {sub, desc, total: sub - desc};
}

function renderCarrinho() {
  $("itens").innerHTML = cart.map((c, n) =>
    `<div class="linha-carrinho"><span>${c.nome}</span>
       <span class="qtd"><button type="button" data-n="${n}" data-d="-1">−</button>${c.qtd}
       <button type="button" data-n="${n}" data-d="1">+</button></span>
       <strong>${brl(c.preco * c.qtd)}</strong></div>`).join("") || "<p>Carrinho vazio.</p>";
  calcular();
}

function calcular() {
  const {sub, desc, total} = totais();
  $("subtotal").textContent = brl(sub); $("vdesc").textContent = brl(desc); $("total").textContent = brl(total);
  const dinheiro = $("forma").value === "dinheiro" && $("status").value === "paga";
  $("linha-receb").hidden = !dinheiro;
  $("linha-venc").hidden = $("status").value !== "pendente";
  const rec = num($("recebido").value);
  $("troco").textContent = rec > 0 && rec < total ? `faltam ${brl(total - rec)}` : brl(Math.max(rec - total, 0));
  $("troco").classList.toggle("neg", rec > 0 && rec < total);
}

function mensagem(html, tipo) {
  const m = $("msg"); m.innerHTML = html; m.className = "alerta " + tipo; m.hidden = false;
}

function addItem(tipo, it) {
  const ex = cart.find(c => c.tipo === tipo && c.id === it.id);
  if (ex) {
    if (tipo === "produto" && ex.qtd >= it.estoque) return mensagem("Estoque máximo atingido para este produto.", "erro");
    ex.qtd++;
  } else cart.push({tipo, id: it.id, nome: it.nome, preco: it.preco, qtd: 1});
  $("msg").hidden = true;
  renderCarrinho();
}

$("catalogo").onclick = e => {
  const b = e.target.closest(".item"); if (!b) return;
  addItem(aba === "produtos" ? "produto" : "servico", CATALOGO[aba].find(i => i.id == b.dataset.id));
};
// leitor de código de barras: digita o código e envia Enter
$("busca").onkeydown = e => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const v = $("busca").value.trim(); if (!v) return;
  const p = CATALOGO.produtos.find(p => p.codigo && semZeros(p.codigo) === semZeros(v));
  if (p) { addItem("produto", p); $("busca").value = ""; renderCatalogo(); }
  else if (/^\d{8,13}$/.test(v)) mensagem("Código não encontrado, ou produto sem estoque.", "erro");
};
$("itens").onclick = e => {
  const b = e.target.closest("button[data-n]"); if (!b) return;
  const c = cart[b.dataset.n]; c.qtd += +b.dataset.d;
  if (c.tipo === "produto") {
    const max = CATALOGO.produtos.find(p => p.id === c.id).estoque; if (c.qtd > max) c.qtd = max;
  }
  if (c.qtd < 1) cart.splice(b.dataset.n, 1);
  renderCarrinho();
};
document.querySelectorAll("[data-aba]").forEach(b => b.onclick = () => {
  aba = b.dataset.aba;
  document.querySelectorAll("[data-aba]").forEach(x => x.classList.toggle("ativo", x === b));
  renderCatalogo();
});
$("busca").oninput = renderCatalogo;
["desconto", "recebido"].forEach(id => $(id).oninput = calcular);
["forma", "status"].forEach(id => $(id).onchange = calcular);

$("nc-salvar").onclick = async () => {
  const nome = $("nc-nome").value.trim();
  if (!nome) return mensagem("Informe o nome do cliente.", "erro");
  const r = await fetch("/clientes/rapido", {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF": CSRF},
    body: JSON.stringify({nome, telefone: $("nc-tel").value})});
  const d = await r.json();
  if (!r.ok) return mensagem(d.erro || "Erro ao salvar cliente.", "erro");
  $("cliente").add(new Option(d.nome + (d.telefone ? " · " + d.telefone : ""), d.id));
  $("cliente").value = d.id; $("nc-nome").value = ""; $("nc-tel").value = "";
  document.querySelector(".novo-cli").open = false;
};

$("finalizar").onclick = async () => {
  if (!cart.length) return mensagem("Adicione itens ao carrinho.", "erro");
  $("finalizar").disabled = true;
  try {
    const r = await fetch("/pdv/finalizar", {
      method: "POST", headers: {"Content-Type": "application/json", "X-CSRF": CSRF},
      body: JSON.stringify({barbeiro_id: $("barbeiro").value, cliente_id: $("cliente").value, forma: $("forma").value,
        status: $("status").value, vencimento: $("vencimento").value, desconto: $("desconto").value, recebido: $("recebido").value,
        itens: cart.map(({tipo, id, qtd}) => ({tipo, id, qtd}))})});
    const d = await r.json();
    if (!r.ok) throw new Error(d.erro || "Erro ao finalizar.");
    let txt = `Venda #${d.id} registrada: <b>${brl(d.total)}</b>`;
    if (d.troco > 0) txt += ` · Troco: <b>${brl(d.troco)}</b>`;
    txt += ` · <a href="/vendas/${d.id}/recibo" target="_blank">🖨 Imprimir recibo</a>`;
    cart.forEach(c => { if (c.tipo === "produto") {
      const p = CATALOGO.produtos.find(p => p.id === c.id); p.estoque -= c.qtd; } });
    CATALOGO.produtos = CATALOGO.produtos.filter(p => p.estoque > 0);
    cart = []; $("desconto").value = ""; $("recebido").value = ""; $("cliente").value = ""; $("vencimento").value = "";
    renderCarrinho(); renderCatalogo(); mensagem(txt, "ok");
  } catch (err) { mensagem(err.message, "erro"); }
  $("finalizar").disabled = !CAIXA;
};
if (!CAIXA) { $("finalizar").disabled = true; mensagem('Caixa fechado. <a href="/caixa">Abra o caixa</a> para registrar vendas.', "erro"); }
renderCatalogo(); renderCarrinho();
