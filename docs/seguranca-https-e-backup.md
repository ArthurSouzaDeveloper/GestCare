# Segurança dos dados, https e backup

Três proteções que entraram juntas. Este arquivo explica o que cada uma faz e o
que precisa ser feito no servidor.

---

## 1. CPF e RG guardados cifrados

**Antes:** o banco é um arquivo (`database/casa_idosos.db`). Quem conseguisse uma
cópia dele — um backup esquecido, o disco do servidor, um pendrive — abria o
arquivo e lia todos os CPFs em texto puro.

**Agora:** CPF e RG de residentes, de responsáveis, do contrato e do Repositório
de identidade são gravados cifrados (AES-256-GCM). No arquivo eles aparecem
assim: `enc1:NHbGy383zHDC...`. Sem a chave não há como voltar ao número.

Nas telas nada mudou: quem tem permissão vê o CPF como sempre. A troca acontece
num único ponto, na saída do banco (`_texto_do_banco` no `app.py`).

### A chave

Fica em `chave_dados.key`, **uma pasta acima** do banco — de propósito: um backup
da pasta `database/` não leva a chave junto. O arquivo é criado sozinho na
primeira vez que o sistema sobe, com permissão `600` (só o serviço lê).

> **Guarde uma cópia da chave fora do servidor.** Sem ela, um backup restaurado
> fica sem os CPFs (o resto — nomes, remédios, evoluções — continua lá).

Para ver a chave e salvar num lugar seguro:

```bash
cat /opt/gestcare/Gest-o-digital-para-Lar-de-idosos/chave_dados.key
```

Também é possível passar a chave por variável de ambiente
(`GESTCARE_DADOS_KEY`, 32 bytes em base64), que tem prioridade sobre o arquivo.

### Conversão do que já existe

No primeiro início depois desta versão, o sistema converte sozinho os CPFs que
já estavam gravados em texto puro. É automático, idempotente (rodar de novo não
repete) e aparece no log como `dados_sensiveis_cifrados`.

### Permissões dos arquivos

O banco passa a ser `600` e as pastas `database/`, `uploads/exames/` e
`uploads/identidade/` passam a ser `700`: só a conta que roda o serviço abre.

---

## 2. https

O código já está pronto para https. Falta o certificado no servidor.

O que entrou no código:

| O quê | Para quê |
|---|---|
| `ProxyFix` | o sistema passa a saber que a visita veio por https e qual é o IP real de quem acessou (antes o registro de acessos às fotos e o limite de tentativas de login viam sempre `127.0.0.1`) |
| `GESTCARE_HTTPS=1` | liga o redirecionamento de http para https e o cookie de sessão "só por conexão segura" |
| `Content-Security-Policy` | o navegador recusa script, imagem ou formulário vindo de fora do site |
| `Cache-Control: private, no-store` | num computador compartilhado, o botão "voltar" não mostra a tela de quem usou antes |
| `GESTCARE_HOST` | com nginx na frente, o sistema ouve só em `127.0.0.1` e ninguém chega pela porta 5000 por fora |

### O que falta: um endereço (domínio)

O certificado gratuito do Let's Encrypt é emitido para um **nome**, não para um
IP. Com o site em `http://178.105.238.245` não há como ter https de verdade.

Com um domínio apontando para o servidor (um `.com.br` custa cerca de R$ 40 por
ano no Registro.br), o resto é rápido:

```bash
apt install -y nginx certbot python3-certbot-nginx
# copie deploy/nginx-gestcare.conf para /etc/nginx/sites-available/gestcare,
# troque SEU-DOMINIO.com.br pelo endereço e crie o link:
ln -s /etc/nginx/sites-available/gestcare /etc/nginx/sites-enabled/gestcare
nginx -t && systemctl reload nginx
certbot --nginx -d SEU-DOMINIO.com.br     # escreve o certificado e renova sozinho
```

Depois, no serviço (`systemctl edit gestcare`), ligue as duas variáveis:

```
[Service]
Environment=GESTCARE_HTTPS=1
Environment=GESTCARE_HOST=127.0.0.1
```

e `systemctl restart gestcare`. A renovação do certificado é automática.

Enquanto não houver domínio, deixe `GESTCARE_HTTPS` desligado: ligar sem
certificado deixaria o site inacessível (todo endereço cairia num https que não
existe).

---

## 3. Backup automático

`backup_banco.py` faz a cópia, apaga as antigas e escreve uma linha de registro.

- Usa a função de backup do próprio SQLite, não `cp`. O banco está em modo WAL:
  copiar só o arquivo principal gera um backup que parece bom e vem incompleto.
- Comprime (`.db.gz`), permissão `600`.
- `--com-arquivos` inclui `uploads/` (fotos de documento, rosto e exames).
- Guarda 14 dias (`--manter`), e sempre deixa as 3 cópias mais recentes.
- A chave **não** entra no backup.

Instalar o temporizador diário (3h da manhã; se o servidor estiver desligado,
roda quando voltar):

```bash
cd /opt/gestcare/Gest-o-digital-para-Lar-de-idosos
PY=$(systemctl show gestcare -p ExecStart --value | grep -o '/[^ ;]*python[^ ;]*' | head -1)
sed "s|/opt/gestcare/venv/bin/python|$PY|" deploy/gestcare-backup.service \
  > /etc/systemd/system/gestcare-backup.service
cp deploy/gestcare-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now gestcare-backup.timer
systemctl start gestcare-backup          # roda uma vez agora, para conferir
```

Conferir depois:

```bash
systemctl list-timers gestcare-backup    # quando roda a próxima vez
ls -lh backup/automatico/                # as cópias
cat backup/automatico/backups.log        # o registro de cada execução
journalctl -u gestcare-backup -n 20      # erros, se houver
```

### Restaurar um backup

```bash
systemctl stop gestcare
cd /opt/gestcare/Gest-o-digital-para-Lar-de-idosos
cp database/casa_idosos.db database/casa_idosos.db.antes-de-restaurar
gunzip -c backup/automatico/gestcare-AAAA-MM-DD_HHMM.db.gz > database/casa_idosos.db
rm -f database/casa_idosos.db-wal database/casa_idosos.db-shm
chmod 600 database/casa_idosos.db
systemctl start gestcare
```

O `chave_dados.key` precisa ser o mesmo de quando o backup foi feito. Se o
servidor foi perdido, use a cópia da chave que você guardou.

---

## O que continua fora do código

- **Senha do servidor:** quem entra no servidor como root vê o banco e a chave.
  A criptografia protege cópias do arquivo, não um invasor com acesso total.
- **Backup fora do servidor:** hoje as cópias ficam no mesmo servidor. Se o
  disco morrer, morrem com ele. Vale copiar a pasta `backup/` para outro lugar
  de vez em quando (ou configurar um envio automático, que dá para fazer depois).
