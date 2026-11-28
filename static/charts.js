const COR = ["#0b63ce", "#1cc88a", "#f6c23e", "#36b9cc", "#8e5ad7", "#e74a3b"];
const FORMA = {dinheiro: "Dinheiro", pix: "Pix", debito: "Débito", credito: "Crédito"};
const brl = v => v.toLocaleString("pt-BR", {style: "currency", currency: "BRL"});
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const g = id => document.getElementById(id);
const vazio = el => { el.innerHTML = '<p class="vazio">Sem dados no período.</p>'; };

function barras(el, dados) {
  if (!dados.some(d => d.v > 0)) return vazio(el);
  const W = 640, H = 250, pl = 54, pr = 10, pt = 10, pb = 28, n = dados.length;
  const max = Math.max(...dados.map(d => d.v)), p = Math.pow(10, Math.floor(Math.log10(max)));
  const topo = Math.ceil(max / p) * p, area = H - pt - pb, bw = (W - pl - pr) / n, passo = Math.ceil(n / 8);
  let s = `<svg class="chart" viewBox="0 0 ${W} ${H}">`;
  for (let i = 0; i <= 4; i++) {
    const y = pt + area - (area * i / 4), v = topo * i / 4;
    s += `<line class="gl" x1="${pl}" x2="${W - pr}" y1="${y}" y2="${y}"/><text x="${pl - 6}" y="${y + 3}" text-anchor="end">${v >= 1000 ? (v / 1000).toFixed(v % 1000 ? 1 : 0) + "k" : v}</text>`;
  }
  dados.forEach((d, i) => {
    const h = d.v / topo * area, x = pl + i * bw + bw * .15;
    s += `<rect x="${x}" y="${pt + area - h}" width="${bw * .7}" height="${h}" rx="3" fill="${COR[0]}"><title>${esc(d.l)}: ${brl(d.v)}</title></rect>`;
    if (i % passo === 0) s += `<text x="${x + bw * .35}" y="${H - 9}" text-anchor="middle">${esc(d.l)}</text>`;
  });
  el.innerHTML = s + "</svg>";
}

function hbar(el, dados, moeda) {
  if (!dados.length) return vazio(el);
  const max = Math.max(...dados.map(d => d.v));
  el.innerHTML = dados.map((d, i) =>
    `<div class="hb"><span class="hl" title="${esc(d.l)}">${esc(d.l)}</span>
     <div class="hbar"><i style="width:${Math.max(d.v / max * 100, 3)}%;background:${COR[i % COR.length]}"></i></div>
     <b>${moeda ? brl(d.v) : d.v + " un."}</b></div>`).join("");
}

function rosca(el, dados) {
  const tot = dados.reduce((s, d) => s + d.v, 0);
  if (!tot) return vazio(el);
  let acc = 0, seg = "", leg = "";
  dados.forEach((d, i) => {
    const pc = d.v / tot * 100;
    seg += `<circle cx="21" cy="21" r="15.9155" fill="none" stroke="${COR[i % COR.length]}" stroke-width="6" stroke-dasharray="${pc} ${100 - pc}" stroke-dashoffset="${25 - acc}"/>`;
    leg += `<div><i style="background:${COR[i % COR.length]}"></i>${esc(FORMA[d.l] || d.l)} — <b>${brl(d.v)}</b> (${pc.toFixed(0)}%)</div>`;
    acc += pc;
  });
  el.innerHTML = `<div class="donut"><svg viewBox="0 0 42 42"><circle cx="21" cy="21" r="15.9155" fill="none" stroke="#eef1f6" stroke-width="6"/>${seg}</svg><div class="leg">${leg}</div></div>`;
}

barras(g("ch-dia"), GRAF.serie);
rosca(g("ch-forma"), GRAF.forma);
hbar(g("ch-barb"), GRAF.barb, true);
hbar(g("ch-prod"), GRAF.prod, false);
