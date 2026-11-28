"""
Painel Super Admin para o BarberStore.

 * Monitor de clientes: cada cliente roda a própria instância deste sistema;
   o painel central consulta /api/monitor/health de cada uma.
 * Cobranças (mensalidades) dos seus clientes.
 * Módulo de empréstimos a juros (protegido por confirmação de senha).
 * Log de auditoria de tudo que é feito no painel.

Uso (em app.py, antes de `with app.app_context(): ensure_schema()`):

    from superadmin import init_superadmin
    init_superadmin(app, db, User=User, Venda=Venda, Produto=Produto, Caixa=Caixa,
                    Cliente=Cliente, PedidoOnline=PedidoOnline, dec=dec, to_int=to_int,
                    add_months=add_months, enviar_email=enviar_email)
"""
import os, io, csv, hmac, json, time, secrets, calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from flask import (Blueprint, Response, abort, flash, has_request_context, jsonify,
                   redirect, render_template, request, session, url_for)
from flask_login import current_user, login_required
from markupsafe import escape
from sqlalchemy import func
from werkzeug.security import check_password_hash

CENT = Decimal("0.01")
TIPOS = {"simples": "Juros simples (parcelas fixas)",
         "price": "Parcelas fixas com juros compostos (Price)",
         "so_juros": "Só juros todo mês, principal na última parcela",
         "recorrente": "Só juros por mês (sem prazo definido)"}
STATUS_CLIENTE = ("teste", "ativo", "suspenso", "cancelado")
FORMAS = ("dinheiro", "pix", "transferencia", "outro")


# ====================================================================== funções puras (sem banco)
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


def gerar_parcelas(principal, taxa_pct, n, tipo, primeiro_venc, add_months):
    """Gera o cronograma. Retorna lista de dicts: numero, vencimento, principal, juros, valor.
    A soma dos principais é sempre igual ao valor emprestado (sem sobra de centavos)."""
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
        j = q2(P * i)
        linhas.append((1, Decimal(0), j))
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


