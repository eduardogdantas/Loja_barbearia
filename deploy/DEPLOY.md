# Publicar o sistema online (VPS Ubuntu 22.04/24.04 + HTTPS)

Você precisa de: um VPS (qualquer provedor, 1 GB de RAM já atende) e um domínio apontado para o IP do servidor
(registro **A**: `seudominio.com.br → IP do VPS`).

## 0. Escolher o VPS e o domínio
- **VPS:** Ubuntu 22.04 ou 24.04 LTS, 1 vCPU, 1–2 GB de RAM, 20 GB+ de SSD, IPv4 fixo e opção de backup/snapshot. Qualquer provedor atende (nacional ou internacional); compare preço, suporte e a localização do datacenter.
- **Domínio:** registre em registro.br (.com.br) ou no registrador que preferir e crie o registro **A** apontando para o IP do VPS (a propagação pode levar de minutos a horas).
- **Acesso:** crie uma chave SSH e use um usuário comum com `sudo`, em vez de trabalhar como root.

## 1. Preparar o servidor
```bash
sudo apt update && sudo apt install -y python3-venv python3-pip mysql-server nginx certbot python3-certbot-nginx ufw
sudo ufw allow OpenSSH && sudo ufw allow "Nginx Full" && sudo ufw enable
```

## 2. Banco de dados
```bash
sudo mysql
```
```sql
CREATE DATABASE loja_barbearia CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'loja'@'localhost' IDENTIFIED BY 'SENHA_FORTE_AQUI';
GRANT ALL PRIVILEGES ON loja_barbearia.* TO 'loja'@'localhost';
FLUSH PRIVILEGES;
```

## 3. Enviar o projeto e instalar
Envie a pasta (sem `venv` e sem `.env`) para `/var/www/loja-barbearia` (scp, rsync ou git).
```bash
cd /var/www/loja-barbearia
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && nano .env
```
No `.env`, preencha: `DATABASE_URL` (usuário `loja`), `ADMIN_EMAIL`, `ADMIN_SENHA`, `LOJA_NOME`, descomente
`BEHIND_PROXY=1` e `COOKIE_SECURE=1` e gere uma chave: `python -c "import secrets; print(secrets.token_hex(32))"` → `SECRET_KEY`.
```bash
flask --app app init-db
sudo chown -R www-data:www-data /var/www/loja-barbearia && sudo chmod 600 .env
```

## 4. Serviço (Gunicorn) e Nginx
```bash
sudo cp deploy/loja.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now loja
sudo cp deploy/limit.conf /etc/nginx/conf.d/loja-limit.conf   # limites de tentativas (login e catálogo)
sudo cp deploy/nginx-loja.conf /etc/nginx/sites-available/loja
sudo nano /etc/nginx/sites-available/loja        # troque SEU_DOMINIO.com.br
sudo ln -s /etc/nginx/sites-available/loja /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

## 5. HTTPS gratuito
```bash
sudo certbot --nginx -d seudominio.com.br -d www.seudominio.com.br
```
Pronto: acesse `https://seudominio.com.br`. A renovação do certificado é automática.

## 6. Backup diário
```bash
sudo cp deploy/backup.sh /usr/local/bin/backup-loja.sh
sudo crontab -e      # adicione:  0 3 * * * /usr/local/bin/backup-loja.sh
```
Também dá para baixar um backup a qualquer momento pelo menu do usuário → **Baixar backup** (admin).
Para restaurar um backup `.sql` em um banco vazio: `mysql -u loja -p loja_barbearia < backup.sql`.

## 6.1 Alerta diário de estoque baixo por e-mail (opcional)
Configure as variáveis `SMTP_*` e `ALERTA_EMAIL` no `.env` e agende:
```bash
sudo crontab -e      # adicione:  0 8 * * * cd /var/www/loja-barbearia && venv/bin/flask --app app alerta-estoque
```

## 7. Atualizar o sistema depois
```bash
cd /var/www/loja-barbearia && source venv/bin/activate
pip install -r requirements.txt && sudo systemctl restart loja
```
(Colunas novas do banco são criadas automaticamente na inicialização.)

## Boas práticas
- Troque a senha do admin no primeiro acesso (menu do usuário → Alterar senha).
- Nunca publique o `.env`; use senhas fortes no MySQL e não abra a porta 3306 no firewall.
- Teste o backup restaurando em outro banco de vez em quando.

## Catálogo online público
O catálogo fica em `https://seudominio.com.br/catalogo` e não exige login. Defina `CATALOGO_WHATSAPP` no `.env` (e reinicie com
`sudo systemctl restart loja`). Os pedidos aparecem em **Pedidos online** no menu. O limite de requisições do Nginx (`deploy/limit.conf`)
protege o envio de pedidos e o login contra abuso.
