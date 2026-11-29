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


def fmt_dt(v):
    return v.strftime("%d/%m/%Y %H:%M") if v else ""


app.add_template_filter(fmt_dia, "dia")
app.add_template_filter(fmt_dt, "dt")
app.add_template_filter(fmt_brl, "brl")
app.jinja_env.globals.update(csrf=csrf, sa_wa=wa_url, sa_tipos=TIPOS,
                             sa_score=score_devedor, sa_score_txt=classificar_score)


@app.context_processor
def _ctx():
    return dict(csrf_token=_csrf_token())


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
    return render_template("superadmin/dashboard.html", n_ativos=len(ativos), n_teste=sum(1 for c in cs if c.status == "teste"),
        mrr=sum((c.valor_mensal for c in ativos), Decimal(0)), inad=len(inad),
        valor_atrasado=sum((x.valor for x in atrasadas), Decimal(0)), recebido_mes=recebido_mes,
        offline=offline, atencao=[c for c in cs if c.id in inad or c in offline or c.bloqueado],
        fat_hoje=sum((Decimal(str(c.snap.get("faturamento_hoje", 0))) for c in cs if c.online), Decimal(0)),
        n_online=sum(1 for c in cs if c.online), n_total=len(cs),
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
    return render_template("superadmin/clientes.html", lista=q.order_by(ClienteSaas.nome).all(), st=st, busca=busca,
                           status_lista=STATUS_CLIENTE)


@app.route("/clientes/<int:cid>")
@login_required
def cliente(cid):
    c = db.session.get(ClienteSaas, cid) or abort(404)
    cobs = sorted(c.cobrancas, key=lambda x: x.vencimento, reverse=True)
    return render_template("superadmin/cliente.html", c=c, cobs=cobs, status_lista=STATUS_CLIENTE, hoje=date.today())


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
    return render_template("superadmin/cobrancas.html", lista=lista, st=st, total=sum((x.valor for x in lista), Decimal(0)),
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


@app.route("/monitor")
@login_required
def monitor():
    cs = ClienteSaas.query.filter(ClienteSaas.status != "cancelado").order_by(ClienteSaas.nome).all()
    return render_template("superadmin/monitor.html", lista=cs,
                           tot_hoje=sum((Decimal(str(c.snap.get("faturamento_hoje", 0))) for c in cs if c.online), Decimal(0)),
                           tot_mes=sum((Decimal(str(c.snap.get("faturamento_mes", 0))) for c in cs if c.online), Decimal(0)))


@app.route("/logs")
@login_required
def logs():
    acao = request.args.get("acao", "").strip()
    q = SaLog.query
    if acao:
        q = q.filter(SaLog.acao.like(f"%{acao}%"))
    return render_template("superadmin/logs.html", lista=q.order_by(SaLog.id.desc()).limit(300).all(), acao=acao)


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
    return render_template("superadmin/emp_pin.html", prox=prox)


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
    return render_template("superadmin/emp_dashboard.html", m=metricas(), atrasadas=atrasadas)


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
    return render_template("superadmin/emp_lista.html", lista=lista, st=st, busca=busca)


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
            return render_template("superadmin/emp_novo.html", devedores=devedores, f=f, hoje=date.today(), devedor_sel=0)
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
    return render_template("superadmin/emp_novo.html", devedores=devedores, f={}, hoje=date.today(),
                           devedor_sel=to_int(request.args.get("devedor")))


@app.route("/emprestimos/<int:eid>")
@emp_required
def emp_detalhe(eid):
    e = db.session.get(Emprestimo, eid) or abort(404)
    return render_template("superadmin/emp_detalhe.html", e=e, formas=FORMAS)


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
    return render_template("superadmin/emp_devedores.html", lista=q.order_by(Devedor.nome).all(), busca=busca)


@app.route("/emprestimos/devedores/<int:did>")
@emp_required
def emp_devedor(did):
    d = db.session.get(Devedor, did) or abort(404)
    return render_template("superadmin/emp_devedor.html", d=d)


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
    return render_template("superadmin/emp_relatorios.html", de=de, ate=ate, pg=pg, meses=meses, maior=maior,
                           tot=sum((x.valor for x in pg), Decimal(0)), juros=sum((x.juros for x in pg), Decimal(0)),
                           principal=sum((x.principal for x in pg), Decimal(0)), emprestado=Decimal(novos or 0))


# ====================================================================== telas (templates embutidos)
_CSS = r""":root{--azul:#0b5fd6;--linha:#e6e9f2;--txt:#2b3550;--mut:#778}
*{box-sizing:border-box}body{margin:0;font:15px 'Segoe UI',system-ui,sans-serif;background:#f1f3f9;color:var(--txt)}
a{color:var(--azul)}h1{font-size:26px;margin:0 0 18px;color:#1e2a4a}h2{font-size:18px;margin:0 0 12px;color:#1e2a4a}h3{font-size:15px;margin:0 0 8px;color:#1e2a4a}
header.top{position:sticky;top:0;z-index:5;height:56px;background:#fff;box-shadow:0 1px 6px #0000001a;display:flex;align-items:center;gap:12px;padding:0 18px}
.logo{display:flex;align-items:center;gap:10px;font-size:19px;font-weight:600;color:#1e2a4a}.logo i{width:34px;height:34px;border-radius:50%;background:var(--azul);color:#fff;display:grid;place-items:center;font-style:normal;font-size:16px}
.logo b{color:var(--azul)}.pill{background:#e8f0fd;color:var(--azul);border-radius:99px;padding:4px 12px;font-size:12px;font-weight:600}.pill.lock{background:#fff4d9;color:#8a6100}.sp{flex:1}
header.top a{color:#556;text-decoration:none;font-size:14px}header.top form{margin:0}header.top button{background:none;border:0;color:#2b3550;font:inherit;cursor:pointer;padding:6px 10px}
.wrap{display:flex;min-height:calc(100vh - 56px)}nav.side{width:224px;flex:none;background:linear-gradient(180deg,#0d6efd,#0a4fc0);padding:12px 10px}
nav.side .grp{color:#ffffffb3;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;padding:14px 14px 6px}
nav.side a{display:block;color:#fff;text-decoration:none;font-weight:600;padding:10px 14px;border-radius:8px;margin-bottom:3px;opacity:.92}nav.side a:hover{background:#ffffff26}nav.side a.on{background:#ffffff40;opacity:1}
nav.side svg{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;margin-right:10px;vertical-align:-4px}
main{flex:1;min-width:0;max-width:1220px;padding:24px 26px}
.box{background:#fff;border-radius:10px;padding:18px;box-shadow:0 1px 5px #00000012;margin-bottom:18px}.box.flat{padding:0;overflow:hidden}
.hd{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:14px 18px}.box:not(.flat)>.hd{padding:0 0 12px}.hd h2{margin:0}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:16px;margin-bottom:20px}
.stat{--c:#4e73df;background:#fff;border-radius:8px;border-left:4px solid var(--c);padding:14px 16px;box-shadow:0 1px 5px #00000012}
.stat.azul{--c:#4e73df}.stat.indigo{--c:#6f6af8}.stat.verde{--c:#1cc88a}.stat.amarelo{--c:#f6c23e}.stat.vermelho{--c:#e74a3b}.stat.ciano{--c:#36b9cc}.stat.roxo{--c:#8e5cd9}
.stat small{display:block;color:var(--c);font-weight:700;font-size:12px;text-transform:uppercase;margin-bottom:4px}.stat strong{display:block;font-size:24px;color:var(--txt)}.stat em{display:block;font-style:normal;color:var(--mut);font-size:12px;margin-top:3px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:18px;margin-bottom:18px}.grid2>.box{margin-bottom:0}
.tbl-w{overflow-x:auto}.tbl{width:100%;border-collapse:collapse}.tbl th,.tbl td{padding:10px 14px;text-align:left;border-bottom:1px solid var(--linha);vertical-align:middle}
.tbl th{background:#f7f8fc;font-size:12px;color:#667;text-transform:uppercase;white-space:nowrap}.tbl tr:last-child td{border-bottom:0}.tbl tr.late td{background:#fff6f5}
.num{text-align:right!important}.nw{white-space:nowrap}.mut{color:var(--mut)}.pq{font-size:13px}.vazio{padding:28px;text-align:center;color:var(--mut)}
.acoes{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.acoes form{margin:0}form.pagar{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:0}form.pagar input{width:95px}form.pagar select{width:auto}
label{display:block;font-size:13px;color:#667;margin-bottom:3px}input,select,textarea{width:100%;padding:8px 10px;border:1px solid #cfd6e4;border-radius:6px;font:inherit;background:#fff;color:var(--txt)}
input:focus,select:focus,textarea:focus{outline:2px solid #0b5fd633;border-color:var(--azul)}textarea{min-height:70px;resize:vertical}
.acoes input,.acoes select,.pagar input,.pagar select{width:auto}
.fg{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin-bottom:14px}.fg .full{grid-column:1/-1}
.filtros{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin-bottom:16px}.filtros input,.filtros select{width:auto;min-width:170px}
details.novo{background:#fff;border-radius:10px;box-shadow:0 1px 5px #00000012;margin-bottom:18px}details.novo>summary{padding:14px 18px;cursor:pointer;font-weight:600;color:var(--azul)}details.novo>div{padding:0 18px 18px}
.btn,button.btn{display:inline-block;background:var(--azul);color:#fff;border:0;border-radius:6px;padding:9px 16px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
.btn.pq{padding:5px 11px;font-size:13px}.btn.sec{background:#fff;color:var(--txt);border:1px solid #d5dbe8}.btn.sec:hover{background:#f1f3f9}
.btn.wa{background:#25d366;color:#fff}.btn.verde{background:#1cc88a}.btn.verm{background:#e74a3b}
.badge{display:inline-block;padding:2px 10px;border-radius:99px;font-size:12px;font-weight:600;background:#e8ecf5;color:#445}.badge.ok{background:#e3f6ec;color:#1d7a43}
.badge.erro{background:#fdeceb;color:#b3261e}.badge.aviso{background:#fff4d9;color:#8a6100}.badge.info{background:#e3eeff;color:#0b4bb0}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}.dot.on{background:#1cc88a}.dot.off{background:#e74a3b}
.barra{height:8px;border-radius:4px;background:#e8ecf5;overflow:hidden;min-width:70px;margin-top:4px}.barra i{display:block;height:100%;background:var(--azul)}.barra.v i{background:#1cc88a}
.flash{padding:12px 16px;border-radius:8px;margin-bottom:14px}.flash.ok{background:#e3f6ec;color:#1d5b2c;border:1px solid #bfe6cf}.flash.erro{background:#fdeceb;color:#8c1d18;border:1px solid #f4c6c2}
.code{background:#1e2a4a;color:#e8eefc;font:13px Consolas,monospace;padding:12px;border-radius:8px;white-space:pre-wrap;word-break:break-all}
dl.kv{display:grid;grid-template-columns:170px 1fr;gap:8px 14px;margin:0}dl.kv dt{color:var(--mut)}dl.kv dd{margin:0}
@media(max-width:820px){.wrap{flex-direction:column}nav.side{width:auto;display:flex;overflow-x:auto;gap:4px;padding:8px}nav.side .grp{display:none}nav.side a{white-space:nowrap;margin:0}main{padding:16px}dl.kv{grid-template-columns:1fr}}
@media print{header.top,nav.side,.filtros,.btn{display:none!important}main{padding:0}}
"""

_T = {}
_T["superadmin/base.html"] = r"""{% macro ico(n) -%}
<svg viewBox="0 0 24 24" aria-hidden="true">
{%- if n == 'grid' %}<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/>
{%- elif n == 'users' %}<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>
{%- elif n == 'card' %}<rect x="1" y="4" width="22" height="16" rx="2"/><path d="M1 10h22"/>
{%- elif n == 'pulse' %}<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>
{%- elif n == 'file' %}<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h8"/>
{%- elif n == 'money' %}<path d="M12 1v22M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/>
{%- elif n == 'cal' %}<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>
{%- elif n == 'user' %}<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>
{%- elif n == 'bars' %}<path d="M18 20V10M12 20V4M6 20v-6"/>
{%- elif n == 'home' %}<path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 22V12h6v10"/>
{%- elif n == 'lock' %}<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>
{%- endif %}</svg>
{%- endmacro %}
{% set ep = request.endpoint or '' %}
{% macro item(endpoint, icone, rotulo, ativo) -%}
<a href="{{ url_for(endpoint) }}" class="{{ 'on' if ativo }}">{{ ico(icone) }}{{ rotulo }}</a>
{%- endmacro %}
<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{% block title %}Super Admin{% endblock %} · Super Admin</title>
<style>""" + _CSS + r"""</style>
</head>
<body>
<header class="top">
  <div class="logo"><i>&#9986;</i>Barber<b>Store</b></div>
  <span class="pill">Super Admin</span>
  {% if session.get('emp_ok') %}<span class="pill lock">Empréstimos desbloqueado</span>{% endif %}
  <span class="sp"></span>
  <a href="{{ url_for('trocar_senha') }}">Senha</a>
  <form method="post" action="{{ url_for('sair') }}"><input type="hidden" name="_csrf" value="{{ csrf_token }}"><button>Sair</button></form>
</header>
<div class="wrap">
  <nav class="side">
    <div class="grp">Painel</div>
    {{ item('home', 'grid', 'Visão geral', ep == 'home') }}
    {{ item('clientes', 'users', 'Clientes', ep in ('clientes', 'cliente')) }}
    {{ item('cobrancas', 'card', 'Cobranças', ep == 'cobrancas') }}
    {{ item('monitor', 'pulse', 'Monitoramento', ep == 'monitor') }}
    {{ item('logs', 'file', 'Logs e auditoria', ep == 'logs') }}
    <div class="grp">Empréstimos</div>
    {{ item('emp_home', 'money', 'Resumo', ep == 'emp_home') }}
    {{ item('emp_lista', 'file', 'Empréstimos', ep in ('emp_lista', 'emp_novo', 'emp_detalhe')) }}
    {{ item('emp_vencimentos', 'cal', 'Vencimentos', ep == 'emp_vencimentos') }}
    {{ item('emp_devedores', 'user', 'Devedores', ep in ('emp_devedores', 'emp_devedor')) }}
    {{ item('emp_relatorios', 'bars', 'Relatórios', ep == 'emp_relatorios') }}
  </nav>
  <main>
    {% for cat, msg in get_flashed_messages(with_categories=true) %}
      <div class="flash {{ 'erro' if cat == 'erro' else 'ok' }}">{{ msg }}</div>
    {% endfor %}
    {% block content %}{% endblock %}
  </main>
</div>
</body>
</html>
"""
_T["superadmin/_m.html"] = r"""{# Macros compartilhadas. Importar com: {% from "superadmin/_m.html" import stat, csrf, st_badge with context %} #}
{% macro csrf() %}<input type="hidden" name="_csrf" value="{{ csrf_token }}">{% endmacro %}

{% macro stat(rotulo, valor, cor='', nota='') %}
<div class="stat {{ cor }}"><small>{{ rotulo }}</small><strong>{{ valor }}</strong>{% if nota %}<em>{{ nota }}</em>{% endif %}</div>
{% endmacro %}

{% macro st_badge(s) %}
{%- set m = {'ativo':'ok','paga':'ok','quitado':'ok','teste':'info','aberta':'info','suspenso':'aviso','atrasada':'erro','cancelado':'','cancelada':''} -%}
<span class="badge {{ m.get(s, '') }}">{{ s|capitalize }}</span>
{% endmacro %}
"""
_T["superadmin/_cliente_form.html"] = r"""{# Formulário de cliente. Espera a variável c (None para novo). #}
<form method="post" action="{{ url_for('cliente_salvar') }}">
  <input type="hidden" name="_csrf" value="{{ csrf_token }}">
  {% if c %}<input type="hidden" name="id" value="{{ c.id }}">{% endif %}
  <div class="fg">
    <div class="full"><label>Nome da loja / cliente *</label><input name="nome" required value="{{ c.nome if c }}"></div>
    <div><label>Responsável</label><input name="responsavel" value="{{ c.responsavel or '' if c }}"></div>
    <div><label>Telefone (WhatsApp)</label><input name="telefone" value="{{ c.telefone or '' if c }}"></div>
    <div><label>E-mail</label><input type="email" name="email" value="{{ c.email or '' if c }}"></div>
    <div><label>Endereço do sistema (URL)</label><input name="url" placeholder="https://loja.exemplo.com.br" value="{{ c.url or '' if c }}"></div>
    <div><label>Plano</label><input name="plano" placeholder="Básico, Pro..." value="{{ c.plano or '' if c }}"></div>
    <div><label>Mensalidade (R$)</label><input name="valor_mensal" inputmode="decimal" value="{{ ('%.2f'|format(c.valor_mensal)).replace('.', ',') if c else '' }}"></div>
    <div><label>Dia do vencimento (1-28)</label><input type="number" min="1" max="28" name="dia_venc" value="{{ c.dia_venc if c else 10 }}"></div>
    <div><label>Cliente desde</label><input type="date" name="inicio" value="{{ c.inicio if c and c.inicio }}"></div>
    <div><label>Status</label>
      <select name="status">{% for s in status_lista %}<option value="{{ s }}" {{ 'selected' if c and c.status == s }}>{{ s|capitalize }}</option>{% endfor %}</select>
    </div>
    <div class="full"><label>Observações</label><textarea name="obs">{{ c.obs or '' if c }}</textarea></div>
  </div>
  <button class="btn">Salvar cliente</button>
</form>
"""
_T["superadmin/_linha_venc.html"] = r"""{% from "superadmin/_m.html" import csrf with context %}
{# Linha de parcela com recebimento rápido. Espera p e formas. #}
<tr class="{{ 'late' if p.dias_atraso }}">
  <td><a href="{{ url_for('emp_detalhe', eid=p.emprestimo_id) }}#p{{ p.id }}"><strong>{{ p.emprestimo.devedor.nome }}</strong></a></td>
  <td>{{ p.numero }}/{{ p.emprestimo.n_parcelas }}</td><td>{{ p.vencimento|dia }}</td>
  <td class="num">{{ p.dias_atraso or '-' }}</td><td class="num">{{ p.atualizado|brl }}</td>
  <td>
    {% set msg = 'Olá ' ~ p.emprestimo.devedor.nome ~ ', tudo bem? Passando para lembrar da parcela ' ~ p.numero ~ '/' ~ p.emprestimo.n_parcelas ~ ' no valor de ' ~ (p.atualizado|brl) ~ ', com vencimento em ' ~ (p.vencimento|dia) ~ '. Podemos combinar o pagamento?' %}
    {% set w = sa_wa(p.emprestimo.devedor.telefone, msg) %}
    <div class="acoes">
      {% if w %}<a class="btn wa pq" href="{{ w }}" target="_blank" rel="noopener">Cobrar</a>{% endif %}
      <form method="post" action="{{ url_for('emp_pagar', eid=p.emprestimo_id) }}" class="pagar">
        {{ csrf() }}<input type="hidden" name="parcela_id" value="{{ p.id }}"><input type="hidden" name="voltar" value="{{ request.full_path.rstrip('?') }}">
        <input name="valor" inputmode="decimal" value="{{ ('%.2f'|format(p.atualizado)).replace('.', ',') }}" aria-label="Valor recebido">
        <select name="forma" aria-label="Forma">{% for fm in formas %}<option>{{ fm }}</option>{% endfor %}</select>
        <button class="btn verde pq">Receber</button>
      </form>
    </div>
  </td>
</tr>
"""
_T["superadmin/dashboard.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import stat, st_badge with context %}
{% block title %}Visão geral{% endblock %}
{% block content %}
<h1>Visão geral</h1>
<div class="cards">
  {{ stat('Clientes ativos', n_ativos, '', n_teste ~ ' em teste') }}
  {{ stat('Receita mensal (MRR)', mrr|brl, 'verde', 'soma das mensalidades ativas') }}
  {{ stat('Recebido no mês', recebido_mes|brl, 'ciano') }}
  {{ stat('Clientes inadimplentes', inad, 'vermelho', valor_atrasado|brl ~ ' em atraso') }}
  {{ stat('Online agora', n_online ~ ' de ' ~ n_total, 'indigo', (offline|length) ~ ' offline') }}
  {{ stat('Faturamento hoje (clientes)', fat_hoje|brl, 'roxo', 'soma dos clientes online') }}
</div>

<div class="grid2">
  <section class="box flat">
    <div class="hd"><h2>Precisam de atenção</h2><a href="{{ url_for('monitor') }}">Monitoramento</a></div>
    {% if atencao %}
    <div class="tbl-w"><table class="tbl">
      <tr><th>Cliente</th><th>Motivo</th></tr>
      {% for c in atencao %}
      <tr>
        <td><a href="{{ url_for('cliente', cid=c.id) }}">{{ c.nome }}</a></td>
        <td>
          {% if c.online == false %}<span class="badge erro">Offline</span> {% endif %}
          {% if c.em_atraso %}<span class="badge aviso">Mensalidade em atraso</span> {% endif %}
          {% if c.bloqueado %}<span class="badge erro">Bloqueado</span>{% endif %}
        </td>
      </tr>
      {% endfor %}
    </table></div>
    {% else %}<div class="vazio">Tudo certo por aqui: nenhum cliente offline ou em atraso.</div>{% endif %}
  </section>

  <section class="box flat">
    <div class="hd"><h2>Últimas ações</h2><a href="{{ url_for('logs') }}">Ver tudo</a></div>
    {% if logs %}
    <div class="tbl-w"><table class="tbl">
      {% for l in logs %}<tr><td class="nw mut pq">{{ l.criado_em|dt }}</td><td>{{ l.detalhe or l.acao }}</td></tr>{% endfor %}
    </table></div>
    {% else %}<div class="vazio">Nenhuma ação registrada ainda.</div>{% endif %}
  </section>
</div>
{% endblock %}
"""
_T["superadmin/clientes.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import st_badge with context %}
{% block title %}Clientes{% endblock %}
{% block content %}
<h1>Clientes</h1>
<details class="novo"><summary>+ Novo cliente</summary><div>{% with c=None %}{% include "superadmin/_cliente_form.html" %}{% endwith %}</div></details>

<form class="filtros" method="get">
  <div><label>Buscar</label><input name="q" value="{{ busca }}" placeholder="Nome do cliente"></div>
  <div><label>Status</label>
    <select name="status"><option value="">Todos</option>{% for s in status_lista %}<option value="{{ s }}" {{ 'selected' if st == s }}>{{ s|capitalize }}</option>{% endfor %}</select>
  </div>
  <button class="btn sec">Filtrar</button>
</form>

<section class="box flat">
{% if lista %}
<div class="tbl-w"><table class="tbl">
  <tr><th>Cliente</th><th>Plano</th><th class="num">Mensalidade</th><th>Status</th><th>Sistema</th><th>Cobrança</th><th></th></tr>
  {% for c in lista %}
  <tr>
    <td><a href="{{ url_for('cliente', cid=c.id) }}"><strong>{{ c.nome }}</strong></a><br><span class="mut pq">{{ c.responsavel or '' }}</span></td>
    <td>{{ c.plano or '-' }}</td>
    <td class="num">{{ c.valor_mensal|brl }}<br><span class="mut pq">dia {{ c.dia_venc }}</span></td>
    <td>{{ st_badge(c.status) }}{% if c.bloqueado %} <span class="badge erro">Bloqueado</span>{% endif %}</td>
    <td>{% if c.online is none %}<span class="mut">não verificado</span>{% elif c.online %}<span class="dot on"></span>Online{% else %}<span class="dot off"></span>Offline{% endif %}</td>
    <td>{% if c.em_atraso %}<span class="badge erro">Em atraso</span>{% else %}<span class="badge ok">Em dia</span>{% endif %}</td>
    <td class="num">
      {% set w = sa_wa(c.telefone, 'Olá ' ~ (c.responsavel or c.nome) ~ ', tudo bem?') %}
      {% if w %}<a class="btn wa pq" href="{{ w }}" target="_blank" rel="noopener">WhatsApp</a>{% endif %}
    </td>
  </tr>
  {% endfor %}
</table></div>
{% else %}<div class="vazio">Nenhum cliente encontrado. Use "Novo cliente" para cadastrar o primeiro.</div>{% endif %}
</section>
{% endblock %}
"""
_T["superadmin/cliente.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import st_badge, csrf with context %}
{% block title %}{{ c.nome }}{% endblock %}
{% block content %}
<h1>{{ c.nome }} {{ st_badge(c.status) }}{% if c.bloqueado %} <span class="badge erro">Bloqueado</span>{% endif %}</h1>

<div class="grid2">
  <section class="box">
    <div class="hd"><h2>Situação do sistema</h2>
      <form method="post" action="{{ url_for('cliente_checar', cid=c.id) }}">{{ csrf() }}<button class="btn sec pq">Verificar agora</button></form>
    </div>
    {% if c.online is none %}
      <p class="mut">Ainda não verificado. Preencha a URL, configure o token no cliente (veja abaixo) e clique em "Verificar agora".</p>
    {% else %}
      <dl class="kv">
        <dt>Estado</dt><dd>{% if c.online %}<span class="dot on"></span>Online ({{ c.latencia_ms }} ms){% else %}<span class="dot off"></span>Offline: {{ c.erro }}{% endif %}</dd>
        <dt>Última verificação</dt><dd>{{ c.ultimo_check|dt }}</dd>
        {% if c.online %}
        {% set s = c.snap %}
        <dt>Versão</dt><dd>{{ s.versao }}</dd>
        <dt>Vendas hoje</dt><dd>{{ s.vendas_hoje }} ({{ s.faturamento_hoje|brl }})</dd>
        <dt>Faturamento do mês</dt><dd>{{ s.faturamento_mes|brl }} em {{ s.vendas_mes }} vendas</dd>
        <dt>Última venda</dt><dd>{{ s.ultima_venda.replace('T', ' ') if s.ultima_venda else 'nenhuma' }}</dd>
        <dt>Produtos</dt><dd>{{ s.produtos_ativos }} ativos, {{ s.estoque_baixo }} com estoque baixo</dd>
        <dt>Usuários / clientes</dt><dd>{{ s.usuarios_ativos }} usuários, {{ s.clientes_cadastrados }} clientes</dd>
        <dt>Caixa</dt><dd>{{ 'aberto' if s.caixa_aberto else 'fechado' }}</dd>
        {% endif %}
      </dl>
    {% endif %}
    <hr style="border:0;border-top:1px solid var(--linha);margin:16px 0">
    <h3>Acesso do cliente</h3>
    <form method="post" action="{{ url_for('cliente_bloqueio', cid=c.id) }}" class="acoes">
      {{ csrf() }}
      <input name="mensagem" placeholder="Mensagem exibida ao cliente (opcional)" style="max-width:340px">
      {% if c.bloqueado %}
        <button class="btn verde" name="acao" value="desbloquear">Desbloquear</button>
      {% else %}
        <button class="btn verm" name="acao" value="bloquear" onclick='return confirm({{ ("Bloquear o acesso de " ~ c.nome ~ " ao sistema?")|tojson }})'>Bloquear acesso</button>
      {% endif %}
    </form>
    <p class="mut pq">O bloqueio é aplicado no sistema do cliente na hora. Os dados dele não são apagados.</p>
  </section>

  <section class="box">
    <h2>Conexão de monitoramento</h2>
    <p class="mut pq">Coloque estas linhas no arquivo <b>.env</b> do sistema desse cliente e reinicie o serviço:</p>
    <div class="code">MONITOR_TOKEN={{ c.token }}
APP_VERSION=1.0</div>
    <div class="acoes" style="margin-top:12px">
      <form method="post" action="{{ url_for('cliente_token', cid=c.id) }}" onsubmit="return confirm('Gerar novo token? O monitoramento para até você atualizar o .env do cliente.')">{{ csrf() }}<button class="btn sec pq">Gerar novo token</button></form>
      {% set w = sa_wa(c.telefone, 'Olá ' ~ (c.responsavel or c.nome) ~ ', tudo bem?') %}
      {% if w %}<a class="btn wa pq" href="{{ w }}" target="_blank" rel="noopener">WhatsApp</a>{% endif %}
      {% if c.url %}<a class="btn sec pq" href="{{ c.url }}" target="_blank" rel="noopener">Abrir sistema</a>{% endif %}
    </div>
  </section>
</div>

<section class="box" style="margin-top:20px">
  <h2>Dados do cliente</h2>
  {% include "superadmin/_cliente_form.html" %}
</section>

<section class="box flat">
  <div class="hd"><h2>Cobranças</h2></div>
  {% if cobs %}
  <div class="tbl-w"><table class="tbl">
    <tr><th>Competência</th><th>Vencimento</th><th class="num">Valor</th><th>Status</th><th></th></tr>
    {% for x in cobs %}
    <tr class="{{ 'late' if x.atrasada }}">
      <td>{{ x.competencia }}</td><td>{{ x.vencimento|dia }}</td><td class="num">{{ x.valor|brl }}</td>
      <td>{{ st_badge('atrasada' if x.atrasada else x.status) }}</td>
      <td class="num">{% if x.status == 'aberta' %}
        <form method="post" action="{{ url_for('cobranca_pagar', xid=x.id) }}" class="acoes" style="justify-content:flex-end">
          {{ csrf() }}<input type="hidden" name="voltar" value="{{ request.path }}">
          <button class="btn verde pq">Marcar como paga</button></form>{% endif %}</td>
    </tr>
    {% endfor %}
  </table></div>
  {% else %}<div class="vazio">Sem cobranças. Gere as mensalidades na aba Cobranças.</div>{% endif %}
</section>

<section class="box">
  <h2>Excluir cliente</h2>
  <p class="mut pq">Remove o cadastro e as cobranças deste cliente do painel. Não mexe no sistema dele. Digite o nome exato para confirmar.</p>
  <form method="post" action="{{ url_for('cliente_excluir', cid=c.id) }}" class="acoes">
    {{ csrf() }}<input name="confirmar" placeholder="{{ c.nome }}" style="max-width:300px" autocomplete="off">
    <button class="btn verm">Excluir</button>
  </form>
</section>
{% endblock %}
"""
_T["superadmin/cobrancas.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import st_badge, csrf with context %}
{% block title %}Cobranças{% endblock %}
{% block content %}
<h1>Cobranças</h1>

<div class="grid2" style="margin-bottom:20px">
  <section class="box">
    <h2>Gerar mensalidades do mês</h2>
    <p class="mut pq">Cria a cobrança de cada cliente <b>ativo</b> que ainda não tem uma nessa competência, usando a mensalidade e o dia de vencimento do cadastro.</p>
    <form method="post" action="{{ url_for('cobranca_gerar') }}" class="acoes">
      {{ csrf() }}<input type="month" name="competencia" value="{{ comp }}" style="max-width:180px"><button class="btn">Gerar cobranças</button>
    </form>
  </section>
  <details class="novo" style="margin:0"><summary>+ Cobrança avulsa</summary><div>
    <form method="post" action="{{ url_for('cobranca_nova') }}">
      {{ csrf() }}
      <div class="fg">
        <div class="full"><label>Cliente</label><select name="cliente_id" required>{% for c in clientes %}<option value="{{ c.id }}">{{ c.nome }}</option>{% endfor %}</select></div>
        <div><label>Competência</label><input type="month" name="competencia" value="{{ comp }}"></div>
        <div><label>Vencimento</label><input type="date" name="vencimento" required></div>
        <div><label>Valor (R$)</label><input name="valor" inputmode="decimal" placeholder="vazio = mensalidade"></div>
        <div><label>Observação</label><input name="obs"></div>
      </div>
      <button class="btn">Criar cobrança</button>
    </form>
  </div></details>
</div>

<div class="acoes" style="margin-bottom:14px">
  {% for k, r in (('aberta','Em aberto'),('atrasada','Atrasadas'),('paga','Pagas'),('cancelada','Canceladas'),('todas','Todas')) %}
    <a class="btn {{ '' if st == k else 'sec' }} pq" href="{{ url_for('cobrancas', status=k) }}">{{ r }}</a>
  {% endfor %}
  <span class="mut" style="margin-left:auto">Total listado: <b>{{ total|brl }}</b></span>
</div>

<section class="box flat">
{% if lista %}
<div class="tbl-w"><table class="tbl">
  <tr><th>Cliente</th><th>Competência</th><th>Vencimento</th><th class="num">Valor</th><th>Status</th><th></th></tr>
  {% for x in lista %}
  <tr class="{{ 'late' if x.atrasada }}">
    <td><a href="{{ url_for('cliente', cid=x.cliente_id) }}">{{ x.cliente.nome }}</a></td>
    <td>{{ x.competencia }}</td><td>{{ x.vencimento|dia }}</td><td class="num">{{ x.valor|brl }}</td>
    <td>{{ st_badge('atrasada' if x.atrasada else x.status) }}{% if x.pago_em %}<br><span class="mut pq">{{ x.pago_em|dt }}</span>{% endif %}</td>
    <td class="num"><div class="acoes" style="justify-content:flex-end">
      {% if x.status == 'aberta' %}
        {% set msg = 'Olá ' ~ (x.cliente.responsavel or x.cliente.nome) ~ ', tudo bem? Passando para lembrar da mensalidade do sistema (' ~ x.competencia ~ ') no valor de ' ~ (x.valor|brl) ~ ', com vencimento em ' ~ (x.vencimento|dia) ~ '. Qualquer dúvida estou à disposição!' %}
        {% set w = sa_wa(x.cliente.telefone, msg) %}
        {% if w %}<a class="btn wa pq" href="{{ w }}" target="_blank" rel="noopener">Cobrar</a>{% endif %}
        <form method="post" action="{{ url_for('cobranca_pagar', xid=x.id) }}">{{ csrf() }}<input type="hidden" name="voltar" value="{{ request.full_path.rstrip('?') }}"><button class="btn verde pq">Paga</button></form>
        <form method="post" action="{{ url_for('cobranca_cancelar', xid=x.id) }}" onsubmit="return confirm('Cancelar esta cobrança?')">{{ csrf() }}<input type="hidden" name="voltar" value="{{ request.full_path.rstrip('?') }}"><button class="btn sec pq">Cancelar</button></form>
      {% endif %}
    </div></td>
  </tr>
  {% endfor %}
</table></div>
{% else %}<div class="vazio">Nenhuma cobrança nesse filtro.</div>{% endif %}
</section>
{% endblock %}
"""
_T["superadmin/logs.html"] = r"""{% extends "superadmin/base.html" %}
{% block title %}Logs e auditoria{% endblock %}
{% block content %}
<h1>Logs e auditoria</h1>
<form class="filtros" method="get">
  <div><label>Filtrar por ação</label><input name="acao" value="{{ acao }}" placeholder="ex.: emprestimo, cliente, monitor"></div>
  <button class="btn sec">Filtrar</button>
</form>
<section class="box flat">
{% if lista %}
<div class="tbl-w"><table class="tbl">
  <tr><th>Quando</th><th>Quem</th><th>Ação</th><th>Detalhe</th><th>IP</th></tr>
  {% for l in lista %}
  <tr><td class="nw">{{ l.criado_em|dt }}</td><td>{{ l.email or 'sistema' }}</td><td><span class="badge info">{{ l.acao }}</span></td><td>{{ l.detalhe }}</td><td class="mut pq">{{ l.ip or '' }}</td></tr>
  {% endfor %}
</table></div>
{% else %}<div class="vazio">Nenhum registro.</div>{% endif %}
</section>
<p class="mut pq">Mostrando os 300 registros mais recentes. Ações do painel, acessos ao módulo de empréstimos e mudanças de estado dos clientes ficam registradas aqui.</p>
{% endblock %}
"""
_T["superadmin/monitor.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import st_badge, stat, csrf with context %}
{% block title %}Monitoramento{% endblock %}
{% block content %}
<div class="hd" style="display:flex;justify-content:space-between;align-items:center;margin-bottom:18px;flex-wrap:wrap;gap:10px">
  <h1 style="margin:0">Monitoramento</h1>
  <form method="post" action="{{ url_for('clientes_checar_todos') }}">{{ csrf() }}<input type="hidden" name="voltar" value="{{ request.path }}"><button class="btn">Atualizar todos agora</button></form>
</div>
<div class="cards">
  {{ stat('Faturamento hoje', tot_hoje|brl, 'roxo', 'soma dos clientes online') }}
  {{ stat('Faturamento do mês', tot_mes|brl, 'verde', 'soma dos clientes online') }}
</div>
<p class="mut pq">Dica: agende <code>flask checar-clientes</code> no cron a cada 5 minutos para receber aviso por e-mail quando um cliente cair.</p>

<section class="box flat">
{% if lista %}
<div class="tbl-w"><table class="tbl">
  <tr><th>Cliente</th><th>Estado</th><th class="num">Latência</th><th class="num">Vendas hoje</th><th class="num">Fat. hoje</th><th class="num">Fat. mês</th><th>Última venda</th><th class="num">Estoque baixo</th><th>Caixa</th><th>Verificado</th></tr>
  {% for c in lista %}{% set s = c.snap %}
  <tr class="{{ 'late' if c.online == false }}">
    <td><a href="{{ url_for('cliente', cid=c.id) }}"><strong>{{ c.nome }}</strong></a>{% if c.bloqueado %} <span class="badge erro">Bloqueado</span>{% endif %}<br><span class="mut pq">{{ s.versao or '' }}</span></td>
    <td>{% if c.online is none %}<span class="mut">-</span>{% elif c.online %}<span class="dot on"></span>Online{% else %}<span class="dot off"></span>Offline<br><span class="mut pq">{{ c.erro }}</span>{% endif %}</td>
    {% if c.online %}
    <td class="num">{{ c.latencia_ms }} ms</td><td class="num">{{ s.vendas_hoje }}</td><td class="num">{{ s.faturamento_hoje|brl }}</td><td class="num">{{ s.faturamento_mes|brl }}</td>
    <td class="pq">{{ s.ultima_venda.replace('T', ' ') if s.ultima_venda else '-' }}</td>
    <td class="num">{{ s.estoque_baixo }}</td><td>{{ 'aberto' if s.caixa_aberto else 'fechado' }}</td>
    {% else %}<td colspan="6" class="mut pq">sem dados</td>{% endif %}
    <td class="pq mut nw">{{ c.ultimo_check|dt or 'nunca' }}</td>
  </tr>
  {% endfor %}
</table></div>
{% else %}<div class="vazio">Cadastre clientes com a URL do sistema para acompanhar aqui.</div>{% endif %}
</section>
{% endblock %}
"""
_T["superadmin/emp_dashboard.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import stat, csrf with context %}
{% block title %}Empréstimos{% endblock %}
{% block content %}
<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:18px">
  <h1 style="margin:0">Empréstimos</h1>
  <div class="acoes">
    <a class="btn" href="{{ url_for('emp_novo') }}">+ Novo empréstimo</a>
    <form method="post" action="{{ url_for('emp_sair') }}">{{ csrf() }}<button class="btn sec">Bloquear módulo</button></form>
  </div>
</div>
<div class="cards">
  {{ stat('Total a receber', m.a_receber|brl, 'azul', m.n_ativos ~ ' empréstimos ativos') }}
  {{ stat('Capital na rua', m.capital|brl, 'indigo', 'principal ainda não devolvido') }}
  {{ stat('Em atraso', m.em_atraso|brl, 'vermelho', m.n_devedores_atraso ~ ' devedor(es)') }}
  {{ stat('Inadimplência', ('%.1f'|format(m.inad)) ~ '%', 'amarelo', 'atraso sobre o total a receber') }}
  {{ stat('Vence hoje', m.vence_hoje|brl, 'ciano', 'próximos 7 dias: ' ~ (m.prox7|brl)) }}
  {{ stat('Juros recebidos no mês', m.juros_mes|brl, 'verde', 'recebido total: ' ~ (m.recebido_mes|brl)) }}
  {{ stat('Total já emprestado', m.emprestado|brl, 'roxo') }}
  {{ stat('Multa e mora acumuladas', m.encargos|brl, '', 'sobre parcelas em atraso (ainda não recebido)') }}
</div>

<section class="box flat">
  <div class="hd"><h2>Parcelas atrasadas mais antigas</h2><a href="{{ url_for('emp_vencimentos') }}">Ver todos os vencimentos</a></div>
  {% if atrasadas %}
  <div class="tbl-w"><table class="tbl">
    <tr><th>Devedor</th><th>Parcela</th><th>Vencimento</th><th class="num">Dias</th><th class="num">Saldo</th></tr>
    {% for p in atrasadas %}
    <tr class="late">
      <td><a href="{{ url_for('emp_detalhe', eid=p.emprestimo_id) }}">{{ p.emprestimo.devedor.nome }}</a></td>
      <td>{{ p.numero }}/{{ p.emprestimo.n_parcelas }}</td><td>{{ p.vencimento|dia }}</td>
      <td class="num">{{ p.dias_atraso }}</td><td class="num">{{ p.atualizado|brl }}</td>
    </tr>
    {% endfor %}
  </table></div>
  {% else %}<div class="vazio">Nenhuma parcela em atraso.</div>{% endif %}
</section>
{% endblock %}
"""
_T["superadmin/emp_lista.html"] = r"""{% extends "superadmin/base.html" %}
{% block title %}Empréstimos{% endblock %}
{% block content %}
<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:18px">
  <h1 style="margin:0">Empréstimos</h1><a class="btn" href="{{ url_for('emp_novo') }}">+ Novo empréstimo</a>
</div>
<form class="filtros" method="get">
  <div><label>Devedor</label><input name="q" value="{{ busca }}" placeholder="Nome"></div>
  <div><label>Situação</label>
    <select name="status">
      {% for k, r in (('ativo','Ativos'),('atraso','Em atraso'),('quitado','Quitados'),('cancelado','Cancelados'),('todos','Todos')) %}<option value="{{ k }}" {{ 'selected' if st == k }}>{{ r }}</option>{% endfor %}
    </select></div>
  <button class="btn sec">Filtrar</button>
</form>
<section class="box flat">
{% if lista %}
<div class="tbl-w"><table class="tbl">
  <tr><th>#</th><th>Devedor</th><th class="num">Emprestado</th><th class="num">Taxa</th><th>Parcelas</th><th class="num">Saldo</th><th>Próximo vencimento</th><th>Situação</th></tr>
  {% for e in lista %}
  <tr class="{{ 'late' if e.atrasado }}">
    <td><a href="{{ url_for('emp_detalhe', eid=e.id) }}">{{ e.id }}</a></td>
    <td><a href="{{ url_for('emp_detalhe', eid=e.id) }}"><strong>{{ e.devedor.nome }}</strong></a><br><span class="mut pq">{{ e.data_emprestimo|dia }}</span></td>
    <td class="num">{{ e.principal|brl }}</td><td class="num">{{ '%.2f'|format(e.taxa) }}% a.m.</td>
    <td>{{ e.qtd_pagas }}/{{ e.n_parcelas }}<div class="barra v"><i style="width:{{ (100 * e.qtd_pagas / e.n_parcelas)|round|int }}%"></i></div></td>
    <td class="num">{{ e.restante|brl }}</td>
    <td>{{ e.proxima.vencimento|dia if e.proxima else '-' }}</td>
    <td>{% if e.status == 'quitado' %}<span class="badge ok">Quitado</span>{% elif e.status == 'cancelado' %}<span class="badge">Cancelado</span>{% elif e.atrasado %}<span class="badge erro">Em atraso</span>{% else %}<span class="badge info">Em dia</span>{% endif %}</td>
  </tr>
  {% endfor %}
</table></div>
{% else %}<div class="vazio">Nenhum empréstimo nesse filtro.</div>{% endif %}
</section>
{% endblock %}
"""
_T["superadmin/emp_novo.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import csrf with context %}
{% block title %}Novo empréstimo{% endblock %}
{% block content %}
<h1>Novo empréstimo</h1>
<form method="post" id="f">
  {{ csrf() }}
  <div class="grid2">
    <section class="box">
      <h2>Devedor</h2>
      <div class="fg">
        <div class="full"><label>Devedor já cadastrado</label>
          <select name="devedor_id" id="dev">
            <option value="">+ Cadastrar um novo</option>
            {% for d in devedores %}<option value="{{ d.id }}" {{ 'selected' if (f.get('devedor_id')|string == d.id|string) or (devedor_sel == d.id) }}>{{ d.nome }}</option>{% endfor %}
          </select></div>
      </div>
      <div class="fg" id="novo">
        <div class="full"><label>Nome do novo devedor</label><input name="nome_novo" value="{{ f.get('nome_novo', '') }}"></div>
        <div><label>CPF</label><input name="cpf_novo" value="{{ f.get('cpf_novo', '') }}"></div>
        <div><label>Telefone (WhatsApp)</label><input name="telefone_novo" value="{{ f.get('telefone_novo', '') }}"></div>
      </div>
      <h2 style="margin-top:8px">Condições</h2>
      <div class="fg">
        <div><label>Valor emprestado (R$) *</label><input name="principal" inputmode="decimal" required value="{{ f.get('principal', '') }}"></div>
        <div><label>Juros (% ao mês) *</label><input name="taxa" inputmode="decimal" required value="{{ f.get('taxa', '') }}"></div>
        <div><label>Nº de parcelas *</label><input type="number" name="n_parcelas" min="1" max="360" required value="{{ f.get('n_parcelas', 1) }}"></div>
        <div class="full"><label>Tipo de cálculo</label>
          <select name="tipo">{% for k, r in sa_tipos.items() %}<option value="{{ k }}" {{ 'selected' if f.get('tipo') == k }}>{{ r }}</option>{% endfor %}</select></div>
        <div><label>Data do empréstimo</label><input type="date" name="data" value="{{ f.get('data') or hoje }}"></div>
        <div><label>1º vencimento</label><input type="date" name="primeiro_venc" value="{{ f.get('primeiro_venc', '') }}"></div>
        <div><label>Multa por atraso (%)</label><input name="multa_pct" inputmode="decimal" value="{{ f.get('multa_pct', '2') }}"></div>
        <div><label>Mora (% ao mês, por dia)</label><input name="mora_pct_mes" inputmode="decimal" value="{{ f.get('mora_pct_mes', '1') }}"></div>
        <div class="full"><label>Observações</label><input name="obs" maxlength="300" value="{{ f.get('obs', '') }}"></div>
      </div>
      <div class="acoes"><button class="btn">Registrar empréstimo</button><a class="btn sec" href="{{ url_for('emp_lista') }}">Cancelar</a></div>
    </section>

    <section class="box">
      <h2>Simulação das parcelas</h2>
      <p class="mut pq" id="msg">Preencha valor, juros e parcelas para ver o cronograma.</p>
      <div id="resumo" class="pq" style="margin-bottom:10px"></div>
      <div class="tbl-w"><table class="tbl" id="tab" hidden>
        <thead><tr><th>#</th><th>Vencimento</th><th class="num">Principal</th><th class="num">Juros</th><th class="num">Parcela</th></tr></thead><tbody></tbody>
      </table></div>
    </section>
  </div>
</form>
<script>
(function () {
  var f = document.getElementById('f'), dev = document.getElementById('dev'), novo = document.getElementById('novo');
  var tab = document.getElementById('tab'), body = tab.querySelector('tbody'), msg = document.getElementById('msg'), resumo = document.getElementById('resumo');
  var timer;
  function modo() { novo.style.display = dev.value ? 'none' : ''; }
  function cel(tr, txt, cls) { var td = document.createElement('td'); td.textContent = txt; if (cls) td.className = cls; tr.appendChild(td); }
  function simular() {
    var fd = new FormData(f);
    if (!fd.get('principal') || !fd.get('taxa') || !fd.get('n_parcelas')) { return; }
    fetch('{{ url_for("emp_simular") }}', { method: 'POST', body: fd, headers: { 'X-CSRF': '{{ csrf_token }}' } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        body.textContent = '';
        if (!j.ok) { tab.hidden = true; resumo.textContent = ''; msg.textContent = j.erro; return; }
        msg.textContent = '';
        resumo.textContent = 'Total a receber: ' + j.total + '  |  Juros do contrato: ' + j.juros_total;
        j.parcelas.forEach(function (p) {
          var tr = document.createElement('tr');
          cel(tr, p.n); cel(tr, p.venc); cel(tr, p.principal, 'num'); cel(tr, p.juros, 'num'); cel(tr, p.valor, 'num');
          body.appendChild(tr);
        });
        tab.hidden = false;
      })
      .catch(function () { msg.textContent = 'Não foi possível simular agora.'; });
  }
  f.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(simular, 350); });
  dev.addEventListener('change', modo);
  modo(); simular();
})();
</script>
{% endblock %}
"""
_T["superadmin/emp_detalhe.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import stat, csrf with context %}
{% block title %}Empréstimo #{{ e.id }}{% endblock %}
{% block content %}
<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:18px">
  <h1 style="margin:0">{{ e.devedor.nome }} <span class="mut" style="font-size:16px">empréstimo #{{ e.id }}</span>
    {% if e.status == 'quitado' %}<span class="badge ok">Quitado</span>{% elif e.status == 'cancelado' %}<span class="badge">Cancelado</span>{% elif e.atrasado %}<span class="badge erro">Em atraso</span>{% else %}<span class="badge info">Em dia</span>{% endif %}</h1>
  <div class="acoes">
    <a class="btn sec" href="{{ url_for('emp_devedor', did=e.devedor_id) }}">Ver devedor</a>
    {% set w = sa_wa(e.devedor.telefone, 'Olá ' ~ e.devedor.nome ~ ', tudo bem?') %}
    {% if w %}<a class="btn wa" href="{{ w }}" target="_blank" rel="noopener">WhatsApp</a>{% endif %}
  </div>
</div>

<div class="cards">
  {{ stat('Valor emprestado', e.principal|brl, 'azul', e.tipo and sa_tipos.get(e.tipo, '') ) }}
  {{ stat('Total do contrato', e.total|brl, 'indigo', 'juros: ' ~ (e.juros_total|brl) ~ ' (' ~ ('%.2f'|format(e.taxa)) ~ '% a.m.)') }}
  {{ stat('Já recebido', e.pago|brl, 'verde', e.qtd_pagas ~ ' de ' ~ e.n_parcelas ~ ' parcelas') }}
  {{ stat('Falta receber', e.restante|brl, 'vermelho' if e.atrasado else 'amarelo', 'multa ' ~ ('%.2f'|format(e.multa_pct)) ~ '% + mora ' ~ ('%.2f'|format(e.mora_pct_mes)) ~ '% a.m. por dia') }}
</div>
{% if e.obs %}<p class="mut">Obs.: {{ e.obs }}</p>{% endif %}

{% if e.status == 'ativo' and e.tipo == 'recorrente' %}
<section class="box" style="margin-bottom:16px">
  <h2>Quitar principal e encerrar</h2>
  <p class="mut pq">Use quando o cliente devolver o principal ({{ e.principal|brl }}) para encerrar este contrato recorrente.</p>
  <form method="post" action="{{ url_for('emp_quitar', eid=e.id) }}"
        style="display:flex;gap:8px;flex-wrap:wrap;align-items:center"
        onsubmit="return confirm('Registrar quitação deste empréstimo?')">
    {{ csrf() }}
    <input name="valor" inputmode="decimal" placeholder="Valor (opcional)" style="width:140px">
    <select name="forma" aria-label="Forma">{% for fm in formas %}<option>{{ fm }}</option>{% endfor %}</select>
    <input name="obs" placeholder="Observação" style="min-width:180px">
    <button class="btn verde pq">Quitar empréstimo</button>
  </form>
</section>
{% endif %}

<section class="box flat">
  <div class="hd"><h2>Parcelas</h2></div>
  <div class="tbl-w"><table class="tbl">
    <tr><th>#</th><th>Vencimento</th><th class="num">Valor</th><th class="num">Pago</th><th class="num">Multa/mora</th><th class="num">A pagar hoje</th><th>Situação</th><th>Receber</th></tr>
    {% for p in e.parcelas %}
    <tr id="p{{ p.id }}" class="{{ 'late' if p.dias_atraso }}">
      <td>{{ p.numero }}/{{ e.n_parcelas }}</td><td>{{ p.vencimento|dia }}</td>
      <td class="num">{{ p.valor|brl }}</td><td class="num">{{ p.pago|brl }}</td>
      <td class="num">{{ p.encargos|brl if p.encargos else '-' }}</td>
      <td class="num"><strong>{{ p.atualizado|brl if not p.quitada else '-' }}</strong></td>
      <td>{% if p.quitada %}<span class="badge ok">Paga{% if p.pago_em %} em {{ p.pago_em|dia }}{% endif %}</span>{% elif p.dias_atraso %}<span class="badge erro">{{ p.dias_atraso }} dia(s) de atraso</span>{% elif p.pago > 0 %}<span class="badge aviso">Parcial</span>{% else %}<span class="badge info">A vencer</span>{% endif %}</td>
      <td>
        {% if not p.quitada and e.status != 'cancelado' %}
        <form method="post" action="{{ url_for('emp_pagar', eid=e.id) }}" class="pagar">
          {{ csrf() }}<input type="hidden" name="parcela_id" value="{{ p.id }}">
          <input name="valor" inputmode="decimal" value="{{ ('%.2f'|format(p.atualizado)).replace('.', ',') }}" aria-label="Valor recebido">
          <select name="forma" aria-label="Forma">{% for fm in formas %}<option>{{ fm }}</option>{% endfor %}</select>
          <button class="btn verde pq">Receber</button>
        </form>
        <details style="margin-top:6px">
          <summary class="mut pq" style="cursor:pointer">Ajustar data/valor</summary>
          <form method="post" action="{{ url_for('emp_ajustar_parcela', eid=e.id, pid=p.id) }}"
                style="display:flex;gap:6px;flex-wrap:wrap;margin-top:6px;align-items:center">
            {{ csrf() }}
            <input type="date" name="vencimento" value="{{ p.vencimento.isoformat() }}" required aria-label="Novo vencimento">
            <input type="text" name="valor" inputmode="decimal"
                   value="{{ ('%.2f'|format(p.valor)).replace('.', ',') }}"
                   placeholder="420,00" required aria-label="Novo valor" style="width:90px">
            <button class="btn sec pq">Salvar</button>
          </form>
        </details>
        {% endif %}
      </td>
    </tr>
    {% endfor %}
  </table></div>
</section>

<section class="box flat">
  <div class="hd"><h2>Histórico de recebimentos</h2></div>
  {% if e.pagamentos %}
  <div class="tbl-w"><table class="tbl">
    <tr><th>Data</th><th>Parcela</th><th class="num">Recebido</th><th class="num">Principal</th><th class="num">Juros+multa</th><th>Forma</th><th></th></tr>
    {% for x in e.pagamentos %}
    <tr{% if x.estornado %} style="opacity:.5;text-decoration:line-through"{% endif %}>
      <td class="nw">{{ x.criado_em|dt }}</td><td>{{ x.parcela.numero }}/{{ e.n_parcelas }}</td>
      <td class="num">{{ x.valor|brl }}</td><td class="num">{{ x.principal|brl }}</td><td class="num">{{ x.juros|brl }}</td><td>{{ x.forma or '' }}</td>
      <td class="num">{% if not x.estornado %}
        <form method="post" action="{{ url_for('emp_estornar', xid=x.id) }}" onsubmit="return confirm('Estornar este pagamento?')">{{ csrf() }}<button class="btn sec pq">Estornar</button></form>
      {% else %}<span class="mut pq">estornado</span>{% endif %}</td>
    </tr>
    {% endfor %}
  </table></div>
  {% else %}<div class="vazio">Nenhum pagamento registrado.</div>{% endif %}
</section>

{% if e.status != 'cancelado' %}
<section class="box">
  <h2>Cancelar empréstimo</h2>
  <p class="mut pq">Use apenas para lançamento errado. Só é possível se não houver pagamentos ativos (estorne-os antes).</p>
  <form method="post" action="{{ url_for('emp_cancelar', eid=e.id) }}" onsubmit="return confirm('Cancelar este empréstimo?')">{{ csrf() }}<button class="btn verm">Cancelar empréstimo</button></form>
</section>
{% endif %}
{% endblock %}"""
_T["superadmin/emp_vencimentos.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import csrf with context %}
{% block title %}Vencimentos{% endblock %}
{% block content %}
<h1>Vencimentos</h1>
{% macro bloco(titulo, lista, vazio) %}
<section class="box flat">
  <div class="hd"><h2>{{ titulo }} ({{ lista|length }})</h2></div>
  {% if lista %}
  <div class="tbl-w"><table class="tbl">
    <tr><th>Devedor</th><th>Parcela</th><th>Vencimento</th><th class="num">Dias</th><th class="num">Valor hoje</th><th>Ações</th></tr>
    {% for p in lista %}{% include "superadmin/_linha_venc.html" %}{% endfor %}
  </table></div>
  {% else %}<div class="vazio">{{ vazio }}</div>{% endif %}
</section>
{% endmacro %}
{{ bloco('Atrasadas', atrasadas, 'Nenhuma parcela atrasada.') }}
{{ bloco('Vencem hoje', hoje_l, 'Nenhuma parcela vence hoje.') }}
<form class="filtros" method="get">
  <div><label>Próximos dias</label><select name="dias" onchange="this.form.submit()">{% for d in (7, 15, 30, 60) %}<option value="{{ d }}" {{ 'selected' if dias == d }}>{{ d }} dias</option>{% endfor %}</select></div>
</form>
{{ bloco('A vencer', proximas, 'Nada vence nesse período.') }}
{% endblock %}
"""
_T["superadmin/emp_devedores.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import csrf with context %}
{% block title %}Devedores{% endblock %}
{% block content %}
<h1>Devedores</h1>
<details class="novo"><summary>+ Novo devedor</summary><div>
  <form method="post" action="{{ url_for('emp_devedor_salvar') }}">
    {{ csrf() }}
    <div class="fg">
      <div class="full"><label>Nome *</label><input name="nome" required></div>
      <div><label>CPF</label><input name="cpf"></div>
      <div><label>Telefone (WhatsApp)</label><input name="telefone"></div>
      <div class="full"><label>Endereço</label><input name="endereco"></div>
      <div class="full"><label>Observações</label><textarea name="obs"></textarea></div>
    </div>
    <button class="btn">Salvar devedor</button>
  </form>
</div></details>
<form class="filtros" method="get"><div><label>Buscar</label><input name="q" value="{{ busca }}" placeholder="Nome"></div><button class="btn sec">Buscar</button></form>
<section class="box flat">
{% if lista %}
<div class="tbl-w"><table class="tbl">
  <tr><th>Nome</th><th>Telefone</th><th class="num">Empréstimos ativos</th><th class="num">Saldo devedor</th><th>Score</th></tr>
  {% for d in lista %}
  {% set ativos = d.emprestimos|selectattr('status', 'equalto', 'ativo')|list %}
  {% set sc = sa_score(d) %}
  <tr>
    <td><a href="{{ url_for('emp_devedor', did=d.id) }}"><strong>{{ d.nome }}</strong></a></td>
    <td>{{ d.telefone or '-' }}</td>
    <td class="num">{{ ativos|length }}</td>
    <td class="num">{{ (ativos|sum(attribute='restante')) | brl }}</td>
    <td>{% set tx = sa_score_txt(sc) %}<span class="badge {{ 'ok' if tx == 'Bom' else 'aviso' if tx == 'Regular' else 'erro' if tx == 'Ruim' else '' }}">{{ tx }}{% if sc is not none %} ({{ sc }}){% endif %}</span></td>
  </tr>
  {% endfor %}
</table></div>
{% else %}<div class="vazio">Nenhum devedor cadastrado.</div>{% endif %}
</section>
<p class="mut pq">Score interno: pontua pagamentos em dia (100%), pagos com atraso (60%) e parcelas vencidas em aberto (0%). Quem ainda não tem histórico aparece como "Novo".</p>
{% endblock %}
"""
_T["superadmin/emp_devedor.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import csrf with context %}
{% block title %}{{ d.nome }}{% endblock %}
{% block content %}
{% set sc = sa_score(d) %}{% set tx = sa_score_txt(sc) %}
<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:18px">
  <h1 style="margin:0">{{ d.nome }} <span class="badge {{ 'ok' if tx == 'Bom' else 'aviso' if tx == 'Regular' else 'erro' if tx == 'Ruim' else '' }}">{{ tx }}{% if sc is not none %} ({{ sc }}){% endif %}</span></h1>
  <div class="acoes">
    <a class="btn" href="{{ url_for('emp_novo', devedor=d.id) }}">+ Novo empréstimo</a>
    {% set w = sa_wa(d.telefone, 'Olá ' ~ d.nome ~ ', tudo bem?') %}{% if w %}<a class="btn wa" href="{{ w }}" target="_blank" rel="noopener">WhatsApp</a>{% endif %}
  </div>
</div>

<section class="box">
  <h2>Dados</h2>
  <form method="post" action="{{ url_for('emp_devedor_salvar') }}">
    {{ csrf() }}<input type="hidden" name="id" value="{{ d.id }}">
    <div class="fg">
      <div class="full"><label>Nome *</label><input name="nome" required value="{{ d.nome }}"></div>
      <div><label>CPF</label><input name="cpf" value="{{ d.cpf or '' }}"></div>
      <div><label>Telefone (WhatsApp)</label><input name="telefone" value="{{ d.telefone or '' }}"></div>
      <div class="full"><label>Endereço</label><input name="endereco" value="{{ d.endereco or '' }}"></div>
      <div class="full"><label>Observações</label><textarea name="obs">{{ d.obs or '' }}</textarea></div>
    </div>
    <button class="btn">Salvar</button>
  </form>
</section>

<section class="box flat">
  <div class="hd"><h2>Empréstimos</h2></div>
  {% if d.emprestimos %}
  <div class="tbl-w"><table class="tbl">
    <tr><th>#</th><th>Data</th><th class="num">Emprestado</th><th>Parcelas</th><th class="num">Saldo</th><th>Situação</th></tr>
    {% for e in d.emprestimos|sort(attribute='id', reverse=true) %}
    <tr class="{{ 'late' if e.atrasado }}">
      <td><a href="{{ url_for('emp_detalhe', eid=e.id) }}">{{ e.id }}</a></td><td>{{ e.data_emprestimo|dia }}</td>
      <td class="num">{{ e.principal|brl }}</td><td>{{ e.qtd_pagas }}/{{ e.n_parcelas }}</td><td class="num">{{ e.restante|brl }}</td>
      <td>{% if e.status == 'quitado' %}<span class="badge ok">Quitado</span>{% elif e.status == 'cancelado' %}<span class="badge">Cancelado</span>{% elif e.atrasado %}<span class="badge erro">Em atraso</span>{% else %}<span class="badge info">Em dia</span>{% endif %}</td>
    </tr>
    {% endfor %}
  </table></div>
  {% else %}<div class="vazio">Nenhum empréstimo para este devedor.</div>{% endif %}
</section>
{% endblock %}
"""
_T["superadmin/emp_pin.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import csrf with context %}
{% block title %}Empréstimos{% endblock %}
{% block content %}
<div class="box" style="max-width:440px;margin:40px auto">
  <h1 style="font-size:22px">Módulo de empréstimos</h1>
  <p class="mut">Área protegida. Confirme a senha da sua conta para continuar. O acesso fica liberado por 30 minutos.</p>
  <form method="post">
    {{ csrf() }}<input type="hidden" name="next" value="{{ prox }}">
    <label>Sua senha</label>
    <input type="password" name="senha" required autofocus autocomplete="current-password" style="margin-bottom:14px">
    <button class="btn">Desbloquear</button>
  </form>
</div>
{% endblock %}
"""
_T["superadmin/emp_relatorios.html"] = r"""{% extends "superadmin/base.html" %}
{% from "superadmin/_m.html" import stat with context %}
{% block title %}Relatórios{% endblock %}
{% block content %}
<h1>Relatórios de empréstimos</h1>
<form class="filtros" method="get">
  <div><label>De</label><input type="date" name="de" value="{{ de }}"></div>
  <div><label>Até</label><input type="date" name="ate" value="{{ ate }}"></div>
  <button class="btn sec">Filtrar</button>
  <a class="btn" href="{{ url_for('emp_relatorios', de=de, ate=ate, csv=1) }}">Exportar para Excel (CSV)</a>
  <button type="button" class="btn sec" onclick="window.print()">Imprimir / PDF</button>
</form>
<div class="cards">
  {{ stat('Recebido no período', tot|brl, 'verde', pg|length ~ ' pagamento(s)') }}
  {{ stat('Juros e multas recebidos', juros|brl, 'roxo', 'lucro bruto do período') }}
  {{ stat('Principal recebido', principal|brl, 'azul', 'capital devolvido') }}
  {{ stat('Emprestado no período', emprestado|brl, 'amarelo', 'novos empréstimos') }}
</div>

<section class="box">
  <h2>Fluxo dos últimos 6 meses</h2>
  <div class="tbl-w"><table class="tbl">
    <tr><th>Mês</th><th style="width:36%">Recebido</th><th class="num">Recebido</th><th class="num">Juros</th><th class="num">Emprestado</th></tr>
    {% for m in meses %}
    <tr>
      <td>{{ m.rotulo }}</td>
      <td><div class="barra v"><i style="width:{{ (100 * m.recebido / maior)|round|int }}%"></i></div></td>
      <td class="num">{{ m.recebido|brl }}</td><td class="num">{{ m.juros|brl }}</td><td class="num">{{ m.emprestado|brl }}</td>
    </tr>
    {% endfor %}
  </table></div>
</section>

<section class="box flat">
  <div class="hd"><h2>Recebimentos do período</h2></div>
  {% if pg %}
  <div class="tbl-w"><table class="tbl">
    <tr><th>Data</th><th>Devedor</th><th>Parcela</th><th class="num">Valor</th><th class="num">Principal</th><th class="num">Juros+multa</th><th>Forma</th></tr>
    {% for x in pg %}
    <tr><td class="nw">{{ x.criado_em|dt }}</td>
      <td><a href="{{ url_for('emp_detalhe', eid=x.emprestimo_id) }}">{{ x.emprestimo.devedor.nome }}</a></td>
      <td>{{ x.parcela.numero }}/{{ x.emprestimo.n_parcelas }}</td><td class="num">{{ x.valor|brl }}</td>
      <td class="num">{{ x.principal|brl }}</td><td class="num">{{ x.juros|brl }}</td><td>{{ x.forma or '' }}</td></tr>
    {% endfor %}
  </table></div>
  {% else %}<div class="vazio">Nenhum recebimento nesse período.</div>{% endif %}
</section>
{% endblock %}
"""

_T["login"] = r"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Super Admin</title><style>""" + _CSS + r"""</style></head>
<body><div class="box" style="max-width:380px;margin:12vh auto 0"><div class="logo" style="margin-bottom:16px"><i>&#9986;</i>Barber<b>Store</b> <span class="pill">Super Admin</span></div>
{% for c, m in get_flashed_messages(with_categories=true) %}<div class="flash {{ 'erro' if c == 'erro' else 'ok' }}">{{ m }}</div>{% endfor %}
<form method="post">{{ csrf() }}<label>E-mail</label><input name="email" type="email" required autofocus style="margin-bottom:10px">
<label>Senha</label><input name="senha" type="password" required autocomplete="current-password" style="margin-bottom:12px">
<label style="display:flex;gap:8px;align-items:center;margin-bottom:14px"><input type="checkbox" name="lembrar" value="1" style="width:auto"> Manter conectado</label>
<button class="btn" style="width:100%">Entrar</button></form></div></body></html>"""

_T["senha"] = r"""{% extends "superadmin/base.html" %}{% block title %}Trocar senha{% endblock %}{% block content %}
<h1>Trocar senha</h1><div class="box" style="max-width:420px"><form method="post">{{ csrf() }}
<div class="fg"><div class="full"><label>Senha atual</label><input type="password" name="atual" required></div>
<div class="full"><label>Nova senha (mínimo 8 caracteres)</label><input type="password" name="nova" required></div>
<div class="full"><label>Repita a nova senha</label><input type="password" name="nova2" required></div></div>
<button class="btn">Salvar senha</button></form></div>{% endblock %}"""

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
