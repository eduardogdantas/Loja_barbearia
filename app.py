"""
Painel Super Admin INDEPENDENTE (arquivo único).

Contém só o que veio do superadmin.py: clientes do sistema (cadastro, status, monitor),
cobranças (mensalidades), empréstimos a juros (devedores, parcelas, pagamentos) e log de auditoria.
Não depende do app.py da barbearia: tem login e banco próprios.

Instalar:   pip install flask flask-sqlalchemy flask-login python-dotenv   (+ pymysql se usar MySQL)
Rodar:      python painel.py        (http://localhost:5001)
Produção:   gunicorn painel:app

Variáveis (.env):
  SECRET_KEY      chave da sessão (obrigatória em produção)
  DATABASE_URL    padrão: sqlite:///painel.db   (MySQL: mysql+pymysql://user:senha@host/banco?charset=utf8mb4)
  ADMIN_EMAIL / ADMIN_SENHA / ADMIN_NOME   usuário criado na primeira execução
  COOKIE_SECURE=1 (https), BEHIND_PROXY=1 (Railway/Render)
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM, ALERTA_EMAIL   (alerta de cliente offline; opcional)

Cron:  flask --app painel checar-clientes   (a cada 5 min)   |   flask --app painel gerar-cobrancas   (dia 1)
"""
import os, io, csv, json, time, secrets, calendar, smtplib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from email.message import EmailMessage
from functools import wraps
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   session, url_for)
from flask_login import (LoginManager, UserMixin, current_user, login_required, login_user,
                         logout_user)
from flask_sqlalchemy import SQLAlchemy
from jinja2 import DictLoader
from markupsafe import Markup
from sqlalchemy import func
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

# ====================================================================== configuração
_db_url = os.getenv("DATABASE_URL") or os.getenv("MYSQL_URL") or "sqlite:///painel.db"
if _db_url.startswith("mysql://"):
    _db_url = _db_url.replace("mysql://", "mysql+pymysql://", 1)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY", "dev-troque-em-producao"),
    SQLALCHEMY_DATABASE_URI=_db_url,
    SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True, "pool_recycle": 280},
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE") == "1",
    REMEMBER_COOKIE_DURATION=timedelta(days=30), REMEMBER_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_SECURE=os.getenv("COOKIE_SECURE") == "1")
if os.getenv("BEHIND_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
db = SQLAlchemy(app)
login = LoginManager(app)
login.login_view = "entrar"
login.login_message = None

CENT = Decimal("0.01")
TIPOS = {"simples": "Juros simples (parcelas fixas)",
         "price": "Parcelas fixas com juros compostos (Price)",
         "so_juros": "Só juros todo mês, principal na última parcela",
         "recorrente": "Só juros por mês (sem prazo definido)"}
STATUS_CLIENTE = ("teste", "ativo", "suspenso", "cancelado")
FORMAS = ("dinheiro", "pix", "transferencia", "outro")


# ====================================================================== funções puras
def q2(v):
    return Decimal(v).quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_brl(v):
    s = f"{Decimal(v or 0):,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_dia(v):
    return v.strftime("%d/%m/%Y") if v else ""


def so_digitos(t):
    return "".join(ch for ch in (t or "") if ch.isdigit())


def wa_url(telefone, texto):
    d = so_digitos(telefone)
    if not d:
        return ""
    if len(d) <= 11:
        d = "55" + d
    return f"https://wa.me/{d}?text={quote(texto)}"


def dec(v, default="0"):
    s = str(v or default).replace("R$", "").strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal(default)


def money(v):
    return q2(dec(v))


def to_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _date(s, d=None):
    try:
        return date.fromisoformat((s or "").strip())
    except ValueError:
        return d


def add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def gerar_parcelas(principal, taxa_pct, n, tipo, primeiro_venc):
    """Cronograma: lista de dicts (numero, vencimento, principal, juros, valor).
    A soma dos principais sempre fecha com o valor emprestado."""
    P = q2(principal)
    i = Decimal(str(taxa_pct)) / 100
    linhas = []
    if tipo == "price":
        pmt = P / n if i == 0 else P * i / (1 - (1 + i) ** (-n))
        saldo = P
        for k in range(1, n + 1):
            j = q2(saldo * i)
            am = saldo if k == n else q2(pmt) - j
            saldo -= am
            linhas.append((k, am, j))
    elif tipo == "so_juros":
        j = q2(P * i)
        for k in range(1, n + 1):
            linhas.append((k, P if k == n else Decimal(0), j))
    elif tipo == "recorrente":
        linhas.append((1, Decimal(0), q2(P * i)))
    else:  # simples
        jt = q2(P * i * n)
        j1, a1 = q2(jt / n), q2(P / n)
        for k in range(1, n + 1):
            if k == n:
                linhas.append((k, P - a1 * (n - 1), jt - j1 * (n - 1)))
            else:
                linhas.append((k, a1, j1))
    return [dict(numero=k, vencimento=add_months(primeiro_venc, k - 1),
                 principal=am, juros=j, valor=am + j) for k, am, j in linhas]


def classificar_score(pontos):
    if pontos is None:
        return "Novo"
    return "Bom" if pontos >= 80 else "Regular" if pontos >= 50 else "Ruim"


def enviar_email(assunto, corpo):
    host = os.getenv("SMTP_HOST")
    dest = [e.strip() for e in os.getenv("ALERTA_EMAIL", "").split(",") if e.strip()]
    if not host or not dest:
        return False, "Configure SMTP_HOST e ALERTA_EMAIL."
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
    except Exception as e:  # noqa: BLE001
        return False, str(e)


# ====================================================================== modelos
class Usuario(UserMixin, db.Model):
    __tablename__ = "sa_usuario"
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False)
    senha_hash = db.Column(db.String(255), nullable=False)
    ativo = db.Column(db.Boolean, default=True)


class ClienteSaas(db.Model):
    __tablename__ = "sa_cliente"
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False, index=True)
    responsavel = db.Column(db.String(120))
    telefone = db.Column(db.String(30))
    email = db.Column(db.String(150))
    url = db.Column(db.String(250))
    token = db.Column(db.String(80))
    plano = db.Column(db.String(60))
    valor_mensal = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    dia_venc = db.Column(db.Integer, nullable=False, default=10)
    status = db.Column(db.String(10), nullable=False, default="teste", index=True)
    inicio = db.Column(db.Date, default=date.today)
    bloqueado = db.Column(db.Boolean, nullable=False, default=False)
    obs = db.Column(db.Text)
    ultimo_check = db.Column(db.DateTime)
    online = db.Column(db.Boolean)
    latencia_ms = db.Column(db.Integer)
    erro = db.Column(db.String(200))
    snap_json = db.Column(db.Text)
    criado_em = db.Column(db.DateTime, default=datetime.now)

    @property
    def snap(self):
        try:
            return json.loads(self.snap_json or "{}")
        except ValueError:
            return {}

    @property
    def em_atraso(self):
        return any(c.atrasada for c in self.cobrancas)


class Cobranca(db.Model):
    __tablename__ = "sa_cobranca"
    id = db.Column(db.Integer, primary_key=True)
    cliente_id = db.Column(db.Integer, db.ForeignKey("sa_cliente.id"), nullable=False, index=True)
    cliente = db.relationship(ClienteSaas, backref=db.backref("cobrancas", cascade="all, delete-orphan"))
    competencia = db.Column(db.String(7), nullable=False)  # AAAA-MM
    valor = db.Column(db.Numeric(10, 2), nullable=False)
    vencimento = db.Column(db.Date, nullable=False, index=True)
    status = db.Column(db.String(10), nullable=False, default="aberta")  # aberta | paga | cancelada
    pago_em = db.Column(db.DateTime)
    forma = db.Column(db.String(20))
    obs = db.Column(db.String(200))
    criado_em = db.Column(db.DateTime, default=datetime.now)
    __table_args__ = (db.UniqueConstraint("cliente_id", "competencia", name="uq_sa_cobranca"),)

    @property
    def atrasada(self):
        return self.status == "aberta" and self.vencimento < date.today()


class SaLog(db.Model):
    __tablename__ = "sa_log"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(150))
    acao = db.Column(db.String(60), index=True)
    detalhe = db.Column(db.String(300))
    ip = db.Column(db.String(60))
    criado_em = db.Column(db.DateTime, default=datetime.now, index=True)


class Devedor(db.Model):
    __tablename__ = "emp_devedor"
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False, index=True)
    cpf = db.Column(db.String(20))
    telefone = db.Column(db.String(30))
    endereco = db.Column(db.String(250))
    obs = db.Column(db.Text)
    ativo = db.Column(db.Boolean, nullable=False, default=True)
    criado_em = db.Column(db.DateTime, default=datetime.now)


class Emprestimo(db.Model):
    __tablename__ = "emp_emprestimo"
    id = db.Column(db.Integer, primary_key=True)
    devedor_id = db.Column(db.Integer, db.ForeignKey("emp_devedor.id"), nullable=False, index=True)
    devedor = db.relationship(Devedor, backref="emprestimos")
    principal = db.Column(db.Numeric(12, 2), nullable=False)
    taxa = db.Column(db.Numeric(7, 4), nullable=False, default=0)  # % ao mês
    tipo = db.Column(db.String(10), nullable=False, default="simples")
    n_parcelas = db.Column(db.Integer, nullable=False, default=1)
    data_emprestimo = db.Column(db.Date, nullable=False, default=date.today)
    primeiro_venc = db.Column(db.Date, nullable=False)
    multa_pct = db.Column(db.Numeric(5, 2), nullable=False, default=2)
    mora_pct_mes = db.Column(db.Numeric(5, 2), nullable=False, default=1)
    status = db.Column(db.String(10), nullable=False, default="ativo", index=True)  # ativo | quitado | cancelado
    obs = db.Column(db.String(300))
    criado_em = db.Column(db.DateTime, default=datetime.now)

    @property
    def total(self): return sum((p.valor for p in self.parcelas), Decimal(0))
    @property
    def juros_total(self): return sum((p.juros_parte for p in self.parcelas), Decimal(0))
    @property
    def pago(self): return sum((p.pago for p in self.parcelas), Decimal(0))
    @property
    def restante(self): return self.total - self.pago
    @property
    def abertas(self): return [p for p in self.parcelas if not p.quitada]
    @property
    def proxima(self):
        a = self.abertas
        return a[0] if a else None
    @property
    def qtd_pagas(self): return sum(1 for p in self.parcelas if p.quitada)
    @property
    def atrasado(self):
        return self.status == "ativo" and any(p.vencimento < date.today() for p in self.abertas)