# ====================================================================== inicialização
def init_superadmin(app, db, **dep):
    User, Venda, Produto = dep["User"], dep["Venda"], dep["Produto"]
    Caixa, Cliente = dep["Caixa"], dep["Cliente"]
    PedidoOnline = dep.get("PedidoOnline")
    dec, to_int, add_months = dep["dec"], dep["to_int"], dep["add_months"]
    enviar_email = dep.get("enviar_email")
    ATIVO = os.getenv("SUPERADMIN_ATIVO") == "1"

    # ------------------------------------------------------------------ modelos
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

    class ConfigLocal(db.Model):
        __tablename__ = "sa_config"
        chave = db.Column(db.String(40), primary_key=True)
        valor = db.Column(db.Text)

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

    # ------------------------------------------------------------------ utilidades
    def _int(v, d=0):
        return to_int(v, d)

    def _date(s, d=None):
        try:
            return date.fromisoformat((s or "").strip())
        except ValueError:
            return d

    def money(v):
        return q2(dec(v))

    def _voltar(padrao, **kw):
        v = request.form.get("voltar", "")
        if v.startswith("/") and not v.startswith("//"):
            return redirect(v)
        return redirect(url_for(padrao, **kw))

    def _log(acao, detalhe=""):
        email = ip = None
        if has_request_context():
            ip = request.remote_addr
            if current_user.is_authenticated:
                email = current_user.email
        db.session.add(SaLog(email=email, acao=acao, detalhe=(detalhe or "")[:300], ip=ip))

    def _emails():
        return {e.strip().lower() for e in os.getenv("SUPERADMIN_EMAILS", "").split(",") if e.strip()}

    def is_super():
        return (ATIVO and current_user.is_authenticated and current_user.is_admin
                and (current_user.email or "").lower() in _emails())

    def super_required(f):
        @wraps(f)
        @login_required
        def w(*a, **k):
            if not is_super():
                abort(404)  # esconde a existência do painel
            return f(*a, **k)
        return w

    def emp_required(f):
        @wraps(f)
        @super_required
        def w(*a, **k):
            t = session.get("emp_ok")
            if not t or time.time() - t > 1800:  # 30 min
                return redirect(url_for("superadmin.emp_pin", next=request.full_path.rstrip("?")))
            return f(*a, **k)
        return w

    app.add_template_filter(fmt_dia, "dia")
    app.jinja_env.globals.update(sa_wa=wa_url, sa_tipos=TIPOS, sa_fmt=fmt_brl)

    @app.context_processor
    def _sa_ctx():
        return dict(sa_visivel=is_super())

    # ------------------------------------------------------------------ API de monitoramento (roda nos CLIENTES)
    def _monitor_auth():
        tok = os.getenv("MONITOR_TOKEN", "")
        h = request.headers.get("Authorization", "")
        if not tok or not h.startswith("Bearer ") or not hmac.compare_digest(h[7:], tok):
            abort(404)

    @app.get("/api/monitor/health")
    def monitor_health():
        _monitor_auth()
        t0 = time.time()
        hoje = datetime.combine(date.today(), datetime.min.time())
        mes = hoje.replace(day=1)

        def soma(ini):
            r = db.session.query(func.coalesce(func.sum(Venda.total), 0), func.count(Venda.id)).filter(
                Venda.status != "cancelada", Venda.criado_em >= ini).one()
            return float(r[0]), int(r[1])

        fat_h, n_h = soma(hoje)
        fat_m, n_m = soma(mes)
        ult = db.session.query(func.max(Venda.criado_em)).scalar()
        cx = Caixa.query.filter_by(status="aberto").first()
        novos = PedidoOnline.query.filter_by(status="novo").count() if PedidoOnline else 0
        out = dict(
            ok=True, loja=os.getenv("LOJA_NOME", ""), versao=os.getenv("APP_VERSION", "1.0"),
            agora=datetime.now().isoformat(timespec="seconds"),
            vendas_hoje=n_h, faturamento_hoje=fat_h, vendas_mes=n_m, faturamento_mes=fat_m,
            ultima_venda=ult.isoformat(timespec="seconds") if ult else None,
            produtos_ativos=Produto.query.filter_by(ativo=True).count(),
            estoque_baixo=Produto.query.filter(Produto.ativo, Produto.estoque <= Produto.ponto_reposicao).count(),
            usuarios_ativos=User.query.filter_by(ativo=True).count(),
            clientes_cadastrados=Cliente.query.count(),
            caixa_aberto=cx is not None,
            caixa_aberto_desde=cx.aberto_em.isoformat(timespec="seconds") if cx and cx.aberto_em else None,
            pedidos_online_novos=novos,
            db_ms=int((time.time() - t0) * 1000))
        r = jsonify(out)
        r.headers["Cache-Control"] = "no-store"
        return r

    _cache = {"t": 0.0, "v": None}

    def _bloqueio_atual():
        if time.time() - _cache["t"] > 30:
            try:
                r = db.session.get(ConfigLocal, "bloqueio")
                _cache["v"] = json.loads(r.valor) if r and r.valor else None
            except Exception:
                db.session.rollback()
                _cache["v"] = None
            _cache["t"] = time.time()
        return _cache["v"]

    @app.post("/api/monitor/bloqueio")
    def monitor_bloqueio():
        _monitor_auth()
        d = request.get_json(silent=True) or {}
        val = json.dumps({"bloqueado": bool(d.get("bloqueado")), "mensagem": str(d.get("mensagem") or "")[:300]})
        r = db.session.get(ConfigLocal, "bloqueio")
        if r:
            r.valor = val
        else:
            db.session.add(ConfigLocal(chave="bloqueio", valor=val))
        db.session.commit()
        _cache["t"] = 0.0
        return jsonify(ok=True, bloqueado=bool(d.get("bloqueado")))

    @app.before_request
    def _checar_bloqueio():
        if ATIVO or request.path.startswith(("/api/monitor/", "/static/")):
            return None
        b = _bloqueio_atual()
        if b and b.get("bloqueado"):
            msg = escape(b.get("mensagem") or "Acesso suspenso por pendência. Entre em contato com o suporte.")
            return Response(
                "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                "<title>Acesso suspenso</title><body style=\"font-family:system-ui;background:#eef2f8;display:grid;"
                "place-items:center;min-height:100vh;margin:0\"><div style=\"background:#fff;padding:32px;border-radius:12px;"
                f"max-width:420px;box-shadow:0 2px 12px #0002\"><h2 style=\"margin-top:0;color:#1d3557\">Acesso suspenso</h2><p>{msg}</p></div>",
                status=503)
        return None

    if not ATIVO:
        return  # instância de cliente: só expõe o monitor; o painel central não é registrado

    # ================================================================== PAINEL CENTRAL
    bp = Blueprint("superadmin", __name__, url_prefix="/superadmin")

    def _fetch(url, token, path, body=None, timeout=8):
        t0 = time.time()
        try:
            if not (url or "").startswith(("http://", "https://")):
                raise ValueError("URL inválida (use http:// ou https://)")
            data = json.dumps(body).encode() if body is not None else None
            req = Request(url.rstrip("/") + path, data=data, method="POST" if body is not None else "GET",
                          headers={"Authorization": "Bearer " + (token or ""), "Content-Type": "application/json",
                                   "User-Agent": "BarberStore-Monitor/1.0"})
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
            if not c.online and enviar_email and c.status in ("ativo", "teste"):
                try:
                    enviar_email(f"Cliente offline: {c.nome}", f"{c.nome} ({c.url}) não respondeu: {c.erro}")
                except Exception:
                    pass

    def checar(clientes):
        alvo = [c for c in clientes if c.url and c.token and c.status != "cancelado"]
        pares = [(c.url, c.token) for c in alvo]
        if not pares:
            return 0
        with ThreadPoolExecutor(max_workers=8) as ex:
            res = list(ex.map(lambda p: _fetch(p[0], p[1], "/api/monitor/health"), pares))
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

    # ------------------------------------------------------------------ visão geral
    @bp.route("/")
    @super_required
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
            "superadmin/dashboard.html",
            n_ativos=len(ativos), n_teste=sum(1 for c in cs if c.status == "teste"),
            mrr=sum((c.valor_mensal for c in ativos), Decimal(0)), inad=len(inad),
            valor_atrasado=sum((x.valor for x in atrasadas), Decimal(0)), recebido_mes=recebido_mes,
            offline=offline, atencao=[c for c in cs if c.id in inad or c in offline or c.bloqueado],
            fat_hoje=sum((Decimal(str(c.snap.get("faturamento_hoje", 0))) for c in cs if c.online), Decimal(0)),
            n_online=sum(1 for c in cs if c.online), n_total=len(cs),
            logs=SaLog.query.order_by(SaLog.id.desc()).limit(8).all())

    # ------------------------------------------------------------------ clientes
    @bp.route("/clientes")
    @super_required
    def clientes():
        st, busca = request.args.get("status", ""), request.args.get("q", "").strip()
        q = ClienteSaas.query
        if st in STATUS_CLIENTE:
            q = q.filter_by(status=st)
        if busca:
            q = q.filter(ClienteSaas.nome.like(f"%{busca}%"))
        return render_template("superadmin/clientes.html", lista=q.order_by(ClienteSaas.nome).all(),
                               st=st, busca=busca, status_lista=STATUS_CLIENTE)

    @bp.route("/clientes/<int:cid>")
    @super_required
    def cliente(cid):
        c = db.session.get(ClienteSaas, cid) or abort(404)
        cobs = sorted(c.cobrancas, key=lambda x: x.vencimento, reverse=True)
        return render_template("superadmin/cliente.html", c=c, cobs=cobs, status_lista=STATUS_CLIENTE)

    @bp.post("/clientes/salvar")
    @super_required
    def cliente_salvar():
        f = request.form
        nome = f.get("nome", "").strip()
        if not nome:
            flash("Informe o nome do cliente.", "erro")
            return redirect(url_for("superadmin.clientes"))
        novo = not f.get("id")
        c = ClienteSaas(token=secrets.token_urlsafe(32)) if novo else db.session.get(ClienteSaas, _int(f.get("id"))) or abort(404)
        url = f.get("url", "").strip().rstrip("/")
        if url and not url.startswith(("http://", "https://")):
            url = "https://" + url
        st = f.get("status") if f.get("status") in STATUS_CLIENTE else "teste"
        c.nome, c.responsavel, c.telefone, c.email = nome, f.get("responsavel", "").strip(), f.get("telefone", "").strip(), f.get("email", "").strip()
        c.url, c.plano, c.status, c.obs = url, f.get("plano", "").strip(), st, f.get("obs", "").strip()
        c.valor_mensal = money(f.get("valor_mensal"))
        c.dia_venc = min(max(_int(f.get("dia_venc"), 10), 1), 28)
        c.inicio = _date(f.get("inicio"), date.today())
        if novo:
            db.session.add(c)
        _log("cliente_salvar", f"{'novo' if novo else 'editado'}: {nome}")
        db.session.commit()
        flash("Cliente salvo.", "ok")
        return redirect(url_for("superadmin.cliente", cid=c.id))

    @bp.post("/clientes/<int:cid>/status")
    @super_required
    def cliente_status(cid):
        c = db.session.get(ClienteSaas, cid) or abort(404)
        st = request.form.get("status")
        if st in STATUS_CLIENTE:
            c.status = st
            _log("cliente_status", f"{c.nome} -> {st}")
            db.session.commit()
            flash(f"Status alterado para {st}.", "ok")
        return _voltar("superadmin.cliente", cid=cid)

    @bp.post("/clientes/<int:cid>/token")
    @super_required
    def cliente_token(cid):
        c = db.session.get(ClienteSaas, cid) or abort(404)
        c.token = secrets.token_urlsafe(32)
        _log("cliente_token", f"novo token para {c.nome}")
        db.session.commit()
        flash("Novo token gerado. Atualize o MONITOR_TOKEN no .env do cliente.", "ok")
        return redirect(url_for("superadmin.cliente", cid=cid))

    @bp.post("/clientes/<int:cid>/excluir")
    @super_required
    def cliente_excluir(cid):
        c = db.session.get(ClienteSaas, cid) or abort(404)
        if request.form.get("confirmar", "").strip() != c.nome:
            flash("Para excluir, digite o nome exato do cliente.", "erro")
            return redirect(url_for("superadmin.cliente", cid=cid))
        _log("cliente_excluir", c.nome)
        db.session.delete(c)
        db.session.commit()
        flash("Cliente excluído (cobranças incluídas).", "ok")
        return redirect(url_for("superadmin.clientes"))

    @bp.post("/clientes/<int:cid>/checar")
    @super_required
    def cliente_checar(cid):
        c = db.session.get(ClienteSaas, cid) or abort(404)
        if not (c.url and c.token):
            flash("Cadastre a URL do cliente primeiro.", "erro")
        else:
            checar([c])
            flash("Online." if c.online else f"Sem resposta: {c.erro}", "ok" if c.online else "erro")
        return _voltar("superadmin.cliente", cid=cid)

    @bp.post("/clientes/checar-todos")
    @super_required
    def clientes_checar_todos():
        n = checar(ClienteSaas.query.all())
        flash(f"{n} cliente(s) verificados.", "ok")
        return _voltar("superadmin.monitor")

    @bp.post("/clientes/<int:cid>/bloqueio")
    @super_required
    def cliente_bloqueio(cid):
        c = db.session.get(ClienteSaas, cid) or abort(404)
        bloquear = request.form.get("acao") == "bloquear"
        msg = request.form.get("mensagem", "").strip()
        ok, data, _ = _fetch(c.url, c.token, "/api/monitor/bloqueio", {"bloqueado": bloquear, "mensagem": msg})
        if ok and isinstance(data, dict) and data.get("ok"):
            c.bloqueado = bloquear
            _log("cliente_bloqueio", f"{c.nome}: {'BLOQUEADO' if bloquear else 'desbloqueado'}")
            db.session.commit()
            flash("Cliente bloqueado." if bloquear else "Cliente desbloqueado.", "ok")
        else:
            flash(f"Não foi possível falar com o cliente: {data}", "erro")
        return redirect(url_for("superadmin.cliente", cid=cid))

    # ------------------------------------------------------------------ cobranças
    @bp.route("/cobrancas")
    @super_required
    def cobrancas():
        st = request.args.get("status", "aberta")
        q = Cobranca.query.join(ClienteSaas)
        if st == "atrasada":
            q = q.filter(Cobranca.status == "aberta", Cobranca.vencimento < date.today())
        elif st in ("aberta", "paga", "cancelada"):
            q = q.filter(Cobranca.status == st)
        lista = q.order_by(Cobranca.vencimento.desc()).limit(300).all()
        return render_template("superadmin/cobrancas.html", lista=lista, st=st,
                               total=sum((x.valor for x in lista), Decimal(0)),
                               clientes=ClienteSaas.query.filter(ClienteSaas.status != "cancelado").order_by(ClienteSaas.nome).all(),
                               comp=date.today().strftime("%Y-%m"))

    @bp.post("/cobrancas/gerar")
    @super_required
    def cobranca_gerar():
        comp = request.form.get("competencia") or date.today().strftime("%Y-%m")
        try:
            n = gerar_cobrancas(comp)
        except ValueError:
            flash("Competência inválida (use AAAA-MM).", "erro")
            return redirect(url_for("superadmin.cobrancas"))
        _log("cobranca_gerar", f"{comp}: {n} cobrança(s)")
        db.session.commit()
        flash(f"{n} cobrança(s) gerada(s) para {comp}.", "ok")
        return redirect(url_for("superadmin.cobrancas"))

    @bp.post("/cobrancas/nova")
    @super_required
    def cobranca_nova():
        f = request.form
        c = db.session.get(ClienteSaas, _int(f.get("cliente_id"))) or abort(404)
        comp = (f.get("competencia") or date.today().strftime("%Y-%m"))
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
        return redirect(url_for("superadmin.cobrancas"))

    @bp.post("/cobrancas/<int:xid>/pagar")
    @super_required
    def cobranca_pagar(xid):
        x = db.session.get(Cobranca, xid) or abort(404)
        if x.status == "aberta":
            x.status, x.pago_em, x.forma = "paga", datetime.now(), request.form.get("forma") if request.form.get("forma") in FORMAS else "pix"
            _log("cobranca_paga", f"{x.cliente.nome} {x.competencia} {fmt_brl(x.valor)}")
            db.session.commit()
            flash("Pagamento registrado.", "ok")
        return _voltar("superadmin.cobrancas")

    @bp.post("/cobrancas/<int:xid>/cancelar")
    @super_required
    def cobranca_cancelar(xid):
        x = db.session.get(Cobranca, xid) or abort(404)
        if x.status != "paga":
            x.status = "cancelada"
            _log("cobranca_cancelada", f"{x.cliente.nome} {x.competencia}")
            db.session.commit()
        return _voltar("superadmin.cobrancas")

    # ------------------------------------------------------------------ monitoramento e logs
    @bp.route("/monitor")
    @super_required
    def monitor():
        cs = ClienteSaas.query.filter(ClienteSaas.status != "cancelado").order_by(ClienteSaas.nome).all()
        return render_template("superadmin/monitor.html", lista=cs,
                               tot_hoje=sum((Decimal(str(c.snap.get("faturamento_hoje", 0))) for c in cs if c.online), Decimal(0)),
                               tot_mes=sum((Decimal(str(c.snap.get("faturamento_mes", 0))) for c in cs if c.online), Decimal(0)))

    @bp.route("/logs")
    @super_required
    def logs():
        acao = request.args.get("acao", "").strip()
        q = SaLog.query
        if acao:
            q = q.filter(SaLog.acao.like(f"%{acao}%"))
        return render_template("superadmin/logs.html", lista=q.order_by(SaLog.id.desc()).limit(300).all(), acao=acao)

    # ================================================================== EMPRÉSTIMOS
    @bp.route("/emprestimos/pin", methods=["GET", "POST"])
    @super_required
    def emp_pin():
        prox = request.values.get("next", "")
        prox = prox if prox.startswith("/") and not prox.startswith("//") else url_for("superadmin.emp_home")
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

    @bp.post("/emprestimos/sair")
    @super_required
    def emp_sair():
        session.pop("emp_ok", None)
        return redirect(url_for("superadmin.home"))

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

    app.jinja_env.globals.update(sa_score=score_devedor, sa_score_txt=classificar_score)

    def _status_emp(e):
        if e.status != "cancelado":
            e.status = "quitado" if all(p.quitada for p in e.parcelas) else "ativo"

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

    @bp.route("/emprestimos")
    @emp_required
    def emp_home():
        atrasadas = Parcela.query.join(Emprestimo).filter(
            Emprestimo.status == "ativo", Parcela.pago < Parcela.valor, Parcela.vencimento < date.today()
        ).order_by(Parcela.vencimento).limit(8).all()
        return render_template("superadmin/emp_dashboard.html", m=metricas(), atrasadas=atrasadas)

    @bp.route("/emprestimos/lista")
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
        n = 1 if tipo == "recorrente" else _int(f.get("n_parcelas"))
        data_emp = _date(f.get("data"), date.today())
        primeiro = _date(f.get("primeiro_venc"), add_months(data_emp, 1))
        if P <= 0:
            return None, "Informe o valor emprestado."
        if not 0 <= taxa <= 100:
            return None, "A taxa deve ficar entre 0% e 100% ao mês."
        if tipo != "recorrente" and not 1 <= n <= 360:
            return None, "O número de parcelas deve ficar entre 1 e 360."
        if tipo not in TIPOS:
            return None, "Tipo de cálculo inválido."
        if tipo in ("so_juros", "recorrente") and taxa <= 0:
            return None, "Para essa modalidade, informe uma taxa maior que zero."
        return dict(P=P, taxa=taxa, n=n, tipo=tipo, data=data_emp, primeiro=primeiro), None

    @bp.post("/emprestimos/simular")
    @emp_required
    def emp_simular():
        d, erro = _calc_form(request.form)
        if erro:
            return jsonify(ok=False, erro=erro)
        ps = gerar_parcelas(d["P"], d["taxa"], d["n"], d["tipo"], d["primeiro"], add_months)
        juros_tot = sum(p["juros"] for p in ps)
        total_real = (d["P"] + juros_tot) if d["tipo"] == "recorrente" else sum(p["valor"] for p in ps)
        return jsonify(
            ok=True,
            total=fmt_brl(total_real),
            juros_total=fmt_brl(juros_tot),
            parcelas=[
                dict(
                    n=p["numero"],
                    venc=fmt_dia(p["vencimento"]),
                    valor=fmt_brl(p["valor"]),
                    principal=fmt_brl(p["principal"]),
                    juros=fmt_brl(p["juros"]),
                )
                for p in ps
            ],
        )
    @bp.post("/emprestimos/<int:eid>/parcelas/<int:pid>/ajustar")
    @emp_required
    def emp_ajustar_parcela(eid, pid):
        e = db.session.get(Emprestimo, eid) or abort(404)
        p = Parcela.query.filter_by(id=pid, emprestimo_id=eid).first() or abort(404)
        if e.status == "cancelado" or p.quitada:
            flash("Não é possível ajustar uma parcela quitada ou de empréstimo cancelado.", "erro")
            return redirect(url_for("superadmin.emp_detalhe", eid=eid))

        f = request.form
        novo_venc = _date(f.get("vencimento"))
        novo_valor = money(f.get("valor"))
        if not novo_venc or novo_valor <= 0:
            flash("Informe uma data de vencimento válida e um valor maior que zero.", "erro")
            return redirect(url_for("superadmin.emp_detalhe", eid=eid))

        if novo_valor < p.pago:
            flash(f"O novo valor ({fmt_brl(novo_valor)}) não pode ser menor que o já pago ({fmt_brl(p.pago)}).", "erro")
            return redirect(url_for("superadmin.emp_detalhe", eid=eid))

        venc_ant = fmt_dia(p.vencimento)
        val_ant = fmt_brl(p.valor)

        p.vencimento = novo_venc
        p.valor = novo_valor
        if p.principal_parte == 0:
            p.juros_parte = novo_valor
        else:
            p.juros_parte = max(q2(novo_valor - p.principal_parte), Decimal(0))

        _status_emp(e)
        _log("emprestimo_ajuste_parcela",
             f"{e.devedor.nome} #{e.id} parc {p.numero}: venc {venc_ant}->{fmt_dia(novo_venc)}, val {val_ant}->{fmt_brl(novo_valor)}")
        db.session.commit()
        flash(f"Parcela atualizada para {fmt_brl(novo_valor)} com vencimento em {fmt_dia(novo_venc)}.", "ok")
        return redirect(url_for("superadmin.emp_detalhe", eid=eid))
    @bp.post("/emprestimos/<int:eid>/quitar")
    @emp_required
    def emp_quitar(eid):
        e = db.session.get(Emprestimo, eid) or abort(404)
        if e.status != "ativo":
            flash("Apenas empréstimos ativos podem ser quitados.", "erro")
            return redirect(url_for("superadmin.emp_detalhe", eid=eid))

        f = request.form
        principal_pago = sum(
            (pg.principal for pg in e.pagamentos if not pg.estornado),
            Decimal(0)
        )
        saldo_principal = max(q2(Decimal(e.principal) - principal_pago), Decimal(0))

        p = e.proxima
        if saldo_principal > 0:
            if not p:
                prox_num = max((x.numero for x in e.parcelas), default=0) + 1
                p = Parcela(
                    numero=prox_num,
                    vencimento=date.today(),
                    valor=saldo_principal,
                    principal_parte=saldo_principal,
                    juros_parte=Decimal(0),
                    pago=Decimal(0),
                )
                e.parcelas.append(p)
                e.n_parcelas = prox_num
            elif p.principal_parte == 0:
                p.principal_parte = q2(p.principal_parte + saldo_principal)
                p.valor = q2(p.principal_parte + p.juros_parte)

        if not p:
            _status_emp(e)
            db.session.commit()
            flash("Empréstimo quitado!", "ok")
            return redirect(url_for("superadmin.emp_detalhe", eid=eid))

        valor = money(f.get("valor") or p.restante)
        if valor <= 0:
            flash("Informe um valor maior que zero.", "erro")
            return redirect(url_for("superadmin.emp_detalhe", eid=eid))

        aplicado = min(valor, p.restante)
        extra = q2(valor - aplicado)
        juros_pendentes = max(q2(p.juros_parte - min(p.pago, p.juros_parte)), Decimal(0))
        j_pago = min(aplicado, juros_pendentes)
        prin_pago = q2(aplicado - j_pago)

        p.pago = q2(p.pago + aplicado)
        if p.quitada:
            p.pago_em = datetime.now()

        db.session.add(Pagamento(
            emprestimo_id=eid,
            parcela=p,
            valor=valor,
            aplicado=aplicado,
            encargos=extra,
            principal=prin_pago,
            juros=q2(j_pago + extra),
            forma=f.get("forma") if f.get("forma") in FORMAS else "pix",
            obs=(f.get("obs") or "Quitação").strip()[:200],
        ))
        _status_emp(e)
        _log("emprestimo_quitado", f"{e.devedor.nome} #{e.id}: {fmt_brl(valor)}")
        db.session.commit()
        flash("Empréstimo quitado!" if e.status == "quitado" else "Pagamento registrado.", "ok")
        return redirect(url_for("superadmin.emp_detalhe", eid=eid))
    @bp.route("/emprestimos/novo", methods=["GET", "POST"])
    @emp_required
    def emp_novo():
        devedores = Devedor.query.filter_by(ativo=True).order_by(Devedor.nome).all()
        if request.method == "POST":
            f = request.form
            d, erro = _calc_form(f)
            dev = db.session.get(Devedor, _int(f.get("devedor_id"))) if f.get("devedor_id") else None
            if not erro and not dev:
                if not f.get("nome_novo", "").strip():
                    erro = "Escolha um devedor ou informe o nome de um novo."
                else:
                    dev = Devedor(nome=f["nome_novo"].strip(), cpf=f.get("cpf_novo", "").strip(),
                                  telefone=f.get("telefone_novo", "").strip())
                    db.session.add(dev)
            if erro:
                flash(erro, "erro")
                return render_template("superadmin/emp_novo.html", devedores=devedores, f=f, hoje=date.today())
            e = Emprestimo(devedor=dev, principal=d["P"], taxa=d["taxa"], tipo=d["tipo"], n_parcelas=d["n"],
                           data_emprestimo=d["data"], primeiro_venc=d["primeiro"],
                           multa_pct=dec(f.get("multa_pct"), "2"), mora_pct_mes=dec(f.get("mora_pct_mes"), "1"),
                           obs=f.get("obs", "").strip()[:300])
            for p in gerar_parcelas(d["P"], d["taxa"], d["n"], d["tipo"], d["primeiro"], add_months):
                e.parcelas.append(Parcela(numero=p["numero"], vencimento=p["vencimento"], valor=p["valor"],
                                          principal_parte=p["principal"], juros_parte=p["juros"], pago=Decimal(0)))
            db.session.add(e)
            _log("emprestimo_novo", f"{dev.nome}: {fmt_brl(d['P'])} em {d['n']}x a {d['taxa']}%")
            db.session.commit()
            flash("Empréstimo registrado.", "ok")
            return redirect(url_for("superadmin.emp_detalhe", eid=e.id))
        return render_template("superadmin/emp_novo.html", devedores=devedores, f={}, hoje=date.today(),
                               devedor_sel=_int(request.args.get("devedor")))

    @bp.route("/emprestimos/<int:eid>")
    @emp_required
    def emp_detalhe(eid):
        e = db.session.get(Emprestimo, eid) or abort(404)
        return render_template("superadmin/emp_detalhe.html", e=e, formas=FORMAS)

    @bp.post("/emprestimos/<int:eid>/pagar")
    @emp_required
    def emp_pagar(eid):
        e = db.session.get(Emprestimo, eid) or abort(404)
        f = request.form
        p = Parcela.query.filter_by(id=_int(f.get("parcela_id")), emprestimo_id=eid).first() or abort(404)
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
                    e.parcelas.append(Parcela(
                        numero=prox_num,
                        vencimento=add_months(p.vencimento, 1),
                        valor=j_prox,
                        principal_parte=Decimal(0),
                        juros_parte=j_prox,
                        pago=Decimal(0),
                    ))
                    e.n_parcelas = prox_num
            db.session.add(Pagamento(emprestimo_id=eid, parcela=p, valor=v, aplicado=aplicado, encargos=extra,
                                     principal=aplicado - j, juros=j + extra,
                                     forma=f.get("forma") if f.get("forma") in FORMAS else "dinheiro",
                                     obs=f.get("obs", "").strip()[:200]))
            _status_emp(e)
            _log("emprestimo_pagamento", f"{e.devedor.nome} parcela {p.numero}/{e.n_parcelas}: {fmt_brl(v)}")
            db.session.commit()
            flash(f"Pagamento de {fmt_brl(v)} registrado." + (" Empréstimo quitado!" if e.status == "quitado" else ""), "ok")
        return _voltar("superadmin.emp_detalhe", eid=eid)

    @bp.post("/emprestimos/pagamentos/<int:xid>/estornar")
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
        return redirect(url_for("superadmin.emp_detalhe", eid=x.emprestimo_id))

    @bp.post("/emprestimos/<int:eid>/cancelar")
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
        return redirect(url_for("superadmin.emp_detalhe", eid=eid))

    @bp.route("/emprestimos/vencimentos")
    @emp_required
    def emp_vencimentos():
        hoje = date.today()
        dias = min(max(_int(request.args.get("dias"), 7), 1), 90)
        base = Parcela.query.join(Emprestimo).filter(Emprestimo.status == "ativo", Parcela.pago < Parcela.valor)
        return render_template(
            "superadmin/emp_vencimentos.html", dias=dias,
            atrasadas=base.filter(Parcela.vencimento < hoje).order_by(Parcela.vencimento).all(),
            hoje_l=base.filter(Parcela.vencimento == hoje).all(),
            proximas=base.filter(Parcela.vencimento > hoje, Parcela.vencimento <= hoje + timedelta(days=dias)).order_by(Parcela.vencimento).all(),
            formas=FORMAS)

    @bp.route("/emprestimos/devedores")
    @emp_required
    def emp_devedores():
        busca = request.args.get("q", "").strip()
        q = Devedor.query
        if busca:
            q = q.filter(Devedor.nome.like(f"%{busca}%"))
        return render_template("superadmin/emp_devedores.html", lista=q.order_by(Devedor.nome).all(), busca=busca)

    @bp.route("/emprestimos/devedores/<int:did>")
    @emp_required
    def emp_devedor(did):
        d = db.session.get(Devedor, did) or abort(404)
        return render_template("superadmin/emp_devedor.html", d=d)

    @bp.post("/emprestimos/devedores/salvar")
    @emp_required
    def emp_devedor_salvar():
        f = request.form
        nome = f.get("nome", "").strip()
        if not nome:
            flash("Informe o nome.", "erro")
            return redirect(url_for("superadmin.emp_devedores"))
        d = db.session.get(Devedor, _int(f.get("id"))) if f.get("id") else Devedor()
        d.nome, d.cpf, d.telefone = nome, f.get("cpf", "").strip(), f.get("telefone", "").strip()
        d.endereco, d.obs = f.get("endereco", "").strip(), f.get("obs", "").strip()
        if not f.get("id"):
            db.session.add(d)
        _log("devedor_salvar", nome)
        db.session.commit()
        flash("Devedor salvo.", "ok")
        return redirect(url_for("superadmin.emp_devedor", did=d.id))

    @bp.route("/emprestimos/relatorios")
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
            m0 = hoje.replace(day=1)
            ano, mes = m0.year, m0.month - k
            while mes <= 0:
                ano, mes = ano - 1, mes + 12
            a = datetime(ano, mes, 1)
            b = datetime(ano + (mes == 12), mes % 12 + 1, 1)
            ps = Pagamento.query.filter(Pagamento.estornado == False, Pagamento.criado_em >= a, Pagamento.criado_em < b).all()  # noqa: E712
            emp = db.session.query(func.coalesce(func.sum(Emprestimo.principal), 0)).filter(
                Emprestimo.status != "cancelado", Emprestimo.data_emprestimo >= a.date(), Emprestimo.data_emprestimo < b.date()).scalar()
            meses.append(dict(rotulo=f"{mes:02d}/{ano}", recebido=sum((x.valor for x in ps), Decimal(0)),
                              juros=sum((x.juros for x in ps), Decimal(0)), emprestado=Decimal(emp or 0)))
        maior = max([x["recebido"] for x in meses] + [x["emprestado"] for x in meses] + [Decimal(1)])
        novos = db.session.query(func.coalesce(func.sum(Emprestimo.principal), 0)).filter(
            Emprestimo.status != "cancelado", Emprestimo.data_emprestimo >= de, Emprestimo.data_emprestimo <= ate).scalar()
        return render_template(
            "superadmin/emp_relatorios.html", de=de, ate=ate, pg=pg, meses=meses, maior=maior,
            tot=sum((x.valor for x in pg), Decimal(0)), juros=sum((x.juros for x in pg), Decimal(0)),
            principal=sum((x.principal for x in pg), Decimal(0)), emprestado=Decimal(novos or 0))

    app.register_blueprint(bp)

    @app.before_request
    def _home_do_super():
        """Super admin que abre a página inicial (/) cai direto no painel.
        Para ver a loja (PDV, estoque...) use /?loja=1. Desligue com SUPERADMIN_HOME=0."""
        if (request.method == "GET" and request.path == "/" and not request.args.get("loja")
                and os.getenv("SUPERADMIN_HOME", "1") == "1" and is_super()):
            return redirect(url_for("superadmin.home"))

    # ------------------------------------------------------------------ comandos para o cron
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
