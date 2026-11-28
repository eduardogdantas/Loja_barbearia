# Loja Barbearia – Estoque + PDV

Flask · SQLAlchemy · MySQL · HTML/CSS (responsivo) · JS puro no PDV.

## Rodar
```bash
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
mysql -u root -p -e "CREATE DATABASE loja_barbearia CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
cp .env.example .env     # ajuste DATABASE_URL, SECRET_KEY e dados do admin
flask --app app init-db  # cria tabelas + administrador
flask --app app run      # http://127.0.0.1:5000
```
Produção: `gunicorn app:app` atrás de Nginx com HTTPS.

## Perfis
- **Administrador**: tudo (produtos, fornecedores, estoque, equipe/serviços/usuários, relatórios, cancelar vendas).
- **Vendedor/Caixa**: PDV, suas vendas (marcar pendente como paga), consulta de produtos (sem custo).

Primeiros passos: login como admin → *Equipe* (barbeiros, serviços, usuário vendedor) → *Fornecedores* → *Produtos* → PDV.

## Regras
- Venda de produto baixa o estoque automaticamente (movimentação "saída" ligada à venda); cancelar devolve ao estoque.
- Alerta de baixo estoque: quantidade ≤ ponto de reposição (selo no menu, painel e relatório com sugestão de compra).
- Ajuste = informar a **nova contagem**; o sistema grava a diferença no histórico.
- Proteção CSRF em todos os POSTs; senhas com hash; valores calculados no servidor.

## Recursos adicionais
- **PDV**: desconto, valor recebido/troco e recibo para impressão (`/vendas/<id>/recibo`).
- **Comissão por vendedor**: percentual em *Equipe*; relatório em *Relatórios → Comissões* (serviços de vendas pagas, desconto rateado).
- **Entradas / Saídas**: páginas próprias com filtro de datas; botões *+ Entrada / − Saída / Ajuste* em cada produto do Estoque.
- **Senhas**: cada usuário altera a sua (menu do usuário); o admin redefine as dos outros em *Equipe*.
- **Backup**: menu do usuário → *Baixar backup* (.sql). Banco existente é atualizado automaticamente ao iniciar.
- **Publicação online**: veja `deploy/DEPLOY.md` (VPS + Nginx + HTTPS + backup diário).

## Novidades (v3)
- **Código de barras**: campo no cadastro do produto (vazio = código interno EAN-13 automático); no PDV, bipe o produto no campo de busca. Página *Etiquetas* imprime etiquetas com código de barras.
- **Caixa**: o PDV só vende com o caixa aberto. Menu *Caixa*: abrir (fundo de troco), sangria/suprimento e fechamento com conferência do dinheiro (esperado × contado).
- **Clientes**: cadastro, escolha do cliente no PDV (com cadastro rápido) e histórico completo por cliente.
- **Dashboard**: gráficos de faturamento por dia, formas de pagamento, barbeiros, produtos e serviços mais vendidos (vendas pagas; 7/14/30 dias).

## Novidades (v4)
- **Vendedor no PDV**: obrigatório quando há vendedores ativos; cada usuário pode ter um *vendedor padrão* (Vendedores → Usuários).
- **Devoluções e trocas**: botão *Devolver* nas vendas pagas; reembolso sai do caixa aberto, troca vira crédito; estoque e comissões são ajustados.
- **Contas a pagar e a receber**: menu *Contas* (parcelas mensais, baixa com opção de sair do caixa; vendas pendentes com cliente e vencimento).
- **Alertas de estoque baixo**: e-mail automático quando um produto cruza o ponto de reposição (configure SMTP no `.env`), botão de e-mail e de WhatsApp no painel, e `flask --app app alerta-estoque` para agendar no cron.

## Novidades (v5)
- **Importar produtos por planilha** (.csv ou .xlsx): *Produtos → Importar planilha* (baixe o modelo). Atualiza produtos existentes (por código de barras ou nome) e cria os novos; ajusta o estoque pela coluna `estoque`.
- **Relatório de lucro**: *Relatórios → Lucro por produto / por vendedor* (receita − custo, com descontos e devoluções). O custo é gravado no momento da venda.
- **Pedidos de compra**: *Pedidos de compra* sugere a reposição por fornecedor, gera o pedido (WhatsApp/e-mail/impressão) e, ao receber, dá entrada no estoque, atualiza o custo e pode gerar as contas a pagar.

## Novidades (v6)
- **Etiquetas de preço em lote**: *Selecionar pendentes* marca produtos nunca impressos e os que mudaram de preço.
- **Metas de vendas**: menu *Metas* (por mês, loja e vendedores) com progresso e ritmo diário; o dashboard mostra a meta da loja (admin) e a do vendedor vinculado.
- **Curva ABC e Giro de estoque**: abas em *Relatórios* (classe A/B/C por receita; cobertura em dias e produtos parados).
- **Catálogo online**: página pública em `/catalogo` com pedido pelo WhatsApp; os pedidos ficam em *Pedidos online* (variável `CATALOGO_WHATSAPP`).

## Novidades (v7) – App dos barbeiros
- **App (PWA)** em `/app/`: o barbeiro se cadastra (a loja aprova em *Clientes*), vê o catálogo, monta o pedido (retirada ou entrega, forma de pagamento), acompanha o status e pede de novo. Instala na tela inicial do celular.
- **Pedidos online**: status Recebido → Separando → Pronto → Entregue, aviso por WhatsApp e botão *Gerar venda* (baixa o estoque e lança no caixa).
- **Clientes**: define a senha de acesso, aprova ou bloqueia o app. Variável opcional `PEDIDO_MINIMO`.

## Novidades (v8) – App Flutter
- **API `/api/v1`** (token Bearer) para o app: cadastro, login, catálogo, pedidos, conta.
- **`app_flutter/`**: código do aplicativo instalável + scripts `setup.ps1`/`setup.sh` (veja `app_flutter/README.md`).

## Novidades (v9)
- **Fotos dos produtos** (campo no cadastro do produto; reduzidas automaticamente com Pillow) e **preço especial no app dos barbeiros**.
- **Avisos do app** (menu *Avisos do app*): recados e promoções que aparecem no catálogo do app.
- **API**: `/api/v1/avisos` e `/api/v1/financeiro`; o catálogo da API agora traz foto e preço do app.
- **App Flutter** com as cores do sistema, Financeiro, avisos, favoritos e detalhe do produto.
- Instale a nova dependência: `pip install -r requirements.txt` (Pillow). As fotos ficam em `static/uploads/produtos` (o `backup.sh` também as copia).
