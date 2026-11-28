// Gerador de código de barras EAN-13 / EAN-8 / UPC-A em SVG (sem bibliotecas externas)
const _L = ["0001101","0011001","0010011","0111101","0100011","0110001","0101111","0111011","0110111","0001011"];
const _R = _L.map(s => [...s].map(b => b === "1" ? "0" : "1").join(""));
const _G = _R.map(s => [...s].reverse().join(""));
const _P = ["LLLLLL","LLGLGG","LLGGLG","LLGGGL","LGLLGG","LGGLLG","LGGGLL","LGLGLG","LGLGGL","LGGLGL"];
function eanBits(code) {
  if (code.length === 12) code = "0" + code;
  if (code.length === 13) {
    let b = "101";
    for (let i = 0; i < 6; i++) b += (_P[+code[0]][i] === "L" ? _L : _G)[+code[i + 1]];
    b += "01010";
    for (let i = 7; i < 13; i++) b += _R[+code[i]];
    return b + "101";
  }
  if (code.length === 8) {
    let b = "101";
    for (let i = 0; i < 4; i++) b += _L[+code[i]];
    b += "01010";
    for (let i = 4; i < 8; i++) b += _R[+code[i]];
    return b + "101";
  }
  return null;
}
function barcodeSVG(code, h = 46) {
  code = String(code || "").replace(/\D/g, "");
  const bits = eanBits(code); if (!bits) return "";
  let rects = "";
  for (let i = 0; i < bits.length;) {
    if (bits[i] === "1") { let j = i; while (bits[j] === "1") j++; rects += `<rect x="${9 + i}" y="0" width="${j - i}" height="${h}"/>`; i = j; }
    else i++;
  }
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${bits.length + 18} ${h + 13}" preserveAspectRatio="xMidYMid meet">
    <rect width="100%" height="100%" fill="#fff"/><g fill="#000">${rects}</g>
    <text x="50%" y="${h + 11}" text-anchor="middle" font-size="10" font-family="monospace">${code}</text></svg>`;
}
