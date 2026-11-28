import os, csv, io, json, secrets, smtplib, threading, calendar, unicodedata
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation
from collections import Counter
from email.message import EmailMessage
from urllib.parse import quote
from functools import wraps

from dotenv import load_dotenv
from flask import (Flask, render_template, request, redirect, url_for, flash,
                   session, jsonify, abort, Response, g, send_from_directory)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (LoginManager, UserMixin, login_user, logout_user,
                         login_required, current_user)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import inspect, text, func

load_dotenv()

raw_db_url = (
    os.getenv("DATABASE_URL")
    or os.getenv("MYSQL_URL")
    or "mysql+pymysql://root:senha@localhost:3306/loja_barbearia?charset=utf8mb4"
)
if raw_db_url.startswith("mysql://"):
    raw_db_url = raw_db_url.replace("mysql://", "mysql+pymysql://", 1)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY", "dev-troque-em-producao"),
    SQLALCHEMY_DATABASE_URI=raw_db_url,
    SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True, "pool_recycle": 280},
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE") == "1",
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    REMEMBER_COOKIE_DURATION=timedelta(days=30), REMEMBER_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_SECURE=os.getenv("COOKIE_SECURE") == "1")
if os.getenv("BEHIND_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
db = SQLAlchemy(app)
login = LoginManager(app)
login.login_view = "entrar"
login.login_message = None

    

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False)
    senha_hash = db.Column(db.String(255), nullable=False)
    perfil = db.Column(db.String(20), default="vendedor")  # admin | vendedor
    vendedor_id = db.Column(db.Integer, db.ForeignKey("barbeiro.id"))  # vendedor padrão no PDV
    ativo = db.Column(db.Boolean, default=True)
    @property
    def is_admin(self): return self.perfil == "admin"

class Fornecedor(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False)
    cnpj = db.Column(db.String(20))
    telefone = db.Column(db.String(30))
    email = db.Column(db.String(150))
    ativo = db.Column(db.Boolean, default=True)

class Produto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False, index=True)
    categoria = db.Column(db.String(80), index=True)
    descricao = db.Column(db.Text)
    preco_venda = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    custo = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    ponto_reposicao = db.Column(db.Integer, nullable=False, default=0)
    estoque = db.Column(db.Integer, nullable=False, default=0)
    codigo_barras = db.Column(db.String(20), index=True)
    publico = db.Column(db.Boolean, nullable=False, default=True, server_default="1")  # aparece no catálogo online
    preco_alterado_em = db.Column(db.DateTime)
    etiqueta_em = db.Column(db.DateTime)  # última impressão de etiqueta
    preco_app = db.Column(db.Numeric(10, 2))  # preço especial no app dos barbeiros (vazio = preço normal)
    foto = db.Column(db.String(120))
    fornecedor_id = db.Column(db.Integer, db.ForeignKey("fornecedor.id"))
    fornecedor = db.relationship("Fornecedor")
    ativo = db.Column(db.Boolean, default=True)
    @property
    def baixo(self): return self.estoque <= self.ponto_reposicao
    @property
    def etiqueta_pendente(self):
        return self.etiqueta_em is None or (self.preco_alterado_em is not None and self.preco_alterado_em > self.etiqueta_em)
    @property
    def preco_cliente(self):
        return self.preco_app if self.preco_app and self.preco_app > 0 else self.preco_venda