class Parcela(db.Model):
    __tablename__ = "emp_parcela"
    id = db.Column(db.Integer, primary_key=True)
    emprestimo_id = db.Column(db.Integer, db.ForeignKey("emp_emprestimo.id"), nullable=False, index=True)
    emprestimo = db.relationship(Emprestimo, backref=db.backref(
        "parcelas", order_by="Parcela.numero", cascade="all, delete-orphan"))
    numero = db.Column(db.Integer, nullable=False)
    vencimento = db.Column(db.Date, nullable=False, index=True)
    valor = db.Column(db.Numeric(12, 2), nullable=False)
    principal_parte = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    juros_parte = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    pago = db.Column(db.Numeric(12, 2), nullable=False, default=0, server_default="0")
    pago_em = db.Column(db.DateTime)  # quando quitou por completo

    @property
    def restante(self): return max(self.valor - self.pago, Decimal(0))
    @property
    def quitada(self): return self.pago >= self.valor
    @property
    def dias_atraso(self):
        return 0 if self.quitada else max((date.today() - self.vencimento).days, 0)
    @property
    def encargos(self):
        """Multa (uma vez) + mora proporcional aos dias de atraso, sobre o que falta pagar."""
        d = self.dias_atraso
        if d <= 0:
            return Decimal(0)
        e = self.emprestimo
        multa = self.restante * Decimal(e.multa_pct or 0) / 100
        mora = self.restante * Decimal(e.mora_pct_mes or 0) / 100 / 30 * d
        return q2(multa + mora)
    @property
    def atualizado(self): return self.restante + self.encargos


class Pagamento(db.Model):
    __tablename__ = "emp_pagamento"
    id = db.Column(db.Integer, primary_key=True)
    emprestimo_id = db.Column(db.Integer, db.ForeignKey("emp_emprestimo.id"), nullable=False, index=True)
    emprestimo = db.relationship(Emprestimo, backref=db.backref(
        "pagamentos", order_by="Pagamento.id.desc()"))
    parcela_id = db.Column(db.Integer, db.ForeignKey("emp_parcela.id"), nullable=False)
    parcela = db.relationship(Parcela)
    valor = db.Column(db.Numeric(12, 2), nullable=False)       # total recebido
    aplicado = db.Column(db.Numeric(12, 2), nullable=False)    # abatido da parcela
    encargos = db.Column(db.Numeric(12, 2), nullable=False, default=0)  # multa/mora recebida
    principal = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    juros = db.Column(db.Numeric(12, 2), nullable=False, default=0)     # juros + encargos
    forma = db.Column(db.String(20))
    obs = db.Column(db.String(200))
    estornado = db.Column(db.Boolean, nullable=False, default=False, server_default="0")
    criado_em = db.Column(db.DateTime, default=datetime.now, index=True)


@login.user_loader
def _load_user(uid):
    u = db.session.get(Usuario, to_int(uid))
    return u if u and u.ativo else None


# ====================================================================== utilidades
def _log(acao, detalhe=""):
    email = current_user.email if current_user.is_authenticated else None
    db.session.add(SaLog(email=email, acao=acao, detalhe=(detalhe or "")[:300], ip=request.remote_addr))


def _voltar(padrao, **kw):
    v = request.form.get("voltar", "")
    if v.startswith("/") and not v.startswith("//"):
        return redirect(v)
    return redirect(url_for(padrao, **kw))


def _csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def csrf():
    return Markup(f'<input type="hidden" name="_csrf" value="{_csrf_token()}">')


@app.before_request
def _csrf_protect():
    if request.method == "POST":
        tok = request.form.get("_csrf") or request.headers.get("X-CSRF")
        if not tok or tok != session.get("csrf"):
            abort(400, "Token CSRF inválido. Recarregue a página.")


def emp_required(f):
    @wraps(f)
    @login_required
    def w(*a, **k):
        t = session.get("emp_ok")
        if not t or time.time() - t > 1800:  # 30 min
            return redirect(url_for("emp_pin", next=request.full_path.rstrip("?")))
        return f(*a, **k)
    return w


def score_devedor(d):
    hoje = date.today()
    ps = [p for e in d.emprestimos if e.status != "cancelado" for p in e.parcelas if p.quitada or p.vencimento < hoje]
    if not ps:
        return None
    pts = 0.0
    for p in ps:
        if p.quitada:
            pts += 1 if (p.pago_em and p.pago_em.date() <= p.vencimento) else 0.6
    return round(100 * pts / len(ps))


def _status_emp(e):
    if e.status != "cancelado":
        e.status = "quitado" if all(p.quitada for p in e.parcelas) else "ativo"


app.add_template_filter(fmt_dia, "dia")
app.add_template_filter(fmt_brl, "brl")
app.jinja_env.globals.update(csrf=csrf, csrf_token=_csrf_token, wa=wa_url, tipos=TIPOS,
                             score=score_devedor, score_txt=classificar_score)


# ====================================================================== login
@app.route("/entrar", methods=["GET", "POST"])
def entrar():
    if request.method == "POST":
        u = Usuario.query.filter_by(email=request.form.get("email", "").strip().lower()).first()
        if u and u.ativo and check_password_hash(u.senha_hash, request.form.get("senha", "")):
            login_user(u, remember=request.form.get("lembrar") == "1")
            _log("login", "entrou no painel")
            db.session.commit()
            prox = request.args.get("next", "")
            return redirect(prox if prox.startswith("/") and not prox.startswith("//") else url_for("home"))
        flash("E-mail ou senha inválidos.", "erro")
    return render_template("login")


@app.post("/sair")
def sair():
    session.pop("emp_ok", None)
    logout_user()
    return redirect(url_for("entrar"))


@app.route("/senha", methods=["GET", "POST"])
@login_required
def trocar_senha():
    if request.method == "POST":
        f = request.form
        if not check_password_hash(current_user.senha_hash, f.get("atual", "")):
            flash("Senha atual incorreta.", "erro")
        elif len(f.get("nova", "")) < 8 or f.get("nova") != f.get("nova2"):
            flash("A nova senha precisa ter 8+ caracteres e ser digitada duas vezes igual.", "erro")
        else:
            current_user.senha_hash = generate_password_hash(f["nova"])
            _log("senha_alterada", "")
            db.session.commit()
            flash("Senha alterada.", "ok")
            return redirect(url_for("home"))
    return render_template("senha")


# ====================================================================== monitor dos clientes
def _fetch(url, token, path, body=None, timeout=8):
    t0 = time.time()
    try:
        if not (url or "").startswith(("http://", "https://")):
            raise ValueError("URL inválida (use http:// ou https://)")
        data = json.dumps(body).encode() if body is not None else None
        req = Request(url.rstrip("/") + path, data=data, method="POST" if body is not None else "GET",
                      headers={"Authorization": "Bearer " + (token or ""), "Content-Type": "application/json",
                               "User-Agent": "Painel-Monitor/1.0"})
        with urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read(200000).decode("utf-8"))
        return True, payload, int((time.time() - t0) * 1000)
    except HTTPError as e:
        msg = "Token recusado ou monitor não configurado (HTTP 404)" if e.code == 404 else f"HTTP {e.code}"
        return False, msg, int((time.time() - t0) * 1000)
    except (URLError, ValueError, OSError) as e:
        return False, str(getattr(e, "reason", e))[:150], int((time.time() - t0) * 1000)


def _aplicar_check(c, ok, data, ms):
    antes = c.online
    c.ultimo_check, c.latencia_ms = datetime.now(), ms
    if ok and isinstance(data, dict) and data.get("ok"):
        c.online, c.erro, c.snap_json = True, None, json.dumps(data)
    else:
        c.online = False
        c.erro = (data if isinstance(data, str) else "Resposta inválida")[:200]
    if antes is not None and antes != c.online:
        _log("monitor", f"{c.nome} ficou {'ONLINE' if c.online else 'OFFLINE'}" + (f" ({c.erro})" if c.erro else ""))
        if not c.online and c.status in ("ativo", "teste"):
            try:
                enviar_email(f"Cliente offline: {c.nome}", f"{c.nome} ({c.url}) não respondeu: {c.erro}")
            except Exception:  # noqa: BLE001
                pass


def checar(clientes):
    alvo = [c for c in clientes if c.url and c.token and c.status != "cancelado"]
    if not alvo:
        return 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(lambda c: _fetch(c.url, c.token, "/api/monitor/health"), alvo))
    for c, (ok, data, ms) in zip(alvo, res):
        _aplicar_check(c, ok, data, ms)
    db.session.commit()
    return len(alvo)


def gerar_cobrancas(comp=None):
    comp = comp or date.today().strftime("%Y-%m")
    ano, mes = (int(x) for x in comp.split("-"))
    n = 0
    for c in ClienteSaas.query.filter_by(status="ativo").all():
        if (c.valor_mensal or 0) <= 0 or Cobranca.query.filter_by(cliente_id=c.id, competencia=comp).first():
            continue
        dia = min(c.dia_venc or 10, calendar.monthrange(ano, mes)[1])
        db.session.add(Cobranca(cliente_id=c.id, competencia=comp, valor=c.valor_mensal,
                                vencimento=date(ano, mes, dia)))
        n += 1
    return n


# ====================================================================== visão geral
@app.route("/")
@login_required
def home():
    cs = ClienteSaas.query.order_by(ClienteSaas.nome).all()
    hoje = date.today()
    ativos = [c for c in cs if c.status == "ativo"]
    atrasadas = Cobranca.query.filter(Cobranca.status == "aberta", Cobranca.vencimento < hoje).all()
    inad = {x.cliente_id for x in atrasadas}
    offline = [c for c in cs if c.status in ("ativo", "teste") and c.online is False]
    mes_ini = datetime.combine(hoje.replace(day=1), datetime.min.time())
    recebido_mes = sum((x.valor for x in Cobranca.query.filter(Cobranca.status == "paga", Cobranca.pago_em >= mes_ini)), Decimal(0))
    return render_template(
        "dashboard", n_ativos=len(ativos), n_teste=sum(1 for c in cs if c.status == "teste"),
        mrr=sum((c.valor_mensal for c in ativos), Decimal(0)), inad=len(inad),
        valor_atrasado=sum((x.valor for x in atrasadas), Decimal(0)), recebido_mes=recebido_mes,
        offline=offline, atencao=[c for c in cs if c.id in inad or c in offline or c.bloqueado],
        logs=SaLog.query.order_by(SaLog.id.desc()).limit(8).all())


# ====================================================================== clientes
@app.route("/clientes")
@login_required
def clientes():
    st, busca = request.args.get("status", ""), request.args.get("q", "").strip()
    q = ClienteSaas.query
    if st in STATUS_CLIENTE:
        q = q.filter_by(status=st)
    if busca:
        q = q.filter(ClienteSaas.nome.like(f"%{busca}%"))
    return render_template("clientes", lista=q.order_by(ClienteSaas.nome).all(), st=st, busca=busca,
                           status_lista=STATUS_CLIENTE)


@app.route("/clientes/novo")
@login_required
def cliente_novo():
    return render_template("cliente", c=None, cobs=[], status_lista=STATUS_CLIENTE, hoje=date.today())


@app.route("/clientes/<int:cid>")
@login_required
def cliente(cid):
    c = db.session.get(ClienteSaas, cid) or abort(404)
    cobs = sorted(c.cobrancas, key=lambda x: x.vencimento, reverse=True)
    return render_template("cliente", c=c, cobs=cobs, status_lista=STATUS_CLIENTE, hoje=date.today())


