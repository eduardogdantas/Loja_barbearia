#!/bin/bash
# Backup diário do MySQL, mantendo os últimos 14 dias.
# Crie /root/.my.cnf (chmod 600) com:  [client]  user=loja  password=SUA_SENHA
DEST=/var/backups/loja
mkdir -p "$DEST"
mysqldump --single-transaction loja_barbearia | gzip > "$DEST/loja_$(date +%F).sql.gz"
find "$DEST" -name 'loja_*.sql.gz' -mtime +14 -delete
# fotos dos produtos (ficam em static/uploads, fora do banco)
tar czf "$DEST/uploads_$(date +%F).tar.gz" -C /var/www/loja-barbearia/static uploads 2>/dev/null
find "$DEST" -name 'uploads_*.tar.gz' -mtime +14 -delete