class Movimentacao(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    produto_id = db.Column(db.Integer, db.ForeignKey("produto.id"), nullable=False, index=True)
    produto = db.relationship("Produto")
    tipo = db.Column(db.String(10), nullable=False)  # entrada | saida | ajuste
    quantidade = db.Column(db.Integer, nullable=False)  # variação (+/-)
    saldo_apos = db.Column(db.Integer, nullable=False)
    motivo = db.Column(db.String(200))
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User")
    venda_id = db.Column(db.Integer, db.ForeignKey("venda.id"))
    criado_em = db.Column(db.DateTime, default=datetime.now, index=True)

class Devolucao(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    venda_id = db.Column(db.Integer, db.ForeignKey("venda.id"), nullable=False, index=True)
    venda = db.relationship("Venda", backref="devolucoes")
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User")
    caixa_id = db.Column(db.Integer, db.ForeignKey("caixa.id"), index=True)
    valor = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    forma = db.Column(db.String(10), default="dinheiro")  # dinheiro | pix | debito | credito | troca
    motivo = db.Column(db.String(200))
    criado_em = db.Column(db.DateTime, default=datetime.now, index=True)
    itens = db.relationship("ItemDevolucao", backref="devolucao", cascade="all, delete-orphan")

class ItemDevolucao(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    devolucao_id = db.Column(db.Integer, db.ForeignKey("devolucao.id"), nullable=False)
    item_venda_id = db.Column(db.Integer, db.ForeignKey("item_venda.id"), index=True)
    produto_id = db.Column(db.Integer, db.ForeignKey("produto.id"))
    descricao = db.Column(db.String(150))
    qtd = db.Column(db.Integer, default=1)
    valor = db.Column(db.Numeric(10, 2), default=0)
    voltou_estoque = db.Column(db.Boolean, default=True)

class ContaPagar(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    fornecedor_id = db.Column(db.Integer, db.ForeignKey("fornecedor.id"))
    fornecedor = db.relationship("Fornecedor")
    descricao = db.Column(db.String(200), nullable=False)
    valor = db.Column(db.Numeric(10, 2), nullable=False)
    vencimento = db.Column(db.Date, nullable=False, index=True)
    status = db.Column(db.String(10), default="aberta")  # aberta | paga
    pago_em = db.Column(db.DateTime)
    criado_em = db.Column(db.DateTime, default=datetime.now)

class PedidoCompra(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    fornecedor_id = db.Column(db.Integer, db.ForeignKey("fornecedor.id"))
    fornecedor = db.relationship("Fornecedor")
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User")
    status = db.Column(db.String(10), default="aberto")  # aberto | recebido | cancelado
    observacao = db.Column(db.String(200))
    criado_em = db.Column(db.DateTime, default=datetime.now)
    recebido_em = db.Column(db.DateTime)
    itens = db.relationship("ItemPedido", backref="pedido", cascade="all, delete-orphan")
    @property
    def total(self):
        return sum(((i.custo or 0) * (i.qtd_recebida if self.status == "recebido" else i.qtd) for i in self.itens), Decimal(0))

class ItemPedido(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    pedido_id = db.Column(db.Integer, db.ForeignKey("pedido_compra.id"), nullable=False)
    produto_id = db.Column(db.Integer, db.ForeignKey("produto.id"))
    descricao = db.Column(db.String(150))
    qtd = db.Column(db.Integer, default=1)
    qtd_recebida = db.Column(db.Integer)
    custo = db.Column(db.Numeric(10, 2), default=0)

class Aviso(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    titulo = db.Column(db.String(120), nullable=False)
    texto = db.Column(db.Text, nullable=False)
    ativo = db.Column(db.Boolean, default=True)
    criado_em = db.Column(db.DateTime, default=datetime.now)

class Meta(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    mes = db.Column(db.String(7), nullable=False, index=True)  # AAAA-MM
    barbeiro_id = db.Column(db.Integer, db.ForeignKey("barbeiro.id"))  # vazio = meta da loja
    valor = db.Column(db.Numeric(12, 2), nullable=False, default=0)

class PedidoOnline(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False)
    telefone = db.Column(db.String(20))
    itens_json = db.Column(db.Text)
    total = db.Column(db.Numeric(10, 2), default=0)
    obs = db.Column(db.String(300))
    status = db.Column(db.String(10), default="novo", index=True)  # novo | separando | pronto | entregue | cancelado
    cliente_id = db.Column(db.Integer, db.ForeignKey("cliente.id"), index=True)
    cliente = db.relationship("Cliente")
    venda_id = db.Column(db.Integer, db.ForeignKey("venda.id"))
    entrega = db.Column(db.String(10))  # retirada | entrega
    endereco = db.Column(db.String(250))
    pagamento = db.Column(db.String(20))  # pix | dinheiro | cartao | combinar
    atualizado_em = db.Column(db.DateTime)
    criado_em = db.Column(db.DateTime, default=datetime.now)
    @property
    def lista(self):
        try:
            return json.loads(self.itens_json or "[]")
        except ValueError:
            return []

class Cliente(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False, index=True)
    telefone = db.Column(db.String(30))
    email = db.Column(db.String(150))
    observacao = db.Column(db.Text)
    endereco = db.Column(db.String(250))
    senha_hash = db.Column(db.String(255))  # acesso ao app dos barbeiros
    aprovado = db.Column(db.Boolean, nullable=False, default=True, server_default="1")
    ultimo_acesso = db.Column(db.DateTime)
    ativo = db.Column(db.Boolean, default=True)
    criado_em = db.Column(db.DateTime, default=datetime.now)

class Caixa(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    status = db.Column(db.String(10), default="aberto")  # aberto | fechado
    aberto_em = db.Column(db.DateTime, default=datetime.now)
    fechado_em = db.Column(db.DateTime)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    fechado_por_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User", foreign_keys=[user_id])
    fechado_por = db.relationship("User", foreign_keys=[fechado_por_id])
    valor_inicial = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    total_vendas = db.Column(db.Numeric(10, 2))
    esperado = db.Column(db.Numeric(10, 2))
    valor_contado = db.Column(db.Numeric(10, 2))
    diferenca = db.Column(db.Numeric(10, 2))
    observacao = db.Column(db.String(255))

class CaixaMov(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    caixa_id = db.Column(db.Integer, db.ForeignKey("caixa.id"), nullable=False, index=True)
    tipo = db.Column(db.String(10), nullable=False)  # sangria | suprimento
    valor = db.Column(db.Numeric(10, 2), nullable=False)
    motivo = db.Column(db.String(200))
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User")
    criado_em = db.Column(db.DateTime, default=datetime.now)

class Barbeiro(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(120), nullable=False)
    comissao = db.Column(db.Numeric(5, 2), nullable=False, default=0, server_default="0")  # % sobre serviços
    ativo = db.Column(db.Boolean, default=True)

class Servico(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(120), nullable=False)
    preco = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    ativo = db.Column(db.Boolean, default=True)

class Venda(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    barbeiro_id = db.Column(db.Integer, db.ForeignKey("barbeiro.id"))
    barbeiro = db.relationship("Barbeiro")
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    user = db.relationship("User")
    total = db.Column(db.Numeric(10, 2), default=0)
    status = db.Column(db.String(12), default="paga")  # paga | pendente | cancelada
    forma_pagamento = db.Column(db.String(20), default="dinheiro")
    desconto = db.Column(db.Numeric(10, 2), nullable=False, default=0, server_default="0")
    valor_recebido = db.Column(db.Numeric(10, 2))
    caixa_id = db.Column(db.Integer, db.ForeignKey("caixa.id"), index=True)
    cliente_id = db.Column(db.Integer, db.ForeignKey("cliente.id"), index=True)
    cliente = db.relationship("Cliente")
    vencimento = db.Column(db.Date)  # vendas pendentes (a receber)
    criado_em = db.Column(db.DateTime, default=datetime.now, index=True)
    itens = db.relationship("ItemVenda", backref="venda", cascade="all, delete-orphan")

class ItemVenda(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    venda_id = db.Column(db.Integer, db.ForeignKey("venda.id"), nullable=False)
    tipo = db.Column(db.String(10), nullable=False)  # produto | servico
    produto_id = db.Column(db.Integer, db.ForeignKey("produto.id"))
    servico_id = db.Column(db.Integer, db.ForeignKey("servico.id"))
    descricao = db.Column(db.String(150))
    qtd = db.Column(db.Integer, default=1)
    valor_unit = db.Column(db.Numeric(10, 2), default=0)
    custo_unit = db.Column(db.Numeric(10, 2))  # custo do produto no momento da venda

# ------------------------------------------------------------------ helpers
@login.user_loader
def load_user(uid):
    u = db.session.get(User, int(uid))
    return u if u and u.ativo else None

def admin_required(f):
    @wraps(f)
    @login_required
    def w(*a, **k):
        if not current_user.is_admin:
            abort(403)
        return f(*a, **k)
    return w

def dec(v, default="0"):
    s = str(v or default).replace("R$", "").strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal(default)

def to_int(v, default=0):
    try: return int(v)
    except (TypeError, ValueError): return default

def voltar(padrao):
    v = request.form.get("voltar", "")
    return redirect(v if v.startswith("/") and not v.startswith("//") else url_for(padrao))

def ean13_check(d12):
    s = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(d12))
    return str((10 - s % 10) % 10)

def codigo_interno(pid):
    base = "2" + str(pid).zfill(11)  # faixa 2xx = uso interno da loja
    return base + ean13_check(base)

FORMAS = ("dinheiro", "pix", "debito", "credito")

def caixa_aberto():
    return Caixa.query.filter_by(status="aberto").first()

def resumo_caixa(c):
    vs = Venda.query.filter_by(caixa_id=c.id).order_by(Venda.id).all()
    pagas = [v for v in vs if v.status == "paga"]
    devs = Devolucao.query.filter_by(caixa_id=c.id).all()
    dev_f = {f: sum((d.valor for d in devs if d.forma == f), Decimal(0)) for f in FORMAS}
    por = {f: sum((v.total for v in pagas if v.forma_pagamento == f), Decimal(0)) - dev_f[f] for f in FORMAS}
    movs = CaixaMov.query.filter_by(caixa_id=c.id).order_by(CaixaMov.id).all()
    sup = sum((m.valor for m in movs if m.tipo == "suprimento"), Decimal(0))
    san = sum((m.valor for m in movs if m.tipo == "sangria"), Decimal(0))
    pend = [v for v in vs if v.status == "pendente"]
    return dict(vendas=vs, n=len(pagas), por=por, dev=sum(dev_f.values(), Decimal(0)), devs=devs, total=sum(por.values(), Decimal(0)), movs=movs,
                sup=sup, san=san, pend_n=len(pend), pend_total=sum((v.total for v in pend), Decimal(0)),
                esperado=Decimal(c.valor_inicial or 0) + por["dinheiro"] + sup - san)

def dados_graficos(dias):
    fim = date.today(); ini = fim - timedelta(days=dias - 1)
    a = datetime.combine(ini, datetime.min.time()); b = datetime.combine(fim + timedelta(days=1), datetime.min.time())
    base = [Venda.status == "paga", Venda.criado_em >= a, Venda.criado_em < b]
    por_dia = {str(r[0]): float(r[1]) for r in db.session.query(func.date(Venda.criado_em), func.sum(Venda.total))
               .filter(*base).group_by(func.date(Venda.criado_em)).all()}
    serie = []
    for i in range(dias):
        d = ini + timedelta(days=i)
        serie.append({"l": d.strftime("%d/%m"), "v": por_dia.get(d.isoformat(), 0)})
    forma = [{"l": r[0], "v": float(r[1])} for r in db.session.query(Venda.forma_pagamento, func.sum(Venda.total))
             .filter(*base).group_by(Venda.forma_pagamento).all()]
    def top(tipo):
        rows = db.session.query(ItemVenda.descricao, func.sum(ItemVenda.qtd))\
            .join(Venda, Venda.id == ItemVenda.venda_id).filter(ItemVenda.tipo == tipo, *base)\
            .group_by(ItemVenda.descricao).order_by(func.sum(ItemVenda.qtd).desc()).limit(5).all()
        return [{"l": r[0], "v": int(r[1])} for r in rows]
    barb = [{"l": r[0], "v": float(r[1])} for r in db.session.query(Barbeiro.nome, func.sum(Venda.total))
            .join(Venda, Venda.barbeiro_id == Barbeiro.id).filter(*base).group_by(Barbeiro.nome)
            .order_by(func.sum(Venda.total).desc()).all()]
    return dict(serie=serie, forma=forma, prod=top("produto"), serv=top("servico"), barb=barb)

UPLOAD_DIR = os.path.join(app.static_folder, "uploads", "produtos")

def salvar_foto(p, arquivo, remover=False):
    """Salva (e reduz, se houver Pillow) a foto do produto. Retorna uma mensagem de erro ou None."""
    def apagar():
        if p.foto:
            try:
                os.remove(os.path.join(UPLOAD_DIR, p.foto))
            except OSError:
                pass
            p.foto = None
    if remover:
        apagar()
    if not arquivo or not arquivo.filename:
        return None
    dados = arquivo.read()
    if not dados:
        return None
    if len(dados) > 5 * 1024 * 1024:
        return "A foto deve ter até 5 MB."
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    nome = f"p{p.id}_{secrets.token_hex(4)}"
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(dados)).convert("RGB")
        img.thumbnail((900, 900))
        arq = nome + ".jpg"
        img.save(os.path.join(UPLOAD_DIR, arq), "JPEG", quality=82)
    except ImportError:  # sem Pillow: aceita JPG/PNG como estão
        if dados[:3] == b"\xff\xd8\xff":
            arq = nome + ".jpg"
        elif dados[:8] == b"\x89PNG\r\n\x1a\n":
            arq = nome + ".png"
        else:
            return "Formato de foto não suportado (use JPG ou PNG)."
        with open(os.path.join(UPLOAD_DIR, arq), "wb") as fh:
            fh.write(dados)
    except Exception:
        return "Não foi possível ler a imagem enviada."
    apagar()
    p.foto = arq
    return None

def loja_nome():
    return os.getenv("LOJA_NOME", "BarberStore")

def enviar_email(assunto, corpo):
    host = os.getenv("SMTP_HOST")
    dest = [e.strip() for e in os.getenv("ALERTA_EMAIL", "").split(",") if e.strip()]
    if not host or not dest:
        return False, "Configure SMTP_HOST e ALERTA_EMAIL no arquivo .env."
    try:
        msg = EmailMessage()
        msg["Subject"] = assunto
        msg["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER") or "alerta@localhost"
        msg["To"] = ", ".join(dest)
        msg.set_content(corpo)
        porta = int(os.getenv("SMTP_PORT", "587"))
        if os.getenv("SMTP_SSL") == "1":
            srv = smtplib.SMTP_SSL(host, porta, timeout=20)
        else:
            srv = smtplib.SMTP(host, porta, timeout=20)
            if os.getenv("SMTP_TLS", "1") == "1":
                srv.starttls()
        with srv:
            if os.getenv("SMTP_USER"):
                srv.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS", ""))
            srv.send_message(msg)
        return True, "ok"
    except Exception as e:
        return False, str(e)

def texto_baixo(produtos):
    linhas = [f"- {p.nome}: {p.estoque} un (mínimo {p.ponto_reposicao})" for p in produtos]
    return f"Estoque baixo - {loja_nome()}\n" + "\n".join(linhas)

def wa_link(texto):
    num = "".join(ch for ch in os.getenv("ALERTA_WHATSAPP", "") if ch.isdigit())
    return f"https://wa.me/{num}?text={quote(texto)}"

@app.after_request
def alertas_de_estoque(resp):
    baixos = g.pop("baixos", None)
    if baixos and resp.status_code < 400:
        corpo = f"Estoque baixo - {loja_nome()}\n" + "\n".join(f"- {n}: {q} un (mínimo {m})" for n, q, m in baixos)
        threading.Thread(target=enviar_email, args=(f"Estoque baixo - {loja_nome()}", corpo), daemon=True).start()
    return resp

def add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))

def devolvido(item_id):
    return db.session.query(func.coalesce(func.sum(ItemDevolucao.qtd), 0))\
        .filter(ItemDevolucao.item_venda_id == item_id).scalar() or 0

def mover(prod, tipo, delta, motivo, venda_id=None):
    novo = prod.estoque + delta
    if novo < 0:
        raise ValueError(f"Estoque insuficiente para {prod.nome} (atual: {prod.estoque}).")
    antes = prod.estoque
    prod.estoque = novo
    if delta < 0 and antes > prod.ponto_reposicao >= novo:  # acabou de cruzar o ponto de reposição
        g.setdefault("baixos", []).append((prod.nome, novo, prod.ponto_reposicao))
    db.session.add(Movimentacao(produto=prod, tipo=tipo, quantidade=delta, saldo_apos=novo,
                                motivo=motivo, user_id=current_user.id, venda_id=venda_id))

def periodo():
    hoje = date.today()
    de = request.args.get("de") or (hoje - timedelta(days=30)).isoformat()
    ate = request.args.get("ate") or hoje.isoformat()
    ini = datetime.fromisoformat(de)
    fim = datetime.fromisoformat(ate) + timedelta(days=1)
    return de, ate, ini, fim

@app.template_filter("brl")
def brl(v):
    s = f"{Decimal(v or 0):,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")

@app.template_filter("dt")
def fmt_dt(v): return v.strftime("%d/%m/%Y %H:%M") if v else ""

@app.context_processor
def globais():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    n, on, novos, pend = 0, False, 0, 0
    if current_user.is_authenticated:
        n = Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao).count()
        on = caixa_aberto() is not None
        if current_user.is_admin:
            novos = PedidoOnline.query.filter_by(status="novo").count()
            pend = Cliente.query.filter(Cliente.ativo == True, Cliente.aprovado == False, Cliente.senha_hash.isnot(None)).count()
    return dict(csrf_token=session["csrf"], baixo_count=n, caixa_on=on, novos_online=novos, cadastros_pend=pend,
                loja=loja_nome(), cli=g.get("cliente"))

@app.before_request
def csrf_protect():
    if request.method == "POST" and not request.path.startswith("/api/"):
        tok = request.form.get("_csrf") or request.headers.get("X-CSRF")
        if not tok or tok != session.get("csrf"):
            abort(400, "Token CSRF inválido. Recarregue a página.")

# ------------------------------------------------------------------ auth
@app.route("/entrar", methods=["GET", "POST"])
def entrar():
    if request.method == "POST":
        u = User.query.filter_by(email=request.form["email"].strip().lower()).first()
        if u and u.ativo and check_password_hash(u.senha_hash, request.form["senha"]):
            login_user(u, remember=request.form.get("lembrar") == "1")
            return redirect(request.args.get("next") or url_for("dashboard"))
        flash("E-mail ou senha inválidos.", "erro")
    return render_template("login.html")

@app.post("/sair")
def sair():
    logout_user()
    return redirect(url_for("entrar"))

# ------------------------------------------------------------------ dashboard
@app.route("/")
@login_required
def dashboard():
    hoje = datetime.combine(date.today(), datetime.min.time())
    q = Venda.query.filter(Venda.criado_em >= hoje, Venda.status != "cancelada")
    if not current_user.is_admin:
        q = q.filter_by(user_id=current_user.id)
    vendas = q.all()
    baixos = Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao)\
        .order_by(Produto.estoque).limit(10).all()
    ps = Produto.query.filter_by(ativo=True).all()
    devs_hoje = sum((d.valor for d in Devolucao.query.filter(Devolucao.criado_em >= hoje, Devolucao.forma != "troca").all()), Decimal(0))
    ab = ContaPagar.query.filter_by(status="aberta").all() if current_user.is_admin else []
    pend = Venda.query.filter_by(status="pendente").all()
    todos_baixos = Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao).order_by(Produto.estoque).all()
    ini_m, fim_m = mes_limites(date.today().strftime("%Y-%m")); mes_atual = ini_m.strftime("%Y-%m")
    por_mes = vendido_periodo(ini_m, fim_m); dias_rest = (fim_m - date.today()).days
    metas_mes = {m.barbeiro_id: m.valor for m in Meta.query.filter_by(mes=mes_atual).all()}
    meta_loja = progresso(metas_mes[None], sum(por_mes.values(), Decimal(0)), dias_rest) if metas_mes.get(None) and current_user.is_admin else None
    vid = current_user.vendedor_id
    meta_vend = progresso(metas_mes[vid], por_mes.get(vid, Decimal(0)), dias_rest) if vid and metas_mes.get(vid) else None
    dias = to_int(request.args.get("dias"), 14)
    dias = dias if dias in (7, 14, 30) else 14
    return render_template("dashboard.html", vendas=len(vendas),
                           total=sum(v.total for v in vendas) - devs_hoje, baixos=baixos,
                           n_baixo=sum(1 for p in ps if p.baixo),
                           qtd_total=sum(p.estoque for p in ps),
                           custo_total=sum(p.custo * p.estoque for p in ps),
                           a_pagar=sum((c.valor for c in ab), Decimal(0)),
                           venc=sum(1 for c in ab if c.vencimento < date.today()),
                           a_receber=sum((v.total for v in pend), Decimal(0)),
                           wa=wa_link(texto_baixo(todos_baixos)) if todos_baixos else None,
                           meta_loja=meta_loja, meta_vend=meta_vend,
                           caixa=caixa_aberto(), dias=dias,
                           graf=dados_graficos(dias) if current_user.is_admin else None)

# ------------------------------------------------------------------ produtos
@app.route("/produtos")
@login_required
def produtos():
    q = request.args.get("q", "").strip()
    cat = request.args.get("cat", "")
    query = Produto.query.filter_by(ativo=True)
    if q: query = query.filter(Produto.nome.like(f"%{q}%"))
    if cat: query = query.filter_by(categoria=cat)
    edit = db.session.get(Produto, to_int(request.args.get("editar"))) if current_user.is_admin else None
    cats = [c[0] for c in db.session.query(Produto.categoria).filter(Produto.categoria != None).distinct()]
    return render_template("produtos.html", itens=query.order_by(Produto.nome).all(), q=q, cat=cat,
                           cats=cats, edit=edit, fornecedores=Fornecedor.query.filter_by(ativo=True).all())

@app.post("/produtos/salvar")
@admin_required
def produto_salvar():
    f = request.form
    p = db.session.get(Produto, to_int(f.get("id"))) or Produto()
    novo = p.id is None
    p.nome = f["nome"].strip(); p.categoria = f.get("categoria", "").strip() or None
    p.descricao = f.get("descricao")
    novo_preco = dec(f.get("preco_venda"))
    if novo or p.preco_venda != novo_preco:
        p.preco_alterado_em = datetime.now()
    p.preco_venda = novo_preco
    p.publico = f.get("publico") == "1"
    pa = dec(f.get("preco_app")) if f.get("preco_app", "").strip() else None
    p.preco_app = pa if pa and pa > 0 else None
    p.custo = dec(f.get("custo")); p.ponto_reposicao = max(0, to_int(f.get("ponto_reposicao")))
    p.fornecedor_id = to_int(f.get("fornecedor_id")) or None
    if not p.nome:
        flash("Informe o nome do produto.", "erro"); return redirect(url_for("produtos"))
    cod = "".join(ch for ch in f.get("codigo_barras", "") if ch.isdigit())
    if cod and len(cod) not in (8, 12, 13):
        flash("O código de barras deve ter 8, 12 ou 13 dígitos.", "erro"); return redirect(url_for("produtos"))
    if cod and Produto.query.filter(Produto.codigo_barras == cod, Produto.id != (p.id or 0)).first():
        flash("Já existe outro produto com este código de barras.", "erro"); return redirect(url_for("produtos"))
    p.codigo_barras = cod or None
    db.session.add(p); db.session.flush()
    if not p.codigo_barras:
        p.codigo_barras = codigo_interno(p.id)
    erro_foto = salvar_foto(p, request.files.get("foto"), f.get("remover_foto") == "1")
    if erro_foto:
        flash(erro_foto, "erro")
    if novo and to_int(f.get("estoque")) > 0:
        mover(p, "entrada", to_int(f.get("estoque")), "Estoque inicial")
    db.session.commit()
    flash("Produto salvo.", "ok")
    return redirect(url_for("produtos"))

@app.post("/produtos/<int:pid>/excluir")
@admin_required
def produto_excluir(pid):
    p = db.get_or_404(Produto, pid); p.ativo = False
    db.session.commit(); flash("Produto removido da lista (histórico preservado).", "ok")
    return redirect(url_for("produtos"))

# ------------------------------------------------------------------ fornecedores
@app.route("/fornecedores")
@admin_required
def fornecedores():
    edit = db.session.get(Fornecedor, to_int(request.args.get("editar")))
    return render_template("fornecedores.html", edit=edit,
                           itens=Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome).all())

@app.post("/fornecedores/salvar")
@admin_required
def fornecedor_salvar():
    f = request.form
    x = db.session.get(Fornecedor, to_int(f.get("id"))) or Fornecedor()
    x.nome = f["nome"].strip(); x.cnpj = f.get("cnpj"); x.telefone = f.get("telefone"); x.email = f.get("email")
    db.session.add(x); db.session.commit(); flash("Fornecedor salvo.", "ok")
    return redirect(url_for("fornecedores"))

@app.post("/fornecedores/<int:fid>/excluir")
@admin_required
def fornecedor_excluir(fid):
    db.get_or_404(Fornecedor, fid).ativo = False
    db.session.commit(); flash("Fornecedor removido.", "ok")
    return redirect(url_for("fornecedores"))

# ------------------------------------------------------------------ estoque
@app.route("/estoque")
@admin_required
def estoque():
    return render_template("estoque.html",
                           produtos=Produto.query.filter_by(ativo=True).order_by(Produto.nome).all(),
                           hist=Movimentacao.query.order_by(Movimentacao.id.desc()).limit(20).all(),
                           sel=to_int(request.args.get("produto")))

@app.post("/estoque/mover")
@admin_required
def estoque_mover():
    f = request.form
    p = db.get_or_404(Produto, to_int(f.get("produto_id")))
    tipo, qtd = f.get("tipo"), to_int(f.get("quantidade"))
    motivo = f.get("motivo", "").strip()
    try:
        if tipo == "entrada":
            if qtd <= 0: raise ValueError("Quantidade deve ser maior que zero.")
            if f.get("custo"): p.custo = dec(f.get("custo"))
            mover(p, "entrada", qtd, motivo or "Entrada de mercadoria")
        elif tipo == "saida":
            if qtd <= 0: raise ValueError("Quantidade deve ser maior que zero.")
            mover(p, "saida", -qtd, motivo or "Saída manual")
        elif tipo == "ajuste":  # quantidade = nova contagem
            if qtd < 0: raise ValueError("Contagem inválida.")
            mover(p, "ajuste", qtd - p.estoque, motivo or "Ajuste de inventário")
        else:
            raise ValueError("Tipo inválido.")
        db.session.commit(); flash("Movimentação registrada.", "ok")
    except ValueError as e:
        db.session.rollback(); flash(str(e), "erro")
    return voltar("estoque")

def _movimentos(tipo, titulo, endpoint):
    de, ate, ini, fim = periodo()
    itens = Movimentacao.query.filter(Movimentacao.tipo == tipo, Movimentacao.criado_em >= ini,
                                      Movimentacao.criado_em < fim)\
        .order_by(Movimentacao.id.desc()).limit(500).all()
    return render_template("movimentos.html", tipo=tipo, titulo=titulo, itens=itens, de=de, ate=ate,
                           voltar=url_for(endpoint),
                           produtos=Produto.query.filter_by(ativo=True).order_by(Produto.nome).all())

@app.route("/estoque/entradas")
@admin_required
def entradas():
    return _movimentos("entrada", "Entradas de estoque", "entradas")

@app.route("/estoque/saidas")
@admin_required
def saidas():
    return _movimentos("saida", "Saídas de estoque", "saidas")

# ------------------------------------------------------------------ equipe (barbeiros, serviços, usuários)
@app.route("/equipe")
@admin_required
def equipe():
    return render_template("equipe.html", barbeiros=Barbeiro.query.order_by(Barbeiro.nome).all(),
                           servicos=Servico.query.order_by(Servico.nome).all(),
                           usuarios=User.query.order_by(User.nome).all())

MODELOS = {"barbeiro": Barbeiro, "servico": Servico, "usuario": User}

@app.post("/equipe/<tipo>/novo")
@admin_required
def equipe_novo(tipo):
    f = request.form
    if tipo == "barbeiro": x = Barbeiro(nome=f["nome"].strip(), comissao=min(max(dec(f.get("comissao")), 0), 100))
    elif tipo == "servico": x = Servico(nome=f["nome"].strip(), preco=dec(f.get("preco")))
    elif tipo == "usuario":
        email = f["email"].strip().lower()
        if User.query.filter_by(email=email).first() or len(f["senha"]) < 6:
            flash("E-mail já usado ou senha com menos de 6 caracteres.", "erro")
            return redirect(url_for("equipe"))
        x = User(nome=f["nome"].strip(), email=email, senha_hash=generate_password_hash(f["senha"]),
                 perfil="admin" if f.get("perfil") == "admin" else "vendedor")
    else: abort(404)
    db.session.add(x); db.session.commit(); flash("Cadastro criado.", "ok")
    return redirect(url_for("equipe"))

@app.post("/equipe/<tipo>/<int:xid>/alternar")
@admin_required
def equipe_alternar(tipo, xid):
    if tipo not in MODELOS: abort(404)
    x = db.get_or_404(MODELOS[tipo], xid)
    if tipo == "usuario" and x.id == current_user.id:
        flash("Você não pode desativar o próprio usuário.", "erro")
    else:
        x.ativo = not x.ativo; db.session.commit()
    return redirect(url_for("equipe"))

# ------------------------------------------------------------------ PDV e vendas
@app.route("/pdv")
@login_required
def pdv():
    catalogo = {
        "produtos": [dict(id=p.id, nome=p.nome, preco=float(p.preco_venda), estoque=p.estoque,
                          categoria=p.categoria or "", codigo=p.codigo_barras or "") for p in
                     Produto.query.filter(Produto.ativo, Produto.estoque > 0).order_by(Produto.nome)],
        "servicos": [dict(id=s.id, nome=s.nome, preco=float(s.preco)) for s in
                     Servico.query.filter_by(ativo=True).order_by(Servico.nome)]}
    return render_template("pdv.html", catalogo=catalogo, caixa_aberto=caixa_aberto() is not None,
                           barbeiros=Barbeiro.query.filter_by(ativo=True).order_by(Barbeiro.nome).all(),
                           vendedor_padrao=current_user.vendedor_id,
                           clientes=Cliente.query.filter_by(ativo=True).order_by(Cliente.nome).limit(1000).all())

@app.post("/pdv/finalizar")
@login_required
def pdv_finalizar():
    d = request.get_json(force=True, silent=True) or {}
    itens = d.get("itens") or []
    if not itens:
        return jsonify(erro="Carrinho vazio."), 400
    caixa = caixa_aberto()
    if not caixa:
        return jsonify(erro="Abra o caixa antes de vender (menu Caixa)."), 400
    status = d.get("status") if d.get("status") in ("paga", "pendente") else "paga"
    forma = d.get("forma") if d.get("forma") in ("dinheiro", "pix", "debito", "credito") else "dinheiro"
    if Barbeiro.query.filter_by(ativo=True).count() and not to_int(d.get("barbeiro_id")):
        return jsonify(erro="Selecione o vendedor da venda."), 400
    if status == "pendente" and not db.session.get(Cliente, to_int(d.get("cliente_id"))):
        return jsonify(erro="Selecione o cliente para registrar uma venda pendente (a receber)."), 400
    try:
        cli = db.session.get(Cliente, to_int(d.get("cliente_id")))
        venc = None
        if status == "pendente" and d.get("vencimento"):
            try:
                venc = date.fromisoformat(d["vencimento"])
            except ValueError:
                raise ValueError("Data de vencimento inválida.")
        venda = Venda(barbeiro_id=to_int(d.get("barbeiro_id")) or None, user_id=current_user.id,
                      status=status, forma_pagamento=forma, caixa_id=caixa.id,
                      cliente_id=cli.id if cli else None, vencimento=venc)
        db.session.add(venda); db.session.flush()
        total = Decimal(0)
        for it in itens:
            q = to_int(it.get("qtd"))
            if q < 1: raise ValueError("Quantidade inválida.")
            if it.get("tipo") == "produto":
                p = db.session.get(Produto, to_int(it.get("id")))
                if not p or not p.ativo: raise ValueError("Produto inválido.")
                mover(p, "saida", -q, f"Venda #{venda.id}", venda.id)
                venda.itens.append(ItemVenda(tipo="produto", produto_id=p.id, descricao=p.nome,
                                             qtd=q, valor_unit=p.preco_venda, custo_unit=p.custo))
                total += p.preco_venda * q
            elif it.get("tipo") == "servico":
                if not venda.barbeiro_id: raise ValueError("Selecione o barbeiro para registrar serviços.")
                s = db.session.get(Servico, to_int(it.get("id")))
                if not s or not s.ativo: raise ValueError("Serviço inválido.")
                venda.itens.append(ItemVenda(tipo="servico", servico_id=s.id, descricao=s.nome,
                                             qtd=q, valor_unit=s.preco))
                total += s.preco * q
            else:
                raise ValueError("Item inválido.")
        desconto = dec(d.get("desconto"))
        if desconto < 0 or desconto > total:
            raise ValueError("Desconto inválido.")
        venda.desconto = desconto
        venda.total = total - desconto
        troco = Decimal(0)
        recebido = dec(d.get("recebido"))
        if forma == "dinheiro" and status == "paga" and recebido > 0:
            if recebido < venda.total:
                raise ValueError("Valor recebido menor que o total.")
            venda.valor_recebido = recebido
            troco = recebido - venda.total
        db.session.commit()
        return jsonify(ok=True, id=venda.id, total=float(venda.total), troco=float(troco))
    except ValueError as e:
        db.session.rollback()
        return jsonify(erro=str(e)), 400

@app.route("/vendas")
@login_required
def vendas():
    de, ate, ini, fim = periodo()
    q = Venda.query.filter(Venda.criado_em >= ini, Venda.criado_em < fim)
    if not current_user.is_admin:
        q = q.filter_by(user_id=current_user.id)
    return render_template("vendas.html", itens=q.order_by(Venda.id.desc()).limit(300).all(), de=de, ate=ate)

@app.post("/vendas/<int:vid>/pagar")
@login_required
def venda_pagar(vid):
    v = db.get_or_404(Venda, vid)
    cx = caixa_aberto()
    if v.status == "pendente" and (current_user.is_admin or v.user_id == current_user.id):
        if not cx:
            flash("Abra o caixa para receber esta venda.", "erro")
        else:
            if request.form.get("forma") in FORMAS:
                v.forma_pagamento = request.form["forma"]
            v.status = "paga"; v.caixa_id = cx.id; db.session.commit(); flash("Venda marcada como paga.", "ok")
    return voltar("vendas")

@app.post("/vendas/<int:vid>/cancelar")
@admin_required
def venda_cancelar(vid):
    v = db.get_or_404(Venda, vid)
    if v.status != "cancelada":
        for it in v.itens:
            if it.tipo == "produto":
                mover(db.session.get(Produto, it.produto_id), "entrada", it.qtd,
                      f"Cancelamento da venda #{v.id}", v.id)
        v.status = "cancelada"; db.session.commit(); flash("Venda cancelada e estoque devolvido.", "ok")
    return redirect(url_for("vendas"))

# ------------------------------------------------------------------ relatórios
@app.route("/relatorios/<tipo>")
@admin_required
def relatorio(tipo):
    de, ate, ini, fim = periodo()
    filtro_data = tipo in ("movimentacao", "vendas", "comissoes", "lucro", "lucro_vendedor", "abc", "giro")
    if tipo == "estoque":
        titulo = "Estoque atual"
        cab = ["Produto", "Categoria", "Fornecedor", "Qtd", "Reposição", "Custo", "Valor em estoque (custo)"]
        ps = Produto.query.filter_by(ativo=True).order_by(Produto.nome).all()
        linhas = [[p.nome, p.categoria or "", p.fornecedor.nome if p.fornecedor else "", p.estoque,
                   p.ponto_reposicao, brl(p.custo), brl(p.custo * p.estoque)] for p in ps]
        resumo = f"Valor total em estoque: {brl(sum(p.custo * p.estoque for p in ps))}"
    elif tipo == "baixo":
        titulo = "Produtos com estoque baixo"
        cab = ["Produto", "Fornecedor", "Telefone", "Qtd", "Reposição", "Sugestão de compra"]
        ps = Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao)\
            .order_by(Produto.estoque).all()
        linhas = [[p.nome, p.fornecedor.nome if p.fornecedor else "", p.fornecedor.telefone if p.fornecedor else "",
                   p.estoque, p.ponto_reposicao, max(p.ponto_reposicao * 2 - p.estoque, 1)] for p in ps]
        resumo = f"{len(ps)} produto(s) abaixo do ponto de reposição"
    elif tipo == "movimentacao":
        titulo = "Movimentação de estoque"
        cab = ["Data", "Produto", "Tipo", "Variação", "Saldo", "Motivo", "Usuário"]
        ms = Movimentacao.query.filter(Movimentacao.criado_em >= ini, Movimentacao.criado_em < fim)\
            .order_by(Movimentacao.id.desc()).all()
        linhas = [[fmt_dt(m.criado_em), m.produto.nome, m.tipo, f"{m.quantidade:+d}", m.saldo_apos,
                   m.motivo or "", m.user.nome if m.user else ""] for m in ms]
        resumo = f"{len(ms)} movimentação(ões) no período"
    elif tipo == "vendas":
        titulo = "Vendas"
        cab = ["Nº", "Data", "Vendedor", "Itens", "Pagamento", "Status", "Desconto", "Total"]
        vs = Venda.query.filter(Venda.criado_em >= ini, Venda.criado_em < fim)\
            .order_by(Venda.id.desc()).all()
        linhas = [[v.id, fmt_dt(v.criado_em), v.barbeiro.nome if v.barbeiro else "—",
                   ", ".join(f"{i.qtd}x {i.descricao}" for i in v.itens), v.forma_pagamento,
                   v.status, brl(v.desconto), brl(v.total)] for v in vs]
        ok = [v for v in vs if v.status != "cancelada"]
        resumo = f"Total (exceto canceladas): {brl(sum(v.total for v in ok))} em {len(ok)} venda(s)"
    elif tipo == "comissoes":
        titulo = "Comissão por vendedor"
        cab = ["Vendedor", "Vendas", "Total vendido", "Comissão %", "Comissão (R$)"]
        vs = Venda.query.filter(Venda.criado_em >= ini, Venda.criado_em < fim, Venda.status == "paga").all()
        acc = {}
        for v in vs:
            if not v.barbeiro:
                continue
            a = acc.setdefault(v.barbeiro_id, dict(b=v.barbeiro, n=0, t=Decimal(0)))
            a["n"] += 1
            a["t"] += v.total
        for dv in Devolucao.query.filter(Devolucao.criado_em >= ini, Devolucao.criado_em < fim).all():
            vv = dv.venda
            if vv and vv.barbeiro:
                a = acc.setdefault(vv.barbeiro_id, dict(b=vv.barbeiro, n=0, t=Decimal(0)))
                a["t"] -= dv.valor
        linhas, tot = [], Decimal(0)
        for a in sorted(acc.values(), key=lambda x: -x["t"]):
            pct = Decimal(a["b"].comissao or 0)
            com = (a["t"] * pct / 100).quantize(Decimal("0.01"))
            tot += com
            linhas.append([a["b"].nome, a["n"], brl(a["t"]), f"{pct}%", brl(com)])
        resumo = f"Total de comissões: {brl(tot)} (vendas pagas; comissão sobre o total vendido, já com desconto e descontadas as devoluções)"
    elif tipo in ("lucro", "lucro_vendedor"):
        prod, vend = calc_lucro(ini, fim)
        def pct(l, r):
            return f"{(l / r * 100):.1f}%" if r else "—"
        if tipo == "lucro":
            titulo = "Lucro por produto"; cab = ["Produto", "Qtd vendida", "Receita", "Custo", "Lucro", "Margem"]
            fonte = [(n, d["q"], d["r"], d["c"]) for n, d in prod.items()]
        else:
            titulo = "Lucro por vendedor"; cab = ["Vendedor", "Vendas", "Receita", "Custo", "Lucro", "Margem"]
            fonte = [(d["nome"], d["n"], d["r"], d["c"]) for d in vend.values()]
        fonte.sort(key=lambda x: x[2] - x[3], reverse=True)
        linhas = [[n, q, brl(r), brl(c), brl(r - c), pct(r - c, r)] for n, q, r, c in fonte]
        rec = sum((x[2] for x in fonte), Decimal(0)); cst = sum((x[3] for x in fonte), Decimal(0))
        resumo = (f"Receita {brl(rec)} · Custo {brl(cst)} · Lucro bruto {brl(rec - cst)} "
                  f"(margem {pct(rec - cst, rec)}) — vendas pagas, com descontos e devoluções")
    elif tipo == "abc":
        titulo = "Curva ABC de produtos (por receita)"
        cab = ["Classe", "Produto", "Qtd vendida", "Receita", "% da receita", "% acumulado"]
        prod, _ = calc_lucro(ini, fim)
        itens = sorted(((n, d["q"], d["r"]) for n, d in prod.items() if d["r"] > 0), key=lambda x: -x[2])
        total = sum((x[2] for x in itens), Decimal(0)); acc = Decimal(0); linhas = []; cont = {"A": 0, "B": 0, "C": 0}
        for n, q, r in itens:
            antes = acc / total * 100
            acc += r
            cl = "A" if antes < 80 else ("B" if antes < 95 else "C")
            cont[cl] += 1
            linhas.append([cl, n, q, brl(r), f"{(r / total * 100):.1f}%", f"{(acc / total * 100):.1f}%"])
        resumo = f"Classe A: {cont['A']} produto(s) (≈80% da receita) · B: {cont['B']} · C: {cont['C']} — receita líquida no período"
    elif tipo == "giro":
        titulo = "Giro e cobertura de estoque"
        cab = ["Produto", "Estoque", "Vendido no período", "Cobertura (dias)", "Situação", "Valor em estoque (custo)"]
        vend_q = {r[0]: r[1] for r in db.session.query(ItemVenda.produto_id, func.sum(ItemVenda.qtd))
                  .join(Venda, Venda.id == ItemVenda.venda_id)
                  .filter(ItemVenda.tipo == "produto", Venda.status == "paga", Venda.criado_em >= ini, Venda.criado_em < fim)
                  .group_by(ItemVenda.produto_id).all()}
        dev_q = {r[0]: r[1] for r in db.session.query(ItemDevolucao.produto_id, func.sum(ItemDevolucao.qtd))
                 .join(Devolucao, Devolucao.id == ItemDevolucao.devolucao_id)
                 .filter(Devolucao.criado_em >= ini, Devolucao.criado_em < fim)
                 .group_by(ItemDevolucao.produto_id).all()}
        dias = max((fim - ini).days, 1); regs = []; parados = 0; parado_val = Decimal(0)
        for p in Produto.query.filter_by(ativo=True).all():
            v = max(int(vend_q.get(p.id, 0) or 0) - int(dev_q.get(p.id, 0) or 0), 0)
            cob = (p.estoque / (v / dias)) if v > 0 else None
            if v == 0 and p.estoque == 0: sit = "Sem estoque e sem vendas"
            elif v == 0: sit = "Parado"; parados += 1; parado_val += p.custo * p.estoque
            elif cob < 15: sit = "Acabando"
            elif cob > 90: sit = "Lento"
            else: sit = "Saudável"
            regs.append((cob if cob is not None else 10 ** 9, p, v, cob, sit))
        regs.sort(key=lambda x: x[0])
        linhas = [[p.nome, p.estoque, v, f"{cob:.0f}" if cob is not None else "—", sit, brl(p.custo * p.estoque)]
                  for _, p, v, cob, sit in regs]
        resumo = f"{parados} produto(s) parado(s), com {brl(parado_val)} (custo) em estoque — análise de {dias} dia(s)"
    else:
        abort(404)
    if request.args.get("csv"):
        out = io.StringIO(); w = csv.writer(out, delimiter=";"); w.writerow(cab); w.writerows(linhas)
        return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={tipo}.csv"})
    return render_template("relatorio.html", tipo=tipo, titulo=titulo, cab=cab, linhas=linhas,
                           resumo=resumo, filtro_data=filtro_data, de=de, ate=ate)

# ------------------------------------------------------------------ caixa
@app.route("/caixa", endpoint="caixa")
@login_required
def caixa_view():
    atual = caixa_aberto()
    hist = Caixa.query.filter_by(status="fechado").order_by(Caixa.id.desc()).limit(20).all()
    return render_template("caixa.html", atual=atual, r=resumo_caixa(atual) if atual else None, hist=hist)

@app.post("/caixa/abrir")
@login_required
def caixa_abrir():
    if caixa_aberto():
        flash("Já existe um caixa aberto.", "erro")
    else:
        db.session.add(Caixa(user_id=current_user.id, valor_inicial=max(dec(request.form.get("inicial")), 0)))
        db.session.commit(); flash("Caixa aberto. Boas vendas!", "ok")
    return redirect(url_for("caixa"))

@app.post("/caixa/mov")
@login_required
def caixa_mov():
    c = caixa_aberto()
    tipo, valor = request.form.get("tipo"), dec(request.form.get("valor"))
    if not c:
        flash("Abra o caixa primeiro.", "erro")
    elif tipo not in ("sangria", "suprimento") or valor <= 0:
        flash("Informe o tipo e um valor maior que zero.", "erro")
    elif tipo == "sangria" and valor > resumo_caixa(c)["esperado"]:
        flash("A sangria é maior que o dinheiro disponível no caixa.", "erro")
    else:
        db.session.add(CaixaMov(caixa_id=c.id, tipo=tipo, valor=valor, user_id=current_user.id,
                                motivo=request.form.get("motivo", "").strip()[:200] or None))
        db.session.commit(); flash("Movimentação de caixa registrada.", "ok")
    return redirect(url_for("caixa"))

@app.post("/caixa/fechar")
@login_required
def caixa_fechar():
    c = caixa_aberto()
    if not c:
        flash("Não há caixa aberto.", "erro"); return redirect(url_for("caixa"))
    if not request.form.get("contado", "").strip():
        flash("Informe o valor contado em dinheiro.", "erro"); return redirect(url_for("caixa"))
    r = resumo_caixa(c); contado = dec(request.form.get("contado"))
    c.valor_contado, c.esperado, c.diferenca, c.total_vendas = contado, r["esperado"], contado - r["esperado"], r["total"]
    c.observacao = request.form.get("obs", "").strip()[:255] or None
    c.status, c.fechado_em, c.fechado_por_id = "fechado", datetime.now(), current_user.id
    db.session.commit(); flash("Caixa fechado.", "ok")
    return redirect(url_for("caixa_detalhe", cid=c.id))

@app.route("/caixa/<int:cid>")
@login_required
def caixa_detalhe(cid):
    c = db.get_or_404(Caixa, cid)
    return render_template("caixa_detalhe.html", c=c, r=resumo_caixa(c), loja=os.getenv("LOJA_NOME", "BarberStore"))

# ------------------------------------------------------------------ clientes
@app.route("/clientes")
@login_required
def clientes():
    q = request.args.get("q", "").strip()
    qs = Cliente.query.filter_by(ativo=True)
    if q:
        qs = qs.filter(db.or_(Cliente.nome.like(f"%{q}%"), Cliente.telefone.like(f"%{q}%")))
    stats = {r[0]: r for r in db.session.query(Venda.cliente_id, func.count(Venda.id), func.sum(Venda.total),
             func.max(Venda.criado_em)).filter(Venda.cliente_id.isnot(None), Venda.status != "cancelada")
             .group_by(Venda.cliente_id).all()}
    edit = db.session.get(Cliente, to_int(request.args.get("editar")))
    return render_template("clientes.html", itens=qs.order_by(Cliente.nome).limit(500).all(), stats=stats, q=q, edit=edit)

@app.post("/clientes/salvar")
@login_required
def cliente_salvar():
    f = request.form
    c = db.session.get(Cliente, to_int(f.get("id"))) or Cliente()
    nome = f.get("nome", "").strip()
    if not nome:
        flash("Informe o nome do cliente.", "erro"); return redirect(url_for("clientes"))
    c.nome = nome; c.telefone = f.get("telefone", "").strip() or None
    c.email = f.get("email", "").strip() or None; c.observacao = f.get("observacao")
    db.session.add(c); db.session.commit(); flash("Cliente salvo.", "ok")
    return redirect(url_for("clientes"))

@app.post("/clientes/rapido")
@login_required
def cliente_rapido():
    d = request.get_json(force=True, silent=True) or {}
    nome = (d.get("nome") or "").strip()
    if not nome:
        return jsonify(erro="Informe o nome."), 400
    c = Cliente(nome=nome[:150], telefone=(d.get("telefone") or "").strip()[:30] or None)
    db.session.add(c); db.session.commit()
    return jsonify(id=c.id, nome=c.nome, telefone=c.telefone or "")

@app.post("/clientes/<int:cid>/excluir")
@admin_required
def cliente_excluir(cid):
    db.get_or_404(Cliente, cid).ativo = False
    db.session.commit(); flash("Cliente removido da lista (histórico preservado).", "ok")
    return redirect(url_for("clientes"))

@app.route("/clientes/<int:cid>")
@login_required
def cliente_detalhe(cid):
    c = db.get_or_404(Cliente, cid)
    vs = Venda.query.filter_by(cliente_id=cid).order_by(Venda.id.desc()).all()
    ok = [v for v in vs if v.status != "cancelada"]
    total = sum((v.total for v in ok), Decimal(0))
    fav = Counter(v.barbeiro.nome for v in ok if v.barbeiro).most_common(1)
    return render_template("cliente_detalhe.html", c=c, vendas=vs, n=len(ok), total=total,
                           ticket=(total / len(ok)) if ok else Decimal(0),
                           ultima=max((v.criado_em for v in ok), default=None), fav=fav[0][0] if fav else None)

# ------------------------------------------------------------------ etiquetas
@app.route("/etiquetas")
@admin_required
def etiquetas():
    return render_template("etiquetas.html", itens=Produto.query.filter_by(ativo=True).order_by(Produto.nome).all())

@app.post("/etiquetas/gerar-codigos")
@admin_required
def gerar_codigos():
    n = 0
    for p in Produto.query.filter(Produto.ativo, db.or_(Produto.codigo_barras.is_(None), Produto.codigo_barras == "")).all():
        p.codigo_barras = codigo_interno(p.id); n += 1
    db.session.commit(); flash(f"{n} código(s) interno(s) gerado(s).", "ok")
    return redirect(url_for("etiquetas"))

@app.route("/etiquetas/imprimir")
@admin_required
def etiquetas_imprimir():
    ids = [to_int(i) for i in request.args.getlist("ids")]
    copias = min(max(to_int(request.args.get("copias"), 1), 1), 50)
    itens = [p for p in Produto.query.filter(Produto.id.in_(ids)).order_by(Produto.nome).all() if p.codigo_barras]
    agora = datetime.now()
    for p in itens:
        p.etiqueta_em = agora
    db.session.commit()
    return render_template("etiquetas_print.html", itens=itens, copias=copias, loja=os.getenv("LOJA_NOME", "BarberStore"))

# ------------------------------------------------------------------ devoluções e trocas
@app.route("/vendas/<int:vid>/devolver", methods=["GET", "POST"])
@login_required
def devolver(vid):
    v = db.get_or_404(Venda, vid)
    if not current_user.is_admin and v.user_id != current_user.id:
        abort(403)
    if v.status != "paga":
        flash("Só é possível devolver itens de vendas pagas.", "erro"); return redirect(url_for("vendas"))
    itens = [(i, devolvido(i.id)) for i in v.itens if i.tipo == "produto"]
    if request.method == "POST":
        f = request.form; forma = f.get("forma")
        if forma not in FORMAS + ("troca",):
            flash("Escolha o tipo de devolução.", "erro"); return redirect(url_for("devolver", vid=vid))
        sub = sum((i.valor_unit * i.qtd for i in v.itens), Decimal(0))
        fator = (v.total / sub) if sub else Decimal(1)  # rateia o desconto da venda
        volta = f.get("estoque") == "1"
        d = Devolucao(venda_id=v.id, user_id=current_user.id, forma=forma, motivo=f.get("motivo", "").strip()[:200] or None)
        total = Decimal(0)
        try:
            for i, ja in itens:
                q = to_int(f.get(f"qtd_{i.id}"))
                if q <= 0:
                    continue
                if q > i.qtd - ja:
                    raise ValueError(f"Quantidade acima do disponível para {i.descricao}.")
                val = (i.valor_unit * q * fator).quantize(Decimal("0.01"))
                d.itens.append(ItemDevolucao(item_venda_id=i.id, produto_id=i.produto_id, descricao=i.descricao,
                                             qtd=q, valor=val, voltou_estoque=volta))
                total += val
                if volta:
                    mover(db.session.get(Produto, i.produto_id), "entrada", q, f"Devolução da venda #{v.id}", v.id)
            if total <= 0:
                raise ValueError("Informe a quantidade de pelo menos um item.")
            d.valor = total
            if forma != "troca":
                cx = caixa_aberto()
                if not cx:
                    raise ValueError("Abra o caixa para registrar um reembolso.")
                if forma == "dinheiro" and total > resumo_caixa(cx)["esperado"]:
                    raise ValueError("Não há dinheiro suficiente no caixa para este reembolso.")
                d.caixa_id = cx.id
            db.session.add(d); db.session.commit()
        except ValueError as e:
            db.session.rollback(); flash(str(e), "erro"); return redirect(url_for("devolver", vid=vid))
        if forma == "troca":
            flash(f"Troca registrada: crédito de {brl(total)}. Faça a nova venda no PDV usando este valor como desconto.", "ok")
        else:
            flash(f"Devolução registrada. Reembolso de {brl(total)} ({forma}).", "ok")
        return redirect(url_for("devolucoes"))
    return render_template("devolver.html", v=v, itens=itens)

@app.route("/devolucoes")
@login_required
def devolucoes():
    de, ate, ini, fim = periodo()
    q = Devolucao.query.filter(Devolucao.criado_em >= ini, Devolucao.criado_em < fim)
    if not current_user.is_admin:
        q = q.filter_by(user_id=current_user.id)
    return render_template("devolucoes.html", itens=q.order_by(Devolucao.id.desc()).limit(300).all(), de=de, ate=ate)

# ------------------------------------------------------------------ contas a pagar / a receber
@app.route("/contas")
@admin_required
def contas():
    aba = "receber" if request.args.get("aba") == "receber" else "pagar"
    filtro = request.args.get("filtro", "abertas"); hoje = date.today()
    q = ContaPagar.query
    if filtro == "abertas": q = q.filter_by(status="aberta")
    elif filtro == "vencidas": q = q.filter(ContaPagar.status == "aberta", ContaPagar.vencimento < hoje)
    elif filtro == "pagas": q = q.filter_by(status="paga")
    pagar = q.order_by(ContaPagar.vencimento).limit(500).all()
    receber = Venda.query.filter_by(status="pendente").order_by(Venda.vencimento.is_(None), Venda.vencimento, Venda.id).all()
    return render_template("contas.html", aba=aba, filtro=filtro, hoje=hoje, pagar=pagar, receber=receber,
                           total_pagar=sum((c.valor for c in pagar if c.status == "aberta"), Decimal(0)),
                           total_receber=sum((v.total for v in receber), Decimal(0)),
                           fornecedores=Fornecedor.query.filter_by(ativo=True).order_by(Fornecedor.nome).all())

@app.post("/contas/pagar/nova")
@admin_required
def conta_nova():
    f = request.form; desc = f.get("descricao", "").strip(); valor = dec(f.get("valor"))
    try:
        venc = date.fromisoformat(f.get("vencimento", ""))
    except ValueError:
        flash("Informe a data de vencimento.", "erro"); return redirect(url_for("contas"))
    if not desc or valor <= 0:
        flash("Informe a descrição e um valor maior que zero.", "erro"); return redirect(url_for("contas"))
    n = min(max(to_int(f.get("parcelas"), 1), 1), 24)
    parte = (valor / n).quantize(Decimal("0.01")); resto = valor - parte * n
    for i in range(n):
        db.session.add(ContaPagar(fornecedor_id=to_int(f.get("fornecedor_id")) or None,
                                  descricao=desc + (f" ({i + 1}/{n})" if n > 1 else ""),
                                  valor=parte + (resto if i == n - 1 else 0), vencimento=add_months(venc, i)))
    db.session.commit(); flash(f"{n} conta(s) a pagar cadastrada(s).", "ok")
    return redirect(url_for("contas", aba="pagar"))

@app.post("/contas/pagar/<int:cid>/baixa")
@admin_required
def conta_baixa(cid):
    c = db.get_or_404(ContaPagar, cid)
    if c.status == "aberta":
        if request.form.get("caixa") == "1":
            cx = caixa_aberto()
            if not cx:
                flash("Abra o caixa para retirar o pagamento do caixa.", "erro"); return redirect(url_for("contas"))
            if c.valor > resumo_caixa(cx)["esperado"]:
                flash("Não há dinheiro suficiente no caixa.", "erro"); return redirect(url_for("contas"))
            db.session.add(CaixaMov(caixa_id=cx.id, tipo="sangria", valor=c.valor, user_id=current_user.id,
                                    motivo=f"Pagamento: {c.descricao}"[:200]))
        c.status = "paga"; c.pago_em = datetime.now(); db.session.commit(); flash("Conta marcada como paga.", "ok")
    return redirect(url_for("contas", aba="pagar"))

@app.post("/contas/pagar/<int:cid>/excluir")
@admin_required
def conta_excluir(cid):
    c = db.get_or_404(ContaPagar, cid)
    if c.status == "aberta":
        db.session.delete(c); db.session.commit(); flash("Conta excluída.", "ok")
    return redirect(url_for("contas", aba="pagar"))

# ------------------------------------------------------------------ alertas de estoque
@app.post("/alertas/enviar")
@admin_required
def alerta_enviar():
    ps = Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao).order_by(Produto.estoque).all()
    if not ps:
        flash("Nenhum produto com estoque baixo no momento.", "ok")
    else:
        ok, msg = enviar_email(f"Estoque baixo - {loja_nome()}", texto_baixo(ps))
        flash("E-mail de alerta enviado." if ok else f"Não foi possível enviar: {msg}", "ok" if ok else "erro")
    return redirect(url_for("dashboard"))

# ------------------------------------------------------------------ metas de vendas
def mes_limites(mes):
    try:
        y, m = map(int, str(mes).split("-")); ini = date(y, m, 1)
    except (ValueError, TypeError):
        ini = date.today().replace(day=1)
    return ini, add_months(ini, 1)

def vendido_periodo(ini_d, fim_d):
    a = datetime.combine(ini_d, datetime.min.time()); b = datetime.combine(fim_d, datetime.min.time())
    por = {}
    for v in Venda.query.filter(Venda.criado_em >= a, Venda.criado_em < b, Venda.status == "paga").all():
        por[v.barbeiro_id] = por.get(v.barbeiro_id, Decimal(0)) + v.total
    for d in Devolucao.query.filter(Devolucao.criado_em >= a, Devolucao.criado_em < b).all():
        k = d.venda.barbeiro_id if d.venda else None
        por[k] = por.get(k, Decimal(0)) - d.valor
    return por

def progresso(meta, vendido, dias_rest=0):
    meta = Decimal(meta or 0); falta = max(meta - vendido, Decimal(0))
    return dict(meta=meta, vendido=vendido, pct=float(vendido / meta * 100) if meta > 0 else 0, falta=falta,
                ritmo=(falta / dias_rest) if dias_rest > 0 and falta > 0 else None)

@app.route("/metas")
@admin_required
def metas():
    ini, fim = mes_limites(request.args.get("mes")); mes = ini.strftime("%Y-%m"); hoje = date.today()
    dias_rest = (fim - max(hoje, ini)).days if hoje < fim else 0
    por = vendido_periodo(ini, fim)
    valores = {m.barbeiro_id: m.valor for m in Meta.query.filter_by(mes=mes).all()}
    linhas = [dict(id=None, nome="Loja (total)", **progresso(valores.get(None), sum(por.values(), Decimal(0)), dias_rest))]
    for b in Barbeiro.query.filter_by(ativo=True).order_by(Barbeiro.nome).all():
        linhas.append(dict(id=b.id, nome=b.nome, **progresso(valores.get(b.id), por.get(b.id, Decimal(0)), dias_rest)))
    return render_template("metas.html", mes=mes, linhas=linhas, dias_rest=dias_rest)

@app.post("/metas/salvar")
@admin_required
def metas_salvar():
    ini, _ = mes_limites(request.form.get("mes")); mes = ini.strftime("%Y-%m")
    for k, v in request.form.items():
        if k == "meta_loja": bid = None
        elif k.startswith("meta_"): bid = to_int(k[5:])
        else: continue
        valor = dec(v) if str(v).strip() else Decimal(0)
        m = Meta.query.filter_by(mes=mes, barbeiro_id=bid).first()
        if valor > 0:
            m = m or Meta(mes=mes, barbeiro_id=bid); m.valor = valor; db.session.add(m)
        elif m:
            db.session.delete(m)
    db.session.commit(); flash("Metas salvas.", "ok")
    return redirect(url_for("metas", mes=mes))

# ------------------------------------------------------------------ catálogo online (público)
def wa_loja():
    return "".join(ch for ch in (os.getenv("CATALOGO_WHATSAPP") or os.getenv("ALERTA_WHATSAPP", "")) if ch.isdigit())

@app.route("/catalogo")
def catalogo():
    q = request.args.get("q", "").strip(); cat = request.args.get("cat", "")
    qs = Produto.query.filter(Produto.ativo == True, Produto.publico == True)
    cats = [c[0] for c in qs.with_entities(Produto.categoria).filter(Produto.categoria.isnot(None)).distinct().order_by(Produto.categoria)]
    if q: qs = qs.filter(Produto.nome.like(f"%{q}%"))
    if cat: qs = qs.filter(Produto.categoria == cat)
    return render_template("catalogo.html", itens=qs.order_by(Produto.nome).all(), cats=cats, q=q, cat=cat, loja=loja_nome())

@app.post("/catalogo/pedido")
def catalogo_pedido():
    d = request.get_json(force=True, silent=True) or {}
    if d.get("site"):  # campo-armadilha contra robôs
        return jsonify(ok=True)
    nome = (d.get("nome") or "").strip()[:150]; tel = "".join(ch for ch in str(d.get("telefone") or "") if ch.isdigit())[:20]
    if not nome or len(tel) < 10:
        return jsonify(erro="Informe seu nome e seu WhatsApp com DDD."), 400
    itens, total = [], Decimal(0)
    for it in (d.get("itens") or [])[:50]:
        p = db.session.get(Produto, to_int(it.get("id"))); q = min(max(to_int(it.get("qtd")), 0), 99)
        if not p or not p.ativo or not p.publico or q <= 0 or p.estoque <= 0:
            continue
        q = min(q, p.estoque)
        itens.append(dict(id=p.id, nome=p.nome, qtd=q, preco=str(p.preco_venda))); total += p.preco_venda * q
    if not itens:
        return jsonify(erro="Nenhum item disponível no pedido."), 400
    obs = (d.get("obs") or "").strip()[:300] or None
    po = PedidoOnline(nome=nome, telefone=tel, itens_json=json.dumps(itens), total=total, obs=obs)
    db.session.add(po); db.session.commit()
    texto = (f"Olá! Pedido #{po.id} pelo catálogo - {loja_nome()}\nCliente: {nome} ({tel})\n"
             + "\n".join(f"- {i['qtd']}x {i['nome']}" for i in itens) + f"\nTotal: {brl(total)}" + (f"\nObs.: {obs}" if obs else ""))
    num = wa_loja()
    return jsonify(ok=True, id=po.id, total=float(total), wa=f"https://wa.me/{num}?text={quote(texto)}" if num else None)

@app.route("/pedidos-online")
@admin_required
def pedidos_online():
    lista = PedidoOnline.query.order_by(PedidoOnline.id.desc()).limit(200).all()
    return render_template("pedidos_online.html", lista=lista, link=url_for("catalogo", _external=True), loja=loja_nome(),
                           wa_ok=bool(wa_loja()), link_app=url_for("app_home", _external=True),
                           vendedores=Barbeiro.query.filter_by(ativo=True).order_by(Barbeiro.nome).all())

@app.template_filter("telwa")
def _telwa(t):
    return tel_wa(t)

@app.template_filter("urlq")
def _urlq(s):
    return quote(str(s))

@app.post("/pedidos-online/<int:pid>/status")
@admin_required
def pedido_online_status(pid):
    po = db.get_or_404(PedidoOnline, pid); novo = request.form.get("status")
    if novo in ("novo", "separando", "pronto", "entregue", "cancelado"):
        po.status = novo; po.atualizado_em = datetime.now(); db.session.commit()
    return redirect(url_for("pedidos_online"))

@app.post("/pedidos-online/<int:pid>/vender")
@admin_required
def pedido_online_vender(pid):
    po = db.get_or_404(PedidoOnline, pid); f = request.form
    if po.venda_id or po.status == "cancelado":
        flash("Este pedido já virou venda ou foi cancelado.", "erro"); return redirect(url_for("pedidos_online"))
    cx = caixa_aberto()
    if not cx:
        flash("Abra o caixa para gerar a venda.", "erro"); return redirect(url_for("pedidos_online"))
    forma = f.get("forma") if f.get("forma") in FORMAS else "dinheiro"
    status = "pendente" if f.get("status") == "pendente" else "paga"
    if status == "pendente" and not po.cliente_id:
        flash("Para venda a receber, o pedido precisa ser de um cliente cadastrado (app).", "erro"); return redirect(url_for("pedidos_online"))
    try:
        venc = date.fromisoformat(f["vencimento"]) if status == "pendente" and f.get("vencimento") else None
        venda = Venda(barbeiro_id=to_int(f.get("vendedor_id")) or current_user.vendedor_id, user_id=current_user.id,
                      status=status, forma_pagamento=forma, caixa_id=cx.id, cliente_id=po.cliente_id, vencimento=venc)
        db.session.add(venda); db.session.flush(); total = Decimal(0)
        for it in po.lista:
            p = db.session.get(Produto, to_int(it.get("id")))
            if not p:
                raise ValueError(f"O produto {it.get('nome')} não existe mais.")
            q = to_int(it.get("qtd")); preco = Decimal(str(it.get("preco")))
            mover(p, "saida", -q, f"Venda #{venda.id} (pedido online #{po.id})", venda.id)
            venda.itens.append(ItemVenda(tipo="produto", produto_id=p.id, descricao=p.nome, qtd=q, valor_unit=preco, custo_unit=p.custo))
            total += preco * q
        venda.total = total; po.venda_id = venda.id; po.atualizado_em = datetime.now()
        db.session.commit()
    except ValueError as e:
        db.session.rollback(); flash(str(e), "erro"); return redirect(url_for("pedidos_online"))
    flash(f"Venda #{venda.id} gerada a partir do pedido #{po.id}.", "ok")
    return redirect(url_for("pedidos_online"))

@app.post("/clientes/<int:cid>/acesso")
@admin_required
def cliente_acesso(cid):
    c = db.get_or_404(Cliente, cid); acao = request.form.get("acao"); senha = request.form.get("senha", "")
    if acao == "senha":
        if len(senha) < 6:
            flash("A senha precisa ter pelo menos 6 caracteres.", "erro")
        else:
            c.senha_hash = generate_password_hash(senha); c.aprovado = True; db.session.commit()
            flash(f"Acesso ao app liberado para {c.nome}.", "ok")
    elif acao == "aprovar":
        if not c.senha_hash:
            flash("Este cliente ainda não tem senha. Defina uma senha.", "erro")
        else:
            c.aprovado = True; db.session.commit(); flash(f"Acesso de {c.nome} aprovado.", "ok")
    elif acao == "bloquear":
        c.aprovado = False; db.session.commit(); flash(f"Acesso de {c.nome} bloqueado.", "ok")
    return redirect(url_for("clientes"))

# ------------------------------------------------------------------ app dos barbeiros (clientes fazem pedidos)
STATUS_PED = {"novo": ("Recebido", "pendente"), "separando": ("Em separação", "pendente"), "pronto": ("Pronto", "paga"),
              "entregue": ("Entregue", "paga"), "atendido": ("Entregue", "paga"), "cancelado": ("Cancelado", "cancelada")}

@app.template_filter("stlabel")
def _stlabel(s):
    return STATUS_PED.get(s, (s, ""))[0]

@app.template_filter("stclass")
def _stclass(s):
    return STATUS_PED.get(s, (s, ""))[1]

def so_digitos(t):
    return "".join(ch for ch in str(t or "") if ch.isdigit())

def achar_cliente(ident):
    ident = (ident or "").strip().lower()
    if "@" in ident:
        return Cliente.query.filter(func.lower(Cliente.email) == ident).first()
    d = so_digitos(ident)
    if len(d) < 10:
        return None
    for c in Cliente.query.filter(Cliente.telefone.isnot(None)).all():
        t = so_digitos(c.telefone)
        if t and (t == d or (len(t) >= 10 and (t.endswith(d) or d.endswith(t)))):
            return c
    return None

def cliente_required(f):
    @wraps(f)
    def w(*a, **k):
        c = db.session.get(Cliente, session.get("cid") or 0)
        if not c or not c.ativo or not c.aprovado or not c.senha_hash:
            session.pop("cid", None)
            return redirect(url_for("app_entrar", next=request.path))
        g.cliente = c
        return f(*a, **k)
    return w

def itens_frequentes(c):
    cont = Counter()
    for po in PedidoOnline.query.filter(PedidoOnline.cliente_id == c.id, PedidoOnline.status != "cancelado")\
            .order_by(PedidoOnline.id.desc()).limit(20).all():
        for i in po.lista:
            cont[to_int(i.get("id"))] += to_int(i.get("qtd"))
    ids = [i for i, _ in cont.most_common(6)]
    prods = {p.id: p for p in Produto.query.filter(Produto.id.in_(ids), Produto.ativo == True, Produto.publico == True,
                                                   Produto.estoque > 0).all()} if ids else {}
    return [prods[i] for i in ids if i in prods]

@app.route("/app/entrar", methods=["GET", "POST"])
def app_entrar():
    if request.method == "POST":
        c = achar_cliente(request.form.get("ident"))
        if not c or not c.ativo or not c.senha_hash or not check_password_hash(c.senha_hash, request.form.get("senha", "")):
            flash("Telefone/e-mail ou senha inválidos.", "erro")
        elif not c.aprovado:
            flash("Seu cadastro ainda está aguardando a aprovação da loja. Avise a loja pelo WhatsApp para agilizar.", "erro")
        else:
            session["cid"] = c.id; session.permanent = True
            c.ultimo_acesso = datetime.now(); db.session.commit()
            prox = request.args.get("next", "")
            return redirect(prox if prox.startswith("/app") and not prox.startswith("//") else url_for("app_home"))
    return render_template("app_login.html")

@app.route("/app/cadastro", methods=["GET", "POST"])
def app_cadastro():
    if request.method == "POST":
        f = request.form
        if f.get("site"):  # campo-armadilha contra robôs
            return redirect(url_for("app_entrar"))
        nome = f.get("nome", "").strip()[:150]; tel = so_digitos(f.get("telefone"))[:20]
        email = f.get("email", "").strip().lower()[:150] or None; senha = f.get("senha", "")
        if not nome or len(tel) < 10:
            flash("Informe o seu nome e o seu WhatsApp com DDD.", "erro")
        elif len(senha) < 6:
            flash("A senha precisa ter pelo menos 6 caracteres.", "erro")
        elif senha != f.get("confirma"):
            flash("A confirmação não confere com a senha.", "erro")
        elif achar_cliente(tel) or (email and achar_cliente(email)):
            flash("Já existe um cadastro com este telefone ou e-mail. Se você já é cliente, peça à loja para liberar o seu acesso.", "erro")
        else:
            db.session.add(Cliente(nome=nome, telefone=tel, email=email, endereco=f.get("endereco", "").strip()[:250] or None,
                                   senha_hash=generate_password_hash(senha), aprovado=False))
            db.session.commit()
            threading.Thread(target=enviar_email, daemon=True, args=(
                f"Novo cadastro no app - {loja_nome()}", f"{nome} ({tel}) pediu acesso ao app. Aprove em Clientes.")).start()
            flash("Cadastro enviado! Assim que a loja aprovar, você poderá entrar e fazer pedidos.", "ok")
            return redirect(url_for("app_entrar"))
    return render_template("app_cadastro.html")

@app.post("/app/sair")
def app_sair():
    session.pop("cid", None)
    return redirect(url_for("app_entrar"))

@app.route("/app/")
@cliente_required
def app_home():
    c = g.cliente; q = request.args.get("q", "").strip(); cat = request.args.get("cat", "")
    base = Produto.query.filter(Produto.ativo == True, Produto.publico == True, Produto.estoque > 0)
    disp = {str(p.id): dict(nome=p.nome, preco=float(p.preco_cliente), max=min(p.estoque, 99)) for p in base.all()}
    cats = [r[0] for r in base.with_entities(Produto.categoria).filter(Produto.categoria.isnot(None)).distinct().order_by(Produto.categoria)]
    qs = base
    if q: qs = qs.filter(Produto.nome.like(f"%{q}%"))
    if cat: qs = qs.filter(Produto.categoria == cat)
    repetir = []
    po = db.session.get(PedidoOnline, to_int(request.args.get("repetir")))
    if po and po.cliente_id == c.id:
        repetir = [dict(id=to_int(i.get("id")), qtd=to_int(i.get("qtd"))) for i in po.lista if str(to_int(i.get("id"))) in disp]
    return render_template("app_catalogo.html", itens=qs.order_by(Produto.nome).all(), cats=cats, q=q, cat=cat, disp=disp,
                           frequentes=itens_frequentes(c) if not q and not cat else [], repetir=repetir,
                           minimo=float(os.getenv("PEDIDO_MINIMO", "0") or 0))

def criar_pedido_do_cliente(c, d):
    """Valida e grava o pedido de um cliente. Retorna (dict, status_http)."""
    entrega = d.get("entrega") if d.get("entrega") in ("retirada", "entrega") else "retirada"
    pagamento = d.get("pagamento") if d.get("pagamento") in ("pix", "dinheiro", "cartao", "combinar") else "combinar"
    endereco = str(d.get("endereco") or "").strip()[:250]
    if entrega == "entrega" and not endereco:
        endereco = c.endereco or ""
    if entrega == "entrega" and not endereco:
        return {"erro": "Informe o endereço de entrega."}, 400
    itens, total, ajustes = [], Decimal(0), []
    for it in (d.get("itens") or [])[:80]:
        p = db.session.get(Produto, to_int(it.get("id"))); q = min(max(to_int(it.get("qtd")), 0), 99)
        if q <= 0:
            continue
        if not p or not p.ativo or not p.publico or p.estoque <= 0:
            ajustes.append(f"{p.nome if p else 'Um produto'}: indisponível, foi retirado do pedido"); continue
        if q > p.estoque:
            ajustes.append(f"{p.nome}: só há {p.estoque} disponível(is)"); q = p.estoque
        itens.append(dict(id=p.id, nome=p.nome, qtd=q, preco=str(p.preco_cliente))); total += p.preco_cliente * q
    if not itens:
        return {"erro": "Nenhum item disponível no pedido."}, 400
    minimo = Decimal(os.getenv("PEDIDO_MINIMO", "0") or 0)
    if total < minimo:
        return {"erro": f"O pedido mínimo é {brl(minimo)}."}, 400
    if entrega == "entrega" and endereco and not c.endereco:
        c.endereco = endereco
    po = PedidoOnline(nome=c.nome, telefone=c.telefone, cliente_id=c.id, itens_json=json.dumps(itens), total=total,
                      obs=str(d.get("obs") or "").strip()[:300] or None, entrega=entrega, endereco=endereco or None,
                      pagamento=pagamento, status="novo")
    db.session.add(po); db.session.commit()
    threading.Thread(target=enviar_email, daemon=True, args=(
        f"Novo pedido #{po.id} - {c.nome}", f"{c.nome} ({c.telefone}) fez o pedido #{po.id}: {brl(total)} ({entrega}). Veja em Pedidos online.")).start()
    return {"ok": True, "id": po.id, "total": float(total), "ajustes": ajustes}, 200

@app.post("/app/pedido")
@cliente_required
def app_pedido_novo():
    resp, code = criar_pedido_do_cliente(g.cliente, request.get_json(force=True, silent=True) or {})
    return jsonify(resp), code

@app.route("/app/pedidos")
@cliente_required
def app_pedidos():
    lista = PedidoOnline.query.filter_by(cliente_id=g.cliente.id).order_by(PedidoOnline.id.desc()).limit(100).all()
    return render_template("app_pedidos.html", lista=lista)

@app.route("/app/pedidos/<int:pid>")
@cliente_required
def app_pedido(pid):
    po = db.get_or_404(PedidoOnline, pid)
    if po.cliente_id != g.cliente.id:
        abort(404)
    num = wa_loja()
    texto = f"Olá! Sobre o meu pedido #{po.id} no app da {loja_nome()}."
    return render_template("app_pedido.html", po=po, novo=request.args.get("novo") == "1",
                           wa=f"https://wa.me/{num}?text={quote(texto)}" if num else None)

@app.post("/app/pedidos/<int:pid>/cancelar")
@cliente_required
def app_pedido_cancelar(pid):
    po = db.get_or_404(PedidoOnline, pid)
    if po.cliente_id != g.cliente.id:
        abort(404)
    if po.status == "novo":
        po.status = "cancelado"; po.atualizado_em = datetime.now(); db.session.commit(); flash("Pedido cancelado.", "ok")
    else:
        flash("Este pedido já está em andamento. Fale com a loja para cancelar.", "erro")
    return redirect(url_for("app_pedido", pid=pid))

@app.route("/app/conta", methods=["GET", "POST"])
@cliente_required
def app_conta():
    c = g.cliente
    if request.method == "POST":
        f = request.form
        if f.get("acao") == "senha":
            if not check_password_hash(c.senha_hash, f.get("atual", "")):
                flash("Senha atual incorreta.", "erro")
            elif len(f.get("nova", "")) < 6 or f.get("nova") != f.get("confirma"):
                flash("A nova senha precisa ter 6+ caracteres e a confirmação deve ser igual.", "erro")
            else:
                c.senha_hash = generate_password_hash(f["nova"]); db.session.commit(); flash("Senha alterada.", "ok")
        else:
            email = f.get("email", "").strip().lower()[:150] or None
            outro = achar_cliente(email) if email else None
            if outro and outro.id != c.id:
                flash("Este e-mail já está em uso por outro cadastro.", "erro")
            else:
                c.nome = f.get("nome", "").strip()[:150] or c.nome; c.email = email
                c.endereco = f.get("endereco", "").strip()[:250] or None
                db.session.commit(); flash("Dados atualizados.", "ok")
        return redirect(url_for("app_conta"))
    return render_template("app_conta.html")

@app.route("/app/manifest.webmanifest")
def app_manifest():
    nome = loja_nome()
    m = {"name": f"{nome} - Pedidos", "short_name": nome[:12], "start_url": "/app/", "scope": "/app/", "display": "standalone",
         "background_color": "#f1f4f9", "theme_color": "#0b63ce", "lang": "pt-BR",
         "icons": [{"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                   {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}
    return Response(json.dumps(m), mimetype="application/manifest+json")

@app.route("/app/sw.js")
def app_sw():
    r = send_from_directory(app.static_folder, "sw.js", mimetype="text/javascript")
    r.headers["Service-Worker-Allowed"] = "/app/"; r.headers["Cache-Control"] = "no-cache"
    return r

@app.route("/app/offline")
def app_offline():
    return render_template("app_offline.html")

# ------------------------------------------------------------------ API do app Flutter (token Bearer)
@app.route("/avisos")
@admin_required
def avisos():
    return render_template("avisos.html", itens=Aviso.query.order_by(Aviso.id.desc()).all(),
                           edit=db.session.get(Aviso, to_int(request.args.get("editar"))))

@app.post("/avisos/salvar")
@admin_required
def aviso_salvar():
    f = request.form; a = db.session.get(Aviso, to_int(f.get("id"))) or Aviso()
    titulo = f.get("titulo", "").strip()[:120]; texto = f.get("texto", "").strip()[:1000]
    if not titulo or not texto:
        flash("Informe o título e o texto do aviso.", "erro"); return redirect(url_for("avisos"))
    a.titulo, a.texto = titulo, texto
    db.session.add(a); db.session.commit(); flash("Aviso salvo.", "ok")
    return redirect(url_for("avisos"))

@app.post("/avisos/<int:aid>/alternar")
@admin_required
def aviso_alternar(aid):
    a = db.get_or_404(Aviso, aid); a.ativo = not a.ativo; db.session.commit()
    return redirect(url_for("avisos"))

@app.post("/avisos/<int:aid>/excluir")
@admin_required
def aviso_excluir(aid):
    db.session.delete(db.get_or_404(Aviso, aid)); db.session.commit(); flash("Aviso excluído.", "ok")
    return redirect(url_for("avisos"))

@app.before_request
def api_preflight():
    # responde direto ao "preflight" do navegador (OPTIONS) nas rotas da API
    if request.method == "OPTIONS" and request.path.startswith("/api/") and os.getenv("API_CORS", "1") != "0":
        return "", 204

@app.after_request
def cors_api(resp):
    # permite testar o app Flutter no navegador (Chrome); a API usa token Bearer, não cookies. Desative com API_CORS=0.
    if (request.path.startswith("/api/") or request.path.startswith("/static/uploads/")) and os.getenv("API_CORS", "1") != "0":
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp

from itsdangerous import URLSafeTimedSerializer, BadSignature

def _ser():
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="api-cliente-v1")

def gerar_token(c):
    # o trecho do hash da senha invalida o token quando a senha muda
    return _ser().dumps({"c": c.id, "h": (c.senha_hash or "")[-10:]})

def api_cliente_required(f):
    @wraps(f)
    def w(*a, **k):
        h = request.headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            return jsonify(erro="Não autenticado."), 401
        try:
            d = _ser().loads(h[7:], max_age=90 * 86400)
        except BadSignature:
            return jsonify(erro="Sessão expirada. Entre novamente."), 401
        c = db.session.get(Cliente, to_int(d.get("c")))
        if not c or not c.ativo or not c.aprovado or not c.senha_hash or c.senha_hash[-10:] != d.get("h"):
            return jsonify(erro="Sessão inválida. Entre novamente."), 401
        g.cliente = c
        return f(*a, **k)
    return w

def cliente_json(c):
    return dict(id=c.id, nome=c.nome, telefone=c.telefone or "", email=c.email or "", endereco=c.endereco or "")

def pedido_json(po):
    st = "entregue" if po.status == "atendido" else po.status
    return dict(id=po.id, status=st, status_label=STATUS_PED.get(st, (st, ""))[0],
                criado_em=po.criado_em.isoformat() if po.criado_em else None, total=float(po.total or 0),
                entrega=po.entrega or "retirada", endereco=po.endereco or "", pagamento=po.pagamento or "combinar",
                obs=po.obs or "", itens=[dict(id=to_int(i.get("id")), nome=i.get("nome") or "", qtd=to_int(i.get("qtd")),
                                              preco=float(i.get("preco") or 0)) for i in po.lista])

@app.route("/api/v1/config")
def api_config():
    return jsonify(loja=loja_nome(), whatsapp=wa_loja(), pedido_minimo=float(os.getenv("PEDIDO_MINIMO", "0") or 0), api=1)

@app.post("/api/v1/auth/login")
def api_login():
    d = request.get_json(force=True, silent=True) or {}
    c = achar_cliente(d.get("ident"))
    if not c or not c.ativo or not c.senha_hash or not check_password_hash(c.senha_hash, str(d.get("senha") or "")):
        return jsonify(erro="Telefone/e-mail ou senha inválidos."), 401
    if not c.aprovado:
        return jsonify(erro="Seu cadastro ainda está aguardando a aprovação da loja."), 403
    c.ultimo_acesso = datetime.now(); db.session.commit()
    return jsonify(token=gerar_token(c), cliente=cliente_json(c))

@app.post("/api/v1/auth/cadastro")
def api_cadastro():
    d = request.get_json(force=True, silent=True) or {}
    nome = str(d.get("nome") or "").strip()[:150]; tel = so_digitos(d.get("telefone"))[:20]
    email = str(d.get("email") or "").strip().lower()[:150] or None; senha = str(d.get("senha") or "")
    if not nome or len(tel) < 10:
        return jsonify(erro="Informe o seu nome e o seu WhatsApp com DDD."), 400
    if len(senha) < 6:
        return jsonify(erro="A senha precisa ter pelo menos 6 caracteres."), 400
    if achar_cliente(tel) or (email and achar_cliente(email)):
        return jsonify(erro="Já existe um cadastro com este telefone ou e-mail. Se você já é cliente, peça à loja para liberar o seu acesso."), 409
    db.session.add(Cliente(nome=nome, telefone=tel, email=email, endereco=str(d.get("endereco") or "").strip()[:250] or None,
                           senha_hash=generate_password_hash(senha), aprovado=False))
    db.session.commit()
    threading.Thread(target=enviar_email, daemon=True, args=(
        f"Novo cadastro no app - {loja_nome()}", f"{nome} ({tel}) pediu acesso ao app. Aprove em Clientes.")).start()
    return jsonify(ok=True, mensagem="Cadastro enviado! Assim que a loja aprovar, você poderá entrar e fazer pedidos."), 201

@app.route("/api/v1/me", methods=["GET", "POST"])
@api_cliente_required
def api_me():
    c = g.cliente
    if request.method == "POST":
        d = request.get_json(force=True, silent=True) or {}
        email = str(d.get("email") or "").strip().lower()[:150] or None
        outro = achar_cliente(email) if email else None
        if outro and outro.id != c.id:
            return jsonify(erro="Este e-mail já está em uso por outro cadastro."), 409
        c.nome = str(d.get("nome") or "").strip()[:150] or c.nome; c.email = email
        c.endereco = str(d.get("endereco") or "").strip()[:250] or None
        db.session.commit()
    return jsonify(cliente=cliente_json(c))

@app.post("/api/v1/me/senha")
@api_cliente_required
def api_me_senha():
    c = g.cliente; d = request.get_json(force=True, silent=True) or {}
    if not check_password_hash(c.senha_hash, str(d.get("atual") or "")):
        return jsonify(erro="Senha atual incorreta."), 400
    if len(str(d.get("nova") or "")) < 6:
        return jsonify(erro="A nova senha precisa ter pelo menos 6 caracteres."), 400
    c.senha_hash = generate_password_hash(str(d["nova"])); db.session.commit()
    return jsonify(ok=True, token=gerar_token(c))

@app.route("/api/v1/catalogo")
@api_cliente_required
def api_catalogo():
    prods = Produto.query.filter(Produto.ativo == True, Produto.publico == True, Produto.estoque > 0).order_by(Produto.nome).all()
    return jsonify(loja=loja_nome(), whatsapp=wa_loja(), pedido_minimo=float(os.getenv("PEDIDO_MINIMO", "0") or 0),
                   categorias=sorted({p.categoria for p in prods if p.categoria}),
                   produtos=[dict(id=p.id, nome=p.nome, categoria=p.categoria or "", descricao=p.descricao or "",
                                  preco=float(p.preco_cliente), preco_normal=float(p.preco_venda), max=min(p.estoque, 99),
                                  foto=("/static/uploads/produtos/" + p.foto) if p.foto else "") for p in prods],
                   frequentes=[p.id for p in itens_frequentes(g.cliente)])

@app.route("/api/v1/avisos")
@api_cliente_required
def api_avisos():
    lista = Aviso.query.filter_by(ativo=True).order_by(Aviso.id.desc()).limit(10).all()
    return jsonify(avisos=[dict(id=a.id, titulo=a.titulo, texto=a.texto,
                                data=a.criado_em.isoformat() if a.criado_em else None) for a in lista])

def venda_json(v):
    hoje = date.today()
    return dict(id=v.id, data=v.criado_em.isoformat() if v.criado_em else None, total=float(v.total or 0), status=v.status,
                vencimento=v.vencimento.isoformat() if v.vencimento else None,
                atrasada=bool(v.status == "pendente" and v.vencimento and v.vencimento < hoje), forma=v.forma_pagamento or "",
                itens=[dict(nome=i.descricao or "", qtd=i.qtd, valor=float((i.valor_unit or 0) * i.qtd)) for i in v.itens])

@app.route("/api/v1/financeiro")
@api_cliente_required
def api_financeiro():
    c = g.cliente; hoje = date.today()
    pend = Venda.query.filter_by(cliente_id=c.id, status="pendente")\
        .order_by(Venda.vencimento.is_(None), Venda.vencimento, Venda.id).all()
    pagas = Venda.query.filter_by(cliente_id=c.id, status="paga").order_by(Venda.id.desc()).limit(30).all()
    return jsonify(em_aberto=float(sum((v.total for v in pend), Decimal(0))),
                   vencidas=sum(1 for v in pend if v.vencimento and v.vencimento < hoje),
                   pendentes=[venda_json(v) for v in pend], historico=[venda_json(v) for v in pagas])

@app.route("/api/v1/pedidos", methods=["GET", "POST"])
@api_cliente_required
def api_pedidos():
    c = g.cliente
    if request.method == "POST":
        resp, code = criar_pedido_do_cliente(c, request.get_json(force=True, silent=True) or {})
        return jsonify(resp), code
    lista = PedidoOnline.query.filter_by(cliente_id=c.id).order_by(PedidoOnline.id.desc()).limit(100).all()
    return jsonify(pedidos=[pedido_json(p) for p in lista])

@app.route("/api/v1/pedidos/<int:pid>")
@api_cliente_required
def api_pedido(pid):
    po = db.session.get(PedidoOnline, pid)
    if not po or po.cliente_id != g.cliente.id:
        return jsonify(erro="Pedido não encontrado."), 404
    return jsonify(pedido=pedido_json(po))

@app.post("/api/v1/pedidos/<int:pid>/cancelar")
@api_cliente_required
def api_pedido_cancelar(pid):
    po = db.session.get(PedidoOnline, pid)
    if not po or po.cliente_id != g.cliente.id:
        return jsonify(erro="Pedido não encontrado."), 404
    if po.status != "novo":
        return jsonify(erro="Este pedido já está em andamento. Fale com a loja para cancelar."), 409
    po.status = "cancelado"; po.atualizado_em = datetime.now(); db.session.commit()
    return jsonify(pedido=pedido_json(po))

# ------------------------------------------------------------------ lucro
def calc_lucro(ini, fim):
    vs = Venda.query.filter(Venda.criado_em >= ini, Venda.criado_em < fim, Venda.status == "paga").all()
    cache = {}
    def custo_item(i):
        if i.custo_unit is not None:
            return Decimal(i.custo_unit)
        if i.produto_id not in cache:  # vendas antigas: usa o custo atual do produto
            p = db.session.get(Produto, i.produto_id) if i.produto_id else None
            cache[i.produto_id] = Decimal(p.custo) if p else Decimal(0)
        return cache[i.produto_id]
    prod, vend = {}, {}
    def vd(v):
        chave = v.barbeiro_id if v else None
        return vend.setdefault(chave, dict(nome=(v.barbeiro.nome if v and v.barbeiro else "Sem vendedor"),
                                           n=0, r=Decimal(0), c=Decimal(0)))
    def pr(nome):
        return prod.setdefault(nome, dict(q=0, r=Decimal(0), c=Decimal(0)))
    for v in vs:
        sub = sum((i.valor_unit * i.qtd for i in v.itens), Decimal(0))
        fator = (v.total / sub) if sub else Decimal(1)  # rateia o desconto
        a = vd(v); a["n"] += 1
        for i in v.itens:
            rec = i.valor_unit * i.qtd * fator
            cst = custo_item(i) * i.qtd if i.tipo == "produto" else Decimal(0)
            p = pr(i.descricao); p["q"] += i.qtd; p["r"] += rec; p["c"] += cst
            a["r"] += rec; a["c"] += cst
    for d in Devolucao.query.filter(Devolucao.criado_em >= ini, Devolucao.criado_em < fim).all():
        a = vd(d.venda)
        for it in d.itens:
            p = pr(it.descricao); p["q"] -= it.qtd; p["r"] -= it.valor; a["r"] -= it.valor
            if it.voltou_estoque:
                iv = db.session.get(ItemVenda, it.item_venda_id) if it.item_venda_id else None
                c = custo_item(iv) * it.qtd if iv else Decimal(0)
                p["c"] -= c; a["c"] -= c
    return prod, vend

# ------------------------------------------------------------------ importar produtos (planilha)
def norm(s):
    t = unicodedata.normalize("NFD", str(s or "").strip().lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn").replace(" ", "_").replace("-", "_")

COLUNAS = {"nome": "nome", "produto": "nome", "categoria": "categoria", "descricao": "descricao",
           "preco_venda": "preco_venda", "preco_de_venda": "preco_venda", "preco": "preco_venda", "venda": "preco_venda", "valor": "preco_venda",
           "custo": "custo", "preco_de_custo": "custo", "preco_custo": "custo",
           "estoque": "estoque", "quantidade": "estoque", "qtd": "estoque", "saldo": "estoque",
           "ponto_reposicao": "ponto_reposicao", "ponto_de_reposicao": "ponto_reposicao", "reposicao": "ponto_reposicao",
           "estoque_minimo": "ponto_reposicao", "minimo": "ponto_reposicao",
           "codigo_barras": "codigo_barras", "codigo_de_barras": "codigo_barras", "ean": "codigo_barras", "gtin": "codigo_barras", "codigo": "codigo_barras",
           "fornecedor": "fornecedor"}

def ler_planilha(f):
    nome = (f.filename or "").lower(); dados = f.read()
    if nome.endswith(".xlsx"):
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise ValueError("Para ler .xlsx instale o openpyxl (pip install openpyxl) ou envie um arquivo .csv.")
        wb = load_workbook(io.BytesIO(dados), read_only=True, data_only=True)
        linhas = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    elif nome.endswith((".csv", ".txt")):
        try:
            txt = dados.decode("utf-8-sig")
        except UnicodeDecodeError:
            txt = dados.decode("latin-1")
        primeira = txt.splitlines()[0] if txt.strip() else ""
        linhas = list(csv.reader(io.StringIO(txt), delimiter=";" if primeira.count(";") >= primeira.count(",") else ","))
    else:
        raise ValueError("Envie um arquivo .csv ou .xlsx.")
    linhas = [l for l in linhas if any(str(c if c is not None else "").strip() for c in l)]
    if len(linhas) < 2:
        raise ValueError("A planilha está vazia ou não tem linhas de produtos.")
    cab = [COLUNAS.get(norm(c)) for c in linhas[0]]
    if "nome" not in cab:
        raise ValueError("Não encontrei a coluna 'nome' no cabeçalho da planilha.")
    return [{cab[k]: l[k] for k in range(min(len(cab), len(l))) if cab[k]} for l in linhas[1:]]

def _txt(v):
    return "" if v is None else str(v).strip()

def importar_linhas(linhas):
    criados = atualizados = 0; erros = []
    for n, l in enumerate(linhas, start=2):
        nome = _txt(l.get("nome"))
        if not nome:
            erros.append((n, "Nome vazio.")); continue
        try:
            with db.session.begin_nested():
                cod = "".join(ch for ch in _txt(l.get("codigo_barras")).split(".")[0] if ch.isdigit())
                if cod and len(cod) not in (8, 12, 13):
                    raise ValueError("Código de barras inválido (use 8, 12 ou 13 dígitos).")
                p = Produto.query.filter(Produto.codigo_barras == cod).first() if cod else None
                if not p:
                    p = Produto.query.filter(func.lower(Produto.nome) == nome.lower(), Produto.ativo == True).first()
                novo = p is None
                if novo:
                    p = Produto(nome=nome)
                if _txt(l.get("categoria")): p.categoria = _txt(l["categoria"])[:80]
                if _txt(l.get("descricao")): p.descricao = _txt(l["descricao"])
                if _txt(l.get("preco_venda")):
                    novo_preco = dec(_txt(l["preco_venda"]))
                    if novo or p.preco_venda != novo_preco:
                        p.preco_alterado_em = datetime.now()
                    p.preco_venda = novo_preco
                    if p.preco_venda < 0: raise ValueError("Preço de venda negativo.")
                if _txt(l.get("custo")):
                    p.custo = dec(_txt(l["custo"]))
                    if p.custo < 0: raise ValueError("Custo negativo.")
                if _txt(l.get("ponto_reposicao")):
                    p.ponto_reposicao = max(0, int(dec(_txt(l["ponto_reposicao"]))))
                if _txt(l.get("fornecedor")):
                    nf = _txt(l["fornecedor"])[:150]
                    forn = Fornecedor.query.filter(func.lower(Fornecedor.nome) == nf.lower()).first()
                    if not forn:
                        forn = Fornecedor(nome=nf); db.session.add(forn); db.session.flush()
                    p.fornecedor_id = forn.id
                if cod and cod != p.codigo_barras:
                    if Produto.query.filter(Produto.codigo_barras == cod, Produto.id != (p.id or 0)).first():
                        raise ValueError("Código de barras já usado por outro produto.")
                    p.codigo_barras = cod
                db.session.add(p); db.session.flush()
                if not p.codigo_barras:
                    p.codigo_barras = codigo_interno(p.id)
                if _txt(l.get("estoque")):
                    alvo = max(0, int(dec(_txt(l["estoque"]))))
                    if novo and alvo > 0:
                        mover(p, "entrada", alvo, "Importação de planilha")
                    elif not novo and alvo != p.estoque:
                        mover(p, "ajuste", alvo - p.estoque, "Importação de planilha (ajuste)")
                if novo: criados += 1
                else: atualizados += 1
        except (ValueError, InvalidOperation) as e:
            erros.append((n, str(e) if isinstance(e, ValueError) else "Número inválido."))
    db.session.commit()
    return dict(criados=criados, atualizados=atualizados, erros=erros)

@app.route("/produtos/importar", methods=["GET", "POST"])
@admin_required
def produtos_importar():
    resultado = None
    if request.method == "POST":
        f = request.files.get("arquivo")
        if not f or not f.filename:
            flash("Escolha um arquivo .csv ou .xlsx.", "erro")
        else:
            try:
                linhas = ler_planilha(f)
                if len(linhas) > 5000:
                    raise ValueError("Limite de 5000 linhas por importação.")
                resultado = importar_linhas(linhas)
            except ValueError as e:
                flash(str(e), "erro")
    return render_template("importar.html", r=resultado)

@app.route("/produtos/modelo.csv")
@admin_required
def produtos_modelo():
    out = io.StringIO(); w = csv.writer(out, delimiter=";")
    w.writerow(["nome", "categoria", "descricao", "preco_venda", "custo", "estoque", "ponto_reposicao", "codigo_barras", "fornecedor"])
    w.writerow(["Pomada Modeladora 120g", "Pomadas", "Efeito matte", "39,90", "18,50", "24", "6", "", "Distribuidora Exemplo"])
    w.writerow(["Óleo para Barba 30ml", "Barba", "", "29,90", "12,00", "15", "5", "7891000100103", "Distribuidora Exemplo"])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=modelo_produtos.csv"})

# ------------------------------------------------------------------ pedidos de compra
def criar_parcelas(fornecedor_id, desc, valor, venc, n):
    parte = (valor / n).quantize(Decimal("0.01")); resto = valor - parte * n
    for i in range(n):
        db.session.add(ContaPagar(fornecedor_id=fornecedor_id, descricao=desc + (f" ({i + 1}/{n})" if n > 1 else ""),
                                  valor=parte + (resto if i == n - 1 else 0), vencimento=add_months(venc, i)))

def tel_wa(t):
    d = "".join(ch for ch in str(t or "") if ch.isdigit())
    return d if (d.startswith("55") and len(d) >= 12) or not d else "55" + d

@app.route("/pedidos")
@admin_required
def pedidos():
    baixos = Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao).order_by(Produto.nome).all()
    grupos = {}
    for p in baixos:
        grupos.setdefault(p.fornecedor_id, dict(f=p.fornecedor, itens=[]))["itens"].append(
            (p, max(p.ponto_reposicao * 2 - p.estoque, 1)))
    return render_template("pedidos.html", grupos=list(grupos.values()),
                           lista=PedidoCompra.query.order_by(PedidoCompra.id.desc()).limit(100).all())

@app.post("/pedidos/gerar")
@admin_required
def pedido_gerar():
    f = request.form
    ped = PedidoCompra(fornecedor_id=to_int(f.get("fornecedor_id")) or None, user_id=current_user.id,
                       observacao=f.get("observacao", "").strip()[:200] or None)
    for k, v in f.items():
        if k.startswith("qtd_") and to_int(v) > 0:
            p = db.session.get(Produto, to_int(k[4:]))
            if p:
                ped.itens.append(ItemPedido(produto_id=p.id, descricao=p.nome, qtd=to_int(v), custo=p.custo))
    if not ped.itens:
        flash("Informe a quantidade de pelo menos um produto.", "erro"); return redirect(url_for("pedidos"))
    db.session.add(ped); db.session.commit()
    flash(f"Pedido de compra #{ped.id} criado.", "ok")
    return redirect(url_for("pedido_detalhe", pid=ped.id))

@app.route("/pedidos/<int:pid>")
@admin_required
def pedido_detalhe(pid):
    ped = db.get_or_404(PedidoCompra, pid)
    linhas = [f"- {i.qtd}x {i.descricao}" for i in ped.itens]
    texto = f"Pedido de compra #{ped.id} - {loja_nome()}\n" + "\n".join(linhas) + (f"\nObs.: {ped.observacao}" if ped.observacao else "")
    f = ped.fornecedor
    return render_template("pedido_detalhe.html", p=ped, wa=f"https://wa.me/{tel_wa(f.telefone if f else '')}?text={quote(texto)}",
                           mail=(f"mailto:{f.email}?subject={quote('Pedido de compra #' + str(ped.id))}&body={quote(texto)}" if f and f.email else None),
                           loja=loja_nome())

@app.post("/pedidos/<int:pid>/receber")
@admin_required
def pedido_receber(pid):
    ped = db.get_or_404(PedidoCompra, pid); f = request.form
    if ped.status != "aberto":
        flash("Este pedido não está em aberto.", "erro"); return redirect(url_for("pedido_detalhe", pid=pid))
    venc = None
    if f.get("vencimento"):
        try:
            venc = date.fromisoformat(f["vencimento"])
        except ValueError:
            flash("Data de vencimento inválida.", "erro"); return redirect(url_for("pedido_detalhe", pid=pid))
    total = Decimal(0)
    try:
        for it in ped.itens:
            q = max(to_int(f.get(f"rec_{it.id}"), it.qtd), 0)
            custo = max(dec(f.get(f"custo_{it.id}"), str(it.custo or 0)), 0)
            it.qtd_recebida = q; it.custo = custo
            if q > 0:
                p = db.session.get(Produto, it.produto_id)
                p.custo = custo
                mover(p, "entrada", q, f"Pedido de compra #{ped.id}")
            total += custo * q
        if venc and total > 0:
            criar_parcelas(ped.fornecedor_id, f"Pedido de compra #{ped.id}", total, venc, min(max(to_int(f.get("parcelas"), 1), 1), 24))
        ped.status = "recebido"; ped.recebido_em = datetime.now(); db.session.commit()
    except ValueError as e:
        db.session.rollback(); flash(str(e), "erro"); return redirect(url_for("pedido_detalhe", pid=pid))
    flash("Pedido recebido: estoque e custos atualizados" + (" e contas a pagar geradas." if venc and total > 0 else "."), "ok")
    return redirect(url_for("pedido_detalhe", pid=pid))

@app.post("/pedidos/<int:pid>/cancelar")
@admin_required
def pedido_cancelar(pid):
    ped = db.get_or_404(PedidoCompra, pid)
    if ped.status == "aberto":
        ped.status = "cancelado"; db.session.commit(); flash("Pedido cancelado.", "ok")
    return redirect(url_for("pedidos"))

# ------------------------------------------------------------------ conta, recibo, backup
@app.route("/conta", methods=["GET", "POST"])
@login_required
def conta():
    if request.method == "POST":
        f = request.form
        if not check_password_hash(current_user.senha_hash, f.get("atual", "")):
            flash("Senha atual incorreta.", "erro")
        elif len(f.get("nova", "")) < 6:
            flash("A nova senha precisa ter pelo menos 6 caracteres.", "erro")
        elif f.get("nova") != f.get("confirma"):
            flash("A confirmação não confere com a nova senha.", "erro")
        else:
            current_user.senha_hash = generate_password_hash(f["nova"])
            db.session.commit(); flash("Senha alterada com sucesso.", "ok")
            return redirect(url_for("dashboard"))
    return render_template("conta.html")

@app.post("/equipe/usuario/<int:xid>/senha")
@admin_required
def usuario_senha(xid):
    u = db.get_or_404(User, xid); nova = request.form.get("nova", "")
    if len(nova) < 6:
        flash("A senha precisa ter pelo menos 6 caracteres.", "erro")
    else:
        u.senha_hash = generate_password_hash(nova); db.session.commit()
        flash(f"Senha de {u.nome} redefinida.", "ok")
    return redirect(url_for("equipe"))

@app.post("/equipe/usuario/<int:xid>/perfil")
@admin_required
def usuario_perfil(xid):
    u = db.get_or_404(User, xid); perfil = request.form.get("perfil")
    if perfil not in ("admin", "vendedor"):
        flash("Perfil inválido.", "erro")
    elif u.perfil == perfil:
        pass
    elif perfil != "admin" and u.id == current_user.id:
        flash("Você não pode remover o seu próprio acesso de administrador.", "erro")
    elif perfil != "admin" and User.query.filter(User.perfil == "admin", User.ativo == True, User.id != u.id).count() == 0:
        flash("O sistema precisa ter pelo menos um administrador ativo.", "erro")
    else:
        u.perfil = perfil; db.session.commit()
        flash(f"{u.nome} agora é {'administrador' if perfil == 'admin' else 'vendedor / caixa'}.", "ok")
    return redirect(url_for("equipe"))

@app.post("/equipe/usuario/<int:xid>/vendedor")
@admin_required
def usuario_vendedor(xid):
    u = db.get_or_404(User, xid); b = db.session.get(Barbeiro, to_int(request.form.get("vendedor_id")))
    u.vendedor_id = b.id if b else None; db.session.commit()
    flash("Vendedor padrão do usuário atualizado.", "ok")
    return redirect(url_for("equipe"))

@app.post("/equipe/barbeiro/<int:xid>/comissao")
@admin_required
def barbeiro_comissao(xid):
    b = db.get_or_404(Barbeiro, xid); c = dec(request.form.get("comissao"))
    if c < 0 or c > 100:
        flash("A comissão deve estar entre 0 e 100%.", "erro")
    else:
        b.comissao = c; db.session.commit(); flash("Comissão atualizada.", "ok")
    return redirect(url_for("equipe"))

@app.route("/vendas/<int:vid>/recibo")
@login_required
def recibo(vid):
    v = db.get_or_404(Venda, vid)
    if not current_user.is_admin and v.user_id != current_user.id:
        abort(403)
    sub = sum(i.valor_unit * i.qtd for i in v.itens)
    troco = (v.valor_recebido - v.total) if v.valor_recebido is not None else None
    return render_template("recibo.html", v=v, sub=sub, troco=troco, loja=os.getenv("LOJA_NOME", "BarberStore"))

def sql_val(v):
    if v is None: return "NULL"
    if isinstance(v, bool): return "1" if v else "0"
    if isinstance(v, (int, float, Decimal)): return str(v)
    if isinstance(v, datetime): return "'" + v.strftime("%Y-%m-%d %H:%M:%S") + "'"
    if isinstance(v, date): return "'" + v.isoformat() + "'"
    return "'" + str(v).replace("\\", "\\\\").replace("'", "''") + "'"

@app.route("/backup")
@admin_required
def backup():
    from sqlalchemy.schema import CreateTable
    out = io.StringIO()
    out.write(f"-- Backup BarberStore {datetime.now():%Y-%m-%d %H:%M:%S}\nSET NAMES utf8mb4;\nSET FOREIGN_KEY_CHECKS=0;\n\n")
    for t in db.metadata.sorted_tables:
        out.write(str(CreateTable(t, if_not_exists=True).compile(dialect=db.engine.dialect)).strip() + ";\n")
        cols = ", ".join(f"`{c.name}`" for c in t.columns)
        for r in db.session.execute(t.select()).fetchall():
            out.write(f"INSERT INTO `{t.name}` ({cols}) VALUES ({', '.join(sql_val(x) for x in r)});\n")
        out.write("\n")
    out.write("SET FOREIGN_KEY_CHECKS=1;\n")
    return Response(out.getvalue(), mimetype="application/sql",
                    headers={"Content-Disposition": f"attachment; filename=backup_{date.today()}.sql"})

def ensure_schema():
    """Cria tabelas novas e adiciona colunas de versões anteriores."""
    db.create_all()
    insp = inspect(db.engine)
    novas = [("barbeiro", "comissao", "DECIMAL(5,2) NOT NULL DEFAULT 0"),
             ("venda", "desconto", "DECIMAL(10,2) NOT NULL DEFAULT 0"),
             ("venda", "valor_recebido", "DECIMAL(10,2) NULL"),
             ("venda", "caixa_id", "INT NULL"), ("venda", "cliente_id", "INT NULL"),
             ("produto", "codigo_barras", "VARCHAR(20) NULL"),
             ("user", "vendedor_id", "INT NULL"), ("venda", "vencimento", "DATE NULL"),
             ("item_venda", "custo_unit", "DECIMAL(10,2) NULL"),
             ("produto", "publico", "TINYINT(1) NOT NULL DEFAULT 1"),
             ("produto", "preco_alterado_em", "DATETIME NULL"), ("produto", "etiqueta_em", "DATETIME NULL"),
             ("pedido_online", "cliente_id", "INT NULL"), ("pedido_online", "venda_id", "INT NULL"),
             ("pedido_online", "entrega", "VARCHAR(10) NULL"), ("pedido_online", "endereco", "VARCHAR(250) NULL"),
             ("pedido_online", "pagamento", "VARCHAR(20) NULL"), ("pedido_online", "atualizado_em", "DATETIME NULL"),
             ("cliente", "endereco", "VARCHAR(250) NULL"), ("cliente", "senha_hash", "VARCHAR(255) NULL"),
             ("cliente", "aprovado", "TINYINT(1) NOT NULL DEFAULT 1"), ("cliente", "ultimo_acesso", "DATETIME NULL"),
             ("produto", "preco_app", "DECIMAL(10,2) NULL"), ("produto", "foto", "VARCHAR(120) NULL")]
    with db.engine.begin() as c:
        for tabela, col, ddl in novas:
            if col not in [x["name"] for x in insp.get_columns(tabela)]:
                c.execute(text(f"ALTER TABLE `{tabela}` ADD COLUMN `{col}` {ddl}"))
from superadmin import init_superadmin
init_superadmin(app, db, User=User, Venda=Venda, Produto=Produto, Caixa=Caixa, Cliente=Cliente,
                PedidoOnline=PedidoOnline, dec=dec, to_int=to_int, add_months=add_months,
                enviar_email=enviar_email)
with app.app_context():
    try:
        ensure_schema()
        if User.query.count() == 0:
            db.session.add(User(
                nome=os.getenv("ADMIN_NOME", "Administrador"),
                email=os.getenv("ADMIN_EMAIL", "admin@loja.com").lower(),
                perfil="admin",
                senha_hash=generate_password_hash(os.getenv("ADMIN_SENHA", "admin123"))))
            db.session.commit()
    except Exception as e:
        print("Aviso: não foi possível verificar o banco:", e)

# ------------------------------------------------------------------ CLI
@app.cli.command("alerta-estoque")
def alerta_estoque_cli():
    """Envia por e-mail o resumo dos produtos com estoque baixo (use no cron)."""
    ps = Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao).order_by(Produto.estoque).all()
    if not ps:
        print("Nenhum produto com estoque baixo."); return
    ok, msg = enviar_email(f"Estoque baixo - {loja_nome()}", texto_baixo(ps))
    print("E-mail enviado." if ok else f"Falha: {msg}")

@app.cli.command("init-db")
def init_db():
    """Cria as tabelas e o administrador inicial."""
    ensure_schema()
    email = os.getenv("ADMIN_EMAIL", "admin@loja.com").lower()
    if not User.query.filter_by(email=email).first():
        db.session.add(User(nome=os.getenv("ADMIN_NOME", "Administrador"), email=email, perfil="admin",
                            senha_hash=generate_password_hash(os.getenv("ADMIN_SENHA", "admin123"))))
        db.session.commit()
    print("Banco pronto. Admin:", email)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