@app.post("/clientes/salvar")
@login_required
def cliente_salvar():
    f = request.form
    nome = f.get("nome", "").strip()
    if not nome:
        flash("Informe o nome do cliente.", "erro")
        return redirect(url_for("clientes"))
    novo = not f.get("id")
    c = ClienteSaas(token=secrets.token_urlsafe(32)) if novo else db.session.get(ClienteSaas, to_int(f.get("id"))) or abort(404)
    url = f.get("url", "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    c.nome, c.responsavel = nome, f.get("responsavel", "").strip()
    c.telefone, c.email = f.get("telefone", "").strip(), f.get("email", "").strip()
    c.url, c.plano, c.obs = url, f.get("plano", "").strip(), f.get("obs", "").strip()
    c.status = f.get("status") if f.get("status") in STATUS_CLIENTE else "teste"
    c.valor_mensal = money(f.get("valor_mensal"))
    c.dia_venc = min(max(to_int(f.get("dia_venc"), 10), 1), 28)
    c.inicio = _date(f.get("inicio"), date.today())
    if novo:
        db.session.add(c)
    _log("cliente_salvar", f"{'novo' if novo else 'editado'}: {nome}")
    db.session.commit()
    flash("Cliente salvo.", "ok")
    return redirect(url_for("cliente", cid=c.id))


@app.post("/clientes/<int:cid>/status")
@login_required
def cliente_status(cid):
    c = db.session.get(ClienteSaas, cid) or abort(404)
    st = request.form.get("status")
    if st in STATUS_CLIENTE:
        c.status = st
        _log("cliente_status", f"{c.nome} -> {st}")
        db.session.commit()
        flash(f"Status alterado para {st}.", "ok")
    return _voltar("cliente", cid=cid)


@app.post("/clientes/<int:cid>/token")
@login_required
def cliente_token(cid):
    c = db.session.get(ClienteSaas, cid) or abort(404)
    c.token = secrets.token_urlsafe(32)
    _log("cliente_token", f"novo token para {c.nome}")
    db.session.commit()
    flash("Novo token gerado. Atualize o MONITOR_TOKEN no .env do cliente.", "ok")
    return redirect(url_for("cliente", cid=cid))


@app.post("/clientes/<int:cid>/excluir")
@login_required
def cliente_excluir(cid):
    c = db.session.get(ClienteSaas, cid) or abort(404)
    if request.form.get("confirmar", "").strip() != c.nome:
        flash("Para excluir, digite o nome exato do cliente.", "erro")
        return redirect(url_for("cliente", cid=cid))
    _log("cliente_excluir", c.nome)
    db.session.delete(c)
    db.session.commit()
    flash("Cliente excluído (cobranças incluídas).", "ok")
    return redirect(url_for("clientes"))


@app.post("/clientes/<int:cid>/checar")
@login_required
def cliente_checar(cid):
    c = db.session.get(ClienteSaas, cid) or abort(404)
    if not (c.url and c.token):
        flash("Cadastre a URL do cliente primeiro.", "erro")
    else:
        checar([c])
        flash("Online." if c.online else f"Sem resposta: {c.erro}", "ok" if c.online else "erro")
    return _voltar("cliente", cid=cid)


@app.post("/clientes/checar-todos")
@login_required
def clientes_checar_todos():
    n = checar(ClienteSaas.query.all())
    flash(f"{n} cliente(s) verificados.", "ok")
    return _voltar("clientes")


@app.post("/clientes/<int:cid>/bloqueio")
@login_required
def cliente_bloqueio(cid):
    c = db.session.get(ClienteSaas, cid) or abort(404)
    bloquear = request.form.get("acao") == "bloquear"
    ok, data, _ = _fetch(c.url, c.token, "/api/monitor/bloqueio",
                         {"bloqueado": bloquear, "mensagem": request.form.get("mensagem", "").strip()})
    if ok and isinstance(data, dict) and data.get("ok"):
        c.bloqueado = bloquear
        _log("cliente_bloqueio", f"{c.nome}: {'BLOQUEADO' if bloquear else 'desbloqueado'}")
        db.session.commit()
        flash("Cliente bloqueado." if bloquear else "Cliente desbloqueado.", "ok")
    else:
        flash(f"Não foi possível falar com o cliente: {data}", "erro")
    return redirect(url_for("cliente", cid=cid))


# ====================================================================== cobranças
@app.route("/cobrancas")
@login_required
def cobrancas():
    st = request.args.get("status", "aberta")
    q = Cobranca.query.join(ClienteSaas)
    if st == "atrasada":
        q = q.filter(Cobranca.status == "aberta", Cobranca.vencimento < date.today())
    elif st in ("aberta", "paga", "cancelada"):
        q = q.filter(Cobranca.status == st)
    lista = q.order_by(Cobranca.vencimento.desc()).limit(300).all()
    return render_template("cobrancas", lista=lista, st=st, total=sum((x.valor for x in lista), Decimal(0)),
                           clientes=ClienteSaas.query.filter(ClienteSaas.status != "cancelado").order_by(ClienteSaas.nome).all(),
                           comp=date.today().strftime("%Y-%m"), formas=FORMAS)


@app.post("/cobrancas/gerar")
@login_required
def cobranca_gerar():
    comp = request.form.get("competencia") or date.today().strftime("%Y-%m")
    try:
        n = gerar_cobrancas(comp)
    except ValueError:
        flash("Competência inválida (use AAAA-MM).", "erro")
        return redirect(url_for("cobrancas"))
    _log("cobranca_gerar", f"{comp}: {n} cobrança(s)")
    db.session.commit()
    flash(f"{n} cobrança(s) gerada(s) para {comp}.", "ok")
    return redirect(url_for("cobrancas"))


@app.post("/cobrancas/nova")
@login_required
def cobranca_nova():
    f = request.form
    c = db.session.get(ClienteSaas, to_int(f.get("cliente_id"))) or abort(404)
    comp = f.get("competencia") or date.today().strftime("%Y-%m")
    v, venc = money(f.get("valor") or c.valor_mensal), _date(f.get("vencimento"))
    if v <= 0 or not venc:
        flash("Informe valor e vencimento.", "erro")
    elif Cobranca.query.filter_by(cliente_id=c.id, competencia=comp).first():
        flash("Já existe cobrança desse cliente nessa competência.", "erro")
    else:
        db.session.add(Cobranca(cliente_id=c.id, competencia=comp, valor=v, vencimento=venc, obs=f.get("obs", "")[:200]))
        _log("cobranca_nova", f"{c.nome} {comp} {fmt_brl(v)}")
        db.session.commit()
        flash("Cobrança criada.", "ok")
    return redirect(url_for("cobrancas"))


@app.post("/cobrancas/<int:xid>/pagar")
@login_required
def cobranca_pagar(xid):
    x = db.session.get(Cobranca, xid) or abort(404)
    if x.status == "aberta":
        x.status, x.pago_em = "paga", datetime.now()
        x.forma = request.form.get("forma") if request.form.get("forma") in FORMAS else "pix"
        _log("cobranca_paga", f"{x.cliente.nome} {x.competencia} {fmt_brl(x.valor)}")
        db.session.commit()
        flash("Pagamento registrado.", "ok")
    return _voltar("cobrancas")


@app.post("/cobrancas/<int:xid>/cancelar")
@login_required
def cobranca_cancelar(xid):
    x = db.session.get(Cobranca, xid) or abort(404)
    if x.status != "paga":
        x.status = "cancelada"
        _log("cobranca_cancelada", f"{x.cliente.nome} {x.competencia}")
        db.session.commit()
    return _voltar("cobrancas")


@app.route("/logs")
@login_required
def logs():
    acao = request.args.get("acao", "").strip()
    q = SaLog.query
    if acao:
        q = q.filter(SaLog.acao.like(f"%{acao}%"))
    return render_template("logs", lista=q.order_by(SaLog.id.desc()).limit(300).all(), acao=acao)


# ====================================================================== empréstimos
@app.route("/emprestimos/pin", methods=["GET", "POST"])
@login_required
def emp_pin():
    prox = request.values.get("next", "")
    prox = prox if prox.startswith("/") and not prox.startswith("//") else url_for("emp_home")
    if request.method == "POST":
        if time.time() < session.get("emp_trava", 0):
            flash("Muitas tentativas. Aguarde alguns minutos.", "erro")
        elif check_password_hash(current_user.senha_hash, request.form.get("senha", "")):
            session["emp_ok"], session["emp_falhas"] = time.time(), 0
            _log("emprestimos_acesso", "módulo desbloqueado")
            db.session.commit()
            return redirect(prox)
        else:
            session["emp_falhas"] = session.get("emp_falhas", 0) + 1
            if session["emp_falhas"] >= 5:
                session["emp_trava"], session["emp_falhas"] = time.time() + 300, 0
            _log("emprestimos_senha_errada", "tentativa de acesso")
            db.session.commit()
            flash("Senha incorreta.", "erro")
    return render_template("pin", prox=prox)


@app.post("/emprestimos/sair")
@login_required
def emp_sair():
    session.pop("emp_ok", None)
    return redirect(url_for("home"))


def metricas():
    hoje = date.today()
    mes_ini = datetime.combine(hoje.replace(day=1), datetime.min.time())
    abertas = Parcela.query.join(Emprestimo).filter(Emprestimo.status == "ativo", Parcela.pago < Parcela.valor).all()
    a_receber = sum((p.restante for p in abertas), Decimal(0))
    atraso = [p for p in abertas if p.vencimento < hoje]
    em_atraso = sum((p.restante for p in atraso), Decimal(0))
    capital = sum((q2(p.principal_parte * p.restante / p.valor) for p in abertas if p.valor), Decimal(0))
    pg = Pagamento.query.filter(Pagamento.estornado == False, Pagamento.criado_em >= mes_ini).all()  # noqa: E712
    emprestado = db.session.query(func.coalesce(func.sum(Emprestimo.principal), 0)).filter(
        Emprestimo.status.in_(("ativo", "quitado"))).scalar()
    return dict(
        a_receber=a_receber, em_atraso=em_atraso, capital=capital,
        inad=(em_atraso / a_receber * 100) if a_receber else Decimal(0),
        encargos=sum((p.encargos for p in atraso), Decimal(0)),
        prox7=sum((p.restante for p in abertas if hoje <= p.vencimento <= hoje + timedelta(days=7)), Decimal(0)),
        vence_hoje=sum((p.restante for p in abertas if p.vencimento == hoje), Decimal(0)),
        juros_mes=sum((x.juros for x in pg), Decimal(0)),
        recebido_mes=sum((x.valor for x in pg), Decimal(0)),
        emprestado=Decimal(emprestado or 0),
        n_ativos=Emprestimo.query.filter_by(status="ativo").count(),
        n_devedores_atraso=len({p.emprestimo.devedor_id for p in atraso}))


@app.route("/emprestimos")
@emp_required
def emp_home():
    atrasadas = Parcela.query.join(Emprestimo).filter(
        Emprestimo.status == "ativo", Parcela.pago < Parcela.valor, Parcela.vencimento < date.today()
    ).order_by(Parcela.vencimento).limit(8).all()
    return render_template("emp_dashboard", m=metricas(), atrasadas=atrasadas)


@app.route("/emprestimos/lista")
@emp_required
def emp_lista():
    st, busca = request.args.get("status", "ativo"), request.args.get("q", "").strip()
    q = Emprestimo.query.join(Devedor)
    if st in ("ativo", "quitado", "cancelado"):
        q = q.filter(Emprestimo.status == st)
    if busca:
        q = q.filter(Devedor.nome.like(f"%{busca}%"))
    lista = q.order_by(Emprestimo.id.desc()).limit(300).all()
    if st == "atraso":
        lista = [e for e in Emprestimo.query.join(Devedor).filter(Emprestimo.status == "ativo").all() if e.atrasado]
    return render_template("emp_lista", lista=lista, st=st, busca=busca)


def _calc_form(f):
    P, taxa = money(f.get("principal")), dec(f.get("taxa"))
    tipo = f.get("tipo", "simples")
    n = 1 if tipo == "recorrente" else to_int(f.get("n_parcelas"))
    data_emp = _date(f.get("data"), date.today())
    primeiro = _date(f.get("primeiro_venc"), add_months(data_emp, 1))
    if P <= 0:
        return None, "Informe o valor emprestado."
    if not 0 <= taxa <= 100:
        return None, "A taxa deve ficar entre 0% e 100% ao mês."
    if tipo not in TIPOS:
        return None, "Tipo de cálculo inválido."
    if tipo != "recorrente" and not 1 <= n <= 360:
        return None, "O número de parcelas deve ficar entre 1 e 360."
    if tipo in ("so_juros", "recorrente") and taxa <= 0:
        return None, "Para essa modalidade, informe uma taxa maior que zero."
    return dict(P=P, taxa=taxa, n=n, tipo=tipo, data=data_emp, primeiro=primeiro), None


@app.post("/emprestimos/simular")
@emp_required
def emp_simular():
    d, erro = _calc_form(request.form)
    if erro:
        return jsonify(ok=False, erro=erro)
    ps = gerar_parcelas(d["P"], d["taxa"], d["n"], d["tipo"], d["primeiro"])
    juros_tot = sum(p["juros"] for p in ps)
    total = (d["P"] + juros_tot) if d["tipo"] == "recorrente" else sum(p["valor"] for p in ps)
    return jsonify(ok=True, total=fmt_brl(total), juros_total=fmt_brl(juros_tot),
                   parcelas=[dict(n=p["numero"], venc=fmt_dia(p["vencimento"]), valor=fmt_brl(p["valor"]),
                                  principal=fmt_brl(p["principal"]), juros=fmt_brl(p["juros"])) for p in ps])


@app.route("/emprestimos/novo", methods=["GET", "POST"])
@emp_required
def emp_novo():
    devedores = Devedor.query.filter_by(ativo=True).order_by(Devedor.nome).all()
    if request.method == "POST":
        f = request.form
        d, erro = _calc_form(f)
        dev = db.session.get(Devedor, to_int(f.get("devedor_id"))) if f.get("devedor_id") else None
        if not erro and not dev:
            if not f.get("nome_novo", "").strip():
                erro = "Escolha um devedor ou informe o nome de um novo."
            else:
                dev = Devedor(nome=f["nome_novo"].strip(), cpf=f.get("cpf_novo", "").strip(),
                              telefone=f.get("telefone_novo", "").strip())
                db.session.add(dev)
        if erro:
            flash(erro, "erro")
            return render_template("emp_novo", devedores=devedores, f=f, hoje=date.today(), devedor_sel=0)
        e = Emprestimo(devedor=dev, principal=d["P"], taxa=d["taxa"], tipo=d["tipo"], n_parcelas=d["n"],
                       data_emprestimo=d["data"], primeiro_venc=d["primeiro"],
                       multa_pct=dec(f.get("multa_pct"), "2"), mora_pct_mes=dec(f.get("mora_pct_mes"), "1"),
                       obs=f.get("obs", "").strip()[:300])
        for p in gerar_parcelas(d["P"], d["taxa"], d["n"], d["tipo"], d["primeiro"]):
            e.parcelas.append(Parcela(numero=p["numero"], vencimento=p["vencimento"], valor=p["valor"],
                                      principal_parte=p["principal"], juros_parte=p["juros"], pago=Decimal(0)))
        db.session.add(e)
        _log("emprestimo_novo", f"{dev.nome}: {fmt_brl(d['P'])} em {d['n']}x a {d['taxa']}%")
        db.session.commit()
        flash("Empréstimo registrado.", "ok")
        return redirect(url_for("emp_detalhe", eid=e.id))
    return render_template("emp_novo", devedores=devedores, f={}, hoje=date.today(),
                           devedor_sel=to_int(request.args.get("devedor")))


@app.route("/emprestimos/<int:eid>")
@emp_required
def emp_detalhe(eid):
    e = db.session.get(Emprestimo, eid) or abort(404)
    return render_template("emp_detalhe", e=e, formas=FORMAS)


@app.post("/emprestimos/<int:eid>/pagar")
@emp_required
def emp_pagar(eid):
    e = db.session.get(Emprestimo, eid) or abort(404)
    f = request.form
    p = Parcela.query.filter_by(id=to_int(f.get("parcela_id")), emprestimo_id=eid).first() or abort(404)
    v = money(f.get("valor"))
    if e.status == "cancelado":
        flash("Empréstimo cancelado não recebe pagamentos.", "erro")
    elif p.quitada:
        flash("Essa parcela já está quitada.", "erro")
    elif v <= 0:
        flash("Informe um valor maior que zero.", "erro")
    else:
        aplicado = min(v, p.restante)
        extra = v - aplicado  # excedente = multa/mora recebida
        ratio = (p.juros_parte / p.valor) if p.valor else Decimal(0)
        j = q2(aplicado * ratio)
        p.pago = p.pago + aplicado
        if p.quitada:
            p.pago_em = datetime.now()
            if e.tipo == "recorrente" and p.principal_parte == 0 and not any(not x.quitada for x in e.parcelas):
                j_prox = q2(e.principal * Decimal(e.taxa or 0) / 100)
                prox_num = max((x.numero for x in e.parcelas), default=0) + 1
                e.parcelas.append(Parcela(numero=prox_num, vencimento=add_months(p.vencimento, 1), valor=j_prox,
                                          principal_parte=Decimal(0), juros_parte=j_prox, pago=Decimal(0)))
                e.n_parcelas = prox_num
        db.session.add(Pagamento(emprestimo_id=eid, parcela=p, valor=v, aplicado=aplicado, encargos=extra,
                                 principal=aplicado - j, juros=j + extra,
                                 forma=f.get("forma") if f.get("forma") in FORMAS else "dinheiro",
                                 obs=f.get("obs", "").strip()[:200]))
        _status_emp(e)
        _log("emprestimo_pagamento", f"{e.devedor.nome} parcela {p.numero}/{e.n_parcelas}: {fmt_brl(v)}")
        db.session.commit()
        flash(f"Pagamento de {fmt_brl(v)} registrado." + (" Empréstimo quitado!" if e.status == "quitado" else ""), "ok")
    return _voltar("emp_detalhe", eid=eid)


@app.post("/emprestimos/pagamentos/<int:xid>/estornar")
@emp_required
def emp_estornar(xid):
    x = db.session.get(Pagamento, xid) or abort(404)
    if not x.estornado:
        x.estornado = True
        x.parcela.pago = max(x.parcela.pago - x.aplicado, Decimal(0))
        if not x.parcela.quitada:
            x.parcela.pago_em = None
        _status_emp(x.emprestimo)
        _log("emprestimo_estorno", f"{x.emprestimo.devedor.nome}: {fmt_brl(x.valor)}")
        db.session.commit()
        flash("Pagamento estornado.", "ok")
    return redirect(url_for("emp_detalhe", eid=x.emprestimo_id))


@app.post("/emprestimos/<int:eid>/cancelar")
@emp_required
def emp_cancelar(eid):
    e = db.session.get(Emprestimo, eid) or abort(404)
    if any(not x.estornado for x in e.pagamentos):
        flash("Há pagamentos registrados: estorne-os antes de cancelar.", "erro")
    else:
        e.status = "cancelado"
        _log("emprestimo_cancelado", f"{e.devedor.nome} #{e.id}")
        db.session.commit()
        flash("Empréstimo cancelado.", "ok")
    return redirect(url_for("emp_detalhe", eid=eid))


@app.post("/emprestimos/<int:eid>/parcelas/<int:pid>/ajustar")
@emp_required
def emp_ajustar_parcela(eid, pid):
    e = db.session.get(Emprestimo, eid) or abort(404)
    p = Parcela.query.filter_by(id=pid, emprestimo_id=eid).first() or abort(404)
    if e.status == "cancelado" or p.quitada:
        flash("Não é possível ajustar uma parcela quitada ou de empréstimo cancelado.", "erro")
        return redirect(url_for("emp_detalhe", eid=eid))
    f = request.form
    novo_venc, novo_valor = _date(f.get("vencimento")), money(f.get("valor"))
    if not novo_venc or novo_valor <= 0:
        flash("Informe uma data de vencimento válida e um valor maior que zero.", "erro")
    elif novo_valor < p.pago:
        flash(f"O novo valor ({fmt_brl(novo_valor)}) não pode ser menor que o já pago ({fmt_brl(p.pago)}).", "erro")
    else:
        antes = f"venc {fmt_dia(p.vencimento)}, val {fmt_brl(p.valor)}"
        p.vencimento, p.valor = novo_venc, novo_valor
        p.juros_parte = novo_valor if p.principal_parte == 0 else max(q2(novo_valor - p.principal_parte), Decimal(0))
        _status_emp(e)
        _log("emprestimo_ajuste_parcela", f"{e.devedor.nome} #{e.id} parc {p.numero}: {antes} -> venc {fmt_dia(novo_venc)}, val {fmt_brl(novo_valor)}")
        db.session.commit()
        flash(f"Parcela atualizada para {fmt_brl(novo_valor)} com vencimento em {fmt_dia(novo_venc)}.", "ok")
    return redirect(url_for("emp_detalhe", eid=eid))


@app.post("/emprestimos/<int:eid>/quitar")
@emp_required
def emp_quitar(eid):
    e = db.session.get(Emprestimo, eid) or abort(404)
    if e.status != "ativo":
        flash("Apenas empréstimos ativos podem ser quitados.", "erro")
        return redirect(url_for("emp_detalhe", eid=eid))
    f = request.form
    principal_pago = sum((pg.principal for pg in e.pagamentos if not pg.estornado), Decimal(0))
    saldo_principal = max(q2(Decimal(e.principal) - principal_pago), Decimal(0))
    p = e.proxima
    if saldo_principal > 0:
        if not p:
            prox_num = max((x.numero for x in e.parcelas), default=0) + 1
            p = Parcela(numero=prox_num, vencimento=date.today(), valor=saldo_principal,
                        principal_parte=saldo_principal, juros_parte=Decimal(0), pago=Decimal(0))
            e.parcelas.append(p)
            e.n_parcelas = prox_num
        elif p.principal_parte == 0:
            p.principal_parte = q2(p.principal_parte + saldo_principal)
            p.valor = q2(p.principal_parte + p.juros_parte)
    if not p:
        _status_emp(e)
        db.session.commit()
        flash("Empréstimo quitado!", "ok")
        return redirect(url_for("emp_detalhe", eid=eid))
    valor = money(f.get("valor") or p.restante)
    if valor <= 0:
        flash("Informe um valor maior que zero.", "erro")
        return redirect(url_for("emp_detalhe", eid=eid))
    aplicado = min(valor, p.restante)
    extra = q2(valor - aplicado)
    juros_pendentes = max(q2(p.juros_parte - min(p.pago, p.juros_parte)), Decimal(0))
    j_pago = min(aplicado, juros_pendentes)
    p.pago = q2(p.pago + aplicado)
    if p.quitada:
        p.pago_em = datetime.now()
    db.session.add(Pagamento(emprestimo_id=eid, parcela=p, valor=valor, aplicado=aplicado, encargos=extra,
                             principal=q2(aplicado - j_pago), juros=q2(j_pago + extra),
                             forma=f.get("forma") if f.get("forma") in FORMAS else "pix",
                             obs=(f.get("obs") or "Quitação").strip()[:200]))
    _status_emp(e)
    _log("emprestimo_quitado", f"{e.devedor.nome} #{e.id}: {fmt_brl(valor)}")
    db.session.commit()
    flash("Empréstimo quitado!" if e.status == "quitado" else "Pagamento registrado.", "ok")
    return redirect(url_for("emp_detalhe", eid=eid))


@app.route("/emprestimos/vencimentos")
@emp_required
def emp_vencimentos():
    hoje = date.today()
    dias = min(max(to_int(request.args.get("dias"), 7), 1), 90)
    base = Parcela.query.join(Emprestimo).filter(Emprestimo.status == "ativo", Parcela.pago < Parcela.valor)
    return render_template(
        "emp_vencimentos", dias=dias, formas=FORMAS,
        atrasadas=base.filter(Parcela.vencimento < hoje).order_by(Parcela.vencimento).all(),
        hoje_l=base.filter(Parcela.vencimento == hoje).all(),
        proximas=base.filter(Parcela.vencimento > hoje, Parcela.vencimento <= hoje + timedelta(days=dias)).order_by(Parcela.vencimento).all())


@app.route("/emprestimos/devedores")
@emp_required
def emp_devedores():
    busca = request.args.get("q", "").strip()
    q = Devedor.query
    if busca:
        q = q.filter(Devedor.nome.like(f"%{busca}%"))
    return render_template("emp_devedores", lista=q.order_by(Devedor.nome).all(), busca=busca)


@app.route("/emprestimos/devedores/<int:did>")
@emp_required
def emp_devedor(did):
    d = db.session.get(Devedor, did) or abort(404)
    return render_template("emp_devedor", d=d)


@app.post("/emprestimos/devedores/salvar")
@emp_required
def emp_devedor_salvar():
    f = request.form
    nome = f.get("nome", "").strip()
    if not nome:
        flash("Informe o nome.", "erro")
        return redirect(url_for("emp_devedores"))
    d = db.session.get(Devedor, to_int(f.get("id"))) if f.get("id") else Devedor()
    d.nome, d.cpf, d.telefone = nome, f.get("cpf", "").strip(), f.get("telefone", "").strip()
    d.endereco, d.obs = f.get("endereco", "").strip(), f.get("obs", "").strip()
    if not f.get("id"):
        db.session.add(d)
    _log("devedor_salvar", nome)
    db.session.commit()
    flash("Devedor salvo.", "ok")
    return redirect(url_for("emp_devedor", did=d.id))


@app.route("/emprestimos/relatorios")
@emp_required
def emp_relatorios():
    hoje = date.today()
    de = _date(request.args.get("de"), hoje.replace(day=1))
    ate = _date(request.args.get("ate"), hoje)
    ini, fim = datetime.combine(de, datetime.min.time()), datetime.combine(ate + timedelta(days=1), datetime.min.time())
    pg = Pagamento.query.filter(Pagamento.estornado == False, Pagamento.criado_em >= ini,  # noqa: E712
                                Pagamento.criado_em < fim).order_by(Pagamento.criado_em.desc()).all()
    if request.args.get("csv") == "1":
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(["Data", "Devedor", "Emprestimo", "Parcela", "Valor", "Principal", "Juros+encargos", "Forma"])
        for x in pg:
            w.writerow([x.criado_em.strftime("%d/%m/%Y %H:%M"), x.emprestimo.devedor.nome, x.emprestimo_id,
                        f"{x.parcela.numero}/{x.emprestimo.n_parcelas}", str(x.valor).replace(".", ","),
                        str(x.principal).replace(".", ","), str(x.juros).replace(".", ","), x.forma or ""])
        _log("relatorio_csv", f"{de} a {ate}")
        db.session.commit()
        return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=recebimentos_{de}_{ate}.csv"})
    meses = []
    for k in range(5, -1, -1):
        ano, mes = hoje.year, hoje.month - k
        while mes <= 0:
            ano, mes = ano - 1, mes + 12
        a, b = datetime(ano, mes, 1), datetime(ano + (mes == 12), mes % 12 + 1, 1)
        ps = Pagamento.query.filter(Pagamento.estornado == False, Pagamento.criado_em >= a, Pagamento.criado_em < b).all()  # noqa: E712
        emp = db.session.query(func.coalesce(func.sum(Emprestimo.principal), 0)).filter(
            Emprestimo.status != "cancelado", Emprestimo.data_emprestimo >= a.date(), Emprestimo.data_emprestimo < b.date()).scalar()
        meses.append(dict(rotulo=f"{mes:02d}/{ano}", recebido=sum((x.valor for x in ps), Decimal(0)),
                          juros=sum((x.juros for x in ps), Decimal(0)), emprestado=Decimal(emp or 0)))
    maior = max([x["recebido"] for x in meses] + [x["emprestado"] for x in meses] + [Decimal(1)])
    novos = db.session.query(func.coalesce(func.sum(Emprestimo.principal), 0)).filter(
        Emprestimo.status != "cancelado", Emprestimo.data_emprestimo >= de, Emprestimo.data_emprestimo <= ate).scalar()
    return render_template("emp_relatorios", de=de, ate=ate, pg=pg, meses=meses, maior=maior,
                           tot=sum((x.valor for x in pg), Decimal(0)), juros=sum((x.juros for x in pg), Decimal(0)),
                           principal=sum((x.principal for x in pg), Decimal(0)), emprestado=Decimal(novos or 0))


# ====================================================================== telas (templates embutidos)
_CSS = """
*{box-sizing:border-box}body{margin:0;font:15px 'Segoe UI',system-ui,sans-serif;background:#f1f3f9;color:#2b3550}
header{position:sticky;top:0;z-index:5;height:56px;background:#fff;box-shadow:0 1px 6px #0000001a;display:flex;align-items:center;gap:14px;padding:0 18px}
.brand{display:flex;align-items:center;gap:10px;font-size:19px;font-weight:600;color:#1e2a4a}.brand i{width:34px;height:34px;border-radius:50%;background:#0b5fd6;color:#fff;display:grid;place-items:center;font-style:normal;font-size:16px}
.brand b{color:#0b5fd6}.pill{background:#e8f0fd;color:#0b5fd6;border-radius:99px;padding:4px 12px;font-size:12px}.sp{flex:1}
header form{margin:0}header button{background:none;color:#2b3550;padding:6px 10px}header .u{color:#556}
.lay{display:flex;min-height:calc(100vh - 56px)}aside{width:210px;flex:none;background:linear-gradient(180deg,#0d6efd,#0a4fc0);padding:12px 10px}
aside a{display:block;color:#fff;text-decoration:none;font-weight:600;padding:11px 14px;border-radius:8px;margin-bottom:4px;opacity:.92}
aside a:hover{background:#ffffff26}aside a.on{background:#ffffff40;opacity:1}
main{flex:1;min-width:0;max-width:1180px;padding:24px 26px}h1{font-size:26px;margin:0 0 18px;color:#1e2a4a}h2{font-size:18px;margin:24px 0 10px;color:#1e2a4a}
.card{background:#fff;border-radius:10px;padding:16px;box-shadow:0 1px 5px #00000012;margin-bottom:16px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px;margin-bottom:18px}
.cards>div{--c:#4e73df;background:#fff;border-radius:8px;border-left:4px solid var(--c);padding:14px 16px;box-shadow:0 1px 5px #00000012}
.cards>div:nth-child(7n+1){--c:#f6c23e}.cards>div:nth-child(7n+2){--c:#4e73df}.cards>div:nth-child(7n+3){--c:#1cc88a}
.cards>div:nth-child(7n+4){--c:#36b9cc}.cards>div:nth-child(7n+5){--c:#8e5cd9}.cards>div:nth-child(7n+6){--c:#e74a3b}.cards>div:nth-child(7n+7){--c:#6f6af8}
.cards small{display:block;color:var(--c);font-weight:700;font-size:12px;text-transform:uppercase;letter-spacing:.2px;margin-bottom:4px}.cards b{font-size:24px;color:#2b3550}
.cards small+small{color:#778;text-transform:none;font-weight:400;margin:2px 0 0}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 1px 5px #00000012}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid #eef0f6}th{background:#f7f8fc;font-size:12px;color:#667;text-transform:uppercase}
.wrap{overflow-x:auto}.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:14px}
form.row,form.grid{margin-bottom:0}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
label{display:block;font-size:13px;color:#667;margin-bottom:3px}input,select,textarea{width:100%;padding:8px 10px;border:1px solid #cfd6e4;border-radius:6px;font:inherit;background:#fff}
input:focus,select:focus,textarea:focus{outline:2px solid #0b5fd633;border-color:#0b5fd6}.row input,.row select{width:auto}
button,.btn{background:#0b5fd6;color:#fff;border:0;border-radius:6px;padding:8px 16px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block}
button.sec,.btn.sec{background:#fff;color:#2b3550;border:1px solid #d5dbe8}.btn.sec:hover,button.sec:hover{background:#f1f3f9}
button.red{background:#e74a3b}button.sm{padding:4px 10px;font-size:13px}a{color:#0b5fd6}
.fl{padding:12px 16px;border-radius:8px;margin-bottom:12px}.fl.ok{background:#e3f6ec;color:#1d5b2c;border:1px solid #bfe6cf}.fl.erro{background:#fdeceb;color:#8c1d18;border:1px solid #f4c6c2}
.b{display:inline-block;padding:2px 10px;border-radius:99px;font-size:12px;font-weight:600;background:#e8ecf5;color:#445}
.b.ok,.b.ativo,.b.paga,.b.quitado,.b.Bom{background:#e3f6ec;color:#1d7a43}
.b.erro,.b.atraso,.b.suspenso,.b.cancelado,.b.cancelada,.b.Ruim{background:#fdeceb;color:#b3261e}
.b.teste,.b.aberta,.b.Regular{background:#fff4d9;color:#8a6100}.mut{color:#778}.r{text-align:right}
.bar{height:10px;border-radius:5px;background:#0b5fd6;margin:2px 0}.bar.g{background:#1cc88a}
.login{max-width:360px;margin:12vh auto}
@media(max-width:760px){.lay{flex-direction:column}aside{width:auto;display:flex;overflow-x:auto;gap:4px;padding:8px}aside a{white-space:nowrap;margin:0}main{padding:16px}}
"""

_NAV = """{% if current_user.is_authenticated %}<header><span class="brand"><i>&#9986;</i>Barber<b>Store</b></span><span class="pill">Painel Super Admin</span><span class="sp"></span>
<span class="u">{{ current_user.nome }}</span><a href="{{ url_for('trocar_senha') }}" style="text-decoration:none;color:#556">Senha</a>
<form method="post" action="{{ url_for('sair') }}">{{ csrf() }}<button>Sair</button></form></header>
<div class="lay"><aside>{% set ep = request.endpoint or '' %}
<a href="{{ url_for('home') }}" class="{{ 'on' if ep == 'home' }}">Dashboard</a>
<a href="{{ url_for('clientes') }}" class="{{ 'on' if ep.startswith('cliente') }}">Clientes</a>
<a href="{{ url_for('cobrancas') }}" class="{{ 'on' if ep.startswith('cobranca') }}">Cobranças</a>
<a href="{{ url_for('emp_home') }}" class="{{ 'on' if ep.startswith('emp_') }}">Empréstimos</a>
<a href="{{ url_for('logs') }}" class="{{ 'on' if ep == 'logs' }}">Logs</a></aside>{% else %}<div class="lay">{% endif %}"""

_EMP_NAV = """<div class="row"><a class="btn sec" href="{{ url_for('emp_home') }}">Resumo</a>
<a class="btn sec" href="{{ url_for('emp_lista') }}">Empréstimos</a><a class="btn sec" href="{{ url_for('emp_vencimentos') }}">Vencimentos</a>
<a class="btn sec" href="{{ url_for('emp_devedores') }}">Devedores</a><a class="btn sec" href="{{ url_for('emp_relatorios') }}">Relatórios</a>
<a class="btn" href="{{ url_for('emp_novo') }}">+ Novo empréstimo</a>
<form method="post" action="{{ url_for('emp_sair') }}" style="margin-left:auto">{{ csrf() }}<button class="sec sm">Travar módulo</button></form></div>"""

_PAGAR = """<form method="post" action="{{ url_for('emp_pagar', eid=p.emprestimo_id) }}" class="row" style="margin:0">{{ csrf() }}
<input type="hidden" name="parcela_id" value="{{ p.id }}"><input type="hidden" name="voltar" value="{{ request.full_path.rstrip('?') }}">
<input name="valor" value="{{ '%.2f'|format(p.atualizado)|replace('.', ',') }}" size="8" style="width:90px">
<select name="forma">{% for f in formas %}<option>{{ f }}</option>{% endfor %}</select><button class="sm">Receber</button></form>"""

_T = {}
_T["base"] = ("<!doctype html><html lang='pt-br'><head><meta charset='utf-8'>"
              "<meta name='viewport' content='width=device-width,initial-scale=1'><title>BarberStore · Painel</title>"
              f"<style>{_CSS}</style></head><body>{_NAV}<main>"
              "{% for c, m in get_flashed_messages(with_categories=true) %}<div class='fl {{ c }}'>{{ m }}</div>{% endfor %}"
              "{% block c %}{% endblock %}</main></div></body></html>")

_T["login"] = """{% extends "base" %}{% block c %}<div class="login card"><h1>Painel Super Admin</h1>
<form method="post">{{ csrf() }}<label>E-mail</label><input name="email" type="email" required autofocus>
<label style="margin-top:8px">Senha</label><input name="senha" type="password" required>
<label style="margin:8px 0"><input type="checkbox" name="lembrar" value="1" style="width:auto"> Manter conectado</label>
<button style="width:100%">Entrar</button></form></div>{% endblock %}"""

_T["senha"] = """{% extends "base" %}{% block c %}<h1>Trocar senha</h1><form method="post" class="card" style="max-width:360px">{{ csrf() }}
<label>Senha atual</label><input type="password" name="atual" required><label>Nova senha (8+)</label><input type="password" name="nova" required>
<label>Repita a nova senha</label><input type="password" name="nova2" required><br><br><button>Salvar</button></form>{% endblock %}"""

_T["pin"] = """{% extends "base" %}{% block c %}<div class="login card"><h1>Módulo de empréstimos</h1>
<p class="mut">Confirme sua senha para continuar (vale por 30 minutos).</p>
<form method="post">{{ csrf() }}<input type="hidden" name="next" value="{{ prox }}"><input type="password" name="senha" required autofocus>
<br><br><button style="width:100%">Desbloquear</button></form></div>{% endblock %}"""

_T["dashboard"] = """{% extends "base" %}{% block c %}<h1>Visão geral</h1><div class="cards">
<div><small>Clientes ativos</small><b>{{ n_ativos }}</b></div><div><small>Em teste</small><b>{{ n_teste }}</b></div>
<div><small>Receita mensal (MRR)</small><b>{{ mrr|brl }}</b></div><div><small>Recebido no mês</small><b>{{ recebido_mes|brl }}</b></div>
<div><small>Inadimplentes</small><b>{{ inad }}</b></div><div><small>Valor em atraso</small><b>{{ valor_atrasado|brl }}</b></div></div>
<h2>Precisam de atenção</h2><div class="wrap"><table><tr><th>Cliente</th><th>Situação</th></tr>
{% for c in atencao %}<tr><td><a href="{{ url_for('cliente', cid=c.id) }}">{{ c.nome }}</a></td><td>
{% if c.em_atraso %}<span class="b atraso">cobrança em atraso</span> {% endif %}{% if c in offline %}<span class="b erro">offline</span> {% endif %}
{% if c.bloqueado %}<span class="b suspenso">bloqueado</span>{% endif %}</td></tr>
{% else %}<tr><td colspan="2" class="mut">Nada pendente.</td></tr>{% endfor %}</table></div>
<h2>Últimas ações</h2><div class="wrap"><table>{% for l in logs %}<tr><td class="mut">{{ l.criado_em.strftime('%d/%m %H:%M') }}</td><td>{{ l.acao }}</td><td>{{ l.detalhe }}</td></tr>{% endfor %}</table></div>{% endblock %}"""

_T["clientes"] = """{% extends "base" %}{% block c %}<h1>Clientes do sistema</h1>
<div class="row"><form class="row"><select name="status" onchange="this.form.submit()"><option value="">Todos</option>
{% for s in status_lista %}<option {{ 'selected' if s == st }}>{{ s }}</option>{% endfor %}</select>
<input name="q" value="{{ busca }}" placeholder="Buscar nome"><button class="sec">Buscar</button></form>
<a class="btn" href="{{ url_for('cliente_novo') }}">+ Novo cliente</a>
<form method="post" action="{{ url_for('clientes_checar_todos') }}">{{ csrf() }}<button class="sec">Checar todos</button></form></div>
<div class="wrap"><table><tr><th>Cliente</th><th>Status</th><th>Plano</th><th class="r">Mensal</th><th>Monitor</th><th>Faturou hoje</th></tr>
{% for c in lista %}<tr><td><a href="{{ url_for('cliente', cid=c.id) }}">{{ c.nome }}</a>{% if c.em_atraso %} <span class="b atraso">atraso</span>{% endif %}</td>
<td><span class="b {{ c.status }}">{{ c.status }}</span></td><td>{{ c.plano or '' }}</td><td class="r">{{ c.valor_mensal|brl }}</td>
<td>{% if c.online is none %}<span class="mut">—</span>{% elif c.online %}<span class="b ok">online {{ c.latencia_ms }}ms</span>{% else %}<span class="b erro" title="{{ c.erro }}">offline</span>{% endif %}</td>
<td>{% if c.online %}{{ (c.snap.get('faturamento_hoje', 0))|brl }}{% endif %}</td></tr>
{% else %}<tr><td colspan="6" class="mut">Nenhum cliente.</td></tr>{% endfor %}</table></div>{% endblock %}"""

_T["cliente"] = """{% extends "base" %}{% block c %}<h1>{{ c.nome if c else 'Novo cliente' }}</h1>
<form method="post" action="{{ url_for('cliente_salvar') }}" class="card grid">{{ csrf() }}{% if c %}<input type="hidden" name="id" value="{{ c.id }}">{% endif %}
<div><label>Nome *</label><input name="nome" value="{{ c.nome if c }}" required></div>
<div><label>Responsável</label><input name="responsavel" value="{{ c.responsavel or '' if c }}"></div>
<div><label>Telefone</label><input name="telefone" value="{{ c.telefone or '' if c }}"></div>
<div><label>E-mail</label><input name="email" value="{{ c.email or '' if c }}"></div>
<div><label>URL do sistema do cliente</label><input name="url" value="{{ c.url or '' if c }}" placeholder="https://cliente.up.railway.app"></div>
<div><label>Plano</label><input name="plano" value="{{ c.plano or '' if c }}"></div>
<div><label>Valor mensal (R$)</label><input name="valor_mensal" value="{{ '%.2f'|format(c.valor_mensal)|replace('.', ',') if c else '0,00' }}"></div>
<div><label>Dia do vencimento (1-28)</label><input name="dia_venc" type="number" min="1" max="28" value="{{ c.dia_venc if c else 10 }}"></div>
<div><label>Início</label><input name="inicio" type="date" value="{{ (c.inicio if c else hoje) }}"></div>
<div><label>Status</label><select name="status">{% for s in status_lista %}<option {{ 'selected' if c and c.status == s }}>{{ s }}</option>{% endfor %}</select></div>
<div style="grid-column:1/-1"><label>Observações</label><textarea name="obs" rows="2">{{ c.obs or '' if c }}</textarea></div>
<div><button>Salvar</button></div></form>
{% if c %}<div class="card"><h2 style="margin-top:0">Monitor</h2>
<p>{% if c.online is none %}Ainda não verificado.{% elif c.online %}<span class="b ok">online</span> {{ c.latencia_ms }}ms{% else %}<span class="b erro">offline</span> {{ c.erro }}{% endif %}
{% if c.ultimo_check %}<span class="mut"> · última checagem {{ c.ultimo_check.strftime('%d/%m %H:%M') }}</span>{% endif %}</p>
{% if c.online %}<p class="mut">Hoje: {{ c.snap.get('vendas_hoje', 0) }} vendas · {{ c.snap.get('faturamento_hoje', 0)|brl }} · Mês: {{ c.snap.get('faturamento_mes', 0)|brl }}</p>{% endif %}
<div class="row"><form method="post" action="{{ url_for('cliente_checar', cid=c.id) }}">{{ csrf() }}<button class="sec">Checar agora</button></form>
<form method="post" action="{{ url_for('cliente_token', cid=c.id) }}" onsubmit="return confirm('Gerar novo token? O MONITOR_TOKEN do cliente precisa ser atualizado.')">{{ csrf() }}<button class="sec">Novo token</button></form></div>
<p class="mut" style="word-break:break-all">MONITOR_TOKEN do cliente: <code>{{ c.token }}</code></p>
<form method="post" action="{{ url_for('cliente_bloqueio', cid=c.id) }}" class="row">{{ csrf() }}<input name="mensagem" placeholder="Mensagem na tela de bloqueio" size="40">
{% if c.bloqueado %}<button name="acao" value="desbloquear">Desbloquear</button>{% else %}<button name="acao" value="bloquear" class="red">Bloquear acesso</button>{% endif %}</form></div>
<h2>Cobranças</h2><div class="wrap"><table><tr><th>Competência</th><th>Vencimento</th><th class="r">Valor</th><th>Status</th></tr>
{% for x in cobs %}<tr><td>{{ x.competencia }}</td><td>{{ x.vencimento|dia }}</td><td class="r">{{ x.valor|brl }}</td><td><span class="b {{ 'atraso' if x.atrasada else x.status }}">{{ 'atrasada' if x.atrasada else x.status }}</span></td></tr>
{% else %}<tr><td colspan="4" class="mut">Sem cobranças.</td></tr>{% endfor %}</table></div>
<form method="post" action="{{ url_for('cliente_excluir', cid=c.id) }}" class="card row" style="margin-top:18px">{{ csrf() }}
<input name="confirmar" placeholder="Digite o nome exato para excluir" size="34"><button class="red sm">Excluir cliente</button></form>{% endif %}{% endblock %}"""

_T["cobrancas"] = """{% extends "base" %}{% block c %}<h1>Cobranças</h1><div class="row">
{% for s in ['aberta', 'atrasada', 'paga', 'cancelada', 'todas'] %}<a class="btn {{ '' if s == st else 'sec' }}" href="?status={{ s }}">{{ s }}</a>{% endfor %}
<form method="post" action="{{ url_for('cobranca_gerar') }}" class="row" style="margin-left:auto">{{ csrf() }}<input name="competencia" value="{{ comp }}" size="8"><button class="sec">Gerar mensalidades</button></form></div>
<details class="card"><summary>Nova cobrança avulsa</summary><form method="post" action="{{ url_for('cobranca_nova') }}" class="grid" style="margin-top:10px">{{ csrf() }}
<div><label>Cliente</label><select name="cliente_id">{% for c in clientes %}<option value="{{ c.id }}">{{ c.nome }}</option>{% endfor %}</select></div>
<div><label>Competência</label><input name="competencia" value="{{ comp }}"></div><div><label>Valor (vazio = mensal)</label><input name="valor"></div>
<div><label>Vencimento</label><input type="date" name="vencimento" required></div><div><label>Obs</label><input name="obs"></div><div><button>Criar</button></div></form></details>
<div class="wrap"><table><tr><th>Cliente</th><th>Comp.</th><th>Vencimento</th><th class="r">Valor</th><th>Status</th><th></th></tr>
{% for x in lista %}<tr><td><a href="{{ url_for('cliente', cid=x.cliente_id) }}">{{ x.cliente.nome }}</a></td><td>{{ x.competencia }}</td><td>{{ x.vencimento|dia }}</td>
<td class="r">{{ x.valor|brl }}</td><td><span class="b {{ 'atraso' if x.atrasada else x.status }}">{{ 'atrasada' if x.atrasada else x.status }}</span></td><td class="row" style="margin:0">
{% if x.status == 'aberta' %}<form method="post" action="{{ url_for('cobranca_pagar', xid=x.id) }}" class="row" style="margin:0">{{ csrf() }}<input type="hidden" name="voltar" value="{{ request.full_path.rstrip('?') }}">
<select name="forma">{% for f in formas %}<option>{{ f }}</option>{% endfor %}</select><button class="sm">Pagou</button></form>
<form method="post" action="{{ url_for('cobranca_cancelar', xid=x.id) }}" style="margin:0">{{ csrf() }}<input type="hidden" name="voltar" value="{{ request.full_path.rstrip('?') }}"><button class="sec sm">Cancelar</button></form>
{% if x.cliente.telefone %}<a class="btn sec sm" target="_blank" href="{{ wa(x.cliente.telefone, 'Olá! Lembrete da mensalidade ' ~ x.competencia ~ ' (' ~ (x.valor|brl) ~ '), vencimento ' ~ (x.vencimento|dia) ~ '.') }}">WhatsApp</a>{% endif %}{% endif %}</td></tr>
{% else %}<tr><td colspan="6" class="mut">Nada por aqui.</td></tr>{% endfor %}
<tr><th colspan="3">Total listado</th><th class="r">{{ total|brl }}</th><th colspan="2"></th></tr></table></div>{% endblock %}"""

_T["logs"] = """{% extends "base" %}{% block c %}<h1>Log de auditoria</h1><form class="row"><input name="acao" value="{{ acao }}" placeholder="Filtrar ação"><button class="sec">Filtrar</button></form>
<div class="wrap"><table><tr><th>Quando</th><th>Usuário</th><th>Ação</th><th>Detalhe</th><th>IP</th></tr>
{% for l in lista %}<tr><td>{{ l.criado_em.strftime('%d/%m/%Y %H:%M') }}</td><td>{{ l.email or '' }}</td><td>{{ l.acao }}</td><td>{{ l.detalhe }}</td><td class="mut">{{ l.ip }}</td></tr>{% endfor %}</table></div>{% endblock %}"""

_T["emp_dashboard"] = ("""{% extends "base" %}{% block c %}<h1>Empréstimos</h1>""" + _EMP_NAV + """<div class="cards">
<div><small>A receber</small><b>{{ m.a_receber|brl }}</b></div><div><small>Capital na rua</small><b>{{ m.capital|brl }}</b></div>
<div><small>Em atraso</small><b>{{ m.em_atraso|brl }}</b><small>{{ '%.1f'|format(m.inad) }}% · {{ m.n_devedores_atraso }} devedor(es)</small></div>
<div><small>Encargos acumulados</small><b>{{ m.encargos|brl }}</b></div><div><small>Vence hoje</small><b>{{ m.vence_hoje|brl }}</b></div>
<div><small>Próximos 7 dias</small><b>{{ m.prox7|brl }}</b></div><div><small>Recebido no mês</small><b>{{ m.recebido_mes|brl }}</b></div>
<div><small>Juros no mês</small><b>{{ m.juros_mes|brl }}</b></div><div><small>Total emprestado</small><b>{{ m.emprestado|brl }}</b></div>
<div><small>Empréstimos ativos</small><b>{{ m.n_ativos }}</b></div></div><h2>Parcelas em atraso</h2><div class="wrap"><table>
<tr><th>Devedor</th><th>Parcela</th><th>Venceu</th><th class="r">Atualizado</th></tr>{% for p in atrasadas %}
<tr><td><a href="{{ url_for('emp_detalhe', eid=p.emprestimo_id) }}">{{ p.emprestimo.devedor.nome }}</a></td><td>{{ p.numero }}/{{ p.emprestimo.n_parcelas }}</td>
<td>{{ p.vencimento|dia }} ({{ p.dias_atraso }}d)</td><td class="r">{{ p.atualizado|brl }}</td></tr>{% else %}<tr><td colspan="4" class="mut">Sem atrasos.</td></tr>{% endfor %}</table></div>{% endblock %}""")

_T["emp_lista"] = ("""{% extends "base" %}{% block c %}<h1>Empréstimos</h1>""" + _EMP_NAV + """<div class="row">
{% for s in ['ativo', 'atraso', 'quitado', 'cancelado', 'todos'] %}<a class="btn {{ '' if s == st else 'sec' }}" href="?status={{ s }}&q={{ busca }}">{{ s }}</a>{% endfor %}
<form class="row"><input type="hidden" name="status" value="{{ st }}"><input name="q" value="{{ busca }}" placeholder="Devedor"><button class="sec">Buscar</button></form></div>
<div class="wrap"><table><tr><th>#</th><th>Devedor</th><th>Tipo</th><th class="r">Emprestado</th><th class="r">Total</th><th class="r">Restante</th><th>Parcelas</th><th>Status</th></tr>
{% for e in lista %}<tr><td><a href="{{ url_for('emp_detalhe', eid=e.id) }}">{{ e.id }}</a></td><td>{{ e.devedor.nome }}</td><td>{{ e.tipo }} {{ e.taxa }}%</td>
<td class="r">{{ e.principal|brl }}</td><td class="r">{{ e.total|brl }}</td><td class="r">{{ e.restante|brl }}</td><td>{{ e.qtd_pagas }}/{{ e.n_parcelas }}</td>
<td><span class="b {{ 'atraso' if e.atrasado else e.status }}">{{ 'atrasado' if e.atrasado else e.status }}</span></td></tr>
{% else %}<tr><td colspan="8" class="mut">Nenhum empréstimo.</td></tr>{% endfor %}</table></div>{% endblock %}""")

_T["emp_novo"] = ("""{% extends "base" %}{% block c %}<h1>Novo empréstimo</h1>""" + _EMP_NAV + """
<form method="post" id="fe" class="card grid">{{ csrf() }}
<div><label>Devedor existente</label><select name="devedor_id"><option value="">— novo devedor —</option>
{% for d in devedores %}<option value="{{ d.id }}" {{ 'selected' if (f.get('devedor_id')|int(0) or devedor_sel) == d.id }}>{{ d.nome }}</option>{% endfor %}</select></div>
<div><label>Nome (se novo)</label><input name="nome_novo" value="{{ f.get('nome_novo', '') }}"></div>
<div><label>CPF (se novo)</label><input name="cpf_novo" value="{{ f.get('cpf_novo', '') }}"></div><div><label>Telefone (se novo)</label><input name="telefone_novo" value="{{ f.get('telefone_novo', '') }}"></div>
<div><label>Valor emprestado</label><input name="principal" value="{{ f.get('principal', '') }}" required></div>
<div><label>Taxa % ao mês</label><input name="taxa" value="{{ f.get('taxa', '') }}" required></div>
<div><label>Tipo</label><select name="tipo">{% for k, v in tipos.items() %}<option value="{{ k }}" {{ 'selected' if f.get('tipo') == k }}>{{ v }}</option>{% endfor %}</select></div>
<div><label>Nº de parcelas</label><input name="n_parcelas" type="number" value="{{ f.get('n_parcelas', 1) }}"></div>
<div><label>Data do empréstimo</label><input name="data" type="date" value="{{ f.get('data', hoje) }}"></div>
<div><label>1º vencimento (vazio = +1 mês)</label><input name="primeiro_venc" type="date" value="{{ f.get('primeiro_venc', '') }}"></div>
<div><label>Multa % (atraso)</label><input name="multa_pct" value="{{ f.get('multa_pct', '2') }}"></div><div><label>Mora % ao mês</label><input name="mora_pct_mes" value="{{ f.get('mora_pct_mes', '1') }}"></div>
<div style="grid-column:1/-1"><label>Observações</label><input name="obs" value="{{ f.get('obs', '') }}"></div>
<div class="row"><button type="button" class="sec" onclick="sim()">Simular</button><button>Registrar empréstimo</button></div></form>
<div id="sim"></div>
<script>async function sim(){const r=await fetch("{{ url_for('emp_simular') }}",{method:"POST",body:new FormData(document.getElementById('fe')),headers:{"X-CSRF":"{{ csrf_token() }}"}});
const d=await r.json(),o=document.getElementById('sim');if(!d.ok){o.innerHTML='<div class="fl erro">'+d.erro+'</div>';return}
o.innerHTML='<p><b>Total: '+d.total+'</b> · Juros: '+d.juros_total+'</p><div class="wrap"><table><tr><th>#</th><th>Vencimento</th><th>Principal</th><th>Juros</th><th>Valor</th></tr>'+
d.parcelas.map(p=>'<tr><td>'+p.n+'</td><td>'+p.venc+'</td><td>'+p.principal+'</td><td>'+p.juros+'</td><td>'+p.valor+'</td></tr>').join('')+'</table></div>'}</script>{% endblock %}""")

_T["emp_detalhe"] = ("""{% extends "base" %}{% block c %}<h1>Empréstimo #{{ e.id }} — {{ e.devedor.nome }}</h1>""" + _EMP_NAV + """
<div class="cards"><div><small>Emprestado</small><b>{{ e.principal|brl }}</b></div><div><small>Total com juros</small><b>{{ e.total|brl }}</b></div>
<div><small>Pago</small><b>{{ e.pago|brl }}</b></div><div><small>Restante</small><b>{{ e.restante|brl }}</b></div>
<div><small>Condições</small><b style="font-size:14px">{{ tipos[e.tipo] }} · {{ e.taxa }}% a.m.</b><small>multa {{ e.multa_pct }}% · mora {{ e.mora_pct_mes }}%/mês</small></div>
<div><small>Status</small><b><span class="b {{ 'atraso' if e.atrasado else e.status }}">{{ 'atrasado' if e.atrasado else e.status }}</span></b></div></div>
{% if e.obs %}<p class="mut">{{ e.obs }}</p>{% endif %}
<div class="wrap"><table><tr><th>#</th><th>Vencimento</th><th class="r">Valor</th><th class="r">Pago</th><th class="r">Atualizado</th><th>Receber / ajustar</th></tr>
{% for p in e.parcelas %}<tr><td>{{ p.numero }}</td><td>{{ p.vencimento|dia }}{% if p.dias_atraso %} <span class="b atraso">{{ p.dias_atraso }}d</span>{% endif %}</td>
<td class="r">{{ p.valor|brl }}</td><td class="r">{{ p.pago|brl }}</td><td class="r">{{ p.atualizado|brl if not p.quitada else '—' }}</td>
<td>{% if p.quitada %}<span class="b ok">quitada</span>{% elif e.status != 'cancelado' %}""" + _PAGAR + """
<details><summary class="mut">ajustar</summary><form method="post" action="{{ url_for('emp_ajustar_parcela', eid=e.id, pid=p.id) }}" class="row">{{ csrf() }}
<input type="date" name="vencimento" value="{{ p.vencimento }}"><input name="valor" value="{{ '%.2f'|format(p.valor)|replace('.', ',') }}" style="width:90px"><button class="sec sm">Salvar</button></form></details>{% endif %}</td></tr>{% endfor %}</table></div>
{% if e.status == 'ativo' %}<div class="row" style="margin-top:12px">
<form method="post" action="{{ url_for('emp_quitar', eid=e.id) }}" class="row" onsubmit="return confirm('Quitar o empréstimo agora?')">{{ csrf() }}<input name="valor" placeholder="Valor da quitação (vazio = parcela)" size="30">
<select name="forma">{% for f in formas %}<option>{{ f }}</option>{% endfor %}</select><button>Quitar</button></form>
<form method="post" action="{{ url_for('emp_cancelar', eid=e.id) }}" onsubmit="return confirm('Cancelar este empréstimo?')">{{ csrf() }}<button class="red">Cancelar empréstimo</button></form></div>{% endif %}
<h2>Pagamentos</h2><div class="wrap"><table><tr><th>Data</th><th>Parcela</th><th class="r">Valor</th><th class="r">Principal</th><th class="r">Juros+enc.</th><th>Forma</th><th></th></tr>
{% for x in e.pagamentos %}<tr style="{{ 'opacity:.5;text-decoration:line-through' if x.estornado }}"><td>{{ x.criado_em.strftime('%d/%m/%Y %H:%M') }}</td><td>{{ x.parcela.numero }}</td>
<td class="r">{{ x.valor|brl }}</td><td class="r">{{ x.principal|brl }}</td><td class="r">{{ x.juros|brl }}</td><td>{{ x.forma or '' }}</td>
<td>{% if not x.estornado %}<form method="post" action="{{ url_for('emp_estornar', xid=x.id) }}" onsubmit="return confirm('Estornar este pagamento?')">{{ csrf() }}<button class="sec sm">Estornar</button></form>{% endif %}</td></tr>
{% else %}<tr><td colspan="7" class="mut">Sem pagamentos.</td></tr>{% endfor %}</table></div>{% endblock %}""")

_T["emp_vencimentos"] = ("""{% extends "base" %}{% block c %}<h1>Vencimentos</h1>""" + _EMP_NAV + """
{% macro tabela(titulo, lista) %}<h2>{{ titulo }} ({{ lista|length }})</h2><div class="wrap"><table><tr><th>Devedor</th><th>Parcela</th><th>Vencimento</th><th class="r">Atualizado</th><th>Receber</th><th></th></tr>
{% for p in lista %}<tr><td><a href="{{ url_for('emp_detalhe', eid=p.emprestimo_id) }}">{{ p.emprestimo.devedor.nome }}</a></td><td>{{ p.numero }}/{{ p.emprestimo.n_parcelas }}</td>
<td>{{ p.vencimento|dia }}</td><td class="r">{{ p.atualizado|brl }}</td><td>""" + _PAGAR.replace("formas", "formas") + """</td>
<td>{% if p.emprestimo.devedor.telefone %}<a class="btn sec sm" target="_blank" href="{{ wa(p.emprestimo.devedor.telefone, 'Olá ' ~ p.emprestimo.devedor.nome ~ ', sua parcela ' ~ p.numero ~ ' de ' ~ (p.atualizado|brl) ~ ' vence/venceu em ' ~ (p.vencimento|dia) ~ '.') }}">WhatsApp</a>{% endif %}</td></tr>
{% else %}<tr><td colspan="6" class="mut">Nada.</td></tr>{% endfor %}</table></div>{% endmacro %}
{{ tabela('Em atraso', atrasadas) }}{{ tabela('Vencem hoje', hoje_l) }}
<form class="row" style="margin-top:14px">Próximos <input name="dias" type="number" value="{{ dias }}" style="width:70px"> dias <button class="sec sm">Ver</button></form>{{ tabela('Próximas', proximas) }}{% endblock %}""")

_T["emp_devedores"] = ("""{% extends "base" %}{% block c %}<h1>Devedores</h1>""" + _EMP_NAV + """
<form class="row"><input name="q" value="{{ busca }}" placeholder="Buscar"><button class="sec">Buscar</button></form>
<details class="card"><summary>+ Novo devedor</summary><form method="post" action="{{ url_for('emp_devedor_salvar') }}" class="grid" style="margin-top:10px">{{ csrf() }}
<div><label>Nome *</label><input name="nome" required></div><div><label>CPF</label><input name="cpf"></div><div><label>Telefone</label><input name="telefone"></div>
<div><label>Endereço</label><input name="endereco"></div><div><label>Obs</label><input name="obs"></div><div><button>Salvar</button></div></form></details>
<div class="wrap"><table><tr><th>Nome</th><th>Telefone</th><th>Empréstimos</th><th>Score</th></tr>{% for d in lista %}
<tr><td><a href="{{ url_for('emp_devedor', did=d.id) }}">{{ d.nome }}</a></td><td>{{ d.telefone or '' }}</td><td>{{ d.emprestimos|length }}</td>
<td>{% set s = score(d) %}<span class="b {{ score_txt(s) }}">{{ score_txt(s) }}{% if s is not none %} {{ s }}{% endif %}</span></td></tr>
{% else %}<tr><td colspan="4" class="mut">Nenhum devedor.</td></tr>{% endfor %}</table></div>{% endblock %}""")

_T["emp_devedor"] = ("""{% extends "base" %}{% block c %}<h1>{{ d.nome }}</h1>""" + _EMP_NAV + """
<form method="post" action="{{ url_for('emp_devedor_salvar') }}" class="card grid">{{ csrf() }}<input type="hidden" name="id" value="{{ d.id }}">
<div><label>Nome</label><input name="nome" value="{{ d.nome }}" required></div><div><label>CPF</label><input name="cpf" value="{{ d.cpf or '' }}"></div>
<div><label>Telefone</label><input name="telefone" value="{{ d.telefone or '' }}"></div><div><label>Endereço</label><input name="endereco" value="{{ d.endereco or '' }}"></div>
<div style="grid-column:1/-1"><label>Obs</label><textarea name="obs" rows="2">{{ d.obs or '' }}</textarea></div><div><button>Salvar</button></div></form>
<p>{% set s = score(d) %}Score de pagamento: <span class="b {{ score_txt(s) }}">{{ score_txt(s) }}{% if s is not none %} ({{ s }}){% endif %}</span>
<a class="btn" style="margin-left:12px" href="{{ url_for('emp_novo', devedor=d.id) }}">+ Novo empréstimo</a></p>
<div class="wrap"><table><tr><th>#</th><th>Data</th><th class="r">Emprestado</th><th class="r">Restante</th><th>Status</th></tr>{% for e in d.emprestimos %}
<tr><td><a href="{{ url_for('emp_detalhe', eid=e.id) }}">{{ e.id }}</a></td><td>{{ e.data_emprestimo|dia }}</td><td class="r">{{ e.principal|brl }}</td><td class="r">{{ e.restante|brl }}</td>
<td><span class="b {{ e.status }}">{{ e.status }}</span></td></tr>{% endfor %}</table></div>{% endblock %}""")

_T["emp_relatorios"] = ("""{% extends "base" %}{% block c %}<h1>Relatórios</h1>""" + _EMP_NAV + """
<form class="row">De <input type="date" name="de" value="{{ de }}"> até <input type="date" name="ate" value="{{ ate }}"><button class="sec">Filtrar</button>
<a class="btn sec" href="?de={{ de }}&ate={{ ate }}&csv=1">Baixar CSV</a></form>
<div class="cards"><div><small>Recebido no período</small><b>{{ tot|brl }}</b></div><div><small>Principal</small><b>{{ principal|brl }}</b></div>
<div><small>Juros + encargos</small><b>{{ juros|brl }}</b></div><div><small>Emprestado no período</small><b>{{ emprestado|brl }}</b></div></div>
<h2>Últimos 6 meses</h2><div class="card">{% for m in meses %}<div style="margin-bottom:8px"><b>{{ m.rotulo }}</b> <span class="mut">recebido {{ m.recebido|brl }} · emprestado {{ m.emprestado|brl }}</span>
<div class="bar g" style="width:{{ (m.recebido / maior * 100)|round(1) }}%"></div><div class="bar" style="width:{{ (m.emprestado / maior * 100)|round(1) }}%"></div></div>{% endfor %}
<small class="mut">verde = recebido · azul = emprestado</small></div>
<h2>Recebimentos</h2><div class="wrap"><table><tr><th>Data</th><th>Devedor</th><th>Parcela</th><th class="r">Valor</th><th>Forma</th></tr>{% for x in pg %}
<tr><td>{{ x.criado_em.strftime('%d/%m/%Y %H:%M') }}</td><td>{{ x.emprestimo.devedor.nome }}</td><td>{{ x.parcela.numero }}/{{ x.emprestimo.n_parcelas }}</td>
<td class="r">{{ x.valor|brl }}</td><td>{{ x.forma or '' }}</td></tr>{% else %}<tr><td colspan="5" class="mut">Sem recebimentos.</td></tr>{% endfor %}</table></div>{% endblock %}""")

app.jinja_loader = DictLoader(_T)


# ====================================================================== inicialização e CLI
def _bootstrap():
    db.create_all()
    if Usuario.query.count() == 0:
        db.session.add(Usuario(nome=os.getenv("ADMIN_NOME", "Administrador"),
                               email=os.getenv("ADMIN_EMAIL", "admin@painel.com").lower(),
                               senha_hash=generate_password_hash(os.getenv("ADMIN_SENHA", "admin123"))))
        db.session.commit()


with app.app_context():
    try:
        _bootstrap()
    except Exception as e:  # noqa: BLE001
        print("Aviso: não foi possível preparar o banco:", e)


@app.cli.command("checar-clientes")
def cli_checar():
    """Consulta o monitor de todos os clientes (rode a cada 5 min no cron)."""
    print(f"{checar(ClienteSaas.query.all())} cliente(s) verificados.")


@app.cli.command("gerar-cobrancas")
def cli_cobrancas():
    """Gera as mensalidades do mês para os clientes ativos (rode todo dia 1)."""
    n = gerar_cobrancas()
    db.session.commit()
    print(f"{n} cobrança(s) gerada(s).")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5001")))
