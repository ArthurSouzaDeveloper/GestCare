import bcrypt
import uuid
import secrets
import json
import base64
import atexit
import re
import logging
import unicodedata
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, send_from_directory, jsonify
from werkzeug.utils import secure_filename
import sqlite3
import os
from datetime import datetime, date, timedelta
from contextlib import contextmanager
from py_vapid import Vapid01 as Vapid
from pywebpush import webpush, WebPushException
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from apscheduler.schedulers.background import BackgroundScheduler
from werkzeug.middleware.proxy_fix import ProxyFix
import verificacao_identidade as vid
import cripto

app = Flask(__name__)

# O GestCare roda atrás do nginx, que é quem fala https com o navegador. Sem
# isto o Flask acha que toda visita é http e vinda do próprio servidor: os
# endereços gerados saem errados, o log registra 127.0.0.1 no lugar do IP de
# quem acessou e o limite de tentativas de login passa a valer para todo mundo
# junto. O nginx de exemplo (deploy/nginx-gestcare.conf) envia os dois cabeçalhos.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

_secret = os.environ.get('GESTCARE_SECRET_KEY', '')
if not _secret:
    import warnings
    warnings.warn('GESTCARE_SECRET_KEY não definida — usando chave insegura. Defina a variável de ambiente em produção.')
    _secret = 'casa-idosos-sistema-2026-troque-em-producao'
app.secret_key = _secret

# Cookies de sessão seguros
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# Com o site em https (GESTCARE_HTTPS=1 no serviço), o cookie de sessão só
# viaja por conexão protegida. Sem isso, quem estiver na mesma rede wi-fi pode
# copiar o cookie e entrar como a pessoa.
HTTPS_OBRIGATORIO = os.environ.get('GESTCARE_HTTPS', '').strip().lower() in ('1', 'true', 'sim', 'on')
app.config['SESSION_COOKIE_SECURE'] = HTTPS_OBRIGATORIO or bool(os.environ.get('HTTPS', ''))
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB máximo por upload

from logger import setup_logger, registrar_hooks
log = setup_logger(app)
registrar_hooks(app)


import hmac
import hashlib

def _gerar_csrf_token():
    if 'csrf_token' not in session:
        session['csrf_token'] = uuid.uuid4().hex
    return session['csrf_token']

def _validar_csrf():
    token_sessao = session.get('csrf_token', '')
    token_form   = request.form.get('csrf_token', '')
    if not token_sessao or not hmac.compare_digest(token_sessao, token_form):
        log.warning('csrf_falhou', extra={'gc_action': 'csrf_check',
                    'gc_path': request.path, 'gc_user_id': session.get('usuario_id')})
        return False
    return True

app.jinja_env.globals['csrf_token'] = _gerar_csrf_token

@app.before_request
def exigir_https():
    """Com GESTCARE_HTTPS=1, quem chegar por http é levado para https.

    Vale para páginas abertas no navegador. Pedidos de dados (POST, JSON) não
    são redirecionados: seria pedir para o navegador reenviar o formulário por
    outro caminho, então respondem com um aviso claro.
    """
    if not HTTPS_OBRIGATORIO or request.is_secure:
        return None
    if request.method in ('GET', 'HEAD'):
        return redirect(request.url.replace('http://', 'https://', 1), code=301)
    return 'Este endereço só aceita conexão segura (https).', 400


ROTAS_SEM_CSRF = {'/push/inscrever', '/push/desinscrever'}

@app.before_request
def checar_csrf():
    if request.method == 'POST' and request.path not in ROTAS_SEM_CSRF:
        if not _validar_csrf():
            flash('Requisição inválida. Recarregue a página e tente novamente.', 'erro')
            return redirect(url_for('login'))


# Rotas que não dependem de sessão: não faz sentido consultar o banco nelas.
_PREFIXOS_SEM_CHECAGEM_SESSAO = ('/static/', '/login', '/entrar/', '/responsavel/cadastro', '/logout')

@app.before_request
def revalidar_sessao():
    """Derruba a sessão quando a conta foi desativada ou excluída, quando o perfil
    mudou ou quando a casa foi desativada. Antes, desativar um usuário só valia no
    próximo login: quem já estava logado continuava com acesso."""
    usuario_id = session.get('usuario_id')
    if not usuario_id or request.path.startswith(_PREFIXOS_SEM_CHECAGEM_SESSAO):
        return None
    with get_db() as conn:
        usuario = conn.execute(
            'SELECT u.ativo, u.perfil, u.casa_id, u.excluido_em, c.ativo AS casa_ativa '
            'FROM usuarios u LEFT JOIN casas c ON c.id = u.casa_id WHERE u.id = ?',
            (usuario_id,)
        ).fetchone()
    motivo = None
    if not usuario or usuario['excluido_em']:
        motivo = 'conta_excluida'
    elif not usuario['ativo']:
        motivo = 'conta_desativada'
    elif usuario['perfil'] != session.get('usuario_perfil'):
        motivo = 'perfil_alterado'
    elif usuario['casa_id'] != session.get('casa_id'):
        motivo = 'casa_alterada'
    elif usuario['casa_id'] and not usuario['casa_ativa']:
        motivo = 'casa_desativada'
    if motivo is None:
        return None
    log.warning('sessao_encerrada', extra={'gc_action': 'revalidar_sessao',
                'gc_user_id': usuario_id, 'gc_motivo': motivo})
    casa_slug = session.get('casa_slug')
    session.clear()
    flash('Sua sessão foi encerrada. Entre novamente.', 'erro')
    if casa_slug:
        return redirect(url_for('login_casa', slug=casa_slug))
    return redirect(url_for('login'))


@app.errorhandler(413)
def arquivo_muito_grande(e):
    flash('Arquivo muito grande. O limite é 16 MB.', 'erro')
    return redirect(request.referrer or url_for('index')), 302

@app.errorhandler(404)
def pagina_nao_encontrada(e):
    return render_template('erro.html', codigo=404, mensagem='Página não encontrada.'), 404

@app.errorhandler(500)
def erro_interno(e):
    log.error('erro_500', extra={'gc_action': 'error_500', 'gc_path': request.path})
    return render_template('erro.html', codigo=500, mensagem='Erro interno. Tente novamente em instantes.'), 500

# Conteúdo permitido na página: tudo vem do próprio site. Se alguém conseguisse
# injetar um endereço de fora (script, imagem, formulário), o navegador recusa.
# 'unsafe-inline' é necessário porque as telas do GestCare usam estilo e script
# escritos dentro do próprio HTML.
CSP = ("default-src 'self'; "
       "script-src 'self' 'unsafe-inline'; "
       "style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; "
       "font-src 'self' data:; "
       "connect-src 'self'; "
       "media-src 'self' blob:; "
       "object-src 'none'; "
       "base-uri 'self'; "
       "form-action 'self'; "
       "frame-ancestors 'none'")


@app.after_request
def adicionar_headers_seguranca(response):
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'geolocation=(), microphone=(), camera=()'
    response.headers.setdefault('Content-Security-Policy', CSP)
    # Páginas com dados de residente nunca ficam guardadas no cache do
    # navegador: num computador compartilhado, o botão "voltar" mostraria a
    # tela de quem usou antes, mesmo depois de sair.
    if not request.path.startswith('/static/'):
        response.headers.setdefault('Cache-Control', 'private, no-store')
    if not app.debug:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    return response

# ---------------------------------------------------------------------------
# Rate limiting simples em memória (por IP, sem dependência externa)
# Máximo: 10 tentativas de login por IP a cada 60 segundos
# ---------------------------------------------------------------------------
_login_tentativas: dict = {}  # {ip: [timestamps]}

def _checar_rate_limit(ip: str, limite: int = 10, janela: int = 60) -> bool:
    """Retorna True se o IP ainda está dentro do limite permitido."""
    agora = datetime.now().timestamp()
    historico = [t for t in _login_tentativas.get(ip, []) if agora - t < janela]
    if len(historico) >= limite:
        _login_tentativas[ip] = historico
        return False
    historico.append(agora)
    _login_tentativas[ip] = historico
    # Limpeza periódica: remove IPs com histórico vazio para evitar crescimento infinito
    if len(_login_tentativas) > 5000:
        _login_tentativas.clear()
    return True


@app.context_processor
def injetar_versao_assets():
    """Versão baseada no mtime do CSS, usada como ?v= para invalidar cache do navegador
    sempre que o arquivo mudar (evita que usuários fiquem com estilo antigo em cache)."""
    try:
        versao_assets = str(int(max(
            os.path.getmtime(os.path.join(app.static_folder, 'css', nome))
            for nome in ('style.css', 'direcoes.css', 'portal.css'))))
    except OSError:
        versao_assets = '1'
    return dict(versao_assets=versao_assets)

DB_PATH = os.path.join(os.path.dirname(__file__), 'database', 'casa_idosos.db')
# Exames ficam FORA de static/: o Flask serve static/ sem login, então um arquivo
# ali abriria para qualquer pessoa com o link. O único caminho de acesso é a rota
# /exame/arquivo/<nome>, que confere sessão, casa e paciente vinculado.
UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads', 'exames')
_UPLOAD_FOLDER_ANTIGO = os.path.join(os.path.dirname(__file__), 'static', 'uploads', 'exames')


def _migrar_exames_da_pasta_publica():
    """Move exames salvos por versões anteriores em static/uploads/exames/ para a
    pasta protegida. Idempotente: não sobrescreve arquivo que já exista no destino."""
    if not os.path.isdir(_UPLOAD_FOLDER_ANTIGO):
        return
    movidos = 0
    for nome in os.listdir(_UPLOAD_FOLDER_ANTIGO):
        origem = os.path.join(_UPLOAD_FOLDER_ANTIGO, nome)
        destino = os.path.join(UPLOAD_FOLDER, nome)
        if os.path.isfile(origem) and not os.path.exists(destino):
            os.replace(origem, destino)
            movidos += 1
    if movidos:
        logging.getLogger('gestcare').info(
            'exames_migrados_para_pasta_protegida', extra={'gc_action': 'migrar_exames',
                                                           'gc_total': movidos})
EXTENSOES_PERMITIDAS = {'pdf', 'png', 'jpg', 'jpeg', 'webp'}

# Fotos de documento e de rosto: também fora de static/, servidas só pela rota
# /identidade/arquivo/<id>/<tipo>, que confere casa e perfil e grava log de acesso.
IDENTIDADE_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads', 'identidade')
EXTENSOES_FOTO = {'png', 'jpg', 'jpeg', 'webp'}
VERSAO_TERMO_BIOMETRIA = 'v1-2026-11'

# ============================================================================
# NOTIFICAÇÕES PUSH (lembrete de antibiótico no celular das enfermeiras)
# ============================================================================
VAPID_KEY_PATH = os.path.join(os.path.dirname(__file__), 'vapid_private_key.pem')
VAPID_CLAIMS_SUB = 'mailto:contato@gestcare.local'


def _b64url(dados_bytes):
    return base64.urlsafe_b64encode(dados_bytes).rstrip(b'=').decode('ascii')


def _obter_chave_publica_vapid():
    vapid = Vapid.from_file(VAPID_KEY_PATH)
    raw = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return _b64url(raw)


try:
    VAPID_PUBLIC_KEY = _obter_chave_publica_vapid()
except Exception:
    VAPID_PUBLIC_KEY = None
    logging.warning('VAPID: chave privada não encontrada — notificações push desativadas')


def enviar_push_para_equipe(casa_id, titulo, corpo, url='/'):
    """Envia uma notificação push para a equipe (enfermeiros/admin) de uma casa específica."""
    payload = json.dumps({'title': titulo, 'body': corpo, 'url': url})
    with get_db() as conn:
        inscricoes = conn.execute('''
            SELECT ps.id, ps.endpoint, ps.p256dh, ps.auth
            FROM push_subscriptions ps
            JOIN usuarios u ON ps.usuario_id = u.id
            WHERE u.ativo = 1 AND u.perfil IN ('cuidador', 'tecnico', 'enfermeiro', 'admin') AND u.casa_id = ?
        ''', (casa_id,)).fetchall()
        for inscricao in inscricoes:
            try:
                webpush(
                    subscription_info={
                        'endpoint': inscricao['endpoint'],
                        'keys': {'p256dh': inscricao['p256dh'], 'auth': inscricao['auth']}
                    },
                    data=payload,
                    vapid_private_key=VAPID_KEY_PATH,
                    vapid_claims={'sub': VAPID_CLAIMS_SUB}
                )
            except WebPushException as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status in (404, 410):
                    conn.execute('DELETE FROM push_subscriptions WHERE id = ?', (inscricao['id'],))
                    logging.getLogger('gestcare.push').info(
                        'push_subscription_removida', extra={'gc_action': 'push_cleanup',
                        'gc_subscription_id': inscricao['id'], 'gc_status': status}
                    )
                else:
                    logging.getLogger('gestcare.push').error(
                        'push_falhou', extra={'gc_action': 'push_send',
                        'gc_subscription_id': inscricao['id'], 'gc_status': status}
                    )


def checar_lembretes_antibiotico():
    """Job periódico: avisa a equipe quando um tratamento com antibiótico
    está terminando (em até 2 dias) ou já terminou, uma vez por dia."""
    hoje = date.today().isoformat()
    with app.app_context(), get_db() as conn:
        medicamentos = conn.execute('''
            SELECT m.id, m.nome, m.data_fim_tratamento, m.ultimo_alerta_enviado,
                   p.id as paciente_id, p.nome as paciente_nome, p.casa_id
            FROM medicamentos m
            JOIN pacientes p ON m.paciente_id = p.id
            WHERE m.ativo = 1 AND p.ativo = 1 AND m.eh_antibiotico = 1
              AND m.data_fim_tratamento IS NOT NULL
              AND date(m.data_fim_tratamento) <= date('now', 'localtime', '+2 days')
        ''').fetchall()
        for m in medicamentos:
            if m['ultimo_alerta_enviado'] == hoje:
                continue
            try:
                fim = datetime.strptime(m['data_fim_tratamento'], '%Y-%m-%d').date()
            except ValueError:
                continue
            dias = (fim - date.today()).days
            if dias < 0:
                corpo = f"Tratamento com {m['nome']} encerrado há {-dias} dia(s)."
            elif dias == 0:
                corpo = f"Tratamento com {m['nome']} termina hoje."
            else:
                corpo = f"Tratamento com {m['nome']} termina em {dias} dia(s)."
            enviar_push_para_equipe(
                m['casa_id'],
                f"💊 Antibiótico — {m['paciente_nome']}",
                corpo,
                f"/paciente/{m['paciente_id']}"
            )
            conn.execute(
                'UPDATE medicamentos SET ultimo_alerta_enviado = ? WHERE id = ?',
                (hoje, m['id'])
            )


_agendador = None


def iniciar_agendador():
    """Inicia o agendador em thread de fundo (a cada 30 min).
    No PythonAnywhere isso é desnecessário/instável — lá usamos o recurso
    'Scheduled Tasks' deles chamando tarefa_lembretes.py (veja esse arquivo)."""
    global _agendador
    if _agendador is not None:
        return
    if os.environ.get('PYTHONANYWHERE_DOMAIN'):
        return
    _agendador = BackgroundScheduler(daemon=True)
    _agendador.add_job(checar_lembretes_antibiotico, 'interval', minutes=30,
                        next_run_time=datetime.now())
    _agendador.start()
    atexit.register(lambda: _agendador.shutdown(wait=False))

def _texto_do_banco(bruto):
    """Todo texto que sai do banco passa por aqui.

    Valores gravados cifrados (enc1:...) voltam legíveis; o resto volta igual.
    É por isso que nenhuma tela precisou mudar com a criptografia: a troca
    acontece num único ponto, na saída do banco.
    """
    texto = bruto.decode('utf-8')
    if texto.startswith(cripto.PREFIXO):
        return cripto.decifrar(texto, DB_PATH)
    return texto


def cifrar_sensivel(valor):
    """Prepara um CPF/RG para ser gravado. Use em todo INSERT/UPDATE desses campos."""
    return cripto.cifrar(valor, DB_PATH)


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.text_factory = _texto_do_banco
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logging.getLogger('gestcare.db').error(
            'db_rollback: %s', type(exc).__name__,
            exc_info=exc,
            extra={'gc_action': 'db_rollback'}
        )
        raise
    finally:
        conn.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    os.makedirs(IDENTIDADE_FOLDER, exist_ok=True)
    _migrar_exames_da_pasta_publica()
    with get_db() as conn:
        cursor = conn.cursor()

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS casas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL,
                slug TEXT,
                ativo INTEGER DEFAULT 1,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # Exclusão reversível da casa: em vez de apagar, marca quando e por quem
        # foi excluída. A casa some da lista, ninguém dela entra, e dá para restaurar.
        for coluna in ('excluida_em TEXT', 'excluida_por INTEGER'):
            try:
                cursor.execute(f'ALTER TABLE casas ADD COLUMN {coluna}')
            except Exception:
                pass

        # Migration: add slug column if it doesn't exist yet (without UNIQUE — SQLite limitation)
        colunas = [r[1] for r in cursor.execute("PRAGMA table_info(casas)").fetchall()]
        if 'slug' not in colunas:
            cursor.execute('ALTER TABLE casas ADD COLUMN slug TEXT')
        # Populate slugs for existing casas that have none
        sem_slug = conn.execute('SELECT id, nome FROM casas WHERE slug IS NULL OR slug = ""').fetchall()
        for row in sem_slug:
            base = gerar_slug(row['nome'])
            slug = slug_unico(conn, base)
            conn.execute('UPDATE casas SET slug = ? WHERE id = ?', (slug, row['id']))

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS pacientes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL,
                data_nascimento DATE NOT NULL,
                sexo TEXT, cpf TEXT, rg TEXT, telefone TEXT, quarto TEXT,
                contato_emergencia_nome TEXT, contato_emergencia_telefone TEXT,
                contato_emergencia_parentesco TEXT, observacoes TEXT,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ativo INTEGER DEFAULT 1
            )
        ''')

        try:
            cursor.execute('ALTER TABLE pacientes ADD COLUMN casa_id INTEGER REFERENCES casas(id)')
        except Exception:
            pass

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS condicoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL, nome TEXT NOT NULL,
                descricao TEXT, gravidade TEXT, data_diagnostico DATE,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS medicamentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL, nome TEXT NOT NULL,
                dosagem TEXT, via_administracao TEXT, instrucoes TEXT,
                ativo INTEGER DEFAULT 1,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        try:
            cursor.execute('ALTER TABLE medicamentos ADD COLUMN eh_antibiotico INTEGER DEFAULT 0')
        except Exception:
            pass
        try:
            cursor.execute('ALTER TABLE medicamentos ADD COLUMN data_fim_tratamento DATE')
        except Exception:
            pass
        try:
            cursor.execute('ALTER TABLE medicamentos ADD COLUMN ultimo_alerta_enviado DATE')
        except Exception:
            pass

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS horarios_medicamento (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                medicamento_id INTEGER NOT NULL, horario TIME NOT NULL,
                FOREIGN KEY (medicamento_id) REFERENCES medicamentos(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS doses_administradas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                medicamento_id INTEGER NOT NULL,
                horario_previsto TIMESTAMP NOT NULL,
                horario_administrado TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                administrado_por TEXT, observacoes TEXT,
                FOREIGN KEY (medicamento_id) REFERENCES medicamentos(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
                senha TEXT NOT NULL, perfil TEXT NOT NULL DEFAULT 'enfermeiro',
                paciente_id INTEGER,
                ativo INTEGER NOT NULL DEFAULT 1,
                criado_em TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id)
            )
        ''')

        # Adiciona coluna paciente_id se a tabela já existia sem ela
        try:
            cursor.execute('ALTER TABLE usuarios ADD COLUMN paciente_id INTEGER')
        except Exception:
            pass
        try:
            cursor.execute('ALTER TABLE usuarios ADD COLUMN cpf TEXT')
        except Exception:
            pass
        try:
            cursor.execute('ALTER TABLE usuarios ADD COLUMN casa_id INTEGER REFERENCES casas(id)')
        except Exception:
            pass
        # Exclusão reversível: em vez de apagar a linha, marca quando e por quem
        # foi excluído. O usuário fica fora da lista, sem acesso, e pode ser restaurado.
        for coluna in ('excluido_em TEXT', 'excluido_por INTEGER', 'atualizado_em TEXT',
                       'senha_provisoria_em TEXT'):
            try:
                cursor.execute(f'ALTER TABLE usuarios ADD COLUMN {coluna}')
            except Exception:
                pass

        # Migração: se já existem pacientes/usuários sem casa (banco anterior ao
        # multi-tenant), cria uma "Casa Padrão" e vincula todos os registros a ela.
        sem_casa = cursor.execute(
            "SELECT COUNT(*) as total FROM pacientes WHERE casa_id IS NULL"
        ).fetchone()['total']
        sem_casa += cursor.execute(
            "SELECT COUNT(*) as total FROM usuarios WHERE casa_id IS NULL AND perfil != 'superadmin'"
        ).fetchone()['total']
        if sem_casa > 0:
            casa_padrao = cursor.execute(
                "SELECT id FROM casas ORDER BY id LIMIT 1"
            ).fetchone()
            if casa_padrao:
                casa_padrao_id = casa_padrao['id']
            else:
                casa_padrao_id = cursor.execute(
                    "INSERT INTO casas (nome) VALUES ('Casa Padrão')"
                ).lastrowid
            cursor.execute(
                'UPDATE pacientes SET casa_id = ? WHERE casa_id IS NULL', (casa_padrao_id,)
            )
            cursor.execute(
                "UPDATE usuarios SET casa_id = ? WHERE casa_id IS NULL AND perfil != 'superadmin'",
                (casa_padrao_id,)
            )

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ficha_psicologica (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL UNIQUE,
                antecedentes TEXT, diagnosticos_mentais TEXT,
                medicacao_psiquiatrica TEXT, comportamento TEXT, observacoes TEXT,
                atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS profissionais_consultados (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL, nome TEXT NOT NULL,
                especialidade TEXT, data_consulta DATE, observacoes TEXT,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS comorbidades_dieta (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL UNIQUE,
                peso REAL, altura REAL, comorbidades TEXT,
                restricoes_alimentares TEXT, dieta_especifica TEXT,
                consistencia_alimento TEXT, alergias_alimentares TEXT,
                observacoes_nutricao TEXT,
                atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        try:
            cursor.execute('ALTER TABLE comorbidades_dieta ADD COLUMN peso REAL')
        except Exception:
            pass
        try:
            cursor.execute('ALTER TABLE comorbidades_dieta ADD COLUMN altura REAL')
        except Exception:
            pass

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS visitas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL, visitante_nome TEXT NOT NULL,
                visitante_parentesco TEXT, data_visita DATE NOT NULL,
                hora_entrada TEXT, hora_saida TEXT, observacoes TEXT,
                registrado_por TEXT,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS evolucoes_medicas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL,
                data_evolucao DATE NOT NULL,
                profissional TEXT, especialidade TEXT,
                descricao TEXT NOT NULL,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS exames (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id INTEGER NOT NULL, tipo_exame TEXT NOT NULL,
                data_exame DATE NOT NULL, laboratorio TEXT,
                medico_solicitante TEXT, resultado TEXT,
                valores_referencia TEXT, arquivo_nome TEXT, observacoes TEXT,
                data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id) ON DELETE CASCADE
            )
        ''')

        # Recado da casa para a família: único texto do exame que o portal do
        # responsável mostra. 'observacoes' continua sendo nota interna da equipe.
        try:
            cursor.execute('ALTER TABLE exames ADD COLUMN observacao_familia TEXT')
        except Exception:
            pass

        # ── Repositório de identidade (documento + rosto) ──────────────────
        # tipo_pessoa + pessoa_id apontam para pacientes.id ou usuarios.id
        # (responsável). Não há FK porque a coluna aponta para duas tabelas.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS consentimentos_biometria (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL REFERENCES casas(id),
                tipo_pessoa TEXT NOT NULL CHECK (tipo_pessoa IN ('paciente', 'responsavel')),
                pessoa_id INTEGER NOT NULL,
                consentido_por_nome TEXT NOT NULL,
                relacao TEXT NOT NULL,
                versao_termo TEXT NOT NULL,
                coletado_por INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
                coletado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                revogado_em TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS verificacoes_identidade (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL REFERENCES casas(id),
                tipo_pessoa TEXT NOT NULL CHECK (tipo_pessoa IN ('paciente', 'responsavel')),
                pessoa_id INTEGER NOT NULL,
                consentimento_id INTEGER REFERENCES consentimentos_biometria(id),
                foto_documento TEXT NOT NULL,
                foto_rosto TEXT NOT NULL,
                rosto_presencial INTEGER NOT NULL DEFAULT 0,
                cpf_cadastro TEXT,
                cpf_cadastro_valido INTEGER,
                cpf_documento TEXT,
                cpf_ocr_status TEXT,
                cpf_confere INTEGER,
                resultado_facial TEXT,
                distancia_facial REAL,
                motor TEXT,
                status TEXT NOT NULL DEFAULT 'pendente'
                    CHECK (status IN ('pendente', 'aprovado', 'recusado')),
                motivo TEXT,
                enviado_por INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
                enviado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                revisado_por INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
                revisado_em TEXT
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_verif_pessoa '
                       'ON verificacoes_identidade (casa_id, tipo_pessoa, pessoa_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_verif_status '
                       'ON verificacoes_identidade (casa_id, status)')
        # Log de acesso: sem FK para a verificação, para o registro sobreviver à exclusão.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS acessos_identidade (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER,
                usuario_id INTEGER,
                verificacao_id INTEGER,
                acao TEXT NOT NULL,
                detalhe TEXT,
                ip TEXT,
                em TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_acessos_verif '
                       'ON acessos_identidade (verificacao_id)')

        # LGPD: registro de cada aceite do termo (quem, quando, qual versão, de onde).
        # Sem FK para usuarios: a prova do aceite precisa sobreviver à exclusão da conta.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS aceites_termo (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL,
                casa_id INTEGER,
                tipo_termo TEXT NOT NULL CHECK (tipo_termo IN ('responsavel', 'instituicao')),
                versao_termo TEXT NOT NULL,
                hash_texto TEXT NOT NULL,
                origem TEXT NOT NULL,
                aceito_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                ip TEXT,
                navegador TEXT
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_aceites_usuario '
                       'ON aceites_termo (usuario_id, tipo_termo, versao_termo)')
        # Contato de privacidade da casa (encarregado/DPO), mostrado no termo.
        # Coluna nova e opcional: bancos antigos continuam funcionando sem ela preenchida.
        colunas_casa = [r[1] for r in cursor.execute("PRAGMA table_info(casas)").fetchall()]
        if 'contato_privacidade' not in colunas_casa:
            cursor.execute('ALTER TABLE casas ADD COLUMN contato_privacidade TEXT')

        # Ciclo de vida do residente: "remover" virou desligamento com motivo,
        # data e autor. Colunas novas e opcionais; o paciente continua no banco
        # (ativo = 0) e pode ser reativado pelo administrador.
        colunas_pac = [r[1] for r in cursor.execute("PRAGMA table_info(pacientes)").fetchall()]
        for coluna in ('desligado_em TEXT', 'desligado_por INTEGER', 'motivo_desligamento TEXT',
                       'data_desligamento DATE', 'obs_desligamento TEXT'):
            if coluna.split()[0] not in colunas_pac:
                cursor.execute(f'ALTER TABLE pacientes ADD COLUMN {coluna}')

        # Resultado de cada dose: antes o sistema só guardava dose dada, então
        # recusa e dose não dada ficavam iguais a "sem registro". Colunas novas e
        # opcionais; as doses antigas valem como dadas, que é o que elas eram.
        colunas_doses = [r[1] for r in cursor.execute(
            "PRAGMA table_info(doses_administradas)").fetchall()]
        for coluna in ('resultado TEXT', 'motivo TEXT', 'registrado_por_id INTEGER'):
            if coluna.split()[0] not in colunas_doses:
                cursor.execute(f'ALTER TABLE doses_administradas ADD COLUMN {coluna}')
        cursor.execute("UPDATE doses_administradas SET resultado = 'dada' WHERE resultado IS NULL")

        # Autoria por conta: o nome digitado continua sendo quem fez o atendimento
        # ou recebeu a visita; estas colunas guardam qual conta registrou.
        for tabela in ('evolucoes_medicas', 'visitas'):
            existentes = [r[1] for r in cursor.execute(f'PRAGMA table_info({tabela})').fetchall()]
            for coluna in ('conta_id INTEGER', 'conta_nome TEXT'):
                if coluna.split()[0] not in existentes:
                    cursor.execute(f'ALTER TABLE {tabela} ADD COLUMN {coluna}')

        # Auditoria dos acessos do suporte ao login do administrador da casa.
        # Cada vez que o suporte abre a tela de acessos de uma casa ou define uma
        # senha provisória, fica registrado aqui. Sem FK: o registro precisa
        # sobreviver à casa e à conta que descreve.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS acessos_admin_casa (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER,
                casa_nome TEXT,
                suporte_id INTEGER,
                suporte_nome TEXT,
                acao TEXT NOT NULL,
                alvo_id INTEGER,
                alvo_email TEXT,
                em TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_acessos_admin_casa '
                       'ON acessos_admin_casa (casa_id, id)')

        # Histórico de alterações: cada exclusão de registro clínico, desligamento
        # e reativação guarda quem fez, quando e uma cópia do que existia.
        # Sem FK: o histórico precisa sobreviver ao registro que descreve.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS historico_alteracoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER,
                usuario_id INTEGER,
                usuario_nome TEXT,
                acao TEXT NOT NULL,
                entidade TEXT NOT NULL,
                entidade_id INTEGER,
                paciente_id INTEGER,
                dados_antes TEXT,
                detalhe TEXT,
                em TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_historico_casa '
                       'ON historico_alteracoes (casa_id, id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_historico_paciente '
                       'ON historico_alteracoes (paciente_id, id)')

        # ── Financeiro (Fase 3) ───────────────────────────────────────────
        # Um contrato por residente de cada vez: quanto a família paga por mês,
        # em que dia vence e quem é o responsável financeiro. Encerrar um
        # contrato nunca apaga a linha: guarda a data e o motivo, porque o
        # valor cobrado no passado tem que continuar consultável.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS contratos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                paciente_id INTEGER NOT NULL,
                responsavel_nome TEXT NOT NULL,
                responsavel_cpf TEXT,
                responsavel_telefone TEXT,
                valor_mensal INTEGER NOT NULL,
                dia_vencimento INTEGER NOT NULL,
                data_inicio TEXT NOT NULL,
                observacoes TEXT,
                encerrado_em TEXT,
                encerrado_motivo TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                criado_por_id INTEGER,
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_contratos_casa '
                       'ON contratos (casa_id, encerrado_em)')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_contrato_vigente '
                       'ON contratos (paciente_id) WHERE encerrado_em IS NULL')

        # Uma cobrança por contrato e mês de competência. Cancelar não apaga:
        # guarda data e motivo, para o mês fechado continuar explicável.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS cobrancas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                contrato_id INTEGER NOT NULL,
                paciente_id INTEGER NOT NULL,
                competencia TEXT NOT NULL,
                valor INTEGER NOT NULL,
                vencimento TEXT NOT NULL,
                observacoes TEXT,
                cancelada_em TEXT,
                cancelada_motivo TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                criado_por_id INTEGER,
                FOREIGN KEY (contrato_id) REFERENCES contratos(id),
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id)
            )
        ''')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_cobranca_mes '
                       'ON cobrancas (contrato_id, competencia)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_cobrancas_casa '
                       'ON cobrancas (casa_id, competencia)')

        # Cada pagamento recebido. Estornar é um erro de digitação desfeito,
        # e também não apaga a linha.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS recebimentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                cobranca_id INTEGER NOT NULL,
                valor INTEGER NOT NULL,
                data_recebimento TEXT NOT NULL,
                forma TEXT NOT NULL DEFAULT 'pix',
                observacoes TEXT,
                estornado_em TEXT,
                estorno_motivo TEXT,
                registrado_por_id INTEGER,
                registrado_por_nome TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (cobranca_id) REFERENCES cobrancas(id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_recebimentos_cobranca '
                       'ON recebimentos (cobranca_id)')

        # ── Ocorrências ───────────────────────────────────────────────────
        # Queda, lesão, intercorrência: o que fugiu do esperado no cuidado.
        # O sistema não decide nada clínico: ele guarda o que a pessoa
        # registrou e, para queda com lesão, marca que a notificação à
        # vigilância sanitária é devida — quem notifica é a casa.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS ocorrencias (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                paciente_id INTEGER NOT NULL,
                tipo TEXT NOT NULL,
                gravidade TEXT NOT NULL DEFAULT 'leve',
                ocorrido_em TEXT NOT NULL,
                local TEXT,
                descricao TEXT NOT NULL,
                providencias TEXT,
                houve_lesao INTEGER NOT NULL DEFAULT 0,
                familia_avisada_em TEXT,
                vigilancia_devida INTEGER NOT NULL DEFAULT 0,
                vigilancia_comunicada_em TEXT,
                vigilancia_protocolo TEXT,
                cancelada_em TEXT,
                cancelada_motivo TEXT,
                registrado_por_id INTEGER,
                registrado_por_nome TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_ocorrencias_casa '
                       'ON ocorrencias (casa_id, ocorrido_em)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_ocorrencias_paciente '
                       'ON ocorrencias (paciente_id, ocorrido_em)')

        # ── Passagem de plantão ───────────────────────────────────────────
        # O que a equipe que sai deixa escrito para a equipe que entra, por
        # turno. O texto não é apagado nem editado: quem precisar corrigir
        # escreve outra passagem. A leitura é confirmada por conta, uma vez
        # por pessoa, para a casa saber quem já leu.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS plantoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                turno TEXT NOT NULL,
                data_ref TEXT NOT NULL,
                texto TEXT NOT NULL,
                pendencias TEXT,
                cancelada_em TEXT,
                cancelada_motivo TEXT,
                registrado_por_id INTEGER,
                registrado_por_nome TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_plantoes_casa '
                       'ON plantoes (casa_id, data_ref, turno)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS plantao_leituras (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plantao_id INTEGER NOT NULL,
                usuario_id INTEGER,
                usuario_nome TEXT,
                lido_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (plantao_id) REFERENCES plantoes(id)
            )
        ''')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_plantao_leitura_unica '
                       'ON plantao_leituras (plantao_id, usuario_id)')

        # ── Quartos e leitos ──────────────────────────────────────────────
        # Até aqui o quarto era um texto solto na ficha de cada residente. A
        # casa passa a ter quartos e leitos de verdade, e a ocupação é SEMPRE
        # calculada de quem está em cada leito — nunca um número guardado que
        # pode envelhecer. O texto antigo continua na ficha e continua
        # valendo: quem não for colocado num leito não perde nada.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS quartos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                nome TEXT NOT NULL,
                observacao TEXT,
                desativado_em TEXT,
                desativado_motivo TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
        ''')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_quarto_nome '
                       'ON quartos (casa_id, nome)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS leitos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quarto_id INTEGER NOT NULL,
                nome TEXT NOT NULL,
                desativado_em TEXT,
                desativado_motivo TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (quarto_id) REFERENCES quartos(id)
            )
        ''')
        cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_leito_nome '
                       'ON leitos (quarto_id, nome)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mudancas_leito (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                paciente_id INTEGER NOT NULL,
                leito_antes INTEGER,
                leito_depois INTEGER,
                onde_antes TEXT,
                onde_depois TEXT,
                motivo TEXT,
                quem_id INTEGER,
                quem_nome TEXT,
                quando TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_mudancas_paciente '
                       'ON mudancas_leito (paciente_id, quando)')
        if 'leito_id' not in colunas_pac:
            cursor.execute('ALTER TABLE pacientes ADD COLUMN leito_id INTEGER')
            colunas_pac.append('leito_id')

        # ── Grau de dependência e conta de cuidadores ─────────────────────
        # O grau é uma avaliação de pessoa, feita por quem cuida: o sistema
        # não deduz nem calcula grau nenhum a partir de remédio, idade ou
        # diagnóstico. Ele guarda o que a equipe avaliou, com autoria e
        # histórico, e usa só para CONTAR quantos cuidadores a casa precisa
        # pelos parâmetros que ela mesma confirma.
        if 'grau_dependencia' not in colunas_pac:
            cursor.execute('ALTER TABLE pacientes ADD COLUMN grau_dependencia TEXT')
            colunas_pac.append('grau_dependencia')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS avaliacoes_grau (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                paciente_id INTEGER NOT NULL,
                grau_antes TEXT,
                grau_depois TEXT,
                observacao TEXT,
                quem_id INTEGER,
                quem_nome TEXT,
                quando TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_avaliacoes_grau_paciente '
                       'ON avaliacoes_grau (paciente_id, quando)')
        # Parâmetros da conta, um por casa. Começam com os números do art. 16,
        # II da RDC 502/2021 (1 cuidador para cada 20, 10 e 6 residentes dos
        # graus I, II e III), e a casa pode mudar.
        # ── Documentos com validade ───────────────────────────────────────
        # Alvará, AVCB, laudo, contrato, carteirinha: papel que vence. O
        # sistema guarda o arquivo no mesmo lugar protegido dos documentos de
        # identidade, avisa quando a data chega e NUNCA apaga o arquivo por
        # conta própria — excluir é reversível e pede motivo.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS documentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                casa_id INTEGER NOT NULL,
                escopo TEXT NOT NULL CHECK (escopo IN ('casa', 'residente')),
                paciente_id INTEGER,
                tipo TEXT NOT NULL,
                descricao TEXT,
                arquivo_nome TEXT,
                arquivo_original TEXT,
                emitido_em TEXT,
                vence_em TEXT,
                excluido_em TEXT,
                excluido_motivo TEXT,
                enviado_por_id INTEGER,
                enviado_por_nome TEXT,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (paciente_id) REFERENCES pacientes(id)
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_documentos_casa '
                       'ON documentos (casa_id, vence_em)')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS parametros_equipe (
                casa_id INTEGER PRIMARY KEY,
                por_cuidador_i INTEGER NOT NULL DEFAULT 20,
                por_cuidador_ii INTEGER NOT NULL DEFAULT 10,
                por_cuidador_iii INTEGER NOT NULL DEFAULT 6,
                atualizado_em TEXT,
                atualizado_por TEXT
            )
        ''')

        # Correção de doses registradas pela Agenda antes desta versão: o horário
        # previsto foi gravado só como "08:00", sem data, e o painel Hoje e o portal
        # da família não as encontravam. A data vem do próprio momento do registro.
        # Idempotente: só toca linhas sem data.
        corrigidas = cursor.execute('''
            UPDATE doses_administradas
            SET horario_previsto = date(horario_administrado, 'localtime') || 'T' || substr(horario_previsto, 1, 5)
            WHERE length(horario_previsto) <= 8 AND horario_previsto GLOB '[0-2][0-9]:[0-5][0-9]*'
              AND horario_administrado IS NOT NULL
        ''').rowcount
        if corrigidas:
            logging.getLogger('gestcare.db').info(
                'doses_agenda_corrigidas', extra={'gc_action': 'migrar_doses', 'gc_total': corrigidas})

        # Índices para a lista, a busca e as contagens continuarem rápidas com
        # milhares de pacientes. Só aceleram consultas: não mudam nenhum dado.
        for nome_idx, tabela, colunas in [
            ('idx_pacientes_casa', 'pacientes', 'casa_id, ativo, nome'),
            ('idx_condicoes_paciente', 'condicoes', 'paciente_id'),
            ('idx_medicamentos_paciente', 'medicamentos', 'paciente_id, ativo'),
            ('idx_horarios_medicamento', 'horarios_medicamento', 'medicamento_id'),
            ('idx_doses_medicamento', 'doses_administradas', 'medicamento_id, horario_previsto'),
            ('idx_exames_paciente', 'exames', 'paciente_id, data_exame'),
            ('idx_visitas_paciente', 'visitas', 'paciente_id, data_visita'),
            ('idx_evolucoes_paciente', 'evolucoes_medicas', 'paciente_id, data_evolucao'),
            ('idx_usuarios_casa', 'usuarios', 'casa_id, perfil'),
        ]:
            cursor.execute(f'CREATE INDEX IF NOT EXISTS {nome_idx} ON {tabela} ({colunas})')

        conn.commit()
    # WAL: quem lê não trava quem grava. A configuração fica gravada no arquivo do banco.
    try:
        conexao = sqlite3.connect(DB_PATH)
        conexao.execute('PRAGMA journal_mode = WAL')
        conexao.close()
    except sqlite3.Error:
        logging.getLogger('gestcare.db').warning('wal_indisponivel')

    # Criptografia dos dados sensíveis: cria a chave na primeira vez e converte
    # o que ficou em texto puro de versões anteriores. Rodar de novo não repete.
    cripto.obter_chave(DB_PATH, criar=True)
    with get_db() as conn:
        cripto.cifrar_existentes(conn, DB_PATH)
    proteger_arquivos()


def proteger_arquivos():
    """Fecha o banco e as fotos para outras contas do servidor.

    O arquivo do banco e as fotos de documento ficavam legíveis por qualquer
    usuário do sistema operacional. Passam a ser só do dono (o serviço).
    """
    for pasta in (os.path.dirname(DB_PATH), UPLOAD_FOLDER, IDENTIDADE_FOLDER):
        try:
            os.chmod(pasta, 0o700)
        except OSError:
            pass
    for arquivo in (DB_PATH, DB_PATH + '-wal', DB_PATH + '-shm'):
        try:
            if os.path.exists(arquivo):
                os.chmod(arquivo, 0o600)
        except OSError:
            pass


def calcular_idade(data_nasc_str):
    if not data_nasc_str:
        return None
    try:
        data_nasc = datetime.strptime(data_nasc_str, '%Y-%m-%d').date()
        hoje = date.today()
        return hoje.year - data_nasc.year - (
            (hoje.month, hoje.day) < (data_nasc.month, data_nasc.day)
        )
    except ValueError:
        return None


def _normalizar_documento(valor):
    return ''.join(c for c in (valor or '') if c.isdigit())


def cpf_valido(valor):
    """Valida CPF pelos dois dígitos verificadores (algoritmo da Receita Federal)."""
    cpf = _normalizar_documento(valor)
    if len(cpf) != 11 or cpf == cpf[0] * 11:
        return False
    for tamanho in (9, 10):
        soma = sum(int(cpf[i]) * (tamanho + 1 - i) for i in range(tamanho))
        digito = (soma * 10) % 11 % 10
        if digito != int(cpf[tamanho]):
            return False
    return True


def formatar_cpf(valor):
    """Formata como 000.000.000-00; devolve o valor original se não tiver 11 dígitos."""
    cpf = _normalizar_documento(valor)
    if len(cpf) != 11:
        return valor or ''
    return f'{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}'


def mascarar_cpf(valor):
    """Oculta o CPF deixando apenas os 3 últimos dígitos: •••.•••.789-00."""
    cpf = _normalizar_documento(valor)
    if len(cpf) != 11:
        return '•••' if valor else ''
    return f'•••.•••.{cpf[6:9]}-{cpf[9:]}'


app.jinja_env.filters['formatar_cpf'] = formatar_cpf
app.jinja_env.filters['mascarar_cpf'] = mascarar_cpf


def extensao_permitida(nome_arquivo):
    return '.' in nome_arquivo and nome_arquivo.rsplit('.', 1)[1].lower() in EXTENSOES_PERMITIDAS


_MIME_PERMITIDOS = {
    b'\x25\x50\x44\x46': 'pdf',          # %PDF
    b'\x89\x50\x4e\x47': 'png',          # PNG
    b'\xff\xd8\xff':      'jpg',          # JPEG
    b'\x52\x49\x46\x46': 'webp',         # WEBP (RIFF)
}

def _mime_valido(arquivo) -> bool:
    cabecalho = arquivo.read(8)
    arquivo.seek(0)
    for assinatura in _MIME_PERMITIDOS:
        if cabecalho[:len(assinatura)] == assinatura:
            return True
    return False

def salvar_arquivo_exame(arquivo):
    """Salva o arquivo anexado a um exame (se houver) e retorna o nome salvo."""
    if not arquivo or not arquivo.filename:
        return None
    if not extensao_permitida(arquivo.filename):
        return None
    if not _mime_valido(arquivo):
        log.warning('upload_mime_invalido', extra={'gc_action': 'upload_exame',
                    'gc_user_id': session.get('usuario_id')})
        return None
    ext = arquivo.filename.rsplit('.', 1)[1].lower()
    if ext not in EXTENSOES_PERMITIDAS:
        return None
    arquivo_nome = f"{uuid.uuid4().hex}.{ext}"
    arquivo.save(os.path.join(UPLOAD_FOLDER, arquivo_nome))
    return arquivo_nome


def hash_senha(senha):
    return bcrypt.hashpw(senha.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verificar_senha(senha, hash_armazenado):
    return bcrypt.checkpw(senha.encode('utf-8'), hash_armazenado.encode('utf-8'))


# Uma senha provisória criada pelo suporte vale um dia. Passado isso ela deixa
# de abrir o sistema e é preciso pedir outra.
HORAS_SENHA_PROVISORIA = 24


def senha_provisoria_vencida(usuario):
    """True quando a conta está com senha provisória e ela passou da validade."""
    try:
        marcada = usuario['senha_provisoria_em']
    except (KeyError, IndexError):
        return False
    if not marcada:
        return False
    try:
        criada = datetime.strptime(str(marcada)[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return False
    return datetime.now() - criada > timedelta(hours=HORAS_SENHA_PROVISORIA)


def login_obrigatorio(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'usuario_id' not in session:
            flash('Faça login para acessar esta página.', 'erro')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def apenas_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('usuario_perfil') != 'admin':
            flash('Acesso restrito a administradores.', 'erro')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated

def apenas_equipe(f):
    """Bloqueia responsáveis e o superadmin de acessar páginas de uma casa."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('usuario_perfil') == 'responsavel':
            return redirect(url_for('painel_responsavel'))
        if session.get('usuario_perfil') == 'superadmin':
            return redirect(url_for('listar_casas'))
        return f(*args, **kwargs)
    return decorated

# ---------------------------------------------------------------------------
# PERFIS POR FUNÇÃO
# ---------------------------------------------------------------------------
# Cada perfil corresponde a uma função que existe de verdade na casa. Quem já
# tem conta não muda de perfil: 'enfermeiro' e 'admin' continuam com
# exatamente o mesmo acesso de antes. Os dois perfis novos (cuidador e técnico)
# existem para quem hoje precisa de uma conta de enfermeiro só para registrar
# o cuidado do dia.
NOMES_PERFIL = {
    'cuidador':    'Cuidador(a)',
    'tecnico':     'Técnico(a) de enfermagem',
    'enfermeiro':  'Enfermeiro(a)',
    'admin':       'Administração',
    'responsavel': 'Responsável pelo idoso',
    'superadmin':  'Suporte',
}

# O que cada perfil pode fazer. Sempre acrescentando: quem está acima tem tudo
# do de baixo.
_CUIDADO_DIARIO = {'ver_residentes', 'registrar_dose', 'registrar_visita', 'registrar_evolucao',
                   'passar_plantao',
                   'registrar_ocorrencia'}
_CLINICO = _CUIDADO_DIARIO | {'registrar_exame', 'editar_ficha_clinica'}
_ENFERMAGEM = _CLINICO | {'prescrever_medicamento', 'cadastrar_residente'}

PERMISSOES = {
    'cuidador':   set(_CUIDADO_DIARIO),
    'tecnico':    set(_CLINICO),
    'enfermeiro': set(_ENFERMAGEM),
    'admin':      set(_ENFERMAGEM) | {'administrar_casa', 'gerir_financeiro'},
}

# Perfis que trabalham na casa (não inclui responsável nem suporte).
PERFIS_DE_EQUIPE = ('cuidador', 'tecnico', 'enfermeiro', 'admin')


def pode(permissao, perfil=None):
    """True quando o perfil informado (ou o da sessão) tem essa permissão."""
    perfil = perfil or session.get('usuario_perfil')
    return permissao in PERMISSOES.get(perfil, set())


app.jinja_env.globals['pode'] = pode
app.jinja_env.globals['NOMES_PERFIL'] = NOMES_PERFIL


def exige(permissao):
    """Bloqueia a tela para quem não tem a permissão, explicando o motivo."""
    def wrapper(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not pode(permissao):
                return render_template(
                    'erro.html', codigo=403,
                    mensagem='Seu perfil não tem acesso a esta tela.'), 403
            return f(*args, **kwargs)
        return decorated
    return wrapper


def apenas_superadmin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('usuario_perfil') != 'superadmin':
            flash('Acesso restrito.', 'erro')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated


def casa_id_atual():
    """Casa (instituição) do usuário logado. None para superadmin."""
    return session.get('casa_id')


def buscar_paciente_da_casa(conn, paciente_id):
    """Busca um paciente garantindo que ele pertence à casa do usuário logado."""
    return conn.execute(
        'SELECT * FROM pacientes WHERE id = ? AND casa_id = ?',
        (paciente_id, casa_id_atual())
    ).fetchone()


def registrar_historico(conn, acao, entidade, entidade_id=None, paciente_id=None,
                        antes=None, detalhe=None):
    """Grava no histórico quem fez o quê. 'antes' é a linha como estava (cópia
    em JSON), para que nada saia do sistema sem deixar rastro."""
    conn.execute(
        'INSERT INTO historico_alteracoes (casa_id, usuario_id, usuario_nome, acao, entidade, '
        'entidade_id, paciente_id, dados_antes, detalhe) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (casa_id_atual(), session.get('usuario_id'), session.get('usuario_nome'), acao, entidade,
         entidade_id, paciente_id,
         json.dumps(dict(antes), ensure_ascii=False, default=str) if antes is not None else None,
         (detalhe or None) and str(detalhe)[:500]))


def _apagar_com_historico(conn, tabela, entidade, registro_id):
    """Apaga uma linha clínica de um paciente da casa, guardando a cópia no
    histórico. Devolve a linha apagada (ou None se não for desta casa)."""
    linha = conn.execute(
        f'SELECT t.* FROM {tabela} t JOIN pacientes p ON p.id = t.paciente_id '
        'WHERE t.id = ? AND p.casa_id = ?', (registro_id, casa_id_atual())).fetchone()
    if not linha:
        return None
    registrar_historico(conn, 'excluir', entidade, registro_id, linha['paciente_id'], linha)
    conn.execute(f'DELETE FROM {tabela} WHERE id = ?', (registro_id,))
    return linha


_SO_HORA = re.compile(r'^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$')


def normalizar_horario_previsto(valor, agora=None):
    """A Agenda manda só a hora ('08:00'). Sem a data, o painel Hoje e o portal
    não reconhecem a dose como dada hoje. Hora sozinha vira 'AAAA-MM-DDTHH:MM'."""
    agora = agora or datetime.now()
    valor = (valor or '').strip()
    if not valor:
        return agora.isoformat()
    if _SO_HORA.match(valor):
        return f"{agora.strftime('%Y-%m-%d')}T{valor[:5]}"
    return valor


def indices_do_form(dados, prefixo):
    """Índices numéricos dos blocos repetidos do formulário (ex.: med_nome_0,
    med_nome_3). Remover um bloco no navegador deixa um buraco na numeração; antes
    o servidor parava no primeiro buraco e descartava o resto em silêncio."""
    padrao = re.compile(re.escape(prefixo) + r'(\d+)$')
    return sorted({int(m.group(1)) for k in dados.keys() if (m := padrao.match(k))})


# ---------------------------------------------------------------------------
# LGPD: termo de uso e consentimento (Lei 13.709/2018)
# O texto fica em templates/termos/_texto_<tipo>.html. Ao mudar o texto, suba a
# versão abaixo: todos os responsáveis/administradores aceitam de novo na entrada.
# ---------------------------------------------------------------------------
TERMOS = {
    'responsavel': {'versao': '1.0', 'vigencia': '19/11/2026',
                    'titulo': 'Termo de Uso e Consentimento — Responsável ou familiar'},
    'instituicao': {'versao': '1.0', 'vigencia': '19/11/2026',
                    'titulo': 'Termo de Uso e Tratamento de Dados — Instituição'},
}
# Perfil que precisa ter aceito cada termo para usar o sistema.
TERMO_POR_PERFIL = {'responsavel': 'responsavel', 'admin': 'instituicao'}
app.config.setdefault('TERMO_OBRIGATORIO', True)
_PREFIXOS_SEM_TERMO = ('/static/', '/termo', '/logout', '/login', '/entrar/',
                       '/favicon.ico', '/push/')


def hash_termo(tipo):
    """SHA-256 do arquivo do texto: prova de qual redação exata foi aceita."""
    caminho = os.path.join(app.root_path, 'templates', 'termos', f'_texto_{tipo}.html')
    with open(caminho, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


def registrar_aceite(conn, usuario_id, casa_id, tipo, origem):
    termo = TERMOS[tipo]
    conn.execute(
        'INSERT INTO aceites_termo (usuario_id, casa_id, tipo_termo, versao_termo, hash_texto, '
        'origem, ip, navegador) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (usuario_id, casa_id, tipo, termo['versao'], hash_termo(tipo), origem,
         request.remote_addr, (request.user_agent.string or '')[:300])
    )
    session['termo_aceito'] = f"{usuario_id}:{tipo}:{termo['versao']}"
    log.info('termo_aceito', extra={'gc_action': 'termo_aceito', 'gc_user_id': usuario_id,
             'gc_casa_id': casa_id})


def ultimo_aceite(conn, usuario_id, tipo):
    return conn.execute(
        'SELECT * FROM aceites_termo WHERE usuario_id = ? AND tipo_termo = ? '
        'ORDER BY id DESC LIMIT 1', (usuario_id, tipo)
    ).fetchone()


def _dados_termo(conn, tipo, casa_id=None):
    casa = None
    if casa_id:
        casa = conn.execute('SELECT nome, contato_privacidade FROM casas WHERE id = ?',
                            (casa_id,)).fetchone()
    return dict(tipo=tipo, termo=TERMOS[tipo],
                casa_nome=casa['nome'] if casa else None,
                contato_privacidade=(casa['contato_privacidade'] if casa else None) or None)


@app.before_request
def exigir_aceite_termo():
    """Responsável e administrador da casa só usam o sistema depois de aceitar a
    versão atual do termo. Vale para contas antigas (criadas antes do termo) e
    sempre que a versão do texto subir."""
    perfil = session.get('usuario_perfil')
    tipo = TERMO_POR_PERFIL.get(perfil)
    if (not tipo or not session.get('usuario_id') or not app.config.get('TERMO_OBRIGATORIO')
            or request.path.startswith(_PREFIXOS_SEM_TERMO)):
        return None
    esperado = f"{session['usuario_id']}:{tipo}:{TERMOS[tipo]['versao']}"
    if session.get('termo_aceito') == esperado:
        return None
    with get_db() as conn:
        aceite = conn.execute(
            'SELECT 1 FROM aceites_termo WHERE usuario_id = ? AND tipo_termo = ? AND versao_termo = ?',
            (session['usuario_id'], tipo, TERMOS[tipo]['versao'])
        ).fetchone()
    if aceite:
        session['termo_aceito'] = esperado
        return None
    return redirect(url_for('aceitar_termo', proximo=request.full_path if request.method == 'GET' else None))


@app.route('/termo/<tipo>')
def ver_termo(tipo):
    """Texto completo do termo, aberto a qualquer pessoa (inclusive antes do cadastro)."""
    if tipo not in TERMOS:
        return render_template('erro.html', codigo=404, mensagem='Página não encontrada.'), 404
    casa_id = request.args.get('casa', type=int) or session.get('casa_id')
    with get_db() as conn:
        dados = _dados_termo(conn, tipo, casa_id)
    return render_template('termos/termo.html', modo='leitura', **dados)


@app.route('/termo/aceitar', methods=['GET', 'POST'])
@login_obrigatorio
def aceitar_termo():
    tipo = TERMO_POR_PERFIL.get(session.get('usuario_perfil'))
    if not tipo:
        return redirect(url_for('index'))
    proximo = request.values.get('proximo') or ''
    # Só volta para caminhos internos (evita redirecionar para outro site).
    if not proximo.startswith('/') or proximo.startswith('//') or proximo.startswith('/termo'):
        proximo = ''
    with get_db() as conn:
        anterior = ultimo_aceite(conn, session['usuario_id'], tipo)
        if request.method == 'POST':
            if request.form.get('aceite_termo') != 'sim':
                flash('Para continuar, marque que leu e aceita o termo.', 'erro')
            else:
                origem = 'nova_versao' if anterior else 'primeiro_acesso'
                registrar_aceite(conn, session['usuario_id'], session.get('casa_id'), tipo, origem)
                flash('Termo aceito. Obrigado!', 'sucesso')
                return redirect(proximo or url_for('index'))
        dados = _dados_termo(conn, tipo, session.get('casa_id'))
    return render_template('termos/termo.html', modo='aceite', proximo=proximo,
                           versao_anterior=anterior['versao_termo'] if anterior else None, **dados)


@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.static_folder, 'icons'), 'favicon.ico',
                               mimetype='image/vnd.microsoft.icon', max_age=86400)


def gerar_slug(nome):
    """Gera slug URL-seguro a partir do nome da casa."""
    nome_norm = unicodedata.normalize('NFD', nome)
    nome_ascii = nome_norm.encode('ascii', 'ignore').decode('ascii')
    slug = nome_ascii.lower()
    slug = re.sub(r'[^a-z0-9]+', '-', slug)
    slug = slug.strip('-')
    return slug or 'casa'


def slug_unico(conn, base_slug, excluir_id=None):
    """Garante unicidade do slug adicionando sufixo numérico se necessário."""
    slug = base_slug
    contador = 1
    while True:
        query = 'SELECT id FROM casas WHERE slug = ?'
        params = [slug]
        if excluir_id:
            query += ' AND id != ?'
            params.append(excluir_id)
        if not conn.execute(query, params).fetchone():
            return slug
        slug = f'{base_slug}-{contador}'
        contador += 1


# ============================================================================
# GESTÃO DE CASAS (multi-instituição — restrito ao superadmin)
# ============================================================================

@app.route('/admin/casas')
@login_obrigatorio
@apenas_superadmin
def listar_casas():
    ver_excluidas = request.args.get('ver') == 'excluidas'
    filtro = 'c.excluida_em IS NOT NULL' if ver_excluidas else 'c.excluida_em IS NULL'
    with get_db() as conn:
        casas = conn.execute(f'''
            SELECT c.*,
                   (SELECT COUNT(*) FROM pacientes WHERE casa_id = c.id AND ativo = 1) as total_pacientes,
                   (SELECT COUNT(*) FROM usuarios WHERE casa_id = c.id AND ativo = 1) as total_usuarios
            FROM casas c WHERE {filtro} ORDER BY c.nome
        ''').fetchall()
        total_excluidas = conn.execute(
            'SELECT COUNT(*) FROM casas WHERE excluida_em IS NOT NULL').fetchone()[0]
    return render_template('casas.html', casas=casas, ver_excluidas=ver_excluidas,
                           total_excluidas=total_excluidas)


@app.route('/admin/casas/nova', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_superadmin
def nova_casa():
    if request.method == 'POST':
        dados = request.form
        nome_casa     = dados.get('nome_casa', '').strip()
        admin_nome    = dados.get('admin_nome', '').strip()
        admin_email   = dados.get('admin_email', '').strip().lower()
        admin_senha   = dados.get('admin_senha', '')

        if not nome_casa or not admin_nome or not admin_email or not admin_senha:
            flash('Preencha todos os campos obrigatórios.', 'erro')
            return render_template('casa_form.html')
        if len(admin_senha) < 6:
            flash('A senha do administrador deve ter pelo menos 6 caracteres.', 'erro')
            return render_template('casa_form.html')

        try:
            with get_db() as conn:
                base = gerar_slug(nome_casa)
                slug = slug_unico(conn, base)
                casa_id = conn.execute(
                    'INSERT INTO casas (nome, slug) VALUES (?, ?)', (nome_casa, slug)
                ).lastrowid
                conn.execute('''
                    INSERT INTO usuarios (nome, email, senha, perfil, casa_id)
                    VALUES (?, ?, ?, 'admin', ?)
                ''', (admin_nome, admin_email, hash_senha(admin_senha), casa_id))
        except sqlite3.IntegrityError:
            flash('Este e-mail já está cadastrado para outro usuário.', 'erro')
            return render_template('casa_form.html')

        flash(f'Casa "{nome_casa}" criada! Administrador {admin_nome} pode logar com {admin_email}.', 'sucesso')
        return redirect(url_for('listar_casas'))

    return render_template('casa_form.html')


@app.route('/admin/casas/<int:casa_id>/editar', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_superadmin
def editar_casa(casa_id):
    with get_db() as conn:
        casa = conn.execute('SELECT * FROM casas WHERE id = ?', (casa_id,)).fetchone()
        if not casa:
            flash('Casa não encontrada.', 'erro')
            return redirect(url_for('listar_casas'))

        if request.method == 'POST':
            nome = request.form.get('nome', '').strip()
            if not nome:
                flash('Informe o nome da casa.', 'erro')
                return render_template('casa_editar.html', casa=casa)
            base = gerar_slug(nome)
            slug = slug_unico(conn, base, excluir_id=casa_id)
            conn.execute('UPDATE casas SET nome = ?, slug = ? WHERE id = ?', (nome, slug, casa_id))
            flash('Nome da casa atualizado!', 'sucesso')
            return redirect(url_for('listar_casas'))

    return render_template('casa_editar.html', casa=casa)


@app.route('/admin/casas/<int:casa_id>/toggle', methods=['POST'])
@login_obrigatorio
@apenas_superadmin
def toggle_casa(casa_id):
    with get_db() as conn:
        casa = conn.execute('SELECT ativo, nome FROM casas WHERE id = ?', (casa_id,)).fetchone()
        if casa:
            novo_status = 0 if casa['ativo'] else 1
            conn.execute('UPDATE casas SET ativo = ? WHERE id = ?', (novo_status, casa_id))
            acao = 'ativada' if novo_status else 'desativada'
            flash(f'Casa "{casa["nome"]}" {acao}.', 'sucesso')
    return redirect(url_for('listar_casas'))


@app.route('/admin/casas/<int:casa_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_superadmin
def excluir_casa(casa_id):
    """Tira a casa da lista e corta o acesso de todo mundo dela. Nada é apagado:
    dá para restaurar depois, com os mesmos dados."""
    with get_db() as conn:
        casa = conn.execute('SELECT * FROM casas WHERE id = ? AND excluida_em IS NULL',
                            (casa_id,)).fetchone()
        if not casa:
            flash('Casa não encontrada.', 'erro')
            return redirect(url_for('listar_casas'))
        conn.execute("UPDATE casas SET ativo = 0, excluida_em = datetime('now', 'localtime'), "
                     "excluida_por = ? WHERE id = ?", (session.get('usuario_id'), casa_id))
    log.warning('casa_excluida', extra={'gc_action': 'excluir_casa',
                'gc_user_id': session.get('usuario_id'), 'gc_casa_id': casa_id})
    flash(f'Casa "{casa["nome"]}" excluída. Ela fica em "Excluídas" e pode ser restaurada.',
          'sucesso')
    return redirect(url_for('listar_casas'))


@app.route('/admin/casas/<int:casa_id>/restaurar', methods=['POST'])
@login_obrigatorio
@apenas_superadmin
def restaurar_casa(casa_id):
    with get_db() as conn:
        casa = conn.execute('SELECT * FROM casas WHERE id = ? AND excluida_em IS NOT NULL',
                            (casa_id,)).fetchone()
        if not casa:
            flash('Só dá para restaurar uma casa que está em "Excluídas".', 'erro')
            return redirect(url_for('listar_casas', ver='excluidas'))
        conn.execute('UPDATE casas SET ativo = 1, excluida_em = NULL, excluida_por = NULL '
                     'WHERE id = ?', (casa_id,))
    flash(f'Casa "{casa["nome"]}" restaurada. O acesso voltou como era antes.', 'sucesso')
    return redirect(url_for('listar_casas'))


# Tabelas ligadas ao paciente: somem junto quando a casa é apagada de vez.
_TABELAS_DO_PACIENTE = ('condicoes', 'ficha_psicologica', 'profissionais_consultados',
                        'comorbidades_dieta', 'visitas', 'evolucoes_medicas', 'exames')
# Estas penduram no remédio, não no paciente.
_TABELAS_DO_MEDICAMENTO = ('horarios_medicamento', 'doses_administradas')


@app.route('/admin/casas/<int:casa_id>/apagar', methods=['POST'])
@login_obrigatorio
@apenas_superadmin
def apagar_casa_definitivo(casa_id):
    """Apaga de vez uma casa que já está em "Excluídas", com tudo o que é dela:
    moradores, fichas, registros, contas e fotos de identidade. Não tem volta.
    Para confirmar, o nome da casa precisa ser digitado igual."""
    with get_db() as conn:
        casa = conn.execute('SELECT * FROM casas WHERE id = ? AND excluida_em IS NOT NULL',
                            (casa_id,)).fetchone()
        if not casa:
            flash('Só dá para apagar de vez uma casa que já está em "Excluídas".', 'erro')
            return redirect(url_for('listar_casas', ver='excluidas'))
        if request.form.get('confirmacao', '').strip() != casa['nome']:
            flash('O nome digitado não confere. A casa não foi apagada.', 'erro')
            return redirect(url_for('listar_casas', ver='excluidas'))

        # Fotos de documento e de rosto saem do disco antes das linhas do banco.
        for v in conn.execute('SELECT * FROM verificacoes_identidade WHERE casa_id = ?',
                              (casa_id,)).fetchall():
            _apagar_arquivos_identidade(v['foto_documento'], v['foto_rosto'])

        pacientes = [p['id'] for p in conn.execute(
            'SELECT id FROM pacientes WHERE casa_id = ?', (casa_id,)).fetchall()]
        if pacientes:
            marcas = ','.join('?' * len(pacientes))
            for tabela in _TABELAS_DO_MEDICAMENTO:
                conn.execute(f'DELETE FROM {tabela} WHERE medicamento_id IN '
                             f'(SELECT id FROM medicamentos WHERE paciente_id IN ({marcas}))',
                             pacientes)
            for tabela in _TABELAS_DO_PACIENTE + ('medicamentos',):
                conn.execute(f'DELETE FROM {tabela} WHERE paciente_id IN ({marcas})', pacientes)
        for tabela in ('acessos_identidade', 'verificacoes_identidade', 'consentimentos_biometria',
                       'aceites_termo', 'historico_alteracoes', 'acessos_admin_casa',
                       'pacientes', 'usuarios'):
            try:
                conn.execute(f'DELETE FROM {tabela} WHERE casa_id = ?', (casa_id,))
            except sqlite3.OperationalError:
                pass
        conn.execute('DELETE FROM casas WHERE id = ?', (casa_id,))
    log.warning('casa_apagada_definitivo', extra={'gc_action': 'apagar_casa',
                'gc_user_id': session.get('usuario_id'), 'gc_casa_id': casa_id})
    flash(f'Casa "{casa["nome"]}" apagada definitivamente, com todos os dados dela.', 'sucesso')
    return redirect(url_for('listar_casas', ver='excluidas'))


# --- Login do administrador da casa (para o suporte reenviar) ----------------
# O login é o e-mail de acesso: pode ser mostrado e copiado. A senha é guardada
# cifrada (bcrypt) e não existe em lugar nenhum em texto, nem para o suporte;
# por isso o caminho de recuperação é definir uma senha provisória, que aparece
# uma única vez na tela e deve ser trocada pelo administrador em "Meu perfil".

_ALFABETO_SENHA = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789'


def gerar_senha_provisoria():
    """Senha fácil de ditar: duas partes de 4 caracteres, sem letras ambíguas."""
    sorteio = ''.join(secrets.choice(_ALFABETO_SENHA) for _ in range(8))
    return f'{sorteio[:4]}-{sorteio[4:]}'


def registrar_acesso_admin_casa(conn, casa, acao, alvo=None):
    conn.execute(
        'INSERT INTO acessos_admin_casa (casa_id, casa_nome, suporte_id, suporte_nome, '
        'acao, alvo_id, alvo_email) VALUES (?, ?, ?, ?, ?, ?, ?)',
        (casa['id'], casa['nome'], session.get('usuario_id'), session.get('usuario_nome'),
         acao, (alvo['id'] if alvo else None), (alvo['email'] if alvo else None)))


def _admins_da_casa(conn, casa_id):
    return conn.execute(
        "SELECT id, nome, email, ativo, criado_em FROM usuarios "
        "WHERE casa_id = ? AND perfil = 'admin' AND excluido_em IS NULL "
        "ORDER BY ativo DESC, id", (casa_id,)).fetchall()


@app.route('/admin/casas/<int:casa_id>/acessos')
@login_obrigatorio
@apenas_superadmin
def acessos_casa(casa_id):
    with get_db() as conn:
        casa = conn.execute('SELECT * FROM casas WHERE id = ?', (casa_id,)).fetchone()
        if not casa:
            flash('Casa não encontrada.', 'erro')
            return redirect(url_for('listar_casas'))
        admins = _admins_da_casa(conn, casa_id)
        registrar_acesso_admin_casa(conn, casa, 'ver_login')
        auditoria = conn.execute(
            'SELECT * FROM acessos_admin_casa WHERE casa_id = ? ORDER BY id DESC LIMIT 10',
            (casa_id,)).fetchall()
    provisoria = session.pop('senha_provisoria', None)
    return render_template('casa_acessos.html', casa=casa, admins=admins,
                           auditoria=auditoria, provisoria=provisoria)


@app.route('/admin/casas/<int:casa_id>/acessos/<int:usuario_id>/senha-provisoria', methods=['POST'])
@login_obrigatorio
@apenas_superadmin
def senha_provisoria_admin_casa(casa_id, usuario_id):
    with get_db() as conn:
        casa = conn.execute('SELECT * FROM casas WHERE id = ?', (casa_id,)).fetchone()
        alvo = conn.execute(
            "SELECT id, nome, email FROM usuarios WHERE id = ? AND casa_id = ? "
            "AND perfil = 'admin' AND excluido_em IS NULL", (usuario_id, casa_id)).fetchone()
        if not casa or not alvo:
            flash('Conta de administrador não encontrada nesta casa.', 'erro')
            return redirect(url_for('listar_casas'))
        senha = gerar_senha_provisoria()
        conn.execute('UPDATE usuarios SET senha = ?, senha_provisoria_em = datetime("now", "localtime"), '
                     'atualizado_em = datetime("now", "localtime") WHERE id = ?',
                     (hash_senha(senha), alvo['id']))
        registrar_acesso_admin_casa(conn, casa, 'senha_provisoria', alvo)
    session['senha_provisoria'] = {'nome': alvo['nome'], 'email': alvo['email'], 'senha': senha}
    flash('Senha provisória criada. Ela aparece uma única vez nesta tela.', 'sucesso')
    return redirect(url_for('acessos_casa', casa_id=casa_id))


# ============================================================================
# AUTENTICAÇÃO
# ============================================================================

@app.route('/entrar/<slug>', methods=['GET', 'POST'])
def login_casa(slug):
    if 'usuario_id' in session:
        if session.get('usuario_perfil') == 'responsavel':
            return redirect(url_for('painel_responsavel'))
        if session.get('usuario_perfil') == 'superadmin':
            return redirect(url_for('listar_casas'))
        return redirect(url_for('index'))

    with get_db() as conn:
        casa_pre = conn.execute('SELECT * FROM casas WHERE slug = ? AND ativo = 1', (slug,)).fetchone()
    if not casa_pre:
        flash('Link inválido ou instituição desativada.', 'erro')
        return redirect(url_for('login'))

    if request.method == 'POST':
        ip = request.remote_addr
        if not _checar_rate_limit(ip):
            log.warning('rate_limit_login', extra={'gc_action': 'login_bloqueado', 'gc_ip': ip})
            flash('Muitas tentativas. Aguarde 1 minuto antes de tentar novamente.', 'erro')
            return render_template('login.html', casa_preselecionar=casa_pre)

        email = request.form.get('email', '').strip()
        senha = request.form.get('senha', '')
        casa_id_escolhida = str(casa_pre['id'])

        with get_db() as conn:
            usuario = conn.execute(
                'SELECT * FROM usuarios WHERE LOWER(email) = LOWER(?) AND ativo = 1 AND excluido_em IS NULL',
                (email,)
            ).fetchone()
            casa = None
            if usuario and usuario['casa_id']:
                casa = conn.execute('SELECT * FROM casas WHERE id = ?', (usuario['casa_id'],)).fetchone()

        if (usuario and usuario['casa_id']
                and str(usuario['casa_id']) != casa_id_escolhida):
            flash('Este e-mail não pertence a esta instituição.', 'erro')
            return render_template('login.html', casa_preselecionar=casa_pre)

        if usuario and usuario['casa_id'] and (not casa or not casa['ativo']):
            flash('O acesso da sua instituição está temporariamente desativado. Contate o suporte.', 'erro')
            return render_template('login.html', casa_preselecionar=casa_pre)

        if usuario and verificar_senha(senha, usuario['senha']) and senha_provisoria_vencida(usuario):
            flash('A senha provisória venceu. Peça uma nova ao suporte.', 'erro')
            return render_template('login.html', casa_preselecionar=casa_pre)

        if usuario and verificar_senha(senha, usuario['senha']) and senha_provisoria_vencida(usuario):
            flash('A senha provisória venceu. Peça uma nova ao suporte.', 'erro')
            return render_template('login.html')

        if usuario and verificar_senha(senha, usuario['senha']):
            session.permanent = False
            session['usuario_id']     = usuario['id']
            session['usuario_nome']   = usuario['nome']
            session['usuario_perfil'] = usuario['perfil']
            session['paciente_id']    = usuario['paciente_id']
            session['casa_id']        = usuario['casa_id']
            session['casa_nome']      = casa['nome'] if casa else None
            session['casa_slug']      = casa_pre['slug']
            log.info('login_sucesso', extra={'gc_action': 'login', 'gc_user_id': usuario['id'],
                     'gc_perfil': usuario['perfil'], 'gc_casa_id': usuario['casa_id']})
            flash(f'Bem-vindo(a), {usuario["nome"]}!', 'sucesso')
            if usuario['perfil'] == 'superadmin':
                return redirect(url_for('listar_casas'))
            if usuario['perfil'] == 'responsavel':
                if not usuario['paciente_id']:
                    return redirect(url_for('vincular_idoso'))
                return redirect(url_for('painel_responsavel'))
            return redirect(url_for('hoje'))
        else:
            log.warning('login_falhou', extra={'gc_action': 'login', 'gc_email_hash': hash(email),
                        'gc_casa_slug': casa_pre['slug']})
            flash('E-mail ou senha incorretos.', 'erro')
            return render_template('login.html', casa_preselecionar=casa_pre)

    return render_template('login.html', casa_preselecionar=casa_pre)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'usuario_id' in session:
        if session.get('usuario_perfil') == 'responsavel':
            return redirect(url_for('painel_responsavel'))
        if session.get('usuario_perfil') == 'superadmin':
            return redirect(url_for('listar_casas'))
        return redirect(url_for('index'))

    if request.method == 'POST':
        ip = request.remote_addr
        if not _checar_rate_limit(ip):
            log.warning('rate_limit_login', extra={'gc_action': 'login_bloqueado', 'gc_ip': ip})
            flash('Muitas tentativas. Aguarde 1 minuto antes de tentar novamente.', 'erro')
            return render_template('login.html')

        email = request.form.get('email', '').strip()
        senha = request.form.get('senha', '')

        with get_db() as conn:
            usuario = conn.execute(
                'SELECT * FROM usuarios WHERE LOWER(email) = LOWER(?) AND ativo = 1 AND excluido_em IS NULL',
                (email,)
            ).fetchone()
            casa = None
            if usuario and usuario['casa_id']:
                casa = conn.execute(
                    'SELECT * FROM casas WHERE id = ?', (usuario['casa_id'],)
                ).fetchone()

        if usuario and usuario['casa_id'] and (not casa or not casa['ativo']):
            flash('O acesso da sua instituição está temporariamente desativado. Contate o suporte.', 'erro')
            return render_template('login.html')

        if usuario and verificar_senha(senha, usuario['senha']):
            session.permanent = False
            session['usuario_id']     = usuario['id']
            session['usuario_nome']   = usuario['nome']
            session['usuario_perfil'] = usuario['perfil']
            session['paciente_id']    = usuario['paciente_id']
            session['casa_id']        = usuario['casa_id']
            session['casa_nome']      = casa['nome'] if casa else None
            session['casa_slug']      = casa['slug'] if casa else None
            log.info('login_sucesso', extra={'gc_action': 'login', 'gc_user_id': usuario['id'],
                     'gc_perfil': usuario['perfil'], 'gc_casa_id': usuario['casa_id']})
            flash(f'Bem-vindo(a), {usuario["nome"]}!', 'sucesso')
            if usuario['perfil'] == 'superadmin':
                return redirect(url_for('listar_casas'))
            if usuario['perfil'] == 'responsavel':
                if not usuario['paciente_id']:
                    return redirect(url_for('vincular_idoso'))
                return redirect(url_for('painel_responsavel'))
            return redirect(url_for('hoje'))
        else:
            log.warning('login_falhou', extra={'gc_action': 'login', 'gc_email_hash': hash(email)})
            flash('E-mail ou senha incorretos.', 'erro')
            return render_template('login.html')
    return render_template('login.html')


@app.route('/entrar/<slug>/cadastro', methods=['GET', 'POST'])
def cadastro_responsavel_casa(slug):
    if 'usuario_id' in session:
        return redirect(url_for('index'))
    with get_db() as conn:
        casa_pre = conn.execute('SELECT * FROM casas WHERE slug = ? AND ativo = 1', (slug,)).fetchone()
    if not casa_pre:
        flash('Link inválido ou instituição desativada.', 'erro')
        return redirect(url_for('login'))
    return _processar_cadastro_responsavel(casa_preselecionar=casa_pre)


@app.route('/responsavel/cadastro', methods=['GET', 'POST'])
def cadastro_responsavel():
    if 'usuario_id' in session:
        return redirect(url_for('index'))
    with get_db() as conn:
        casas = conn.execute('SELECT id, nome FROM casas WHERE ativo = 1 ORDER BY nome').fetchall()
    return _processar_cadastro_responsavel(casas=casas)


def _processar_cadastro_responsavel(casas=None, casa_preselecionar=None):
    if request.method == 'POST':
        dados = request.form
        nome    = dados.get('nome', '').strip()
        email   = dados.get('email', '').strip().lower()
        cpf     = dados.get('cpf', '').strip()
        senha   = dados.get('senha', '')
        senha2  = dados.get('confirmar_senha', '')
        casa_id = str(casa_preselecionar['id']) if casa_preselecionar else (dados.get('casa_id') or None)

        if not nome or not email or not cpf or not senha or not casa_id:
            flash('Preencha todos os campos obrigatórios.', 'erro')
            return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])
        if not cpf_valido(cpf):
            flash('CPF inválido. Confira os números digitados.', 'erro')
            return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])
        cpf = formatar_cpf(cpf)
        if len(senha) < 6:
            flash('A senha deve ter pelo menos 6 caracteres.', 'erro')
            return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])
        if senha != senha2:
            flash('As senhas não coincidem.', 'erro')
            return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])
        if dados.get('aceite_termo') != 'sim':
            flash('Para criar a conta, leia e aceite o termo de uso e consentimento (LGPD).', 'erro')
            return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])

        with get_db() as conn:
            casa = conn.execute(
                'SELECT * FROM casas WHERE id = ? AND ativo = 1', (casa_id,)
            ).fetchone()
        if not casa:
            flash('Instituição inválida. Selecione novamente.', 'erro')
            return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])

        try:
            with get_db() as conn:
                cursor = conn.execute('''
                    INSERT INTO usuarios (nome, email, senha, perfil, cpf, casa_id)
                    VALUES (?, ?, ?, 'responsavel', ?, ?)
                ''', (nome, email, hash_senha(senha), cifrar_sensivel(cpf), casa_id))
                usuario_id = cursor.lastrowid
                # Mesma transação: não existe conta de responsável sem o aceite registrado.
                registrar_aceite(conn, usuario_id, casa['id'], 'responsavel', 'cadastro')
        except sqlite3.IntegrityError:
            log.warning('cadastro_email_duplicado', extra={'gc_action': 'cadastro_responsavel',
                        'gc_casa_id': casa_id})
            flash('Este e-mail já está cadastrado.', 'erro')
            return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])

        log.info('cadastro_responsavel_ok', extra={'gc_action': 'cadastro_responsavel',
                 'gc_user_id': usuario_id, 'gc_casa_id': casa['id']})
        session.permanent = False
        session['usuario_id']     = usuario_id
        session['usuario_nome']   = nome
        session['usuario_perfil'] = 'responsavel'
        session['paciente_id']    = None
        session['casa_id']        = casa['id']
        session['casa_nome']      = casa['nome']
        session['casa_slug']      = casa['slug']
        flash(f'Conta criada com sucesso, {nome}! Agora informe o CPF/RG do idoso para continuar.', 'sucesso')
        return redirect(url_for('vincular_idoso'))

    return render_template('responsavel_cadastro.html', casas=casas, casa_preselecionar=casa_preselecionar,
                           termo_versao=TERMOS['responsavel']['versao'])


@app.route('/responsavel/vincular-idoso', methods=['GET', 'POST'])
@login_obrigatorio
def vincular_idoso():
    if session.get('usuario_perfil') != 'responsavel':
        flash('Acesso não autorizado.', 'erro')
        return redirect(url_for('index'))

    if request.method == 'POST':
        documento = _normalizar_documento(request.form.get('cpf_rg', ''))
        if not documento:
            flash('Informe o CPF ou RG do idoso.', 'erro')
            return render_template('responsavel_vincular.html')

        with get_db() as conn:
            # O CPF e o RG ficam cifrados no banco, então a comparação não pode
            # ser feita pelo SQL. A casa tem poucas dezenas de residentes: o
            # sistema lê os da casa e compara aqui, com os números já legíveis.
            paciente = None
            for candidato in conn.execute(
                'SELECT * FROM pacientes WHERE ativo = 1 AND casa_id = ?',
                (casa_id_atual(),)
            ).fetchall():
                if documento in (_normalizar_documento(candidato['cpf']),
                                 _normalizar_documento(candidato['rg'])):
                    paciente = candidato
                    break

            if not paciente:
                flash('Nenhum idoso encontrado com este CPF/RG. Confira o documento e tente novamente.', 'erro')
                return render_template('responsavel_vincular.html')

            conn.execute(
                'UPDATE usuarios SET paciente_id = ? WHERE id = ?',
                (paciente['id'], session['usuario_id'])
            )
        session['paciente_id'] = paciente['id']
        flash(f'Vinculado(a) com sucesso a {paciente["nome"]}!', 'sucesso')
        return redirect(url_for('painel_responsavel'))

    return render_template('responsavel_vincular.html')


@app.route('/responsavel/desvincular', methods=['POST'])
@login_obrigatorio
def desvincular_idoso():
    if session.get('usuario_perfil') != 'responsavel':
        flash('Acesso não autorizado.', 'erro')
        return redirect(url_for('index'))
    with get_db() as conn:
        conn.execute(
            'UPDATE usuarios SET paciente_id = NULL WHERE id = ?',
            (session['usuario_id'],)
        )
    session['paciente_id'] = None
    flash('Você pode vincular outro idoso agora.', 'sucesso')
    return redirect(url_for('vincular_idoso'))


@app.route('/meu-perfil', methods=['GET', 'POST'])
@login_obrigatorio
def meu_perfil():
    usuario_id = session['usuario_id']
    eh_admin = session.get('usuario_perfil') == 'admin'
    with get_db() as conn:
        usuario = conn.execute('SELECT * FROM usuarios WHERE id = ?', (usuario_id,)).fetchone()
        casa = None
        if eh_admin:
            casa = conn.execute('SELECT * FROM casas WHERE id = ?', (casa_id_atual(),)).fetchone()
        tipo_termo = TERMO_POR_PERFIL.get(session.get('usuario_perfil'))
        aceite = ultimo_aceite(conn, usuario_id, tipo_termo) if tipo_termo else None
        impedimento_exclusao = _motivo_nao_pode_excluir_conta(conn, usuario)

        if request.method == 'POST':
            dados = request.form
            nome        = dados.get('nome', '').strip()
            email       = dados.get('email', '').strip().lower()
            senha_atual = dados.get('senha_atual', '')
            senha_nova  = dados.get('senha_nova', '')
            senha_nova2 = dados.get('confirmar_senha_nova', '')
            nome_casa   = dados.get('nome_casa', '').strip()
            contato_priv = dados.get('contato_privacidade', '').strip()[:200]

            if not nome or not email:
                flash('Nome e e-mail são obrigatórios.', 'erro')
                return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)
            if eh_admin and not nome_casa:
                flash('Informe o nome da casa.', 'erro')
                return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)

            quer_trocar_senha = bool(senha_nova or senha_nova2)
            email_mudou = email.lower() != usuario['email'].lower()

            if (quer_trocar_senha or email_mudou) and not senha_atual:
                flash('Informe sua senha atual para confirmar a alteração de e-mail ou senha.', 'erro')
                return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)

            if (quer_trocar_senha or email_mudou) and not verificar_senha(senha_atual, usuario['senha']):
                flash('Senha atual incorreta.', 'erro')
                return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)

            if quer_trocar_senha:
                if len(senha_nova) < 6:
                    flash('A nova senha deve ter pelo menos 6 caracteres.', 'erro')
                    return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)
                if senha_nova != senha_nova2:
                    flash('As senhas novas não coincidem.', 'erro')
                    return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)

            try:
                if quer_trocar_senha:
                    conn.execute(
                        'UPDATE usuarios SET nome = ?, email = ?, senha = ?, '
                        'senha_provisoria_em = NULL WHERE id = ?',
                        (nome, email, hash_senha(senha_nova), usuario_id)
                    )
                else:
                    conn.execute(
                        'UPDATE usuarios SET nome = ?, email = ? WHERE id = ?',
                        (nome, email, usuario_id)
                    )
            except sqlite3.IntegrityError:
                flash('Este e-mail já está em uso por outra conta.', 'erro')
                return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)

            if eh_admin:
                conn.execute('UPDATE casas SET nome = ?, contato_privacidade = ? WHERE id = ?',
                             (nome_casa, contato_priv or None, casa_id_atual()))
                session['casa_nome'] = nome_casa

            session['usuario_nome'] = nome
            flash('Perfil atualizado com sucesso!', 'sucesso')
            return redirect(url_for('meu_perfil'))

    return render_template('meu_perfil.html', usuario=usuario, casa=casa, aceite=aceite, tipo_termo=tipo_termo,
                                   impedimento_exclusao=impedimento_exclusao)


def _eh_unico_admin(conn, usuario_id, casa_id):
    """True se esta conta é o último administrador ativo da casa."""
    return conn.execute(
        "SELECT COUNT(*) FROM usuarios WHERE casa_id = ? AND perfil = 'admin' AND ativo = 1 "
        'AND excluido_em IS NULL AND id != ?', (casa_id, usuario_id)).fetchone()[0] == 0


def _motivo_nao_pode_excluir_conta(conn, usuario):
    """Mensagem explicando por que esta conta não pode ser excluída, ou None."""
    if usuario['perfil'] == 'superadmin':
        return 'A conta de suporte da plataforma não pode ser excluída por aqui.'
    if usuario['perfil'] == 'admin' and _eh_unico_admin(conn, usuario['id'], usuario['casa_id']):
        return ('Você é o único administrador da casa. Promova outra pessoa a administrador '
                'antes de excluir sua conta, para a casa não ficar sem quem administra.')
    return None


@app.route('/meu-perfil/excluir', methods=['POST'])
@login_obrigatorio
def excluir_minha_conta():
    """A própria pessoa encerra sua conta (LGPD, art. 18). A conta sai do ar na
    hora e vai para "Excluídos", de onde o administrador da casa pode restaurar
    se tiver sido engano. Os registros do idoso continuam com a casa: são
    obrigação dela, não dados da conta de quem sai."""
    usuario_id = session['usuario_id']
    with get_db() as conn:
        usuario = conn.execute('SELECT * FROM usuarios WHERE id = ?', (usuario_id,)).fetchone()
        if not usuario:
            session.clear()
            return redirect(url_for('login'))

        impedimento = _motivo_nao_pode_excluir_conta(conn, usuario)
        if impedimento:
            flash(impedimento, 'erro')
            return redirect(url_for('meu_perfil'))
        if request.form.get('confirmar') != 'sim':
            flash('Marque a confirmação para excluir sua conta.', 'erro')
            return redirect(url_for('meu_perfil'))
        if not verificar_senha(request.form.get('senha_atual', ''), usuario['senha']):
            flash('Senha incorreta. Sua conta não foi excluída.', 'erro')
            return redirect(url_for('meu_perfil'))

        apagar_fotos = (usuario['perfil'] == 'responsavel'
                        and request.form.get('apagar_identidade') == 'sim')
        if apagar_fotos:
            # Pedido do próprio dono dos dados biométricos: não tem volta.
            apagar_verificacoes_da_pessoa(conn, 'responsavel', usuario_id)
        registrar_historico(conn, 'excluir', 'conta_propria', usuario_id, None,
                            {'nome': usuario['nome'], 'email': usuario['email'],
                             'perfil': usuario['perfil']},
                            'Fotos de identidade apagadas' if apagar_fotos else None)
        conn.execute(
            "UPDATE usuarios SET ativo = 0, excluido_em = datetime('now'), excluido_por = ? "
            'WHERE id = ?', (usuario_id, usuario_id))
        conn.execute('DELETE FROM push_subscriptions WHERE usuario_id = ?', (usuario_id,))
    log.info('conta_excluida_pelo_proprio', extra={'gc_action': 'excluir_minha_conta',
             'gc_user_id': usuario_id, 'gc_casa_id': usuario['casa_id']})
    casa_slug = session.get('casa_slug')
    session.clear()
    flash('Sua conta foi excluída. Se foi engano, fale com a casa: dá para restaurar.', 'sucesso')
    if casa_slug:
        return redirect(url_for('login_casa', slug=casa_slug))
    return redirect(url_for('login'))


@app.route('/logout')
def logout():
    nome = session.get('usuario_nome', '')
    casa_slug = session.get('casa_slug')
    session.clear()
    flash(f'Até logo, {nome}!', 'sucesso')
    if casa_slug:
        return redirect(url_for('login_casa', slug=casa_slug))
    return redirect(url_for('login'))


# ============================================================================
# PORTAL DO RESPONSÁVEL (somente leitura)
# Início, Saúde, Exames e Visitas. A Conta fica no menu do avatar (meu_perfil).
# ============================================================================

_MESES = ['janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho',
          'agosto', 'setembro', 'outubro', 'novembro', 'dezembro']


def data_br(valor):
    """'2026-11-12' (ou '2026-11-12T08:00') -> '12/11/2026'. Valor vazio ou fora do padrão volta como veio."""
    if not valor:
        return ''
    texto = str(valor)[:10]
    try:
        return datetime.strptime(texto, '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError:
        return str(valor)


def data_curta(valor):
    """'2026-11-12' -> '12/11'."""
    completa = data_br(valor)
    return completa[:5] if len(completa) == 10 else completa


def dinheiro(centavos):
    """150000 -> "1.500,00". O valor é guardado em centavos para não depender
    de arredondamento de número quebrado."""
    if centavos is None:
        return ''
    inteiro, resto = divmod(int(centavos), 100)
    return f'{inteiro:,}'.replace(',', '.') + f',{resto:02d}'


app.jinja_env.filters['dinheiro'] = dinheiro
app.jinja_env.filters['data_br'] = data_br
app.jinja_env.filters['data_curta'] = data_curta


def _identidade_liberada(conn):
    """Libera o portal só para quem a casa aprovou, quando o repositório de identidade existir.
    Enquanto ele não existir neste código, não há aprovação a exigir."""
    verificar = globals().get('responsavel_verificado')
    return True if verificar is None else bool(verificar(conn, session['usuario_id']))


def _abrir_portal(conn):
    """Confere perfil, idoso vinculado e aprovação de identidade.
    Devolve (paciente, None) quando pode seguir, ou (None, resposta) com o redirecionamento."""
    if session.get('usuario_perfil') != 'responsavel':
        flash('Acesso não autorizado.', 'erro')
        return None, redirect(url_for('login'))
    paciente_id = session.get('paciente_id')
    if not paciente_id:
        return None, redirect(url_for('vincular_idoso'))
    if not _identidade_liberada(conn):
        if 'verificacao_responsavel' in app.view_functions:
            flash('Seu acesso à ficha será liberado depois que a casa aprovar sua identidade.', 'erro')
            return None, redirect(url_for('verificacao_responsavel'))
        return None, redirect(url_for('login'))
    paciente = buscar_paciente_da_casa(conn, paciente_id)
    if not paciente:
        flash('Paciente não encontrado.', 'erro')
        return None, redirect(url_for('login'))
    dados = dict(paciente)
    dados['idade'] = calcular_idade(dados['data_nascimento'])
    return dados, None


def _casar_doses(horarios, registros):
    """Devolve, para cada horário previsto, a dose registrada que corresponde a ele.

    Primeiro casa pelo horário que a própria dose traz; o que não casar preenche,
    em ordem, os horários que sobraram (doses registradas pela ficha do paciente
    não apontam para um horário). Lista do mesmo tamanho de horarios, com None
    onde não há registro nenhum."""
    por_horario, sobrando = {}, []
    for r in registros:
        hora = r['hora']
        if hora in horarios and hora not in por_horario:
            por_horario[hora] = r
        else:
            sobrando.append(r)
    saida = []
    for h in horarios:
        registro = por_horario.get(h)
        if registro is None and sobrando:
            registro = sobrando.pop(0)
        saida.append(registro)
    return saida


def _situacao_da_dose(registro):
    """Resultado guardado da dose. Linha antiga, sem resultado, é dose dada."""
    resultado = (registro['resultado'] if 'resultado' in registro.keys() else None) or 'dada'
    return {'dada': 'dado', 'recusada': 'recusada', 'nao_dada': 'nao_dada'}.get(resultado, 'dado')


def _dose_para_familia(dose):
    """O portal da família não diz que o idoso recusou: mostra 'não administrada'.

    Decisão de produto do Arthur em aberto. Para a família passar a ver a recusa,
    basta apagar este tratamento e deixar a situação chegar ao template."""
    if dose.get('situacao') == 'recusada':
        return {**dose, 'situacao': 'nao_dada', 'motivo': ''}
    return dose


def _remedios_do_paciente(conn, paciente_id, agora=None):
    """Remédios ativos com horários, situação das doses de hoje e fim do antibiótico.

    Cada dose registrada hoje é casada com o horário previsto que ela traz. O que não casar
    por horário preenche, em ordem, os horários que sobraram (é o caso das doses registradas
    pela ficha, que não apontam para um horário). Horário que já passou sem nenhum registro
    aparece como 'sem_registro': o sistema não afirma que a dose foi pulada."""
    agora = agora or datetime.now()
    hoje = agora.strftime('%Y-%m-%d')
    hora_agora = agora.strftime('%H:%M')
    remedios = []
    for m in conn.execute(
            'SELECT * FROM medicamentos WHERE paciente_id = ? AND ativo = 1 ORDER BY nome',
            (paciente_id,)).fetchall():
        med = dict(m)
        horarios = [h['horario'][:5] for h in conn.execute(
            'SELECT horario FROM horarios_medicamento WHERE medicamento_id = ? ORDER BY horario',
            (m['id'],)).fetchall()]
        registradas = conn.execute(
            'SELECT administrado_por, resultado, motivo, substr(horario_previsto, 12, 5) AS hora '
            'FROM doses_administradas '
            'WHERE medicamento_id = ? AND substr(horario_previsto, 1, 10) = ? '
            'ORDER BY horario_previsto, id', (m['id'], hoje)).fetchall()
        doses = []
        for h, registro in zip(horarios, _casar_doses(horarios, registradas)):
            if registro is not None:
                doses.append({'horario': h, 'situacao': _situacao_da_dose(registro),
                              'motivo': registro['motivo'] or '',
                              'por': registro['administrado_por'] or ''})
            elif h > hora_agora:
                doses.append({'horario': h, 'situacao': 'mais_tarde', 'motivo': '', 'por': ''})
            else:
                doses.append({'horario': h, 'situacao': 'sem_registro', 'motivo': '', 'por': ''})
        med['horarios'] = horarios
        med['doses_hoje'] = doses
        med['dias_restantes'] = None
        if med.get('eh_antibiotico') and med.get('data_fim_tratamento'):
            try:
                fim = datetime.strptime(str(med['data_fim_tratamento'])[:10], '%Y-%m-%d').date()
                med['dias_restantes'] = (fim - agora.date()).days
            except ValueError:
                pass
        remedios.append(med)
    return remedios


@app.route('/meu-paciente')
@login_obrigatorio
def painel_responsavel():
    """Início: como foi o dia."""
    with get_db() as conn:
        paciente, resposta = _abrir_portal(conn)
        if resposta:
            return resposta
        pid = paciente['id']
        remedios = _remedios_do_paciente(conn, pid)
        doses_hoje = sorted(
            ({'nome': r['nome'], 'dosagem': r['dosagem'], **_dose_para_familia(d)}
             for r in remedios for d in r['doses_hoje']),
            key=lambda d: (d['horario'], d['nome']))
        anotacoes = conn.execute(
            'SELECT * FROM evolucoes_medicas WHERE paciente_id = ? ORDER BY data_evolucao DESC, id DESC LIMIT 2',
            (pid,)).fetchall()
        ultima_visita = conn.execute(
            'SELECT * FROM visitas WHERE paciente_id = ? ORDER BY data_visita DESC, id DESC LIMIT 1',
            (pid,)).fetchone()
        limite = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
        exame_recente = conn.execute(
            'SELECT * FROM exames WHERE paciente_id = ? AND data_exame >= ? '
            'ORDER BY data_exame DESC, id DESC LIMIT 1', (pid, limite)).fetchone()
    return render_template('familia/inicio.html', paciente=paciente, doses_hoje=doses_hoje,
                           anotacoes=anotacoes, ultima_visita=ultima_visita,
                           exame_recente=exame_recente)


@app.route('/meu-paciente/saude')
@login_obrigatorio
def familia_saude():
    """Saúde: remédios, condições, alimentação, acompanhamento e anotações da equipe."""
    with get_db() as conn:
        paciente, resposta = _abrir_portal(conn)
        if resposta:
            return resposta
        pid = paciente['id']
        remedios = _remedios_do_paciente(conn, pid)
        for r in remedios:
            r['doses_hoje'] = [_dose_para_familia(d) for d in r['doses_hoje']]
        condicoes = conn.execute(
            'SELECT * FROM condicoes WHERE paciente_id = ? ORDER BY data_diagnostico DESC', (pid,)).fetchall()
        dieta = conn.execute('SELECT * FROM comorbidades_dieta WHERE paciente_id = ?', (pid,)).fetchone()
        ficha_psico = conn.execute('SELECT * FROM ficha_psicologica WHERE paciente_id = ?', (pid,)).fetchone()
        profissionais = conn.execute(
            'SELECT * FROM profissionais_consultados WHERE paciente_id = ? ORDER BY data_consulta DESC',
            (pid,)).fetchall()
        anotacoes = conn.execute(
            'SELECT * FROM evolucoes_medicas WHERE paciente_id = ? ORDER BY data_evolucao DESC, id DESC',
            (pid,)).fetchall()
    return render_template('familia/saude.html', paciente=paciente, remedios=remedios,
                           condicoes=condicoes, dieta=dieta, ficha_psico=ficha_psico,
                           profissionais=profissionais, anotacoes=anotacoes)


@app.route('/meu-paciente/exames')
@login_obrigatorio
def familia_exames():
    """Exames com PDF e recado da casa, agrupados por mês."""
    with get_db() as conn:
        paciente, resposta = _abrir_portal(conn)
        if resposta:
            return resposta
        linhas = conn.execute(
            'SELECT * FROM exames WHERE paciente_id = ? ORDER BY data_exame DESC, id DESC',
            (paciente['id'],)).fetchall()
    limite = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
    meses, ordem = {}, []
    for linha in linhas:
        exame = dict(linha)
        exame['recente'] = str(exame['data_exame'])[:10] >= limite
        chave = str(exame['data_exame'])[:7]
        if chave not in meses:
            meses[chave] = []
            ordem.append(chave)
        meses[chave].append(exame)

    def titulo_mes(chave):
        try:
            ano, mes = chave.split('-')
            return f'{_MESES[int(mes) - 1].capitalize()} de {ano}'
        except (ValueError, IndexError):
            return chave

    grupos = [(titulo_mes(c), meses[c]) for c in ordem]
    return render_template('familia/exames.html', paciente=paciente, grupos=grupos,
                           total=len(linhas),
                           com_recado=sum(1 for l in linhas if l['observacao_familia']),
                           com_pdf=sum(1 for l in linhas if l['arquivo_nome']))


@app.route('/meu-paciente/visitas')
@login_obrigatorio
def familia_visitas():
    with get_db() as conn:
        paciente, resposta = _abrir_portal(conn)
        if resposta:
            return resposta
        visitas = conn.execute(
            'SELECT * FROM visitas WHERE paciente_id = ? ORDER BY data_visita DESC, id DESC LIMIT 30',
            (paciente['id'],)).fetchall()
    return render_template('familia/visitas.html', paciente=paciente, visitas=visitas)


# ============================================================================
# USUÁRIOS
# ============================================================================

# Perfis que o admin da casa pode atribuir. 'superadmin' nunca entra aqui.
PERFIS_DA_CASA = ('cuidador', 'tecnico', 'enfermeiro', 'admin', 'responsavel')
SENHA_MINIMA = 6


def _pacientes_da_casa(conn):
    return conn.execute(
        'SELECT id, nome, cpf, rg FROM pacientes WHERE ativo = 1 AND casa_id = ? ORDER BY nome',
        (casa_id_atual(),)
    ).fetchall()


def _buscar_usuario_da_casa(conn, usuario_id, excluido=False):
    """Usuário da casa logada. Por padrão só os não excluídos; excluido=True
    busca apenas os que estão na lixeira."""
    filtro = 'excluido_em IS NOT NULL' if excluido else 'excluido_em IS NULL'
    return conn.execute(
        f"SELECT * FROM usuarios WHERE id = ? AND casa_id = ? AND perfil != 'superadmin' AND {filtro}",
        (usuario_id, casa_id_atual())
    ).fetchone()


def _email_de_usuario_excluido(conn, email):
    """True quando o e-mail pertence a um usuário excluído desta casa."""
    return conn.execute(
        'SELECT 1 FROM usuarios WHERE LOWER(email) = LOWER(?) AND casa_id = ? AND excluido_em IS NOT NULL',
        (email, casa_id_atual())
    ).fetchone() is not None


def _ler_form_usuario(conn, exigir_senha):
    """Lê e valida o formulário de usuário (novo ou edição).
    Retorna (dados, erro). A senha só é validada quando informada, ou quando
    exigir_senha=True (cadastro novo)."""
    f = request.form
    dados = {
        'nome':   f.get('nome', '').strip(),
        'email':  f.get('email', '').strip().lower(),
        'perfil': f.get('perfil', 'enfermeiro'),
        'paciente_id': f.get('paciente_id') or None,
        'cpf':    f.get('cpf', '').strip(),
        'senha':  f.get('senha', ''),
        'senha2': f.get('confirmar_senha', ''),
    }
    if not dados['nome'] or not dados['email']:
        return dados, 'Preencha todos os campos obrigatórios.'
    if '@' not in dados['email']:
        return dados, 'Informe um e-mail válido.'
    if dados['perfil'] not in PERFIS_DA_CASA:
        return dados, 'Perfil inválido.'

    if dados['perfil'] == 'responsavel':
        if dados['paciente_id']:
            try:
                dados['paciente_id'] = int(dados['paciente_id'])
            except ValueError:
                return dados, 'Paciente inválido.'
            if not buscar_paciente_da_casa(conn, dados['paciente_id']):
                return dados, 'Paciente inválido.'
        if dados['cpf']:
            if not cpf_valido(dados['cpf']):
                return dados, 'CPF inválido. Confira os números digitados.'
            dados['cpf'] = formatar_cpf(dados['cpf'])
    else:
        # Vínculo com paciente e CPF de responsável só fazem sentido nesse perfil.
        dados['paciente_id'] = None

    if exigir_senha and not dados['senha']:
        return dados, 'Preencha todos os campos obrigatórios.'
    if dados['senha'] or dados['senha2']:
        if len(dados['senha']) < SENHA_MINIMA:
            return dados, f'A senha deve ter pelo menos {SENHA_MINIMA} caracteres.'
        if dados['senha2'] and dados['senha'] != dados['senha2']:
            return dados, 'As senhas não coincidem.'
        if not exigir_senha and dados['senha'] != dados['senha2']:
            return dados, 'As senhas não coincidem.'
    return dados, None


@app.route('/usuarios')
@login_obrigatorio
@apenas_admin
def listar_usuarios():
    ver_excluidos = request.args.get('ver') == 'excluidos'
    with get_db() as conn:
        usuarios = conn.execute(f'''
            SELECT u.id, u.nome, u.email, u.perfil, u.ativo, u.criado_em,
                   u.paciente_id, p.nome as paciente_nome,
                   strftime('%d/%m/%Y às %H:%M', u.excluido_em, 'localtime') as excluido_em_fmt,
                   quem.nome as excluido_por_nome
            FROM usuarios u
            LEFT JOIN pacientes p ON u.paciente_id = p.id
            LEFT JOIN usuarios quem ON quem.id = u.excluido_por
            WHERE u.casa_id = ? AND u.perfil != 'superadmin'
              AND u.excluido_em IS {'NOT NULL' if ver_excluidos else 'NULL'}
            ORDER BY {'u.excluido_em DESC' if ver_excluidos else 'u.nome'}
        ''', (casa_id_atual(),)).fetchall()
        total_excluidos = conn.execute(
            'SELECT COUNT(*) FROM usuarios WHERE casa_id = ? AND excluido_em IS NOT NULL',
            (casa_id_atual(),)
        ).fetchone()[0]
    return render_template('usuarios.html', usuarios=usuarios,
                           ver_excluidos=ver_excluidos, total_excluidos=total_excluidos)


@app.route('/usuarios/novo', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_admin
def novo_usuario():
    with get_db() as conn:
        pacientes = _pacientes_da_casa(conn)
        if request.method == 'POST':
            dados, erro = _ler_form_usuario(conn, exigir_senha=True)
            if erro:
                flash(erro, 'erro')
                return render_template('usuario_form.html', pacientes=pacientes, usuario=None, form=dados)
            try:
                cursor = conn.execute(
                    'INSERT INTO usuarios (nome, email, senha, perfil, paciente_id, cpf, casa_id) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (dados['nome'], dados['email'], hash_senha(dados['senha']), dados['perfil'],
                     dados['paciente_id'],
                     cifrar_sensivel((dados['cpf'] or None) if dados['perfil'] == 'responsavel' else None),
                     casa_id_atual())
                )
            except sqlite3.IntegrityError:
                if _email_de_usuario_excluido(conn, dados['email']):
                    flash('Este e-mail pertence a um usuário excluído. Restaure-o na aba "Excluídos".', 'erro')
                else:
                    flash('Erro: este e-mail já está cadastrado.', 'erro')
                return render_template('usuario_form.html', pacientes=pacientes, usuario=None, form=dados)
            log.info('usuario_criado', extra={'gc_action': 'novo_usuario', 'gc_user_id': session.get('usuario_id'),
                     'gc_alvo_id': cursor.lastrowid, 'gc_perfil': dados['perfil'], 'gc_casa_id': casa_id_atual()})
            flash(f'Usuário {dados["nome"]} criado com sucesso!', 'sucesso')
            return redirect(url_for('listar_usuarios'))
    return render_template('usuario_form.html', pacientes=pacientes, usuario=None, form=None)


@app.route('/usuarios/<int:usuario_id>/editar', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_admin
def editar_usuario(usuario_id):
    # A própria conta é editada em "Meu perfil", que pede a senha atual para
    # trocar e-mail ou senha e não deixa o admin rebaixar o próprio perfil.
    if usuario_id == session.get('usuario_id'):
        return redirect(url_for('meu_perfil'))
    with get_db() as conn:
        usuario = _buscar_usuario_da_casa(conn, usuario_id)
        if not usuario:
            flash('Usuário não encontrado.', 'erro')
            return redirect(url_for('listar_usuarios'))
        pacientes = _pacientes_da_casa(conn)

        if request.method == 'POST':
            dados, erro = _ler_form_usuario(conn, exigir_senha=False)
            if erro:
                flash(erro, 'erro')
                return render_template('usuario_form.html', pacientes=pacientes, usuario=usuario, form=dados)

            cpf = (dados['cpf'] or None) if dados['perfil'] == 'responsavel' else usuario['cpf']
            novos = {'nome': dados['nome'], 'email': dados['email'], 'perfil': dados['perfil'],
                     'paciente_id': dados['paciente_id'], 'cpf': cpf}
            alterados = [campo for campo, valor in novos.items() if usuario[campo] != valor]
            if dados['senha']:
                novos['senha'] = hash_senha(dados['senha'])
                alterados.append('senha')
            if not alterados:
                flash('Nenhuma alteração para salvar.', 'sucesso')
                return redirect(url_for('listar_usuarios'))

            sets = ', '.join(f'{campo} = ?' for campo in novos)
            # A comparação acima usou o CPF legível; o que vai para o banco é cifrado.
            valores = [cifrar_sensivel(v) if campo == 'cpf' else v
                       for campo, v in novos.items()]
            try:
                conn.execute(
                    f"UPDATE usuarios SET {sets}, senha_provisoria_em = NULL, "
                    f"atualizado_em = datetime('now') WHERE id = ? AND casa_id = ?",
                    (*valores, usuario_id, casa_id_atual())
                )
            except sqlite3.IntegrityError:
                flash('Este e-mail já está em uso por outra conta.', 'erro')
                return render_template('usuario_form.html', pacientes=pacientes, usuario=usuario, form=dados)

            # Só os nomes dos campos vão para o log, nunca os valores.
            log.info('usuario_editado', extra={'gc_action': 'editar_usuario', 'gc_user_id': session.get('usuario_id'),
                     'gc_alvo_id': usuario_id, 'gc_campos': ','.join(alterados), 'gc_casa_id': casa_id_atual()})
            msg = f'Usuário {dados["nome"]} atualizado.'
            if 'perfil' in alterados:
                msg += ' A sessão dele foi encerrada e o novo perfil vale no próximo login.'
            flash(msg, 'sucesso')
            return redirect(url_for('listar_usuarios'))

    return render_template('usuario_form.html', pacientes=pacientes, usuario=usuario, form=None)


@app.route('/usuarios/<int:usuario_id>/toggle', methods=['POST'])
@login_obrigatorio
@apenas_admin
def toggle_usuario(usuario_id):
    if usuario_id == session.get('usuario_id'):
        flash('Você não pode desativar sua própria conta.', 'erro')
        return redirect(url_for('listar_usuarios'))
    with get_db() as conn:
        usuario = _buscar_usuario_da_casa(conn, usuario_id)
        if usuario:
            novo_status = 0 if usuario['ativo'] else 1
            conn.execute("UPDATE usuarios SET ativo = ?, atualizado_em = datetime('now') WHERE id = ?",
                         (novo_status, usuario_id))
            acao = 'ativado' if novo_status else 'desativado'
            log.info(f'usuario_{acao}', extra={'gc_action': 'toggle_usuario', 'gc_user_id': session.get('usuario_id'),
                     'gc_alvo_id': usuario_id, 'gc_casa_id': casa_id_atual()})
            flash(f'Usuário {usuario["nome"]} {acao}.', 'sucesso')
        else:
            flash('Usuário não encontrado.', 'erro')
    return redirect(url_for('listar_usuarios'))


@app.route('/usuarios/<int:usuario_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_admin
def excluir_usuario(usuario_id):
    """Exclusão reversível: o usuário perde o acesso na hora (a sessão dele cai
    no próximo clique) e vai para a aba "Excluídos", de onde pode ser restaurado."""
    if usuario_id == session.get('usuario_id'):
        flash('Você não pode excluir sua própria conta.', 'erro')
        return redirect(url_for('listar_usuarios'))
    with get_db() as conn:
        usuario = _buscar_usuario_da_casa(conn, usuario_id)
        if not usuario:
            flash('Usuário não encontrado.', 'erro')
            return redirect(url_for('listar_usuarios'))
        if usuario['perfil'] == 'admin':
            outros_admins = conn.execute(
                'SELECT COUNT(*) as total FROM usuarios WHERE casa_id = ? AND perfil = ? AND ativo = 1 '
                'AND excluido_em IS NULL AND id != ?',
                (casa_id_atual(), 'admin', usuario_id)
            ).fetchone()['total']
            if outros_admins == 0:
                flash('Não é possível excluir o único administrador da casa.', 'erro')
                return redirect(url_for('listar_usuarios'))
        conn.execute(
            "UPDATE usuarios SET ativo = 0, excluido_em = datetime('now'), excluido_por = ? "
            'WHERE id = ? AND casa_id = ?',
            (session.get('usuario_id'), usuario_id, casa_id_atual())
        )
        # Para de mandar notificações para o aparelho de quem foi excluído.
        conn.execute('DELETE FROM push_subscriptions WHERE usuario_id = ?', (usuario_id,))
        log.info('usuario_excluido', extra={'gc_action': 'excluir_usuario', 'gc_user_id': session.get('usuario_id'),
                 'gc_alvo_id': usuario_id, 'gc_casa_id': casa_id_atual()})
        flash(f'Usuário {usuario["nome"]} excluído. Se foi engano, restaure na aba "Excluídos".', 'sucesso')
    return redirect(url_for('listar_usuarios'))


@app.route('/usuarios/<int:usuario_id>/restaurar', methods=['POST'])
@login_obrigatorio
@apenas_admin
def restaurar_usuario(usuario_id):
    """Traz de volta um usuário excluído, com os mesmos dados e senha. Não cria
    sessão para ele: a pessoa precisa entrar de novo com e-mail e senha."""
    with get_db() as conn:
        usuario = _buscar_usuario_da_casa(conn, usuario_id, excluido=True)
        if not usuario:
            flash('Usuário não encontrado na lista de excluídos.', 'erro')
            return redirect(url_for('listar_usuarios', ver='excluidos'))
        conn.execute(
            "UPDATE usuarios SET ativo = 1, excluido_em = NULL, excluido_por = NULL, "
            "atualizado_em = datetime('now') WHERE id = ? AND casa_id = ?",
            (usuario_id, casa_id_atual())
        )
        log.info('usuario_restaurado', extra={'gc_action': 'restaurar_usuario', 'gc_user_id': session.get('usuario_id'),
                 'gc_alvo_id': usuario_id, 'gc_casa_id': casa_id_atual()})
        flash(f'Usuário {usuario["nome"]} restaurado e ativo de novo. Ele entra com o mesmo e-mail e senha.', 'sucesso')
    return redirect(url_for('listar_usuarios'))


@app.route('/usuarios/<int:usuario_id>/apagar', methods=['POST'])
@login_obrigatorio
@apenas_admin
def apagar_usuario_definitivo(usuario_id):
    """Apaga de vez um usuário que já está em "Excluídos" (ex.: pedido de
    eliminação de dados pela LGPD). Não tem volta."""
    with get_db() as conn:
        usuario = _buscar_usuario_da_casa(conn, usuario_id, excluido=True)
        if not usuario:
            flash('Só é possível apagar de vez um usuário que já está em "Excluídos".', 'erro')
            return redirect(url_for('listar_usuarios', ver='excluidos'))
        # Eliminação de dados (LGPD): leva junto as fotos de documento e de rosto.
        if usuario['perfil'] == 'responsavel':
            apagar_verificacoes_da_pessoa(conn, 'responsavel', usuario_id)
        conn.execute('DELETE FROM usuarios WHERE id = ? AND casa_id = ?', (usuario_id, casa_id_atual()))
        log.warning('usuario_apagado_definitivo', extra={'gc_action': 'apagar_usuario',
                    'gc_user_id': session.get('usuario_id'), 'gc_alvo_id': usuario_id,
                    'gc_casa_id': casa_id_atual()})
        flash(f'Usuário {usuario["nome"]} apagado definitivamente.', 'sucesso')
    return redirect(url_for('listar_usuarios', ver='excluidos'))


# ============================================================================
# PACIENTES
# ============================================================================

POR_PAGINA = 25
FAIXAS_IDADE = {'0-69': (0, 69), '70-79': (70, 79), '80-89': (80, 89), '90-200': (90, 200)}


def _norm(valor):
    """Minúsculas e sem acento, para a busca achar 'jose' em 'José'."""
    if valor is None:
        return ''
    txt = unicodedata.normalize('NFD', str(valor).lower())
    return ''.join(c for c in txt if unicodedata.category(c) != 'Mn')


def _padrao_like(texto):
    """Texto digitado vira padrão de busca 'contém', sem deixar % e _ virarem curinga."""
    t = _norm(texto).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return '%' + t + '%'


def _aniversario(ano, hoje):
    try:
        return date(ano, hoje.month, hoje.day)
    except ValueError:  # 29/02 em ano não bissexto
        return date(ano, hoje.month, 28)


def _filtros_pacientes(args):
    """Lê e valida os filtros da lista (GET). Devolve (filtros, SQL, parâmetros)."""
    f = {
        'q': (args.get('q') or '').strip()[:80],
        'quarto': (args.get('quarto') or '').strip()[:40],
        'condicao': (args.get('condicao') or '').strip()[:80],
        'idade': args.get('idade') if args.get('idade') in FAIXAS_IDADE else '',
    }
    where, params = ['p.ativo = 1', 'p.casa_id = ?'], [casa_id_atual()]
    if f['q']:
        where.append("norm(p.nome) LIKE ? ESCAPE '\\'")
        params.append(_padrao_like(f['q']))
    if f['quarto']:
        where.append("norm(COALESCE(p.quarto, '')) = ?")
        params.append(_norm(f['quarto']))
    if f['condicao']:
        where.append('EXISTS (SELECT 1 FROM condicoes c WHERE c.paciente_id = p.id AND norm(c.nome) = ?)')
        params.append(_norm(f['condicao']))
    if f['idade']:
        minimo, maximo = FAIXAS_IDADE[f['idade']]
        hoje = date.today()
        # idade entre minimo e maximo = nascido depois de (hoje - maximo - 1 anos) e até (hoje - minimo anos)
        where.append('p.data_nascimento <= ? AND p.data_nascimento > ?')
        params.append(_aniversario(hoje.year - minimo, hoje).isoformat())
        params.append(_aniversario(hoje.year - maximo - 1, hoje).isoformat())
    return f, ' AND '.join(where), params


# Ordenação da lista de pacientes: chave da URL -> (rótulo, ORDER BY). Só
# estas chaves chegam ao SQL.
ORDENS_PACIENTES = {
    'nome': ('Nome (A–Z)', 'p.nome COLLATE NOCASE, p.id'),
    'quarto': ('Quarto', "CAST(p.quarto AS INTEGER), p.quarto COLLATE NOCASE, p.nome COLLATE NOCASE"),
    'idade': ('Mais idosos primeiro', 'p.data_nascimento, p.id'),
    'recentes': ('Admissão mais recente', 'p.data_cadastro DESC, p.id DESC'),
}


@app.route('/')
@login_obrigatorio
@apenas_equipe
def index():
    casa = casa_id_atual()
    with get_db() as conn:
        conn.create_function('norm', 1, _norm, deterministic=True)
        filtros, where, params = _filtros_pacientes(request.args)
        ordem = request.args.get('ordem') if request.args.get('ordem') in ORDENS_PACIENTES else 'nome'

        total_casa = conn.execute(
            'SELECT COUNT(*) FROM pacientes WHERE ativo = 1 AND casa_id = ?', (casa,)
        ).fetchone()[0]
        total = conn.execute(
            f'SELECT COUNT(*) FROM pacientes p WHERE {where}', params
        ).fetchone()[0]

        paginas = max(1, -(-total // POR_PAGINA))
        try:
            pagina = int(request.args.get('pagina', 1))
        except ValueError:
            pagina = 1
        pagina = min(max(pagina, 1), paginas)

        pacientes = conn.execute(f'''
            SELECT p.*,
                   (SELECT COUNT(*) FROM medicamentos WHERE paciente_id = p.id AND ativo = 1) AS total_medicamentos,
                   (SELECT COUNT(*) FROM condicoes WHERE paciente_id = p.id) AS total_condicoes
            FROM pacientes p WHERE {where}
            ORDER BY {ORDENS_PACIENTES[ordem][1]}
            LIMIT ? OFFSET ?
        ''', params + [POR_PAGINA, (pagina - 1) * POR_PAGINA]).fetchall()
        pacientes_list = []
        for p in pacientes:
            p_dict = dict(p)
            p_dict['idade'] = calcular_idade(p_dict['data_nascimento'])
            pacientes_list.append(p_dict)

        quartos = [r[0] for r in conn.execute(
            "SELECT DISTINCT TRIM(quarto) FROM pacientes "
            "WHERE ativo = 1 AND casa_id = ? AND TRIM(COALESCE(quarto, '')) != ''", (casa,)).fetchall()]
        quartos_lista = sorted(quartos, key=lambda q: (len(q), q))
        condicoes_lista = sorted({r[0].strip() for r in conn.execute(
            'SELECT DISTINCT c.nome FROM condicoes c JOIN pacientes p ON p.id = c.paciente_id '
            'WHERE p.ativo = 1 AND p.casa_id = ?', (casa,)).fetchall() if r[0] and r[0].strip()},
            key=str.lower)

        antibioticos_raw = conn.execute('''
            SELECT m.id, m.nome, m.data_fim_tratamento, p.id as paciente_id, p.nome as paciente_nome
            FROM medicamentos m
            JOIN pacientes p ON m.paciente_id = p.id
            WHERE m.ativo = 1 AND p.ativo = 1 AND m.eh_antibiotico = 1 AND p.casa_id = ?
              AND m.data_fim_tratamento IS NOT NULL
              AND date(m.data_fim_tratamento) <= date('now', 'localtime', '+2 days')
            ORDER BY m.data_fim_tratamento
        ''', (casa,)).fetchall()
        alertas_antibiotico = []
        for a in antibioticos_raw:
            a_dict = dict(a)
            try:
                fim = datetime.strptime(a_dict['data_fim_tratamento'], '%Y-%m-%d').date()
                a_dict['dias_restantes'] = (fim - date.today()).days
            except ValueError:
                a_dict['dias_restantes'] = None
            alertas_antibiotico.append(a_dict)

        agenda_hoje_total = conn.execute('''
            SELECT COUNT(*) FROM horarios_medicamento h
            JOIN medicamentos m ON h.medicamento_id = m.id
            JOIN pacientes p ON m.paciente_id = p.id
            WHERE m.ativo = 1 AND p.ativo = 1 AND p.casa_id = ?
        ''', (casa,)).fetchone()[0]

        equipe_ativa_total = conn.execute('''
            SELECT COUNT(*) FROM usuarios
            WHERE casa_id = ? AND ativo = 1 AND perfil != 'responsavel' AND excluido_em IS NULL
        ''', (casa,)).fetchone()[0]
    filtros_ativos = {k: v for k, v in filtros.items() if v}
    return render_template('index.html', pacientes=pacientes_list,
                           alertas_antibiotico=alertas_antibiotico,
                           agenda_hoje_total=agenda_hoje_total,
                           equipe_ativa_total=equipe_ativa_total,
                           quartos_lista=quartos_lista,
                           condicoes_lista=condicoes_lista,
                           filtros=filtros, filtros_ativos=filtros_ativos,
                           total=total, total_casa=total_casa,
                           pagina=pagina, paginas=paginas, por_pagina=POR_PAGINA,
                           ordem=ordem, ordens=ORDENS_PACIENTES)


RECENTES_MAX = 6


def _registrar_recente(paciente_id):
    lista = [i for i in session.get('recentes', []) if i != paciente_id]
    session['recentes'] = ([paciente_id] + lista)[:RECENTES_MAX]


@app.route('/busca')
@login_obrigatorio
@apenas_equipe
def busca_pacientes():
    """Busca rápida (JSON) para o campo do topo e a tecla '/'. Sem texto, devolve os
    últimos pacientes abertos por esta pessoa."""
    q = (request.args.get('q') or '').strip()[:80]
    casa = casa_id_atual()
    with get_db() as conn:
        conn.create_function('norm', 1, _norm, deterministic=True)
        if len(q) >= 2:
            linhas = conn.execute(
                'SELECT id, nome, quarto FROM pacientes '
                "WHERE ativo = 1 AND casa_id = ? AND norm(nome) LIKE ? ESCAPE '\\' "
                'ORDER BY nome COLLATE NOCASE LIMIT 8',
                (casa, _padrao_like(q))).fetchall()
            recentes = False
        elif q:
            linhas, recentes = [], False
        else:
            ids = [i for i in session.get('recentes', []) if isinstance(i, int)]
            linhas = []
            if ids:
                marcas = ','.join('?' * len(ids))
                achados = {r['id']: r for r in conn.execute(
                    f'SELECT id, nome, quarto FROM pacientes '
                    f'WHERE ativo = 1 AND casa_id = ? AND id IN ({marcas})', [casa] + ids).fetchall()}
                linhas = [achados[i] for i in ids if i in achados]
            recentes = True
    return jsonify(recentes=recentes, resultados=[
        {'id': r['id'], 'nome': r['nome'], 'quarto': r['quarto'] or '',
         'url': url_for('detalhe_paciente', paciente_id=r['id'])} for r in linhas])


@app.route('/paciente/novo', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('cadastrar_residente')
def novo_paciente():
    if request.method == 'POST':
        dados = request.form
        cpf = (dados.get('cpf') or '').strip()
        if cpf and not cpf_valido(cpf):
            flash('CPF inválido. Confira os números digitados.', 'erro')
            return redirect(url_for('novo_paciente'))
        cpf = formatar_cpf(cpf) if cpf else None
        with get_db() as conn:
            cursor = conn.execute('''
                INSERT INTO pacientes (
                    nome, data_nascimento, sexo, cpf, rg, telefone, quarto,
                    contato_emergencia_nome, contato_emergencia_telefone,
                    contato_emergencia_parentesco, observacoes, casa_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                dados.get('nome'), dados.get('data_nascimento'), dados.get('sexo'),
                cifrar_sensivel(cpf), cifrar_sensivel(dados.get('rg')), dados.get('telefone'),
                dados.get('quarto'), dados.get('contato_emergencia_nome'),
                dados.get('contato_emergencia_telefone'),
                dados.get('contato_emergencia_parentesco'), dados.get('observacoes'),
                casa_id_atual()
            ))
            paciente_id = cursor.lastrowid

            # Dieta
            dieta_fields = ['peso', 'altura', 'comorbidades', 'dieta_especifica',
                            'consistencia_alimento', 'restricoes_alimentares',
                            'alergias_alimentares', 'observacoes_nutricao']
            if any(dados.get(f) for f in dieta_fields):
                conn.execute('''
                    INSERT INTO comorbidades_dieta
                        (paciente_id, peso, altura, comorbidades, dieta_especifica,
                         consistencia_alimento, restricoes_alimentares,
                         alergias_alimentares, observacoes_nutricao)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    paciente_id, dados.get('peso') or None, dados.get('altura') or None,
                    dados.get('comorbidades'), dados.get('dieta_especifica'),
                    dados.get('consistencia_alimento'), dados.get('restricoes_alimentares'),
                    dados.get('alergias_alimentares'), dados.get('observacoes_nutricao'),
                ))

            # Medicamentos
            _inserir_medicamentos_do_form(conn, paciente_id, dados)

            # Exames
            for exame_idx in indices_do_form(dados, 'exame_tipo_'):
                tipo_exame = dados.get(f'exame_tipo_{exame_idx}', '').strip()
                if tipo_exame:
                    arquivo_exame = request.files.get(f'exame_arquivo_{exame_idx}')
                    arquivo_nome_exame = salvar_arquivo_exame(arquivo_exame)
                    conn.execute('''
                        INSERT INTO exames
                            (paciente_id, tipo_exame, data_exame, laboratorio,
                             medico_solicitante, resultado, valores_referencia, arquivo_nome, observacoes)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        paciente_id, tipo_exame,
                        dados.get(f'exame_data_{exame_idx}') or date.today().isoformat(),
                        dados.get(f'exame_laboratorio_{exame_idx}', ''),
                        dados.get(f'exame_medico_{exame_idx}', ''),
                        dados.get(f'exame_resultado_{exame_idx}', ''),
                        dados.get(f'exame_valores_{exame_idx}', ''),
                        arquivo_nome_exame,
                        dados.get(f'exame_obs_{exame_idx}', '')
                    ))

            # Ficha psicológica
            psico_fields = ['antecedentes', 'diagnosticos_mentais', 'medicacao_psiquiatrica',
                            'comportamento', 'observacoes_psico']
            if any(dados.get(f) for f in psico_fields):
                conn.execute('''
                    INSERT INTO ficha_psicologica
                        (paciente_id, antecedentes, diagnosticos_mentais,
                         medicacao_psiquiatrica, comportamento, observacoes)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (
                    paciente_id, dados.get('antecedentes'), dados.get('diagnosticos_mentais'),
                    dados.get('medicacao_psiquiatrica'), dados.get('comportamento'),
                    dados.get('observacoes_psico')
                ))

            # Profissionais
            for prof_idx in indices_do_form(dados, 'prof_nome_'):
                prof_nome = dados.get(f'prof_nome_{prof_idx}', '').strip()
                if prof_nome:
                    conn.execute('''
                        INSERT INTO profissionais_consultados
                            (paciente_id, nome, especialidade, data_consulta, observacoes)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (
                        paciente_id, prof_nome,
                        dados.get(f'prof_especialidade_{prof_idx}', ''),
                        dados.get(f'prof_data_{prof_idx}') or None,
                        dados.get(f'prof_obs_{prof_idx}', '')
                    ))

        log.info('paciente_criado', extra={'gc_action': 'novo_paciente',
                 'gc_paciente_id': paciente_id, 'gc_casa_id': casa_id_atual(),
                 'gc_user_id': session.get('usuario_id')})
        flash('Paciente cadastrado com sucesso!', 'sucesso')
        return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))
    return render_template('paciente_form.html', paciente=None, medicamentos=[],
                           dieta=None, ficha_psico=None, profissionais=[])


def _inserir_medicamentos_do_form(conn, paciente_id, dados):
    """Grava os remédios novos dos blocos med_*_N do formulário do paciente."""
    for idx in indices_do_form(dados, 'med_nome_'):
        nome       = dados.get(f'med_nome_{idx}', '').strip()
        dosagem    = dados.get(f'med_dosagem_{idx}', '')
        via        = dados.get(f'med_via_{idx}', '')
        instrucoes = dados.get(f'med_instrucoes_{idx}', '')
        freq_tipo  = dados.get(f'med_freq_tipo_{idx}', 'diaria')
        doses_dia  = dados.get(f'med_doses_dia_{idx}', '1')
        intervalo  = dados.get(f'med_intervalo_{idx}', '')
        dias_sem   = dados.getlist(f'med_dias_{idx}[]')
        horarios   = dados.getlist(f'med_horario_{idx}[]')
        if not nome:
            continue
        info_freq  = _montar_info_frequencia(freq_tipo, doses_dia, intervalo, dias_sem)
        instrucoes_completas = f"{info_freq}\n{instrucoes}".strip() if instrucoes else info_freq
        med_id = conn.execute('''
            INSERT INTO medicamentos
                (paciente_id, nome, dosagem, via_administracao, instrucoes)
            VALUES (?, ?, ?, ?, ?)
        ''', (paciente_id, nome, dosagem, via, instrucoes_completas)).lastrowid
        for h in horarios:
            h = h.strip()
            if h:
                conn.execute(
                    'INSERT INTO horarios_medicamento (medicamento_id, horario) VALUES (?, ?)',
                    (med_id, h)
                )


def _montar_info_frequencia(tipo, doses_dia, intervalo, dias_semana):
    dias_nomes = ['Dom', 'Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb']
    if tipo == 'condicional':
        return 'Frequência: Uso condicional (SOS) — administrar apenas se necessário'
    if tipo == 'semanal' and dias_semana:
        nomes = [dias_nomes[int(d)] for d in dias_semana if d.isdigit()]
        return f"Frequência: Semanal ({', '.join(nomes)})"
    if tipo == 'intervalo' and intervalo:
        return f"Frequência: A cada {intervalo} dias"
    doses_txt = {
        '1': '1 vez ao dia', '2': '2 vezes ao dia',
        '3': '3 vezes ao dia', '4': '4 vezes ao dia',
    }.get(doses_dia, f'{doses_dia}x ao dia')
    return f"Frequência: Diária — {doses_txt}"


@app.route('/paciente/<int:paciente_id>')
@login_obrigatorio
@apenas_equipe
def detalhe_paciente(paciente_id):
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        _registrar_recente(paciente_id)
        paciente_dict = dict(paciente)
        paciente_dict['idade'] = calcular_idade(paciente_dict['data_nascimento'])

        condicoes = conn.execute(
            'SELECT * FROM condicoes WHERE paciente_id = ? ORDER BY data_diagnostico DESC',
            (paciente_id,)
        ).fetchall()

        medicamentos_raw = conn.execute(
            'SELECT * FROM medicamentos WHERE paciente_id = ? AND ativo = 1 ORDER BY nome',
            (paciente_id,)
        ).fetchall()
        medicamentos = []
        for m in medicamentos_raw:
            med_dict = dict(m)
            horarios = conn.execute(
                'SELECT horario FROM horarios_medicamento WHERE medicamento_id = ? ORDER BY horario',
                (m['id'],)
            ).fetchall()
            med_dict['horarios'] = [h['horario'] for h in horarios]

            ultimas_doses = conn.execute(
                'SELECT * FROM doses_administradas WHERE medicamento_id = ? ORDER BY horario_administrado DESC LIMIT 5',
                (m['id'],)
            ).fetchall()
            med_dict['ultimas_doses'] = [dict(d) for d in ultimas_doses]

            contagem = conn.execute('''
                SELECT COALESCE(resultado, 'dada') AS resultado, COUNT(*) AS total
                FROM doses_administradas
                WHERE medicamento_id = ? AND substr(horario_previsto, 1, 10) = ?
                GROUP BY COALESCE(resultado, 'dada')
            ''', (m['id'], date.today().isoformat())).fetchall()
            med_dict['doses_hoje'] = sum(c['total'] for c in contagem)
            med_dict['resultados_hoje'] = {c['resultado']: c['total'] for c in contagem}

            if med_dict.get('eh_antibiotico') and med_dict.get('data_fim_tratamento'):
                try:
                    fim = datetime.strptime(med_dict['data_fim_tratamento'], '%Y-%m-%d').date()
                    med_dict['dias_restantes_antibiotico'] = (fim - date.today()).days
                except ValueError:
                    med_dict['dias_restantes_antibiotico'] = None
            else:
                med_dict['dias_restantes_antibiotico'] = None

            medicamentos.append(med_dict)

        ficha_psico = conn.execute(
            'SELECT * FROM ficha_psicologica WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()

        profissionais = conn.execute(
            'SELECT * FROM profissionais_consultados WHERE paciente_id = ? ORDER BY data_consulta DESC',
            (paciente_id,)
        ).fetchall()

        dieta = conn.execute(
            'SELECT * FROM comorbidades_dieta WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()

        total_visitas = conn.execute(
            'SELECT COUNT(*) as total FROM visitas WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()['total']

        total_exames = conn.execute(
            'SELECT COUNT(*) as total FROM exames WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()['total']

        total_evolucoes = conn.execute(
            'SELECT COUNT(*) as total FROM evolucoes_medicas WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()['total']

        # Documentos e verificação: do idoso e dos responsáveis vinculados a ele.
        foto_rosto = foto_rosto_paciente(conn, paciente_id)
        verificacoes_idoso = _verificacoes_da_pessoa(conn, 'paciente', paciente_id)
        responsaveis = []
        for r in conn.execute(
                "SELECT id, nome FROM usuarios WHERE casa_id = ? AND perfil = 'responsavel' "
                "AND paciente_id = ? AND excluido_em IS NULL ORDER BY nome",
                (casa_id_atual(), paciente_id)).fetchall():
            ultima = conn.execute(
                "SELECT * FROM verificacoes_identidade WHERE casa_id = ? AND "
                "tipo_pessoa = 'responsavel' AND pessoa_id = ? ORDER BY id DESC LIMIT 1",
                (casa_id_atual(), r['id'])).fetchone()
            responsaveis.append({'id': r['id'], 'nome': r['nome'], 'verificacao': ultima})
        # O contrato só é lido para quem cuida do financeiro da casa.
        contrato = _contrato_vigente(conn, paciente_id) if pode('gerir_financeiro') else None

    return render_template(
        'paciente_detalhe.html',
        paciente=paciente_dict, condicoes=condicoes, medicamentos=medicamentos,
        ficha_psico=ficha_psico, profissionais=profissionais, dieta=dieta,
        total_visitas=total_visitas, total_exames=total_exames,
        total_evolucoes=total_evolucoes,
        foto_rosto=foto_rosto, verificacoes_idoso=verificacoes_idoso,
        responsaveis_vinculados=responsaveis, contrato=contrato,
    )


@app.route('/paciente/<int:paciente_id>/editar', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('cadastrar_residente')
def editar_paciente(paciente_id):
    with get_db() as conn:
        paciente_existente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente_existente:
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))

        if request.method == 'POST':
            dados = request.form
            cpf = (dados.get('cpf') or '').strip()
            if cpf and not cpf_valido(cpf):
                flash('CPF inválido. Confira os números digitados.', 'erro')
                return redirect(url_for('editar_paciente', paciente_id=paciente_id))
            cpf = formatar_cpf(cpf) if cpf else None
            conn.execute('''
                UPDATE pacientes SET
                    nome = ?, data_nascimento = ?, sexo = ?, cpf = ?, rg = ?,
                    telefone = ?, quarto = ?, contato_emergencia_nome = ?,
                    contato_emergencia_telefone = ?, contato_emergencia_parentesco = ?,
                    observacoes = ?
                WHERE id = ?
            ''', (
                dados.get('nome'), dados.get('data_nascimento'), dados.get('sexo'),
                cifrar_sensivel(cpf), cifrar_sensivel(dados.get('rg')), dados.get('telefone'),
                dados.get('quarto'), dados.get('contato_emergencia_nome'),
                dados.get('contato_emergencia_telefone'),
                dados.get('contato_emergencia_parentesco'),
                dados.get('observacoes'), paciente_id
            ))

            # Dieta
            existente = conn.execute(
                'SELECT id FROM comorbidades_dieta WHERE paciente_id = ?', (paciente_id,)
            ).fetchone()
            if existente:
                conn.execute('''
                    UPDATE comorbidades_dieta SET
                        peso = ?, altura = ?, comorbidades = ?,
                        dieta_especifica = ?, consistencia_alimento = ?,
                        restricoes_alimentares = ?, alergias_alimentares = ?,
                        observacoes_nutricao = ?, atualizado_em = datetime('now')
                    WHERE paciente_id = ?
                ''', (
                    dados.get('peso') or None, dados.get('altura') or None,
                    dados.get('comorbidades'), dados.get('dieta_especifica'),
                    dados.get('consistencia_alimento'), dados.get('restricoes_alimentares'),
                    dados.get('alergias_alimentares'), dados.get('observacoes_nutricao'),
                    paciente_id
                ))
            else:
                dieta_fields = ['peso', 'altura', 'comorbidades', 'dieta_especifica',
                                'consistencia_alimento', 'restricoes_alimentares',
                                'alergias_alimentares', 'observacoes_nutricao']
                if any(dados.get(f) for f in dieta_fields):
                    conn.execute('''
                        INSERT INTO comorbidades_dieta
                            (paciente_id, peso, altura, comorbidades, dieta_especifica,
                             consistencia_alimento, restricoes_alimentares,
                             alergias_alimentares, observacoes_nutricao)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        paciente_id, dados.get('peso') or None, dados.get('altura') or None,
                        dados.get('comorbidades'), dados.get('dieta_especifica'),
                        dados.get('consistencia_alimento'), dados.get('restricoes_alimentares'),
                        dados.get('alergias_alimentares'), dados.get('observacoes_nutricao'),
                    ))

            # Ficha psicológica
            psico_existente = conn.execute(
                'SELECT id FROM ficha_psicologica WHERE paciente_id = ?', (paciente_id,)
            ).fetchone()
            if psico_existente:
                conn.execute('''
                    UPDATE ficha_psicologica SET
                        antecedentes = ?, diagnosticos_mentais = ?,
                        medicacao_psiquiatrica = ?, comportamento = ?,
                        observacoes = ?, atualizado_em = datetime('now')
                    WHERE paciente_id = ?
                ''', (
                    dados.get('antecedentes'), dados.get('diagnosticos_mentais'),
                    dados.get('medicacao_psiquiatrica'), dados.get('comportamento'),
                    dados.get('observacoes_psico'), paciente_id
                ))
            else:
                psico_fields = ['antecedentes', 'diagnosticos_mentais', 'medicacao_psiquiatrica',
                                'comportamento', 'observacoes_psico']
                if any(dados.get(f) for f in psico_fields):
                    conn.execute('''
                        INSERT INTO ficha_psicologica
                            (paciente_id, antecedentes, diagnosticos_mentais,
                             medicacao_psiquiatrica, comportamento, observacoes)
                        VALUES (?, ?, ?, ?, ?, ?)
                    ''', (
                        paciente_id, dados.get('antecedentes'), dados.get('diagnosticos_mentais'),
                        dados.get('medicacao_psiquiatrica'), dados.get('comportamento'),
                        dados.get('observacoes_psico')
                    ))

            # Profissionais — remove e reinsere. Quem saiu da lista vai para o histórico.
            anteriores = conn.execute(
                'SELECT * FROM profissionais_consultados WHERE paciente_id = ?', (paciente_id,)
            ).fetchall()
            conn.execute(
                'DELETE FROM profissionais_consultados WHERE paciente_id = ?', (paciente_id,)
            )
            mantidos = set()
            for prof_idx in indices_do_form(dados, 'prof_nome_'):
                prof_nome = dados.get(f'prof_nome_{prof_idx}', '').strip()
                if prof_nome:
                    mantidos.add((prof_nome, dados.get(f'prof_especialidade_{prof_idx}', '') or '',
                                  dados.get(f'prof_data_{prof_idx}') or None))
                    conn.execute('''
                        INSERT INTO profissionais_consultados
                            (paciente_id, nome, especialidade, data_consulta, observacoes)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (
                        paciente_id, prof_nome,
                        dados.get(f'prof_especialidade_{prof_idx}', ''),
                        dados.get(f'prof_data_{prof_idx}') or None,
                        dados.get(f'prof_obs_{prof_idx}', '')
                    ))

            for antigo in anteriores:
                if (antigo['nome'], antigo['especialidade'] or '', antigo['data_consulta']) not in mantidos:
                    registrar_historico(conn, 'excluir', 'profissional', antigo['id'], paciente_id, antigo)

            # Remédios novos. Os já cadastrados aparecem só para leitura nesta tela
            # e são suspensos ou criados na ficha, para não perder o histórico de doses.
            _inserir_medicamentos_do_form(conn, paciente_id, dados)

            # Exames novos (os já existentes continuam gerenciáveis na aba Exames)
            for exame_idx in indices_do_form(dados, 'exame_tipo_'):
                tipo_exame = dados.get(f'exame_tipo_{exame_idx}', '').strip()
                if tipo_exame:
                    arquivo_exame = request.files.get(f'exame_arquivo_{exame_idx}')
                    arquivo_nome_exame = salvar_arquivo_exame(arquivo_exame)
                    conn.execute('''
                        INSERT INTO exames
                            (paciente_id, tipo_exame, data_exame, laboratorio,
                             medico_solicitante, resultado, valores_referencia, arquivo_nome, observacoes)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        paciente_id, tipo_exame,
                        dados.get(f'exame_data_{exame_idx}') or date.today().isoformat(),
                        dados.get(f'exame_laboratorio_{exame_idx}', ''),
                        dados.get(f'exame_medico_{exame_idx}', ''),
                        dados.get(f'exame_resultado_{exame_idx}', ''),
                        dados.get(f'exame_valores_{exame_idx}', ''),
                        arquivo_nome_exame,
                        dados.get(f'exame_obs_{exame_idx}', '')
                    ))

            flash('Dados atualizados com sucesso!', 'sucesso')
            return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))

        paciente = paciente_existente

        medicamentos_raw = conn.execute(
            'SELECT * FROM medicamentos WHERE paciente_id = ? AND ativo = 1 ORDER BY nome',
            (paciente_id,)
        ).fetchall()
        medicamentos = []
        for m in medicamentos_raw:
            med_dict = dict(m)
            horarios = conn.execute(
                'SELECT horario FROM horarios_medicamento WHERE medicamento_id = ? ORDER BY horario',
                (m['id'],)
            ).fetchall()
            med_dict['horarios'] = [h['horario'] for h in horarios]
            medicamentos.append(med_dict)

        dieta = conn.execute(
            'SELECT * FROM comorbidades_dieta WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()
        ficha_psico = conn.execute(
            'SELECT * FROM ficha_psicologica WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()
        profissionais = conn.execute(
            'SELECT * FROM profissionais_consultados WHERE paciente_id = ? ORDER BY data_consulta DESC',
            (paciente_id,)
        ).fetchall()

    return render_template('paciente_form.html', paciente=dict(paciente),
                           medicamentos=medicamentos, dieta=dieta,
                           ficha_psico=ficha_psico, profissionais=profissionais)


MOTIVOS_DESLIGAMENTO = {
    'alta': 'Alta / saída a pedido',
    'transferencia': 'Transferência para outra instituição',
    'obito': 'Óbito',
    'hospital': 'Internação prolongada',
    'outro': 'Outro motivo',
    'cadastro_errado': 'Cadastro feito por engano',
}
app.jinja_env.globals['MOTIVOS_DESLIGAMENTO'] = MOTIVOS_DESLIGAMENTO

# Resultado de cada dose. O sistema nunca deduz um resultado: ele só guarda o que
# a equipe registrou. Horário sem registro continua aparecendo como sem registro.
RESULTADOS_DOSE = {
    'dada': 'Administrada',
    'recusada': 'Recusada pelo idoso',
    'nao_dada': 'Não administrada',
}
MOTIVOS_DOSE = {
    'recusou': 'Recusou tomar',
    'dormindo': 'Estava dormindo',
    'ausente': 'Não estava na casa',
    'vomitou': 'Vomitou ou não conseguiu engolir',
    'sem_estoque': 'Remédio em falta',
    'orientacao': 'Orientação do profissional de saúde',
    'internado': 'Internado no hospital',
    'outro': 'Outro motivo',
}
app.jinja_env.globals['RESULTADOS_DOSE'] = RESULTADOS_DOSE
app.jinja_env.globals['MOTIVOS_DOSE'] = MOTIVOS_DOSE


@app.route('/paciente/<int:paciente_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_admin
def excluir_paciente(paciente_id):
    """Desligamento do residente. Nada é apagado: o cadastro sai das listas
    (ativo = 0), guarda motivo, data e quem fez, e pode ser reativado."""
    motivo = request.form.get('motivo')
    if motivo not in MOTIVOS_DESLIGAMENTO:
        flash('Escolha o motivo do desligamento.', 'erro')
        return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))
    data_desl = (request.form.get('data_desligamento') or '').strip() or date.today().isoformat()
    try:
        datetime.strptime(data_desl, '%Y-%m-%d')
    except ValueError:
        data_desl = date.today().isoformat()
    obs = (request.form.get('obs_desligamento') or '').strip()[:500] or None
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente or not paciente['ativo']:
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        conn.execute(
            "UPDATE pacientes SET ativo = 0, desligado_em = datetime('now', 'localtime'), "
            'desligado_por = ?, motivo_desligamento = ?, data_desligamento = ?, obs_desligamento = ? '
            'WHERE id = ? AND casa_id = ?',
            (session.get('usuario_id'), motivo, data_desl, obs, paciente_id, casa_id_atual()))
        registrar_historico(conn, 'desligar', 'paciente', paciente_id, paciente_id,
                            {'nome': paciente['nome'], 'quarto': paciente['quarto']},
                            f'{MOTIVOS_DESLIGAMENTO[motivo]} em {data_br(data_desl)}' + (f' · {obs}' if obs else ''))
    log.info('paciente_desligado', extra={'gc_action': 'desligar_paciente', 'gc_paciente_id': paciente_id,
             'gc_user_id': session.get('usuario_id'), 'gc_casa_id': casa_id_atual()})
    flash(f'{paciente["nome"]} foi desligado(a). O cadastro continua guardado em "Desligados".', 'sucesso')
    return redirect(url_for('index'))


@app.route('/pacientes/desligados')
@login_obrigatorio
@apenas_admin
def pacientes_desligados():
    with get_db() as conn:
        linhas = conn.execute('''
            SELECT p.id, p.nome, p.quarto, p.data_nascimento, p.motivo_desligamento,
                   p.data_desligamento, p.obs_desligamento, p.desligado_em, u.nome AS desligado_por_nome
            FROM pacientes p LEFT JOIN usuarios u ON u.id = p.desligado_por
            WHERE p.casa_id = ? AND p.ativo = 0
            ORDER BY COALESCE(p.desligado_em, '') DESC, p.nome COLLATE NOCASE
        ''', (casa_id_atual(),)).fetchall()
    return render_template('pacientes_desligados.html', pacientes=linhas)


@app.route('/paciente/<int:paciente_id>/reativar', methods=['POST'])
@login_obrigatorio
@apenas_admin
def reativar_paciente(paciente_id):
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente or paciente['ativo']:
            flash('Paciente não encontrado entre os desligados.', 'erro')
            return redirect(url_for('pacientes_desligados'))
        registrar_historico(conn, 'reativar', 'paciente', paciente_id, paciente_id,
                            {k: paciente[k] for k in ('motivo_desligamento', 'data_desligamento',
                                                      'obs_desligamento', 'desligado_em', 'desligado_por')})
        conn.execute(
            'UPDATE pacientes SET ativo = 1, desligado_em = NULL, desligado_por = NULL, '
            'motivo_desligamento = NULL, data_desligamento = NULL, obs_desligamento = NULL '
            'WHERE id = ? AND casa_id = ?', (paciente_id, casa_id_atual()))
    flash(f'{paciente["nome"]} voltou para a lista de residentes.', 'sucesso')
    return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))


@app.route('/historico')
@login_obrigatorio
@apenas_admin
def historico_alteracoes():
    """Quem apagou, desligou ou reativou o quê. Só leitura, só administrador."""
    filtro_pac = request.args.get('paciente', type=int)
    where, params = ['h.casa_id = ?'], [casa_id_atual()]
    if filtro_pac:
        where.append('h.paciente_id = ?'); params.append(filtro_pac)
    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM historico_alteracoes h WHERE {' AND '.join(where)}",
                             params).fetchone()[0]
        paginas = max(1, -(-total // POR_PAGINA))
        pagina = min(_pagina_atual(), paginas)
        linhas = conn.execute(f'''
            SELECT h.*, p.nome AS paciente_nome FROM historico_alteracoes h
            LEFT JOIN pacientes p ON p.id = h.paciente_id
            WHERE {' AND '.join(where)} ORDER BY h.id DESC LIMIT ? OFFSET ?
        ''', params + [POR_PAGINA, (pagina - 1) * POR_PAGINA]).fetchall()
    itens = []
    for l in linhas:
        d = dict(l)
        try:
            d['antes'] = json.loads(d['dados_antes']) if d['dados_antes'] else {}
        except ValueError:
            d['antes'] = {}
        itens.append(d)
    return render_template('historico.html', itens=itens, total=total, pagina=pagina,
                           paginas=paginas, filtro_pac=filtro_pac)


# ============================================================================
# OCORRÊNCIAS
# ============================================================================

TIPOS_OCORRENCIA = {
    'queda': 'Queda',
    'lesao': 'Lesão de pele',
    'intercorrencia': 'Intercorrência clínica',
    'engasgo': 'Engasgo ou broncoaspiração',
    'erro_medicacao': 'Erro de medicação',
    'agressao': 'Agressão ou conflito',
    'evasao': 'Saída sem acompanhamento',
    'internacao': 'Internação ou ida ao hospital',
    'obito': 'Óbito',
    'outro': 'Outro',
}
GRAVIDADES = {'leve': 'Leve', 'moderada': 'Moderada', 'grave': 'Grave'}
app.jinja_env.globals['TIPOS_OCORRENCIA'] = TIPOS_OCORRENCIA
app.jinja_env.globals['GRAVIDADES'] = GRAVIDADES


def _ler_form_ocorrencia():
    """Lê e confere o formulário de ocorrência. Devolve (dados, erro).
    Nada é preenchido por dedução: o que a pessoa não disser fica vazio."""
    f = request.form
    dados = {
        'tipo': f.get('tipo', ''),
        'gravidade': f.get('gravidade', 'leve'),
        'ocorrido_em': f.get('ocorrido_em', '').strip(),
        'local': f.get('local', '').strip(),
        'descricao': f.get('descricao', '').strip(),
        'providencias': f.get('providencias', '').strip(),
        'houve_lesao': 1 if f.get('houve_lesao') else 0,
        'familia_avisada': 1 if f.get('familia_avisada') else 0,
    }
    if dados['tipo'] not in TIPOS_OCORRENCIA:
        return dados, 'Escolha o tipo da ocorrência.'
    if dados['gravidade'] not in GRAVIDADES:
        return dados, 'Escolha a gravidade.'
    if not dados['ocorrido_em']:
        return dados, 'Diga quando aconteceu.'
    if dados['ocorrido_em'][:16] > datetime.now().strftime('%Y-%m-%dT%H:%M'):
        return dados, 'A data e a hora não podem estar no futuro.'
    if len(dados['descricao']) < 5:
        return dados, 'Descreva o que aconteceu.'
    return dados, None


def _vigilancia_devida(dados):
    """Queda com lesão é o caso em que a casa precisa notificar a vigilância
    sanitária. O sistema só MARCA que isso é devido, com o registro de quando
    a casa comunicou; ele não notifica ninguém por conta própria."""
    return 1 if (dados['tipo'] == 'queda' and dados['houve_lesao']) else 0


def _buscar_ocorrencia(conn, ocorrencia_id):
    return conn.execute(
        'SELECT o.*, p.nome AS paciente_nome, p.quarto FROM ocorrencias o '
        'JOIN pacientes p ON p.id = o.paciente_id WHERE o.id = ? AND o.casa_id = ?',
        (ocorrencia_id, casa_id_atual())).fetchone()


@app.route('/ocorrencias')
@login_obrigatorio
@apenas_equipe
def listar_ocorrencias():
    """Todas as ocorrências da casa, da mais recente para a mais antiga."""
    filtro_tipo = request.args.get('tipo')
    filtro_pac = request.args.get('paciente', type=int)
    where, params = ['o.casa_id = ?'], [casa_id_atual()]
    if filtro_tipo in TIPOS_OCORRENCIA:
        where.append('o.tipo = ?'); params.append(filtro_tipo)
    if filtro_pac:
        where.append('o.paciente_id = ?'); params.append(filtro_pac)
    with get_db() as conn:
        ocorrencias = conn.execute(f"""
            SELECT o.*, p.nome AS paciente_nome, p.quarto FROM ocorrencias o
            JOIN pacientes p ON p.id = o.paciente_id
            WHERE {' AND '.join(where)}
            ORDER BY o.ocorrido_em DESC LIMIT 100
        """, params).fetchall()
        pacientes = _pacientes_da_casa(conn)
        vigilancia_pendente = conn.execute(
            'SELECT COUNT(*) FROM ocorrencias WHERE casa_id = ? AND vigilancia_devida = 1 '
            'AND vigilancia_comunicada_em IS NULL AND cancelada_em IS NULL',
            (casa_id_atual(),)).fetchone()[0]
    return render_template('ocorrencias.html', ocorrencias=ocorrencias, pacientes=pacientes,
                           filtro_tipo=filtro_tipo, filtro_pac=filtro_pac,
                           vigilancia_pendente=vigilancia_pendente)


@app.route('/paciente/<int:paciente_id>/ocorrencia/nova', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('registrar_ocorrencia')
def nova_ocorrencia(paciente_id):
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Residente não encontrado.', 'erro')
            return redirect(url_for('listar_ocorrencias'))
        if request.method == 'POST':
            dados, erro = _ler_form_ocorrencia()
            if erro:
                flash(erro, 'erro')
                return render_template('ocorrencia_form.html', paciente=paciente, v=request.form)
            cur = conn.execute(
                'INSERT INTO ocorrencias (casa_id, paciente_id, tipo, gravidade, ocorrido_em, local, '
                'descricao, providencias, houve_lesao, familia_avisada_em, vigilancia_devida, '
                'registrado_por_id, registrado_por_nome) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (casa_id_atual(), paciente_id, dados['tipo'], dados['gravidade'],
                 dados['ocorrido_em'], dados['local'] or None, dados['descricao'],
                 dados['providencias'] or None, dados['houve_lesao'],
                 datetime.now().strftime('%Y-%m-%d %H:%M') if dados['familia_avisada'] else None,
                 _vigilancia_devida(dados), session.get('usuario_id'), session.get('usuario_nome')))
            registrar_historico(conn, 'registrou', 'ocorrencia', cur.lastrowid, paciente_id,
                                detalhe=TIPOS_OCORRENCIA[dados['tipo']])
            conn.commit()
            if _vigilancia_devida(dados):
                flash('Ocorrência registrada. Queda com lesão: a casa precisa notificar a '
                      'vigilância sanitária — registre aqui quando tiver notificado.', 'erro')
            else:
                flash('Ocorrência registrada.', 'sucesso')
            return redirect(url_for('detalhe_ocorrencia', ocorrencia_id=cur.lastrowid))
    return render_template('ocorrencia_form.html', paciente=paciente,
                           v={'ocorrido_em': datetime.now().strftime('%Y-%m-%dT%H:%M'),
                              'gravidade': 'leve'})


@app.route('/ocorrencia/<int:ocorrencia_id>')
@login_obrigatorio
@apenas_equipe
def detalhe_ocorrencia(ocorrencia_id):
    with get_db() as conn:
        ocorrencia = _buscar_ocorrencia(conn, ocorrencia_id)
    if not ocorrencia:
        flash('Ocorrência não encontrada.', 'erro')
        return redirect(url_for('listar_ocorrencias'))
    return render_template('ocorrencia_detalhe.html', o=ocorrencia)


@app.route('/ocorrencia/<int:ocorrencia_id>/familia', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('registrar_ocorrencia')
def marcar_familia_avisada(ocorrencia_id):
    """Registra que a casa avisou a família. Quem avisa é a pessoa; aqui só
    fica o registro de quando foi."""
    with get_db() as conn:
        ocorrencia = _buscar_ocorrencia(conn, ocorrencia_id)
        if not ocorrencia:
            flash('Ocorrência não encontrada.', 'erro')
            return redirect(url_for('listar_ocorrencias'))
        if not ocorrencia['familia_avisada_em']:
            conn.execute("UPDATE ocorrencias SET familia_avisada_em = datetime('now', 'localtime') "
                         'WHERE id = ? AND casa_id = ?', (ocorrencia_id, casa_id_atual()))
            registrar_historico(conn, 'avisou a família', 'ocorrencia', ocorrencia_id,
                                ocorrencia['paciente_id'])
            conn.commit()
    return redirect(url_for('detalhe_ocorrencia', ocorrencia_id=ocorrencia_id))


@app.route('/ocorrencia/<int:ocorrencia_id>/vigilancia', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@apenas_admin
def marcar_vigilancia(ocorrencia_id):
    """Guarda quando a casa notificou a vigilância sanitária e o protocolo.
    O sistema nunca notifica sozinho: isto é o registro de um ato da casa."""
    quando = request.form.get('quando', '').strip()
    protocolo = request.form.get('protocolo', '').strip()
    with get_db() as conn:
        ocorrencia = _buscar_ocorrencia(conn, ocorrencia_id)
        if not ocorrencia:
            flash('Ocorrência não encontrada.', 'erro')
            return redirect(url_for('listar_ocorrencias'))
        voltar = url_for('detalhe_ocorrencia', ocorrencia_id=ocorrencia_id)
        if not quando:
            flash('Diga em que dia a vigilância foi notificada.', 'erro')
            return redirect(voltar)
        conn.execute('UPDATE ocorrencias SET vigilancia_comunicada_em = ?, vigilancia_protocolo = ? '
                     'WHERE id = ? AND casa_id = ?',
                     (quando, protocolo[:100] or None, ocorrencia_id, casa_id_atual()))
        registrar_historico(conn, 'notificou a vigilância', 'ocorrencia', ocorrencia_id,
                            ocorrencia['paciente_id'], detalhe=protocolo or None)
        conn.commit()
    flash('Notificação à vigilância registrada.', 'sucesso')
    return redirect(voltar)


@app.route('/ocorrencia/<int:ocorrencia_id>/cancelar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@apenas_admin
def cancelar_ocorrencia(ocorrencia_id):
    """Para um registro feito por engano. Não apaga: marca com o motivo, para
    que o que foi escrito sobre o cuidado de alguém continue rastreável."""
    motivo = request.form.get('motivo', '').strip()
    with get_db() as conn:
        ocorrencia = _buscar_ocorrencia(conn, ocorrencia_id)
        if not ocorrencia:
            flash('Ocorrência não encontrada.', 'erro')
            return redirect(url_for('listar_ocorrencias'))
        voltar = url_for('detalhe_ocorrencia', ocorrencia_id=ocorrencia_id)
        if not motivo:
            flash('Diga o motivo de cancelar o registro.', 'erro')
            return redirect(voltar)
        if not ocorrencia['cancelada_em']:
            registrar_historico(conn, 'cancelou', 'ocorrencia', ocorrencia_id,
                                ocorrencia['paciente_id'], antes=ocorrencia, detalhe=motivo)
            conn.execute("UPDATE ocorrencias SET cancelada_em = datetime('now', 'localtime'), "
                         'cancelada_motivo = ? WHERE id = ? AND casa_id = ?',
                         (motivo[:200], ocorrencia_id, casa_id_atual()))
            conn.commit()
    flash('Registro cancelado. Ele continua na lista, marcado.', 'sucesso')
    return redirect(voltar)


# ============================================================================
# RELATÓRIOS
# ============================================================================
# Três relatórios de leitura, sem nada escrito no banco: ocupação da casa,
# ocorrências do mês e doses não administradas. Eles contam o que a equipe
# registrou — não corrigem, não interpretam e não dizem se está certo ou
# errado. Cada um baixa em CSV para quem precisar levar o número adiante.


def _mes_do_pedido():
    """O mês pedido na URL, ou o atual. Mês inventado vira o atual."""
    pedido = (request.args.get('mes') or '').strip()
    if len(pedido) == 7 and pedido[4] == '-' and pedido[:4].isdigit() and pedido[5:].isdigit():
        if 1 <= int(pedido[5:]) <= 12:
            return pedido
    return date.today().strftime('%Y-%m')


def _csv(nome, cabecalho, linhas):
    import csv
    import io
    buffer = io.StringIO()
    escritor = csv.writer(buffer, delimiter=';')
    escritor.writerow(cabecalho)
    escritor.writerows(linhas)
    # BOM para o Excel em português abrir com acento certo.
    dados = '\ufeff' + buffer.getvalue()
    return app.response_class(dados, mimetype='text/csv; charset=utf-8', headers={
        'Content-Disposition': f'attachment; filename="{nome}.csv"'})


@app.route('/relatorios')
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def relatorios():
    return render_template('relatorios/index.html', mes=_mes_do_pedido())


@app.route('/relatorios/ocupacao')
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def relatorio_ocupacao():
    """Quantos moram na casa, onde estão e em que grau. Tudo contado agora,
    nada guardado."""
    casa = casa_id_atual()
    mes = _mes_do_pedido()
    with get_db() as conn:
        quartos = _mapa_quartos(conn, casa)
        conta = _conta_equipe(conn, casa)
        sem_leito = len(_sem_leito(conn, casa))
        entradas = conn.execute(
            "SELECT nome, date(data_cadastro) AS quando FROM pacientes "
            "WHERE casa_id = ? AND strftime('%Y-%m', data_cadastro) = ? "
            'ORDER BY data_cadastro', (casa, mes)).fetchall()
        saidas = conn.execute(
            'SELECT nome, COALESCE(data_desligamento, date(desligado_em)) AS quando, '
            'motivo_desligamento FROM pacientes WHERE casa_id = ? AND desligado_em IS NOT NULL '
            "AND strftime('%Y-%m', COALESCE(data_desligamento, desligado_em)) = ? "
            'ORDER BY desligado_em', (casa, mes)).fetchall()
        moradores = conn.execute('SELECT COUNT(*) FROM pacientes WHERE ativo = 1 AND casa_id = ?',
                                 (casa,)).fetchone()[0]
    leitos = sum(x['ocupados'] + x['livres'] for x in quartos)
    ocupados = sum(x['ocupados'] for x in quartos)
    if request.args.get('csv'):
        linhas = [[f'Quarto {x["q"]["nome"]}', x['ocupados'] + x['livres'], x['ocupados'],
                   x['livres']] for x in quartos]
        linhas.append(['TOTAL', leitos, ocupados, leitos - ocupados])
        return _csv(f'ocupacao-{mes}', ['Quarto', 'Leitos', 'Ocupados', 'Livres'], linhas)
    return render_template('relatorios/ocupacao.html', mes=mes, quartos=quartos, conta=conta,
                           moradores=moradores, leitos=leitos, ocupados=ocupados,
                           livres=leitos - ocupados, sem_leito=sem_leito,
                           entradas=entradas, saidas=saidas,
                           ocupacao_pct=round(ocupados * 100 / leitos) if leitos else None)


@app.route('/relatorios/ocorrencias')
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def relatorio_ocorrencias():
    """O que aconteceu no mês, por tipo e por gravidade. Registro cancelado
    fica de fora da conta e é mostrado à parte, para o número não sumir sem
    explicação."""
    casa = casa_id_atual()
    mes = _mes_do_pedido()
    with get_db() as conn:
        linhas = conn.execute("""
            SELECT o.*, p.nome AS paciente_nome FROM ocorrencias o
            JOIN pacientes p ON p.id = o.paciente_id
            WHERE o.casa_id = ? AND strftime('%Y-%m', o.ocorrido_em) = ?
            ORDER BY o.ocorrido_em""", (casa, mes)).fetchall()
    validas = [o for o in linhas if not o['cancelada_em']]
    canceladas = [o for o in linhas if o['cancelada_em']]
    por_tipo = {}
    for o in validas:
        por_tipo[o['tipo']] = por_tipo.get(o['tipo'], 0) + 1
    por_gravidade = {g: sum(1 for o in validas if o['gravidade'] == g) for g in GRAVIDADES}
    vigilancia_devida = [o for o in validas if o['vigilancia_devida']]
    if request.args.get('csv'):
        return _csv(f'ocorrencias-{mes}',
                    ['Quando', 'Residente', 'Tipo', 'Gravidade', 'Houve lesão', 'Local',
                     'Vigilância devida', 'Vigilância comunicada em', 'Descrição'],
                    [[o['ocorrido_em'], o['paciente_nome'],
                      TIPOS_OCORRENCIA.get(o['tipo'], o['tipo']),
                      GRAVIDADES.get(o['gravidade'], o['gravidade']),
                      'sim' if o['houve_lesao'] else 'não', o['local'] or '',
                      'sim' if o['vigilancia_devida'] else 'não',
                      o['vigilancia_comunicada_em'] or '', o['descricao']] for o in validas])
    return render_template('relatorios/ocorrencias.html', mes=mes, validas=validas,
                           canceladas=canceladas,
                           por_tipo=sorted(por_tipo.items(), key=lambda i: -i[1]),
                           por_gravidade=por_gravidade,
                           vigilancia_devida=vigilancia_devida,
                           vigilancia_pendente=[o for o in vigilancia_devida
                                                if not o['vigilancia_comunicada_em']])


@app.route('/relatorios/doses')
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def relatorio_doses():
    """As doses que a equipe registrou como não administradas ou recusadas no
    mês, com o motivo que ela escreveu. O relatório não procura dose que
    ninguém registrou: isso é outra coisa, e o painel Hoje é que mostra."""
    casa = casa_id_atual()
    mes = _mes_do_pedido()
    with get_db() as conn:
        linhas = conn.execute("""
            SELECT d.horario_previsto, d.horario_administrado, d.resultado, d.motivo,
                   d.administrado_por, m.nome AS medicamento, m.dosagem,
                   p.nome AS paciente_nome
            FROM doses_administradas d
            JOIN medicamentos m ON m.id = d.medicamento_id
            JOIN pacientes p ON p.id = m.paciente_id
            WHERE p.casa_id = ? AND d.resultado IN ('nao_dada', 'recusada')
              AND strftime('%Y-%m', d.horario_previsto) = ?
            ORDER BY d.horario_previsto""", (casa, mes)).fetchall()
        total_mes = conn.execute("""
            SELECT COUNT(*) FROM doses_administradas d
            JOIN medicamentos m ON m.id = d.medicamento_id
            JOIN pacientes p ON p.id = m.paciente_id
            WHERE p.casa_id = ? AND strftime('%Y-%m', d.horario_previsto) = ?""",
            (casa, mes)).fetchone()[0]
    por_motivo = {}
    for l in linhas:
        chave = l['motivo'] or ('recusada' if l['resultado'] == 'recusada' else 'outro')
        por_motivo[chave] = por_motivo.get(chave, 0) + 1
    por_residente = {}
    for l in linhas:
        por_residente[l['paciente_nome']] = por_residente.get(l['paciente_nome'], 0) + 1
    if request.args.get('csv'):
        return _csv(f'doses-nao-administradas-{mes}',
                    ['Horário previsto', 'Registrado em', 'Residente', 'Medicamento',
                     'Resultado', 'Motivo', 'Quem registrou'],
                    [[l['horario_previsto'], l['horario_administrado'] or '', l['paciente_nome'],
                      f'{l["medicamento"]} {l["dosagem"] or ""}'.strip(),
                      'Recusada' if l['resultado'] == 'recusada' else 'Não administrada',
                      MOTIVOS_DOSE.get(l['motivo'], l['motivo'] or ''),
                      l['administrado_por'] or ''] for l in linhas])
    return render_template('relatorios/doses.html', mes=mes, linhas=linhas, total_mes=total_mes,
                           por_motivo=sorted(por_motivo.items(), key=lambda i: -i[1]),
                           por_residente=sorted(por_residente.items(), key=lambda i: -i[1]))


# ============================================================================
# DOCUMENTOS COM VALIDADE
# ============================================================================
# Papel que vence: alvará, AVCB, laudo, contrato, carteirinha. O arquivo fica
# no mesmo lugar protegido dos documentos de identidade e só é servido a quem
# é da casa. O sistema avisa quando a data chega; ele nunca renova, nunca
# apaga sozinho e nunca diz que a casa está em dia.

TIPOS_DOCUMENTO_CASA = {
    'alvara': 'Alvará de funcionamento',
    'vigilancia': 'Licença da vigilância sanitária',
    'bombeiros': 'Auto de vistoria do corpo de bombeiros (AVCB)',
    'rt': 'Documento do responsável técnico',
    'dedetizacao': 'Controle de pragas',
    'limpeza_caixa': 'Limpeza da caixa d\'água',
    'seguro': 'Seguro',
    'outro': 'Outro documento da casa',
}
TIPOS_DOCUMENTO_RESIDENTE = {
    'contrato': 'Contrato de prestação de serviço',
    'identidade': 'Documento de identidade',
    'plano': 'Carteirinha do plano de saúde',
    'laudo': 'Laudo ou relatório médico',
    'receita': 'Receita de uso contínuo',
    'interdicao': 'Documento de curatela ou interdição',
    'outro': 'Outro documento do residente',
}
app.jinja_env.globals['TIPOS_DOCUMENTO_CASA'] = TIPOS_DOCUMENTO_CASA
app.jinja_env.globals['TIPOS_DOCUMENTO_RESIDENTE'] = TIPOS_DOCUMENTO_RESIDENTE
AVISO_VENCIMENTO_DIAS = 30


def _nome_tipo_documento(d):
    tabela = TIPOS_DOCUMENTO_CASA if d['escopo'] == 'casa' else TIPOS_DOCUMENTO_RESIDENTE
    return tabela.get(d['tipo'], d['tipo'])


def _situacao_documento(vence_em, hoje=None):
    """(chave, texto) da validade. Sem data de validade o sistema não inventa
    uma: ele diz que não há data."""
    if not vence_em:
        return 'sem_data', 'Sem data de validade'
    hoje = hoje or date.today()
    try:
        dia = date.fromisoformat(vence_em[:10])
    except ValueError:
        return 'sem_data', 'Sem data de validade'
    dias = (dia - hoje).days
    if dias < 0:
        return 'vencido', f'Venceu há {-dias} dia{"s" if dias != -1 else ""}'
    if dias == 0:
        return 'vence_hoje', 'Vence hoje'
    if dias <= AVISO_VENCIMENTO_DIAS:
        return 'vence_perto', f'Vence em {dias} dia{"s" if dias != 1 else ""}'
    return 'em_dia', f'Vence em {dia.strftime("%d/%m/%Y")}'


def _documentos(conn, casa, escopo=None, incluir_excluidos=False):
    where, params = ['d.casa_id = ?'], [casa]
    if escopo in ('casa', 'residente'):
        where.append('d.escopo = ?'); params.append(escopo)
    if not incluir_excluidos:
        where.append('d.excluido_em IS NULL')
    linhas = conn.execute(
        f'SELECT d.*, p.nome AS paciente_nome FROM documentos d '
        'LEFT JOIN pacientes p ON p.id = d.paciente_id '
        f'WHERE {" AND ".join(where)} '
        "ORDER BY CASE WHEN d.vence_em IS NULL OR d.vence_em = '' THEN 1 ELSE 0 END, "
        'd.vence_em, d.id DESC', params).fetchall()
    saida = []
    for d in linhas:
        item = dict(d)
        item['situacao'], item['situacao_texto'] = _situacao_documento(d['vence_em'])
        item['tipo_nome'] = _nome_tipo_documento(d)
        saida.append(item)
    return saida


def _documentos_a_vencer(conn, casa, limite=None):
    """Os que já venceram ou vencem nos próximos 30 dias, do mais urgente
    para o menos. Só leitura, para o painel Hoje."""
    itens = [d for d in _documentos(conn, casa)
             if d['situacao'] in ('vencido', 'vence_hoje', 'vence_perto')]
    return itens[:limite] if limite else itens


@app.route('/documentos')
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def listar_documentos():
    escopo = request.args.get('escopo', '')
    casa = casa_id_atual()
    with get_db() as conn:
        documentos = _documentos(conn, casa, escopo, incluir_excluidos=True)
        pacientes = _pacientes_da_casa(conn)
    vivos = [d for d in documentos if not d['excluido_em']]
    return render_template('documentos.html', documentos=documentos, pacientes=pacientes,
                           escopo=escopo,
                           vencidos=sum(1 for d in vivos if d['situacao'] == 'vencido'),
                           perto=sum(1 for d in vivos
                                     if d['situacao'] in ('vence_hoje', 'vence_perto')))


@app.route('/documentos/novo', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def novo_documento():
    f = request.form
    escopo = f.get('escopo', '')
    tipo = f.get('tipo', '')
    paciente_id = f.get('paciente_id', type=int)
    descricao = f.get('descricao', '').strip()[:200]
    emitido_em = f.get('emitido_em', '').strip()[:10]
    vence_em = f.get('vence_em', '').strip()[:10]
    voltar = url_for('listar_documentos', escopo=escopo if escopo in ('casa', 'residente') else None)
    tabela = TIPOS_DOCUMENTO_CASA if escopo == 'casa' else TIPOS_DOCUMENTO_RESIDENTE
    if escopo not in ('casa', 'residente') or tipo not in tabela:
        flash('Escolha de quem é o documento e o tipo.', 'erro')
        return redirect(voltar)
    if emitido_em and vence_em and vence_em < emitido_em:
        flash('A validade não pode ser anterior à emissão.', 'erro')
        return redirect(voltar)
    with get_db() as conn:
        if escopo == 'residente':
            paciente = buscar_paciente_da_casa(conn, paciente_id) if paciente_id else None
            if not paciente:
                flash('Escolha o residente.', 'erro')
                return redirect(voltar)
        else:
            paciente_id = None
        arquivo = request.files.get('arquivo')
        nome_salvo = salvar_arquivo_exame(arquivo) if arquivo and arquivo.filename else None
        if arquivo and arquivo.filename and not nome_salvo:
            flash('O arquivo precisa ser PDF, PNG, JPG ou WEBP.', 'erro')
            return redirect(voltar)
        cur = conn.execute(
            'INSERT INTO documentos (casa_id, escopo, paciente_id, tipo, descricao, arquivo_nome, '
            'arquivo_original, emitido_em, vence_em, enviado_por_id, enviado_por_nome) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            (casa_id_atual(), escopo, paciente_id, tipo, descricao or None, nome_salvo,
             (arquivo.filename[:120] if arquivo and arquivo.filename else None),
             emitido_em or None, vence_em or None,
             session.get('usuario_id'), session.get('usuario_nome')))
        registrar_historico(conn, 'guardou um documento', 'documento', cur.lastrowid, paciente_id,
                            detalhe=tabela[tipo])
        conn.commit()
    flash('Documento guardado.', 'sucesso')
    return redirect(voltar)


@app.route('/documento/<int:documento_id>/validade', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def atualizar_validade_documento(documento_id):
    """Renovou o papel? A casa registra a nova validade. O documento antigo
    não é apagado: a data anterior fica no histórico."""
    vence_em = request.form.get('vence_em', '').strip()[:10]
    with get_db() as conn:
        d = conn.execute('SELECT * FROM documentos WHERE id = ? AND casa_id = ?',
                         (documento_id, casa_id_atual())).fetchone()
        if not d:
            flash('Documento não encontrado.', 'erro')
            return redirect(url_for('listar_documentos'))
        if not vence_em:
            flash('Diga a nova data de validade.', 'erro')
            return redirect(url_for('listar_documentos'))
        registrar_historico(conn, 'mudou a validade', 'documento', documento_id,
                            d['paciente_id'], antes={'vence_em': d['vence_em']},
                            detalhe=f'{d["vence_em"] or "sem data"} → {vence_em}')
        conn.execute('UPDATE documentos SET vence_em = ? WHERE id = ? AND casa_id = ?',
                     (vence_em, documento_id, casa_id_atual()))
        conn.commit()
    flash('Validade atualizada.', 'sucesso')
    return redirect(url_for('listar_documentos'))


@app.route('/documento/<int:documento_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def excluir_documento(documento_id):
    """Tira o documento da lista, com motivo. O arquivo continua guardado e a
    exclusão é reversível."""
    motivo = request.form.get('motivo', '').strip()
    with get_db() as conn:
        d = conn.execute('SELECT * FROM documentos WHERE id = ? AND casa_id = ?',
                         (documento_id, casa_id_atual())).fetchone()
        if not d:
            flash('Documento não encontrado.', 'erro')
            return redirect(url_for('listar_documentos'))
        if not motivo:
            flash('Diga o motivo de excluir o documento.', 'erro')
            return redirect(url_for('listar_documentos'))
        if not d['excluido_em']:
            registrar_historico(conn, 'excluiu', 'documento', documento_id, d['paciente_id'],
                                antes=d, detalhe=motivo)
            conn.execute("UPDATE documentos SET excluido_em = datetime('now', 'localtime'), "
                         'excluido_motivo = ? WHERE id = ? AND casa_id = ?',
                         (motivo[:200], documento_id, casa_id_atual()))
            conn.commit()
    flash('Documento excluído. O arquivo continua guardado e dá para restaurar.', 'sucesso')
    return redirect(url_for('listar_documentos'))


@app.route('/documento/<int:documento_id>/restaurar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def restaurar_documento(documento_id):
    with get_db() as conn:
        d = conn.execute('SELECT * FROM documentos WHERE id = ? AND casa_id = ?',
                         (documento_id, casa_id_atual())).fetchone()
        if d and d['excluido_em']:
            conn.execute('UPDATE documentos SET excluido_em = NULL, excluido_motivo = NULL '
                         'WHERE id = ? AND casa_id = ?', (documento_id, casa_id_atual()))
            registrar_historico(conn, 'restaurou', 'documento', documento_id, d['paciente_id'])
            conn.commit()
            flash('Documento restaurado.', 'sucesso')
    return redirect(url_for('listar_documentos'))


@app.route('/documento/<int:documento_id>/arquivo')
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def arquivo_documento(documento_id):
    """Serve o arquivo só para a administração da casa dona dele."""
    with get_db() as conn:
        d = conn.execute('SELECT arquivo_nome FROM documentos WHERE id = ? AND casa_id = ?',
                         (documento_id, casa_id_atual())).fetchone()
    if not d or not d['arquivo_nome']:
        log.warning('acesso_negado_documento', extra={'gc_action': 'servir_documento',
                    'gc_user_id': session.get('usuario_id')})
        return 'Acesso negado.', 403
    return send_from_directory(UPLOAD_FOLDER, d['arquivo_nome'])


# ============================================================================
# GRAU DE DEPENDÊNCIA E CONTA DE CUIDADORES
# ============================================================================
# O grau é SEMPRE uma avaliação de gente: a equipe decide e o sistema guarda,
# com autoria e histórico. Nada aqui deduz grau a partir de remédio, idade ou
# diagnóstico, e a conta de cuidadores é só uma conta — ela não diz que a
# casa está regular nem substitui a avaliação de quem fiscaliza.

GRAUS_DEPENDENCIA = {
    'I': 'Grau I — independente, mesmo usando equipamento de apoio',
    'II': 'Grau II — depende de ajuda em até três atividades do dia a dia',
    'III': 'Grau III — depende de ajuda em todas as atividades, ou tem '
           'comprometimento cognitivo',
}
app.jinja_env.globals['GRAUS_DEPENDENCIA'] = GRAUS_DEPENDENCIA
# Origem dos números que vêm preenchidos: art. 16, II da RDC 502/2021 da
# Anvisa. A casa confirma ou muda; o sistema não afirma conformidade.
PADRAO_POR_CUIDADOR = {'I': 20, 'II': 10, 'III': 6}


def _parametros_equipe(conn, casa):
    r = conn.execute('SELECT * FROM parametros_equipe WHERE casa_id = ?', (casa,)).fetchone()
    if r:
        return dict(r)
    return {'casa_id': casa, 'por_cuidador_i': PADRAO_POR_CUIDADOR['I'],
            'por_cuidador_ii': PADRAO_POR_CUIDADOR['II'],
            'por_cuidador_iii': PADRAO_POR_CUIDADOR['III'],
            'atualizado_em': None, 'atualizado_por': None}


def _conta_equipe(conn, casa):
    """Conta quantos residentes há em cada grau e quantos cuidadores saem
    dessa conta. 'ou fração' significa arredondar para cima: 11 residentes de
    grau II, a 10 por cuidador, dão 2."""
    p = _parametros_equipe(conn, casa)
    por_grau = {g: 0 for g in GRAUS_DEPENDENCIA}
    sem_grau = 0
    for r in conn.execute(
            'SELECT grau_dependencia AS g, COUNT(*) AS n FROM pacientes '
            'WHERE ativo = 1 AND casa_id = ? GROUP BY grau_dependencia', (casa,)).fetchall():
        if r['g'] in por_grau:
            por_grau[r['g']] = r['n']
        else:
            sem_grau += r['n']
    razoes = {'I': p['por_cuidador_i'], 'II': p['por_cuidador_ii'], 'III': p['por_cuidador_iii']}
    linhas = []
    for g in GRAUS_DEPENDENCIA:
        n, por = por_grau[g], razoes[g]
        cuidadores = -(-n // por) if (n and por) else 0
        linhas.append({'grau': g, 'residentes': n, 'por_cuidador': por, 'cuidadores': cuidadores})
    return {'linhas': linhas, 'sem_grau': sem_grau,
            'total_cuidadores': sum(l['cuidadores'] for l in linhas),
            'parametros': p}


@app.route('/equipe')
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def conta_equipe():
    casa = casa_id_atual()
    with get_db() as conn:
        conta = _conta_equipe(conn, casa)
        sem_grau = conn.execute(
            'SELECT id, nome, quarto FROM pacientes WHERE ativo = 1 AND casa_id = ? '
            'AND (grau_dependencia IS NULL OR grau_dependencia NOT IN (?,?,?)) '
            'ORDER BY nome COLLATE NOCASE', (casa, 'I', 'II', 'III')).fetchall()
    return render_template('equipe.html', conta=conta, sem_grau=sem_grau)


@app.route('/equipe/parametros', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def salvar_parametros_equipe():
    """A casa confirma ou muda quantos residentes de cada grau um cuidador
    atende na conta. O sistema guarda o que a casa decidiu, e quem decidiu."""
    valores = {}
    for chave, campo in (('I', 'por_cuidador_i'), ('II', 'por_cuidador_ii'),
                         ('III', 'por_cuidador_iii')):
        try:
            n = int(request.form.get(campo, ''))
        except ValueError:
            n = 0
        if n < 1 or n > 100:
            flash(f'O número do grau {chave} precisa estar entre 1 e 100.', 'erro')
            return redirect(url_for('conta_equipe'))
        valores[campo] = n
    with get_db() as conn:
        conn.execute(
            'INSERT INTO parametros_equipe (casa_id, por_cuidador_i, por_cuidador_ii, '
            "por_cuidador_iii, atualizado_em, atualizado_por) "
            "VALUES (?,?,?,?,datetime('now', 'localtime'),?) "
            'ON CONFLICT(casa_id) DO UPDATE SET por_cuidador_i = excluded.por_cuidador_i, '
            'por_cuidador_ii = excluded.por_cuidador_ii, '
            'por_cuidador_iii = excluded.por_cuidador_iii, '
            'atualizado_em = excluded.atualizado_em, atualizado_por = excluded.atualizado_por',
            (casa_id_atual(), valores['por_cuidador_i'], valores['por_cuidador_ii'],
             valores['por_cuidador_iii'], session.get('usuario_nome')))
        registrar_historico(conn, 'mudou os parâmetros', 'equipe', casa_id_atual(), None,
                            detalhe=f"I: {valores['por_cuidador_i']}, II: "
                                    f"{valores['por_cuidador_ii']}, III: {valores['por_cuidador_iii']}")
        conn.commit()
    flash('Parâmetros da casa guardados.', 'sucesso')
    return redirect(url_for('conta_equipe'))


@app.route('/paciente/<int:paciente_id>/grau', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('editar_ficha_clinica')
def avaliar_grau(paciente_id):
    """Registra o grau de dependência avaliado pela equipe. Mudar o grau não
    apaga o anterior: cada avaliação fica, com quem fez e quando."""
    casa = casa_id_atual()
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Residente não encontrado.', 'erro')
            return redirect(url_for('index'))
        if request.method == 'POST':
            grau = request.form.get('grau', '')
            observacao = request.form.get('observacao', '').strip()[:500]
            if grau not in GRAUS_DEPENDENCIA:
                flash('Escolha o grau avaliado.', 'erro')
                return redirect(url_for('avaliar_grau', paciente_id=paciente_id))
            antes = paciente['grau_dependencia'] if 'grau_dependencia' in paciente.keys() else None
            conn.execute('UPDATE pacientes SET grau_dependencia = ? WHERE id = ? AND casa_id = ?',
                         (grau, paciente_id, casa))
            conn.execute('INSERT INTO avaliacoes_grau (casa_id, paciente_id, grau_antes, '
                         'grau_depois, observacao, quem_id, quem_nome) VALUES (?,?,?,?,?,?,?)',
                         (casa, paciente_id, antes, grau, observacao or None,
                          session.get('usuario_id'), session.get('usuario_nome')))
            registrar_historico(conn, 'avaliou o grau de dependência', 'paciente', paciente_id,
                                paciente_id, antes={'grau_dependencia': antes},
                                detalhe=f'{antes or "sem grau"} → {grau}')
            conn.commit()
            flash(f'{paciente["nome"]}: grau {grau} registrado.', 'sucesso')
            return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))
        avaliacoes = conn.execute(
            'SELECT * FROM avaliacoes_grau WHERE paciente_id = ? AND casa_id = ? '
            'ORDER BY datetime(quando) DESC LIMIT 20', (paciente_id, casa)).fetchall()
    return render_template('grau_form.html', paciente=paciente, avaliacoes=avaliacoes)


# ============================================================================
# QUARTOS E LEITOS
# ============================================================================
# A ocupação nunca é um número guardado: ela é contada dos residentes ativos
# que estão em cada leito, toda vez que a página abre. Desativar um quarto ou
# um leito exige motivo e não apaga nada; um leito ocupado não pode ser
# desativado enquanto alguém estiver nele.


def _mapa_quartos(conn, casa, incluir_desativados=False):
    """Quartos da casa, cada um com seus leitos e quem está em cada leito."""
    cond = '' if incluir_desativados else ' AND q.desativado_em IS NULL'
    quartos = conn.execute(
        f'SELECT * FROM quartos q WHERE q.casa_id = ?{cond} '
        'ORDER BY CAST(q.nome AS INTEGER), q.nome COLLATE NOCASE', (casa,)).fetchall()
    leitos = conn.execute("""
        SELECT l.*, p.id AS paciente_id, p.nome AS paciente_nome
        FROM leitos l
        JOIN quartos q ON q.id = l.quarto_id AND q.casa_id = ?
        LEFT JOIN pacientes p ON p.leito_id = l.id AND p.ativo = 1 AND p.casa_id = ?
        ORDER BY CAST(l.nome AS INTEGER), l.nome COLLATE NOCASE""", (casa, casa)).fetchall()
    por_quarto = {}
    for l in leitos:
        por_quarto.setdefault(l['quarto_id'], []).append(l)
    saida = []
    for q in quartos:
        seus = por_quarto.get(q['id'], [])
        ativos = [l for l in seus if not l['desativado_em']]
        saida.append({'q': q, 'leitos': seus,
                      'ocupados': sum(1 for l in ativos if l['paciente_id']),
                      'livres': sum(1 for l in ativos if not l['paciente_id'])})
    return saida


def _sem_leito(conn, casa):
    """Residentes ativos que ainda não foram colocados num leito."""
    return conn.execute(
        'SELECT id, nome, quarto FROM pacientes WHERE ativo = 1 AND casa_id = ? '
        'AND leito_id IS NULL ORDER BY nome COLLATE NOCASE', (casa,)).fetchall()


def _onde_esta(conn, paciente):
    """Texto de onde o residente está: o leito, se tiver; senão o que estava
    escrito na ficha, que continua valendo."""
    if paciente['leito_id']:
        r = conn.execute('SELECT q.nome AS quarto, l.nome AS leito FROM leitos l '
                         'JOIN quartos q ON q.id = l.quarto_id WHERE l.id = ?',
                         (paciente['leito_id'],)).fetchone()
        if r:
            return f"Quarto {r['quarto']} · leito {r['leito']}"
    return f"Quarto {paciente['quarto']}" if paciente['quarto'] else 'Sem quarto definido'


@app.route('/quartos')
@login_obrigatorio
@apenas_equipe
def listar_quartos():
    casa = casa_id_atual()
    with get_db() as conn:
        quartos = _mapa_quartos(conn, casa, incluir_desativados=True)
        sem_leito = _sem_leito(conn, casa)
    vivos = [x for x in quartos if not x['q']['desativado_em']]
    return render_template('quartos.html', quartos=quartos, sem_leito=sem_leito,
                           total_ocupados=sum(x['ocupados'] for x in vivos),
                           total_livres=sum(x['livres'] for x in vivos))


@app.route('/quartos/novo', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def novo_quarto():
    nome = request.form.get('nome', '').strip()[:40]
    observacao = request.form.get('observacao', '').strip()[:200]
    if not nome:
        flash('Dê um nome ou número ao quarto.', 'erro')
        return redirect(url_for('listar_quartos'))
    with get_db() as conn:
        ja = conn.execute('SELECT id FROM quartos WHERE casa_id = ? AND nome = ?',
                          (casa_id_atual(), nome)).fetchone()
        if ja:
            flash(f'Já existe um quarto {nome}.', 'erro')
            return redirect(url_for('listar_quartos'))
        cur = conn.execute('INSERT INTO quartos (casa_id, nome, observacao) VALUES (?,?,?)',
                           (casa_id_atual(), nome, observacao or None))
        registrar_historico(conn, 'criou', 'quarto', cur.lastrowid, None, detalhe=nome)
        conn.commit()
    flash(f'Quarto {nome} criado. Agora acrescente os leitos dele.', 'sucesso')
    return redirect(url_for('listar_quartos'))


@app.route('/quarto/<int:quarto_id>/leito/novo', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def novo_leito(quarto_id):
    nome = request.form.get('nome', '').strip()[:20]
    with get_db() as conn:
        q = conn.execute('SELECT * FROM quartos WHERE id = ? AND casa_id = ?',
                         (quarto_id, casa_id_atual())).fetchone()
        if not q:
            flash('Quarto não encontrado.', 'erro')
            return redirect(url_for('listar_quartos'))
        if not nome:
            # Sem nome, o leito recebe o próximo número livre do quarto.
            usados = [l['nome'] for l in conn.execute(
                'SELECT nome FROM leitos WHERE quarto_id = ?', (quarto_id,)).fetchall()]
            n = 1
            while str(n) in usados:
                n += 1
            nome = str(n)
        ja = conn.execute('SELECT id FROM leitos WHERE quarto_id = ? AND nome = ?',
                          (quarto_id, nome)).fetchone()
        if ja:
            flash(f'O quarto {q["nome"]} já tem um leito {nome}.', 'erro')
            return redirect(url_for('listar_quartos'))
        cur = conn.execute('INSERT INTO leitos (quarto_id, nome) VALUES (?,?)', (quarto_id, nome))
        registrar_historico(conn, 'criou', 'leito', cur.lastrowid, None,
                            detalhe=f'Quarto {q["nome"]} · leito {nome}')
        conn.commit()
    flash('Leito criado.', 'sucesso')
    return redirect(url_for('listar_quartos'))


@app.route('/quarto/<int:quarto_id>/desativar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def desativar_quarto(quarto_id):
    """Tira o quarto de uso. Não apaga: ele some das contas de ocupação e
    continua no banco, com o motivo. Só sai de uso se estiver vazio."""
    motivo = request.form.get('motivo', '').strip()
    with get_db() as conn:
        q = conn.execute('SELECT * FROM quartos WHERE id = ? AND casa_id = ?',
                         (quarto_id, casa_id_atual())).fetchone()
        if not q:
            flash('Quarto não encontrado.', 'erro')
            return redirect(url_for('listar_quartos'))
        if not motivo:
            flash('Diga o motivo de tirar o quarto de uso.', 'erro')
            return redirect(url_for('listar_quartos'))
        ocupado = conn.execute(
            'SELECT COUNT(*) FROM pacientes p JOIN leitos l ON l.id = p.leito_id '
            'WHERE l.quarto_id = ? AND p.ativo = 1', (quarto_id,)).fetchone()[0]
        if ocupado:
            flash('Ainda há residente neste quarto. Mude a pessoa de leito primeiro.', 'erro')
            return redirect(url_for('listar_quartos'))
        if not q['desativado_em']:
            registrar_historico(conn, 'tirou de uso', 'quarto', quarto_id, None,
                                antes=q, detalhe=motivo)
            conn.execute("UPDATE quartos SET desativado_em = datetime('now', 'localtime'), "
                         'desativado_motivo = ? WHERE id = ? AND casa_id = ?',
                         (motivo[:200], quarto_id, casa_id_atual()))
            conn.commit()
    flash('Quarto fora de uso. Ele continua registrado, marcado.', 'sucesso')
    return redirect(url_for('listar_quartos'))


@app.route('/quarto/<int:quarto_id>/voltar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def reativar_quarto(quarto_id):
    with get_db() as conn:
        q = conn.execute('SELECT * FROM quartos WHERE id = ? AND casa_id = ?',
                         (quarto_id, casa_id_atual())).fetchone()
        if q and q['desativado_em']:
            conn.execute('UPDATE quartos SET desativado_em = NULL, desativado_motivo = NULL '
                         'WHERE id = ? AND casa_id = ?', (quarto_id, casa_id_atual()))
            registrar_historico(conn, 'voltou a usar', 'quarto', quarto_id, None, detalhe=q['nome'])
            conn.commit()
            flash('Quarto de volta ao uso.', 'sucesso')
    return redirect(url_for('listar_quartos'))


@app.route('/leito/<int:leito_id>/desativar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def desativar_leito(leito_id):
    motivo = request.form.get('motivo', '').strip()
    with get_db() as conn:
        l = conn.execute('SELECT l.*, q.casa_id, q.nome AS quarto_nome FROM leitos l '
                         'JOIN quartos q ON q.id = l.quarto_id WHERE l.id = ? AND q.casa_id = ?',
                         (leito_id, casa_id_atual())).fetchone()
        if not l:
            flash('Leito não encontrado.', 'erro')
            return redirect(url_for('listar_quartos'))
        if not motivo:
            flash('Diga o motivo de tirar o leito de uso.', 'erro')
            return redirect(url_for('listar_quartos'))
        ocupado = conn.execute('SELECT COUNT(*) FROM pacientes WHERE leito_id = ? AND ativo = 1',
                               (leito_id,)).fetchone()[0]
        if ocupado:
            flash('Há um residente neste leito. Mude a pessoa de leito primeiro.', 'erro')
            return redirect(url_for('listar_quartos'))
        if not l['desativado_em']:
            registrar_historico(conn, 'tirou de uso', 'leito', leito_id, None,
                                antes=l, detalhe=motivo)
            conn.execute("UPDATE leitos SET desativado_em = datetime('now', 'localtime'), "
                         'desativado_motivo = ? WHERE id = ?', (motivo[:200], leito_id))
            conn.commit()
    flash('Leito fora de uso. Ele continua registrado, marcado.', 'sucesso')
    return redirect(url_for('listar_quartos'))


@app.route('/quartos/importar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('administrar_casa')
def importar_quartos():
    """Cria os quartos e leitos a partir do que já está escrito na ficha de
    cada residente, e coloca cada um no seu leito. Não muda o texto da ficha
    nem mexe em quem já estiver num leito. Rodar duas vezes não duplica."""
    casa = casa_id_atual()
    criados_q = criados_l = colocados = 0
    with get_db() as conn:
        pessoas = conn.execute(
            "SELECT id, nome, quarto FROM pacientes WHERE ativo = 1 AND casa_id = ? "
            "AND leito_id IS NULL AND TRIM(COALESCE(quarto, '')) != '' "
            'ORDER BY nome COLLATE NOCASE', (casa,)).fetchall()
        for p in pessoas:
            nome_q = p['quarto'].strip()[:40]
            q = conn.execute('SELECT * FROM quartos WHERE casa_id = ? AND nome = ?',
                             (casa, nome_q)).fetchone()
            if not q:
                cur = conn.execute('INSERT INTO quartos (casa_id, nome) VALUES (?,?)',
                                   (casa, nome_q))
                quarto_id = cur.lastrowid
                criados_q += 1
            elif q['desativado_em']:
                continue
            else:
                quarto_id = q['id']
            livre = conn.execute(
                'SELECT l.id FROM leitos l LEFT JOIN pacientes p ON p.leito_id = l.id AND p.ativo = 1 '
                'WHERE l.quarto_id = ? AND l.desativado_em IS NULL AND p.id IS NULL '
                'ORDER BY CAST(l.nome AS INTEGER), l.nome LIMIT 1', (quarto_id,)).fetchone()
            if livre:
                leito_id = livre['id']
            else:
                usados = [r['nome'] for r in conn.execute(
                    'SELECT nome FROM leitos WHERE quarto_id = ?', (quarto_id,)).fetchall()]
                n = 1
                while str(n) in usados:
                    n += 1
                leito_id = conn.execute('INSERT INTO leitos (quarto_id, nome) VALUES (?,?)',
                                        (quarto_id, str(n))).lastrowid
                criados_l += 1
            conn.execute('UPDATE pacientes SET leito_id = ? WHERE id = ? AND casa_id = ?',
                         (leito_id, p['id'], casa))
            conn.execute('INSERT INTO mudancas_leito (casa_id, paciente_id, leito_antes, '
                         'leito_depois, onde_antes, onde_depois, motivo, quem_id, quem_nome) '
                         'VALUES (?,?,?,?,?,?,?,?,?)',
                         (casa, p['id'], None, leito_id, f'Quarto {nome_q} (texto da ficha)',
                          f'Quarto {nome_q}', 'Organização inicial dos quartos',
                          session.get('usuario_id'), session.get('usuario_nome')))
            colocados += 1
        conn.commit()
    if colocados:
        flash(f'{criados_q} quarto(s) e {criados_l} leito(s) criados; '
              f'{colocados} residente(s) colocados no leito.', 'sucesso')
    else:
        flash('Não havia ninguém com quarto escrito na ficha e sem leito.', 'erro')
    return redirect(url_for('listar_quartos'))


@app.route('/paciente/<int:paciente_id>/leito', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('cadastrar_residente')
def mudar_leito(paciente_id):
    """Coloca ou muda o residente de leito, guardando de onde para onde e por
    quê. O texto do quarto na ficha acompanha a mudança, para o resto do
    sistema continuar mostrando o lugar certo."""
    casa = casa_id_atual()
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Residente não encontrado.', 'erro')
            return redirect(url_for('listar_quartos'))
        if request.method == 'POST':
            destino = request.form.get('leito_id', '')
            motivo = request.form.get('motivo', '').strip()[:200]
            voltar = url_for('listar_quartos')
            antes = _onde_esta(conn, paciente)
            if destino == 'nenhum':
                conn.execute('UPDATE pacientes SET leito_id = NULL WHERE id = ? AND casa_id = ?',
                             (paciente_id, casa))
                depois = 'Sem leito'
                novo_texto = paciente['quarto']
            else:
                l = conn.execute(
                    'SELECT l.id, l.nome, q.nome AS quarto FROM leitos l '
                    'JOIN quartos q ON q.id = l.quarto_id '
                    'WHERE l.id = ? AND q.casa_id = ? AND l.desativado_em IS NULL '
                    'AND q.desativado_em IS NULL', (destino, casa)).fetchone()
                if not l:
                    flash('Escolha um leito em uso desta casa.', 'erro')
                    return redirect(url_for('mudar_leito', paciente_id=paciente_id))
                ocupante = conn.execute(
                    'SELECT nome FROM pacientes WHERE leito_id = ? AND ativo = 1 AND id != ?',
                    (l['id'], paciente_id)).fetchone()
                if ocupante:
                    flash(f'O leito já é de {ocupante["nome"]}. Escolha um livre.', 'erro')
                    return redirect(url_for('mudar_leito', paciente_id=paciente_id))
                conn.execute('UPDATE pacientes SET leito_id = ?, quarto = ? WHERE id = ? AND casa_id = ?',
                             (l['id'], l['quarto'], paciente_id, casa))
                depois = f'Quarto {l["quarto"]} · leito {l["nome"]}'
                novo_texto = l['quarto']
            conn.execute('INSERT INTO mudancas_leito (casa_id, paciente_id, leito_antes, '
                         'leito_depois, onde_antes, onde_depois, motivo, quem_id, quem_nome) '
                         'VALUES (?,?,?,?,?,?,?,?,?)',
                         (casa, paciente_id, paciente['leito_id'],
                          None if destino == 'nenhum' else int(destino), antes, depois,
                          motivo or None, session.get('usuario_id'), session.get('usuario_nome')))
            registrar_historico(conn, 'mudou de lugar', 'paciente', paciente_id, paciente_id,
                                antes={'quarto': paciente['quarto']},
                                detalhe=f'{antes} → {depois}')
            conn.commit()
            flash(f'{paciente["nome"]}: {depois}.', 'sucesso')
            return redirect(voltar)
        quartos = _mapa_quartos(conn, casa)
        mudancas = conn.execute(
            'SELECT * FROM mudancas_leito WHERE paciente_id = ? AND casa_id = ? '
            'ORDER BY datetime(quando) DESC LIMIT 20', (paciente_id, casa)).fetchall()
        onde = _onde_esta(conn, paciente)
    return render_template('leito_form.html', paciente=paciente, quartos=quartos,
                           onde=onde, mudancas=mudancas)


# ============================================================================
# PASSAGEM DE PLANTÃO
# ============================================================================

TURNOS = {'manha': 'Manhã', 'tarde': 'Tarde', 'noite': 'Noite'}
app.jinja_env.globals['TURNOS'] = TURNOS


def _turno_de_agora(agora=None):
    """Sugestão de turno pela hora do relógio. É só o valor que já vem
    marcado no formulário: quem escreve pode trocar."""
    h = (agora or datetime.now()).hour
    if 7 <= h < 15:
        return 'manha'
    if 15 <= h < 23:
        return 'tarde'
    return 'noite'


def _buscar_plantao(conn, plantao_id):
    return conn.execute('SELECT * FROM plantoes WHERE id = ? AND casa_id = ?',
                        (plantao_id, casa_id_atual())).fetchone()


def _plantao_do_turno(conn, casa):
    """A passagem mais recente da casa, se tiver sido escrita nas últimas 24 h,
    com a marca de quem já confirmou a leitura e se quem está olhando já leu."""
    p = conn.execute("""
        SELECT * FROM plantoes WHERE casa_id = ? AND cancelada_em IS NULL
          AND datetime(criado_em) >= datetime('now', 'localtime', '-1 day')
        ORDER BY datetime(criado_em) DESC LIMIT 1""", (casa,)).fetchone()
    if not p:
        return None, [], False
    leituras = conn.execute('SELECT usuario_id, usuario_nome, lido_em FROM plantao_leituras '
                            'WHERE plantao_id = ? ORDER BY lido_em', (p['id'],)).fetchall()
    eu = session.get('usuario_id')
    return p, leituras, any(l['usuario_id'] == eu for l in leituras)


@app.route('/plantao')
@login_obrigatorio
@apenas_equipe
def listar_plantoes():
    """As passagens de plantão da casa, da mais recente para a mais antiga."""
    with get_db() as conn:
        plantoes = conn.execute("""
            SELECT p.*, (SELECT COUNT(*) FROM plantao_leituras l WHERE l.plantao_id = p.id) AS leituras
            FROM plantoes p WHERE p.casa_id = ?
            ORDER BY p.data_ref DESC, p.criado_em DESC LIMIT 100""", (casa_id_atual(),)).fetchall()
    return render_template('plantoes.html', plantoes=plantoes)


@app.route('/plantao/novo', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('passar_plantao')
def novo_plantao():
    """Escreve a passagem do turno. Nada é deduzido pelo sistema: o texto é o
    que a pessoa escreveu, com o nome dela e a hora."""
    if request.method == 'POST':
        f = request.form
        turno = f.get('turno', '')
        data_ref = f.get('data_ref', '').strip()
        texto = f.get('texto', '').strip()
        pendencias = f.get('pendencias', '').strip()
        v = {'turno': turno, 'data_ref': data_ref, 'texto': texto, 'pendencias': pendencias}
        erro = None
        if turno not in TURNOS:
            erro = 'Escolha o turno.'
        elif not data_ref:
            erro = 'Diga o dia do plantão.'
        elif data_ref > date.today().isoformat():
            erro = 'O dia do plantão não pode estar no futuro.'
        elif len(texto) < 5:
            erro = 'Escreva o que a próxima equipe precisa saber.'
        if erro:
            flash(erro, 'erro')
            return render_template('plantao_form.html', v=v)
        with get_db() as conn:
            cur = conn.execute(
                'INSERT INTO plantoes (casa_id, turno, data_ref, texto, pendencias, '
                'registrado_por_id, registrado_por_nome) VALUES (?,?,?,?,?,?,?)',
                (casa_id_atual(), turno, data_ref, texto, pendencias or None,
                 session.get('usuario_id'), session.get('usuario_nome')))
            registrar_historico(conn, 'passou o plantão', 'plantao', cur.lastrowid, None,
                                detalhe=f'{TURNOS[turno]} de {data_ref}')
            conn.commit()
            novo_id = cur.lastrowid
        flash('Passagem de plantão registrada.', 'sucesso')
        return redirect(url_for('detalhe_plantao', plantao_id=novo_id))
    return render_template('plantao_form.html',
                           v={'turno': _turno_de_agora(), 'data_ref': date.today().isoformat()})


@app.route('/plantao/<int:plantao_id>')
@login_obrigatorio
@apenas_equipe
def detalhe_plantao(plantao_id):
    with get_db() as conn:
        p = _buscar_plantao(conn, plantao_id)
        if not p:
            flash('Passagem de plantão não encontrada.', 'erro')
            return redirect(url_for('listar_plantoes'))
        leituras = conn.execute('SELECT usuario_id, usuario_nome, lido_em FROM plantao_leituras '
                                'WHERE plantao_id = ? ORDER BY lido_em', (plantao_id,)).fetchall()
    eu = session.get('usuario_id')
    return render_template('plantao_detalhe.html', p=p, leituras=leituras,
                           ja_li=any(l['usuario_id'] == eu for l in leituras))


@app.route('/plantao/<int:plantao_id>/li', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def confirmar_leitura_plantao(plantao_id):
    """Guarda que esta conta leu a passagem. Uma vez por pessoa; confirmar de
    novo não muda a hora da primeira leitura."""
    voltar = request.form.get('voltar') or url_for('detalhe_plantao', plantao_id=plantao_id)
    with get_db() as conn:
        p = _buscar_plantao(conn, plantao_id)
        if not p:
            flash('Passagem de plantão não encontrada.', 'erro')
            return redirect(url_for('listar_plantoes'))
        if p['cancelada_em']:
            flash('Esta passagem foi cancelada.', 'erro')
            return redirect(voltar)
        conn.execute('INSERT OR IGNORE INTO plantao_leituras (plantao_id, usuario_id, usuario_nome) '
                     'VALUES (?,?,?)',
                     (plantao_id, session.get('usuario_id'), session.get('usuario_nome')))
        conn.commit()
    flash('Leitura confirmada.', 'sucesso')
    return redirect(voltar)


@app.route('/plantao/<int:plantao_id>/cancelar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@apenas_admin
def cancelar_plantao(plantao_id):
    """Para uma passagem escrita por engano. Não apaga o texto: marca com o
    motivo, porque é registro do cuidado de uma casa cheia de gente."""
    motivo = request.form.get('motivo', '').strip()
    with get_db() as conn:
        p = _buscar_plantao(conn, plantao_id)
        if not p:
            flash('Passagem de plantão não encontrada.', 'erro')
            return redirect(url_for('listar_plantoes'))
        voltar = url_for('detalhe_plantao', plantao_id=plantao_id)
        if not motivo:
            flash('Diga o motivo de cancelar a passagem.', 'erro')
            return redirect(voltar)
        if not p['cancelada_em']:
            registrar_historico(conn, 'cancelou', 'plantao', plantao_id, None,
                                antes=p, detalhe=motivo)
            conn.execute("UPDATE plantoes SET cancelada_em = datetime('now', 'localtime'), "
                         'cancelada_motivo = ? WHERE id = ? AND casa_id = ?',
                         (motivo[:200], plantao_id, casa_id_atual()))
            conn.commit()
    flash('Passagem cancelada. Ela continua na lista, marcada.', 'sucesso')
    return redirect(voltar)


# ============================================================================
# FINANCEIRO — CONTRATO E MENSALIDADE
# ============================================================================

FORMAS_PAGAMENTO = {'pix': 'Pix', 'dinheiro': 'Dinheiro', 'transferencia': 'Transferência',
                    'boleto': 'Boleto', 'cartao': 'Cartão', 'outro': 'Outro'}
app.jinja_env.globals['FORMAS_PAGAMENTO'] = FORMAS_PAGAMENTO


def _centavos(texto):
    """Lê "1.500,00", "1500", "1500.50" e devolve centavos. None quando não dá
    para entender o que foi digitado — o formulário avisa em vez de adivinhar."""
    limpo = re.sub(r'[^0-9,.]', '', texto or '')
    if not limpo:
        return None
    if ',' in limpo:                      # formato brasileiro: ponto é milhar
        limpo = limpo.replace('.', '').replace(',', '.')
    try:
        valor = round(float(limpo) * 100)
    except ValueError:
        return None
    return valor if valor >= 0 else None


def _contrato_vigente(conn, paciente_id):
    return conn.execute(
        'SELECT c.* FROM contratos c JOIN pacientes p ON p.id = c.paciente_id '
        'WHERE c.paciente_id = ? AND p.casa_id = ? AND c.encerrado_em IS NULL',
        (paciente_id, casa_id_atual())).fetchone()


def _buscar_contrato(conn, contrato_id):
    return conn.execute('SELECT * FROM contratos WHERE id = ? AND casa_id = ?',
                        (contrato_id, casa_id_atual())).fetchone()


def _ler_form_contrato():
    """Lê e confere o formulário do contrato. Devolve (dados, erro)."""
    f = request.form
    dados = {
        'responsavel_nome': f.get('responsavel_nome', '').strip(),
        'responsavel_cpf': f.get('responsavel_cpf', '').strip(),
        'responsavel_telefone': f.get('responsavel_telefone', '').strip(),
        'valor_mensal': _centavos(f.get('valor_mensal')),
        'dia_vencimento': f.get('dia_vencimento', '').strip(),
        'data_inicio': f.get('data_inicio', '').strip(),
        'observacoes': f.get('observacoes', '').strip(),
    }
    if not dados['responsavel_nome']:
        return dados, 'Diga quem é o responsável financeiro.'
    if dados['valor_mensal'] is None or dados['valor_mensal'] <= 0:
        return dados, 'Informe o valor da mensalidade, por exemplo 1.500,00.'
    try:
        dia = int(dados['dia_vencimento'])
    except ValueError:
        return dados, 'O dia de vencimento é um número de 1 a 28.'
    if not 1 <= dia <= 28:
        return dados, 'Use um dia de 1 a 28, que existe em todos os meses.'
    dados['dia_vencimento'] = dia
    if not dados['data_inicio']:
        return dados, 'Informe desde quando este contrato vale.'
    if dados['responsavel_cpf']:
        if not cpf_valido(dados['responsavel_cpf']):
            return dados, 'CPF inválido. Confira os números digitados.'
        dados['responsavel_cpf'] = formatar_cpf(dados['responsavel_cpf'])
    return dados, None


@app.route('/financeiro/contratos')
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def listar_contratos():
    """Contratos da casa: quem paga quanto, em que dia, e quem ainda não tem."""
    ver_encerrados = request.args.get('ver') == 'encerrados'
    filtro = 'c.encerrado_em IS NOT NULL' if ver_encerrados else 'c.encerrado_em IS NULL'
    with get_db() as conn:
        contratos = conn.execute(f'''
            SELECT c.*, p.nome AS paciente_nome, p.ativo AS paciente_ativo
            FROM contratos c JOIN pacientes p ON p.id = c.paciente_id
            WHERE c.casa_id = ? AND {filtro}
            ORDER BY p.nome
        ''', (casa_id_atual(),)).fetchall()
        sem_contrato = conn.execute(
            'SELECT p.id, p.nome FROM pacientes p WHERE p.casa_id = ? AND p.ativo = 1 '
            'AND NOT EXISTS (SELECT 1 FROM contratos c WHERE c.paciente_id = p.id '
            'AND c.encerrado_em IS NULL) ORDER BY p.nome',
            (casa_id_atual(),)).fetchall()
    total_mes = sum(c['valor_mensal'] for c in contratos) if not ver_encerrados else 0
    return render_template('financeiro/contratos.html', contratos=contratos,
                           sem_contrato=sem_contrato, total_mes=total_mes,
                           ver_encerrados=ver_encerrados)


@app.route('/paciente/<int:paciente_id>/contrato/novo', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def novo_contrato(paciente_id):
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Residente não encontrado.', 'erro')
            return redirect(url_for('listar_contratos'))
        if _contrato_vigente(conn, paciente_id):
            flash('Este residente já tem um contrato em vigor. Edite ou encerre o atual.', 'erro')
            return redirect(url_for('listar_contratos'))
        if request.method == 'POST':
            dados, erro = _ler_form_contrato()
            if erro:
                flash(erro, 'erro')
                return render_template('financeiro/contrato_form.html', paciente=paciente,
                                       v=request.form, contrato=None)
            cur = conn.execute(
                'INSERT INTO contratos (casa_id, paciente_id, responsavel_nome, responsavel_cpf, '
                'responsavel_telefone, valor_mensal, dia_vencimento, data_inicio, observacoes, '
                'criado_por_id) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (casa_id_atual(), paciente_id, dados['responsavel_nome'],
                 cifrar_sensivel(dados['responsavel_cpf'] or None),
                 dados['responsavel_telefone'] or None, dados['valor_mensal'], dados['dia_vencimento'],
                 dados['data_inicio'], dados['observacoes'] or None, session.get('usuario_id')))
            registrar_historico(conn, 'criou', 'contrato', cur.lastrowid, paciente_id,
                                detalhe=f"mensalidade de R$ {dinheiro(dados['valor_mensal'])}")
            conn.commit()
            flash('Contrato registrado.', 'sucesso')
            return redirect(url_for('listar_contratos'))
    return render_template('financeiro/contrato_form.html', paciente=paciente,
                           v={'data_inicio': date.today().isoformat(), 'dia_vencimento': 10},
                           contrato=None)


@app.route('/financeiro/contrato/<int:contrato_id>/editar', methods=['GET', 'POST'])
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def editar_contrato(contrato_id):
    with get_db() as conn:
        contrato = _buscar_contrato(conn, contrato_id)
        if not contrato:
            flash('Contrato não encontrado.', 'erro')
            return redirect(url_for('listar_contratos'))
        paciente = buscar_paciente_da_casa(conn, contrato['paciente_id'])
        if request.method == 'POST':
            dados, erro = _ler_form_contrato()
            if erro:
                flash(erro, 'erro')
                return render_template('financeiro/contrato_form.html', paciente=paciente,
                                       v=request.form, contrato=contrato)
            registrar_historico(conn, 'alterou', 'contrato', contrato_id, contrato['paciente_id'],
                                antes=contrato,
                                detalhe=f"mensalidade de R$ {dinheiro(dados['valor_mensal'])}")
            conn.execute(
                'UPDATE contratos SET responsavel_nome=?, responsavel_cpf=?, responsavel_telefone=?, '
                'valor_mensal=?, dia_vencimento=?, data_inicio=?, observacoes=? WHERE id=? AND casa_id=?',
                (dados['responsavel_nome'], cifrar_sensivel(dados['responsavel_cpf'] or None),
                 dados['responsavel_telefone'] or None, dados['valor_mensal'], dados['dia_vencimento'],
                 dados['data_inicio'], dados['observacoes'] or None, contrato_id, casa_id_atual()))
            conn.commit()
            flash('Contrato atualizado.', 'sucesso')
            return redirect(url_for('listar_contratos'))
    return render_template('financeiro/contrato_form.html', paciente=paciente,
                           v=contrato, contrato=contrato)


@app.route('/financeiro/contrato/<int:contrato_id>/encerrar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def encerrar_contrato(contrato_id):
    """Encerrar não apaga: o contrato sai da lista em vigor e fica consultável,
    porque o valor cobrado no passado precisa continuar à vista."""
    motivo = request.form.get('motivo', '').strip()
    if not motivo:
        flash('Diga o motivo de encerrar o contrato.', 'erro')
        return redirect(url_for('listar_contratos'))
    with get_db() as conn:
        contrato = _buscar_contrato(conn, contrato_id)
        if not contrato or contrato['encerrado_em']:
            flash('Contrato não encontrado.', 'erro')
            return redirect(url_for('listar_contratos'))
        registrar_historico(conn, 'encerrou', 'contrato', contrato_id, contrato['paciente_id'],
                            antes=contrato, detalhe=motivo)
        conn.execute("UPDATE contratos SET encerrado_em = datetime('now', 'localtime'), "
                     'encerrado_motivo = ? WHERE id = ? AND casa_id = ?',
                     (motivo[:200], contrato_id, casa_id_atual()))
        conn.commit()
    flash('Contrato encerrado. Ele continua na lista de encerrados.', 'sucesso')
    return redirect(url_for('listar_contratos'))


# ============================================================================
# FINANCEIRO — COBRANÇAS DO MÊS E RECEBIMENTOS
# ============================================================================


def _competencia_valida(texto):
    """Aceita só AAAA-MM, o mês a que a mensalidade se refere."""
    if not texto or not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', texto):
        return None
    return texto


def _competencia_atual():
    return date.today().strftime('%Y-%m')


def _rotulo_competencia(competencia):
    ano, mes = competencia.split('-')
    meses = ['janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho',
             'agosto', 'setembro', 'outubro', 'novembro', 'dezembro']
    return f'{meses[int(mes) - 1]} de {ano}'


app.jinja_env.globals['rotulo_competencia'] = _rotulo_competencia


@app.context_processor
def _hoje_para_formularios():
    # Data de hoje para os campos de data já virem preenchidos.
    return {'hoje_iso': date.today().isoformat()}


def _situacao_cobranca(cobranca, recebido):
    """Situação de uma cobrança a partir do que já entrou. Nada é deduzido
    além da soma: uma cobrança sem recebimento é 'aberta', não 'caloteira'."""
    if cobranca['cancelada_em']:
        return 'cancelada'
    if recebido <= 0:
        return 'atrasada' if cobranca['vencimento'] < date.today().isoformat() else 'aberta'
    if recebido >= cobranca['valor']:
        return 'paga'
    return 'parcial'


def _cobrancas_do_mes(conn, competencia):
    """Cobranças da competência, já com o quanto entrou e a situação."""
    linhas = conn.execute("""
        SELECT c.*, p.nome AS paciente_nome,
               COALESCE((SELECT SUM(r.valor) FROM recebimentos r
                         WHERE r.cobranca_id = c.id AND r.estornado_em IS NULL), 0) AS recebido
        FROM cobrancas c JOIN pacientes p ON p.id = c.paciente_id
        WHERE c.casa_id = ? AND c.competencia = ?
        ORDER BY c.vencimento, p.nome
    """, (casa_id_atual(), competencia)).fetchall()
    itens = []
    for linha in linhas:
        item = dict(linha)
        item['situacao'] = _situacao_cobranca(linha, linha['recebido'])
        item['falta'] = max(0, linha['valor'] - linha['recebido'])
        itens.append(item)
    return itens


def _em_atraso(conn, limite=None):
    """Cobranças vencidas que ainda não foram pagas por inteiro, da mais antiga
    para a mais nova. Uma cobrança cancelada não entra."""
    sql = """
        SELECT c.*, p.nome AS paciente_nome, ct.responsavel_nome, ct.responsavel_telefone,
               COALESCE((SELECT SUM(r.valor) FROM recebimentos r
                         WHERE r.cobranca_id = c.id AND r.estornado_em IS NULL), 0) AS recebido
        FROM cobrancas c
        JOIN pacientes p ON p.id = c.paciente_id
        JOIN contratos ct ON ct.id = c.contrato_id
        WHERE c.casa_id = ? AND c.cancelada_em IS NULL AND c.vencimento < ?
        ORDER BY c.vencimento, p.nome
    """
    linhas = conn.execute(sql, (casa_id_atual(), date.today().isoformat())).fetchall()
    atrasadas = []
    for linha in linhas:
        falta = linha['valor'] - linha['recebido']
        if falta <= 0:
            continue
        item = dict(linha)
        item['falta'] = falta
        item['dias'] = (date.today() - date.fromisoformat(linha['vencimento'])).days
        atrasadas.append(item)
    return atrasadas[:limite] if limite else atrasadas


@app.route('/financeiro/atrasos')
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def financeiro_atrasos():
    """Quem está devendo, de quando e quanto. Só o que foi registrado: a tela
    não cobra ninguém sozinha nem marca ninguém como inadimplente no cadastro."""
    with get_db() as conn:
        atrasadas = _em_atraso(conn)
    return render_template('financeiro/atrasos.html', atrasadas=atrasadas,
                           total=sum(i['falta'] for i in atrasadas))


def _buscar_cobranca(conn, cobranca_id):
    return conn.execute('SELECT * FROM cobrancas WHERE id = ? AND casa_id = ?',
                        (cobranca_id, casa_id_atual())).fetchone()


@app.route('/financeiro')
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def financeiro_mes():
    """As cobranças de um mês: quem já pagou, quem falta, quanto entrou."""
    competencia = _competencia_valida(request.args.get('mes')) or _competencia_atual()
    with get_db() as conn:
        itens = _cobrancas_do_mes(conn, competencia)
        contratos_sem_cobranca = conn.execute("""
            SELECT COUNT(*) FROM contratos c WHERE c.casa_id = ? AND c.encerrado_em IS NULL
            AND NOT EXISTS (SELECT 1 FROM cobrancas b WHERE b.contrato_id = c.id
                            AND b.competencia = ?)
        """, (casa_id_atual(), competencia)).fetchone()[0]
    previsto = sum(i['valor'] for i in itens if i['situacao'] != 'cancelada')
    recebido = sum(i['recebido'] for i in itens)
    return render_template('financeiro/mes.html', itens=itens, competencia=competencia,
                           previsto=previsto, recebido=recebido,
                           contratos_sem_cobranca=contratos_sem_cobranca)


@app.route('/financeiro/gerar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def gerar_cobrancas():
    """Cria a cobrança do mês para cada contrato em vigor que ainda não tem.
    Rodar duas vezes não duplica nem altera o que já existe."""
    competencia = _competencia_valida(request.form.get('mes')) or _competencia_atual()
    ano, mes = (int(parte) for parte in competencia.split('-'))
    criadas = 0
    with get_db() as conn:
        contratos = conn.execute(
            'SELECT * FROM contratos WHERE casa_id = ? AND encerrado_em IS NULL '
            "AND data_inicio <= ?", (casa_id_atual(), f'{competencia}-31')).fetchall()
        for contrato in contratos:
            existe = conn.execute(
                'SELECT 1 FROM cobrancas WHERE contrato_id = ? AND competencia = ?',
                (contrato['id'], competencia)).fetchone()
            if existe:
                continue
            vencimento = date(ano, mes, contrato['dia_vencimento']).isoformat()
            conn.execute(
                'INSERT INTO cobrancas (casa_id, contrato_id, paciente_id, competencia, valor, '
                'vencimento, criado_por_id) VALUES (?,?,?,?,?,?,?)',
                (casa_id_atual(), contrato['id'], contrato['paciente_id'], competencia,
                 contrato['valor_mensal'], vencimento, session.get('usuario_id')))
            criadas += 1
        if criadas:
            registrar_historico(conn, 'gerou', 'cobrancas', None, None,
                                detalhe=f'{criadas} cobrança(s) de {_rotulo_competencia(competencia)}')
        conn.commit()
    if criadas:
        flash(f'{criadas} cobrança(s) criada(s) para {_rotulo_competencia(competencia)}.', 'sucesso')
    else:
        flash('Nenhuma cobrança nova: este mês já estava gerado.', 'sucesso')
    return redirect(url_for('financeiro_mes', mes=competencia))


@app.route('/financeiro/cobranca/<int:cobranca_id>/receber', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def registrar_recebimento(cobranca_id):
    """Registra um pagamento. Aceita valor parcial: a cobrança fica 'parcial'
    até somar o total, em vez de o sistema decidir por conta própria."""
    with get_db() as conn:
        cobranca = _buscar_cobranca(conn, cobranca_id)
        if not cobranca:
            flash('Cobrança não encontrada.', 'erro')
            return redirect(url_for('financeiro_mes'))
        voltar = url_for('financeiro_mes', mes=cobranca['competencia'])
        if cobranca['cancelada_em']:
            flash('Esta cobrança foi cancelada.', 'erro')
            return redirect(voltar)
        valor = _centavos(request.form.get('valor'))
        if not valor:
            flash('Informe o valor recebido, por exemplo 1.500,00.', 'erro')
            return redirect(voltar)
        data_recebimento = request.form.get('data_recebimento', '').strip() or date.today().isoformat()
        forma = request.form.get('forma', 'pix')
        if forma not in FORMAS_PAGAMENTO:
            forma = 'outro'
        conn.execute(
            'INSERT INTO recebimentos (casa_id, cobranca_id, valor, data_recebimento, forma, '
            'observacoes, registrado_por_id, registrado_por_nome) VALUES (?,?,?,?,?,?,?,?)',
            (casa_id_atual(), cobranca_id, valor, data_recebimento, forma,
             (request.form.get('observacoes') or '').strip() or None,
             session.get('usuario_id'), session.get('usuario_nome')))
        registrar_historico(conn, 'recebeu', 'cobranca', cobranca_id, cobranca['paciente_id'],
                            detalhe=f'R$ {dinheiro(valor)} em {FORMAS_PAGAMENTO[forma]}')
        conn.commit()
    flash('Recebimento registrado.', 'sucesso')
    return redirect(voltar)


@app.route('/financeiro/recebimento/<int:recebimento_id>/estornar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def estornar_recebimento(recebimento_id):
    """Desfaz um recebimento lançado errado sem apagar a linha: ela fica
    marcada como estornada, com o motivo, e para de contar no total."""
    motivo = request.form.get('motivo', '').strip()
    with get_db() as conn:
        recebimento = conn.execute(
            'SELECT r.*, c.competencia, c.paciente_id FROM recebimentos r '
            'JOIN cobrancas c ON c.id = r.cobranca_id WHERE r.id = ? AND r.casa_id = ?',
            (recebimento_id, casa_id_atual())).fetchone()
        if not recebimento:
            flash('Recebimento não encontrado.', 'erro')
            return redirect(url_for('financeiro_mes'))
        voltar = url_for('financeiro_mes', mes=recebimento['competencia'])
        if not motivo:
            flash('Diga o motivo do estorno.', 'erro')
            return redirect(voltar)
        if recebimento['estornado_em']:
            flash('Este recebimento já estava estornado.', 'erro')
            return redirect(voltar)
        registrar_historico(conn, 'estornou', 'recebimento', recebimento_id,
                            recebimento['paciente_id'], antes=recebimento, detalhe=motivo)
        conn.execute("UPDATE recebimentos SET estornado_em = datetime('now', 'localtime'), "
                     'estorno_motivo = ? WHERE id = ? AND casa_id = ?',
                     (motivo[:200], recebimento_id, casa_id_atual()))
        conn.commit()
    flash('Recebimento estornado. Ele continua no histórico da cobrança.', 'sucesso')
    return redirect(voltar)


@app.route('/financeiro/cobranca/<int:cobranca_id>/cancelar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def cancelar_cobranca(cobranca_id):
    """Cancelar tira a cobrança da conta do mês sem apagá-la."""
    motivo = request.form.get('motivo', '').strip()
    with get_db() as conn:
        cobranca = _buscar_cobranca(conn, cobranca_id)
        if not cobranca:
            flash('Cobrança não encontrada.', 'erro')
            return redirect(url_for('financeiro_mes'))
        voltar = url_for('financeiro_mes', mes=cobranca['competencia'])
        if not motivo:
            flash('Diga o motivo de cancelar a cobrança.', 'erro')
            return redirect(voltar)
        if cobranca['cancelada_em']:
            return redirect(voltar)
        registrar_historico(conn, 'cancelou', 'cobranca', cobranca_id, cobranca['paciente_id'],
                            antes=cobranca, detalhe=motivo)
        conn.execute("UPDATE cobrancas SET cancelada_em = datetime('now', 'localtime'), "
                     'cancelada_motivo = ? WHERE id = ? AND casa_id = ?',
                     (motivo[:200], cobranca_id, casa_id_atual()))
        conn.commit()
    flash('Cobrança cancelada. Ela continua na lista, marcada como cancelada.', 'sucesso')
    return redirect(voltar)


@app.route('/financeiro/cobranca/<int:cobranca_id>')
@login_obrigatorio
@apenas_equipe
@exige('gerir_financeiro')
def detalhe_cobranca(cobranca_id):
    """Uma cobrança e os pagamentos que entraram nela."""
    with get_db() as conn:
        cobranca = conn.execute(
            'SELECT c.*, p.nome AS paciente_nome FROM cobrancas c '
            'JOIN pacientes p ON p.id = c.paciente_id WHERE c.id = ? AND c.casa_id = ?',
            (cobranca_id, casa_id_atual())).fetchone()
        if not cobranca:
            flash('Cobrança não encontrada.', 'erro')
            return redirect(url_for('financeiro_mes'))
        recebimentos = conn.execute(
            'SELECT * FROM recebimentos WHERE cobranca_id = ? ORDER BY data_recebimento, id',
            (cobranca_id,)).fetchall()
    recebido = sum(r['valor'] for r in recebimentos if not r['estornado_em'])
    return render_template('financeiro/cobranca.html', cobranca=cobranca,
                           recebimentos=recebimentos, recebido=recebido,
                           falta=max(0, cobranca['valor'] - recebido),
                           situacao=_situacao_cobranca(cobranca, recebido))


# ============================================================================
# CONDIÇÕES
# ============================================================================

@app.route('/paciente/<int:paciente_id>/condicao/nova', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('editar_ficha_clinica')
def nova_condicao(paciente_id):
    dados = request.form
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        conn.execute('''
            INSERT INTO condicoes (paciente_id, nome, descricao, gravidade, data_diagnostico)
            VALUES (?, ?, ?, ?, ?)
        ''', (
            paciente_id, dados.get('nome'), dados.get('descricao'),
            dados.get('gravidade'), dados.get('data_diagnostico') or None
        ))
    flash('Condição adicionada com sucesso!', 'sucesso')
    return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))


@app.route('/condicao/<int:condicao_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('editar_ficha_clinica')
def excluir_condicao(condicao_id):
    with get_db() as conn:
        cond = _apagar_com_historico(conn, 'condicoes', 'condicao', condicao_id)
        if cond:
            paciente_id = cond['paciente_id']
            flash('Condição removida.', 'sucesso')
            return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))
    return redirect(url_for('index'))


# ============================================================================
# MEDICAMENTOS
# ============================================================================

@app.route('/paciente/<int:paciente_id>/medicamento/novo', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('prescrever_medicamento')
def novo_medicamento(paciente_id):
    dados = request.form
    horarios = request.form.getlist('horarios[]')
    eh_antibiotico = 1 if dados.get('eh_antibiotico') else 0
    data_fim_tratamento = dados.get('data_fim_tratamento') or None
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        cursor = conn.execute('''
            INSERT INTO medicamentos
                (paciente_id, nome, dosagem, via_administracao, instrucoes,
                 eh_antibiotico, data_fim_tratamento)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            paciente_id, dados.get('nome'), dados.get('dosagem'),
            dados.get('via_administracao'), dados.get('instrucoes'),
            eh_antibiotico, data_fim_tratamento if eh_antibiotico else None
        ))
        medicamento_id = cursor.lastrowid
        for h in horarios:
            if h.strip():
                conn.execute(
                    'INSERT INTO horarios_medicamento (medicamento_id, horario) VALUES (?, ?)',
                    (medicamento_id, h)
                )
    flash('Medicamento cadastrado com sucesso!', 'sucesso')
    return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))


@app.route('/medicamento/<int:medicamento_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('prescrever_medicamento')
def excluir_medicamento(medicamento_id):
    with get_db() as conn:
        med = conn.execute('''
            SELECT m.* FROM medicamentos m
            JOIN pacientes p ON m.paciente_id = p.id
            WHERE m.id = ? AND p.casa_id = ?
        ''', (medicamento_id, casa_id_atual())).fetchone()
        if med:
            paciente_id = med['paciente_id']
            conn.execute('UPDATE medicamentos SET ativo = 0 WHERE id = ?', (medicamento_id,))
            registrar_historico(conn, 'suspender', 'medicamento', medicamento_id, paciente_id, med)
            flash('Medicamento removido.', 'sucesso')
            return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))
    return redirect(url_for('index'))


@app.route('/medicamento/<int:medicamento_id>/administrar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def administrar_dose(medicamento_id):
    dados = request.form
    administrado_por = session.get('usuario_nome', dados.get('administrado_por', ''))
    resultado = (dados.get('resultado') or 'dada').strip()
    if resultado not in RESULTADOS_DOSE:
        flash('Escolha o que aconteceu com a dose.', 'erro')
        return redirect(request.referrer or url_for('index'))
    motivo = (dados.get('motivo') or '').strip() or None
    if resultado == 'nao_dada' and motivo not in MOTIVOS_DOSE:
        flash('Para uma dose que não foi administrada, diga o motivo.', 'erro')
        return redirect(request.referrer or url_for('index'))
    if resultado == 'dada':
        motivo = None
    with get_db() as conn:
        med = conn.execute('''
            SELECT m.paciente_id FROM medicamentos m
            JOIN pacientes p ON m.paciente_id = p.id
            WHERE m.id = ? AND p.casa_id = ?
        ''', (medicamento_id, casa_id_atual())).fetchone()
        if not med:
            flash('Medicamento não encontrado.', 'erro')
            return redirect(url_for('index'))
        conn.execute('''
            INSERT INTO doses_administradas
                (medicamento_id, horario_previsto, administrado_por, observacoes,
                 resultado, motivo, registrado_por_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            medicamento_id,
            normalizar_horario_previsto(dados.get('horario_previsto')),
            administrado_por, dados.get('observacoes'),
            resultado, motivo, session.get('usuario_id')
        ))
    if resultado == 'dada':
        flash(f'Dose registrada por {administrado_por}!', 'sucesso')
    else:
        complemento = f' · {MOTIVOS_DOSE[motivo]}' if motivo in MOTIVOS_DOSE else ''
        flash(f'{RESULTADOS_DOSE[resultado]} · registrado por {administrado_por}{complemento}.', 'sucesso')
    return redirect(request.referrer or url_for('detalhe_paciente', paciente_id=med['paciente_id']))


# ============================================================================
# FICHA PSICOLÓGICA
# ============================================================================

@app.route('/paciente/<int:paciente_id>/psicologico/salvar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('editar_ficha_clinica')
def salvar_psicologico(paciente_id):
    dados = request.form
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        existente = conn.execute(
            'SELECT id, diagnosticos_mentais, medicacao_psiquiatrica FROM ficha_psicologica '
            'WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()
        # Diagnósticos e medicação psiquiátrica saíram do formulário: as doenças ficam
        # em Condições e os remédios em Medicamentos. O que já estava escrito é mantido.
        def _preservado(campo):
            if campo in dados:
                return dados.get(campo)
            return existente[campo] if existente else None
        diagnosticos = _preservado('diagnosticos_mentais')
        medicacao = _preservado('medicacao_psiquiatrica')
        if existente:
            conn.execute('''
                UPDATE ficha_psicologica SET
                    antecedentes = ?, diagnosticos_mentais = ?,
                    medicacao_psiquiatrica = ?, comportamento = ?,
                    observacoes = ?, atualizado_em = datetime('now')
                WHERE paciente_id = ?
            ''', (
                dados.get('antecedentes'), diagnosticos,
                medicacao, dados.get('comportamento'),
                dados.get('observacoes'), paciente_id
            ))
        else:
            conn.execute('''
                INSERT INTO ficha_psicologica
                    (paciente_id, antecedentes, diagnosticos_mentais,
                     medicacao_psiquiatrica, comportamento, observacoes)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (
                paciente_id, dados.get('antecedentes'), diagnosticos,
                medicacao, dados.get('comportamento'),
                dados.get('observacoes')
            ))
    flash('Ficha psicológica salva com sucesso!', 'sucesso')
    return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))


# Texto solto que duplica uma lista real. A equipe decide quando mover: o sistema
# não converte nada sozinho, para não inventar diagnóstico de ninguém.
CAMPOS_ANTIGOS = {
    'comorbidades': ('comorbidades_dieta', 'comorbidades', 'Comorbidades'),
    'diagnosticos_mentais': ('ficha_psicologica', 'diagnosticos_mentais', 'Diagnósticos'),
}


def _texto_para_itens(texto):
    """Quebra "Obesidade, Osteoporose; Diabetes" em três itens."""
    return [parte.strip() for parte in re.split(r'[;\n,]+', texto or '') if parte.strip()]


@app.route('/paciente/<int:paciente_id>/condicoes/importar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('editar_ficha_clinica')
def importar_condicoes(paciente_id):
    """Vira cada item da anotação antiga em uma condição e limpa o texto solto."""
    origem = request.form.get('origem', '')
    if origem not in CAMPOS_ANTIGOS:
        flash('Não sei de onde mover esse texto.', 'erro')
        return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))
    tabela, coluna, rotulo = CAMPOS_ANTIGOS[origem]
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        linha = conn.execute(
            f'SELECT {coluna} AS texto FROM {tabela} WHERE paciente_id = ?', (paciente_id,)).fetchone()
        itens = _texto_para_itens(linha['texto'] if linha else '')
        if not itens:
            flash('Não há nada para mover.', 'erro')
            return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))
        existentes = {
            _norm(r['nome']) for r in conn.execute(
                'SELECT nome FROM condicoes WHERE paciente_id = ?', (paciente_id,)).fetchall()}
        criadas = 0
        for item in itens:
            if _norm(item) in existentes:
                continue
            conn.execute(
                'INSERT INTO condicoes (paciente_id, nome, descricao) VALUES (?, ?, ?)',
                (paciente_id, item[:120], f'Veio de {rotulo} do cadastro antigo.'))
            existentes.add(_norm(item))
            criadas += 1
        registrar_historico(conn, 'mover', 'condicao', None, paciente_id,
                            {coluna: linha['texto']},
                            f'{criadas} condição(ões) criada(s) a partir de {rotulo}')
        conn.execute(f'UPDATE {tabela} SET {coluna} = NULL WHERE paciente_id = ?', (paciente_id,))
    if criadas:
        flash(f'{criadas} condição(ões) criada(s). O texto antigo saiu da ficha.', 'sucesso')
    else:
        flash('Essas condições já estavam cadastradas. O texto antigo saiu da ficha.', 'sucesso')
    return redirect(url_for('detalhe_paciente', paciente_id=paciente_id) + '#condicoes')


@app.route('/paciente/<int:paciente_id>/profissional/novo', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('cadastrar_residente')
def novo_profissional(paciente_id):
    dados = request.form
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        conn.execute('''
            INSERT INTO profissionais_consultados
                (paciente_id, nome, especialidade, data_consulta, observacoes)
            VALUES (?, ?, ?, ?, ?)
        ''', (
            paciente_id, dados.get('nome'), dados.get('especialidade'),
            dados.get('data_consulta') or None, dados.get('observacoes')
        ))
    flash('Profissional adicionado!', 'sucesso')
    return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))


@app.route('/profissional/<int:prof_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('cadastrar_residente')
def excluir_profissional(prof_id):
    with get_db() as conn:
        prof = _apagar_com_historico(conn, 'profissionais_consultados', 'profissional', prof_id)
        if prof:
            flash('Profissional removido.', 'sucesso')
            return redirect(url_for('detalhe_paciente', paciente_id=prof['paciente_id']))
    return redirect(url_for('index'))


# ============================================================================
# COMORBIDADES E DIETA
# ============================================================================

@app.route('/paciente/<int:paciente_id>/dieta/salvar', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('editar_ficha_clinica')
def salvar_dieta(paciente_id):
    dados = request.form
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        existente = conn.execute(
            'SELECT id, comorbidades FROM comorbidades_dieta WHERE paciente_id = ?', (paciente_id,)
        ).fetchone()
        # O formulário não pede mais comorbidades (as doenças ficam em Condições).
        # Quando o campo não vem, o texto antigo continua guardado.
        comorbidades = dados.get('comorbidades') if 'comorbidades' in dados \
            else (existente['comorbidades'] if existente else None)
        if existente:
            conn.execute('''
                UPDATE comorbidades_dieta SET
                    peso = ?, altura = ?, comorbidades = ?,
                    restricoes_alimentares = ?, dieta_especifica = ?,
                    consistencia_alimento = ?, alergias_alimentares = ?,
                    observacoes_nutricao = ?, atualizado_em = datetime('now')
                WHERE paciente_id = ?
            ''', (
                dados.get('peso') or None, dados.get('altura') or None,
                comorbidades, dados.get('restricoes_alimentares'),
                dados.get('dieta_especifica'), dados.get('consistencia_alimento'),
                dados.get('alergias_alimentares'), dados.get('observacoes_nutricao'),
                paciente_id
            ))
        else:
            conn.execute('''
                INSERT INTO comorbidades_dieta
                    (paciente_id, peso, altura, comorbidades, restricoes_alimentares,
                     dieta_especifica, consistencia_alimento,
                     alergias_alimentares, observacoes_nutricao)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                paciente_id, dados.get('peso') or None, dados.get('altura') or None,
                comorbidades, dados.get('restricoes_alimentares'),
                dados.get('dieta_especifica'), dados.get('consistencia_alimento'),
                dados.get('alergias_alimentares'), dados.get('observacoes_nutricao')
            ))
    flash('Informações de dieta salvas com sucesso!', 'sucesso')
    return redirect(url_for('detalhe_paciente', paciente_id=paciente_id))


# ============================================================================
# EVOLUÇÃO MÉDICA
# ============================================================================

@app.route('/paciente/<int:paciente_id>/evolucoes')
@login_obrigatorio
@apenas_equipe
def listar_evolucoes(paciente_id):
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        evolucoes = conn.execute(
            'SELECT * FROM evolucoes_medicas WHERE paciente_id = ? ORDER BY data_evolucao DESC, id DESC',
            (paciente_id,)
        ).fetchall()
    return render_template('evolucoes.html', paciente=dict(paciente), evolucoes=evolucoes,
                           hoje=date.today().isoformat())


@app.route('/paciente/<int:paciente_id>/evolucao/nova', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def nova_evolucao(paciente_id):
    dados = request.form
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        conn.execute('''
            INSERT INTO evolucoes_medicas
                (paciente_id, data_evolucao, profissional, especialidade, descricao,
                 conta_id, conta_nome)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            paciente_id, dados.get('data_evolucao') or date.today().isoformat(),
            dados.get('profissional') or session.get('usuario_nome', ''),
            dados.get('especialidade'), dados.get('descricao'),
            session.get('usuario_id'), session.get('usuario_nome', '')
        ))
    flash('Evolução médica registrada com sucesso!', 'sucesso')
    return redirect(url_for('listar_evolucoes', paciente_id=paciente_id))


@app.route('/evolucao/<int:evolucao_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def excluir_evolucao(evolucao_id):
    with get_db() as conn:
        evolucao = _apagar_com_historico(conn, 'evolucoes_medicas', 'evolucao', evolucao_id)
        if evolucao:
            flash('Registro de evolução removido.', 'sucesso')
            return redirect(url_for('listar_evolucoes', paciente_id=evolucao['paciente_id']))
    return redirect(url_for('index'))


# ============================================================================
# VISITAS
# ============================================================================

@app.route('/paciente/<int:paciente_id>/visitas')
@login_obrigatorio
@apenas_equipe
def listar_visitas(paciente_id):
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        visitas = conn.execute(
            'SELECT * FROM visitas WHERE paciente_id = ? ORDER BY data_visita DESC, hora_entrada DESC',
            (paciente_id,)
        ).fetchall()
    return render_template('visitas.html', paciente=dict(paciente), visitas=visitas,
                           hoje=date.today().isoformat())


@app.route('/paciente/<int:paciente_id>/visita/nova', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def nova_visita(paciente_id):
    dados = request.form
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        conn.execute('''
            INSERT INTO visitas
                (paciente_id, visitante_nome, visitante_parentesco,
                 data_visita, hora_entrada, hora_saida, observacoes, registrado_por,
                 conta_id, conta_nome)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            paciente_id, dados.get('visitante_nome'), dados.get('visitante_parentesco'),
            dados.get('data_visita'), dados.get('hora_entrada') or None,
            dados.get('hora_saida') or None, dados.get('observacoes'),
            session.get('usuario_nome', ''),
            session.get('usuario_id'), session.get('usuario_nome', '')
        ))
    flash('Visita registrada com sucesso!', 'sucesso')
    return redirect(url_for('listar_visitas', paciente_id=paciente_id))


@app.route('/visita/<int:visita_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def excluir_visita(visita_id):
    with get_db() as conn:
        visita = _apagar_com_historico(conn, 'visitas', 'visita', visita_id)
        if visita:
            flash('Visita removida.', 'sucesso')
            return redirect(url_for('listar_visitas', paciente_id=visita['paciente_id']))
    return redirect(url_for('index'))


# ============================================================================
# EXAMES
# ============================================================================

@app.route('/paciente/<int:paciente_id>/exames')
@login_obrigatorio
@apenas_equipe
def listar_exames(paciente_id):
    with get_db() as conn:
        paciente = buscar_paciente_da_casa(conn, paciente_id)
        if not paciente:
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))
        exames = conn.execute(
            'SELECT * FROM exames WHERE paciente_id = ? ORDER BY data_exame DESC',
            (paciente_id,)
        ).fetchall()
    return render_template('exames.html', paciente=dict(paciente), exames=exames)


@app.route('/paciente/<int:paciente_id>/exame/novo', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('registrar_exame')
def novo_exame(paciente_id):
    dados = request.form
    with get_db() as conn:
        if not buscar_paciente_da_casa(conn, paciente_id):
            flash('Paciente não encontrado.', 'erro')
            return redirect(url_for('index'))

    arquivo = request.files.get('arquivo')
    if arquivo and arquivo.filename and not extensao_permitida(arquivo.filename):
        flash('Formato de arquivo não permitido. Use PDF, JPG, PNG ou WEBP.', 'erro')
        return redirect(url_for('listar_exames', paciente_id=paciente_id))
    arquivo_nome = salvar_arquivo_exame(arquivo)

    with get_db() as conn:
        conn.execute('''
            INSERT INTO exames
                (paciente_id, tipo_exame, data_exame, laboratorio,
                 medico_solicitante, resultado, valores_referencia, arquivo_nome, observacoes,
                 observacao_familia)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            paciente_id, dados.get('tipo_exame'), dados.get('data_exame'),
            dados.get('laboratorio'), dados.get('medico_solicitante'),
            dados.get('resultado'), dados.get('valores_referencia'),
            arquivo_nome, dados.get('observacoes'),
            (dados.get('observacao_familia') or '').strip() or None
        ))
    flash('Exame registrado com sucesso!', 'sucesso')
    return redirect(url_for('listar_exames', paciente_id=paciente_id))


@app.route('/exame/<int:exame_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_equipe
@exige('registrar_exame')
def excluir_exame(exame_id):
    with get_db() as conn:
        # O arquivo do exame fica guardado na pasta protegida (ninguém o abre sem
        # a linha do exame); a cópia no histórico diz qual era, caso precise voltar.
        exame = _apagar_com_historico(conn, 'exames', 'exame', exame_id)
        if exame:
            flash('Exame removido.', 'sucesso')
            return redirect(url_for('listar_exames', paciente_id=exame['paciente_id']))
    return redirect(url_for('index'))


@app.route('/exame/arquivo/<nome_arquivo>')
@login_obrigatorio
def servir_exame(nome_arquivo):
    """Serve arquivos de exame apenas para usuários autenticados com acesso ao paciente."""
    perfil = session.get('usuario_perfil')
    with get_db() as conn:
        if perfil == 'responsavel':
            # Responsável só acessa exames do seu próprio paciente vinculado
            paciente_id = session.get('paciente_id')
            exame = conn.execute(
                'SELECT e.id FROM exames e WHERE e.arquivo_nome = ? AND e.paciente_id = ?',
                (nome_arquivo, paciente_id)
            ).fetchone() if responsavel_verificado(conn, session.get('usuario_id')) else None
        else:
            # Equipe e superadmin: restringe à casa
            exame = conn.execute('''
                SELECT e.id FROM exames e
                JOIN pacientes p ON e.paciente_id = p.id
                WHERE e.arquivo_nome = ? AND p.casa_id = ?
            ''', (nome_arquivo, casa_id_atual())).fetchone()

    if not exame:
        log.warning('acesso_negado_exame', extra={'gc_action': 'servir_exame',
                    'gc_arquivo': nome_arquivo, 'gc_user_id': session.get('usuario_id')})
        return 'Acesso negado.', 403

    return send_from_directory(UPLOAD_FOLDER, nome_arquivo)


# ============================================================================
# REPOSITÓRIO DE IDENTIDADE (foto do documento + foto do rosto)
# ============================================================================
# A análise automática (CPF, OCR, comparação facial) roda localmente e só
# SINALIZA. Quem aprova ou recusa é sempre o administrador da casa.

TERMO_BIOMETRIA = (
    'Autorizo a instituição a guardar uma foto do meu documento de identidade e uma '
    'foto do meu rosto, e a compará-las de forma automática neste servidor, apenas para '
    'confirmar minha identidade no cadastro. As fotos não são enviadas a outras empresas, '
    'só a administração da casa vê o documento, e posso pedir a exclusão a qualquer momento.'
)

ROTULOS_RESULTADO_FACIAL = {
    'compativel': 'Rostos compatíveis',
    'inconclusivo': 'Inconclusivo',
    'incompativel': 'Rostos não conferem',
    'sem_rosto_documento': 'Nenhum rosto no documento',
    'sem_rosto_selfie': 'Nenhum rosto na foto',
    'indisponivel': 'Comparação indisponível',
    'erro': 'Falha ao analisar',
}
app.jinja_env.globals['ROTULOS_RESULTADO_FACIAL'] = ROTULOS_RESULTADO_FACIAL
app.jinja_env.globals['TERMO_BIOMETRIA'] = TERMO_BIOMETRIA
app.jinja_env.tests['atencao_identidade'] = lambda v: vid.precisa_atencao(dict(v))


def salvar_foto_identidade(arquivo):
    """Salva uma foto (JPG, PNG ou WEBP) com nome aleatório. Devolve o nome ou None."""
    if not arquivo or not arquivo.filename or '.' not in arquivo.filename:
        return None
    ext = arquivo.filename.rsplit('.', 1)[1].lower()
    if ext not in EXTENSOES_FOTO:
        return None
    cabecalho = arquivo.read(12)
    arquivo.seek(0)
    eh_imagem = (cabecalho.startswith(b'\x89PNG') or cabecalho.startswith(b'\xff\xd8\xff')
                 or (cabecalho.startswith(b'RIFF') and cabecalho[8:12] == b'WEBP'))
    if not eh_imagem:
        log.warning('upload_identidade_invalido', extra={'gc_action': 'upload_identidade',
                    'gc_user_id': session.get('usuario_id')})
        return None
    nome = f'{uuid.uuid4().hex}.{"jpg" if ext == "jpeg" else ext}'
    arquivo.save(os.path.join(IDENTIDADE_FOLDER, nome))
    return nome


def _apagar_arquivos_identidade(*nomes):
    for nome in nomes:
        if not nome:
            continue
        caminho = os.path.join(IDENTIDADE_FOLDER, os.path.basename(nome))
        if os.path.isfile(caminho):
            os.remove(caminho)


def _registrar_acesso_identidade(conn, verificacao_id, acao, detalhe=None):
    conn.execute(
        'INSERT INTO acessos_identidade (casa_id, usuario_id, verificacao_id, acao, detalhe, ip) '
        'VALUES (?, ?, ?, ?, ?, ?)',
        (casa_id_atual(), session.get('usuario_id'), verificacao_id, acao, detalhe,
         request.remote_addr)
    )


def _pessoa_da_casa(conn, tipo_pessoa, pessoa_id):
    """Nome e CPF de um idoso ou responsável da casa atual (None se não for da casa)."""
    if tipo_pessoa == 'paciente':
        row = conn.execute(
            'SELECT id, nome, cpf, contato_emergencia_nome, contato_emergencia_parentesco '
            'FROM pacientes WHERE id = ? AND casa_id = ? AND ativo = 1',
            (pessoa_id, casa_id_atual())).fetchone()
    elif tipo_pessoa == 'responsavel':
        row = conn.execute(
            "SELECT id, nome, cpf, paciente_id FROM usuarios "
            "WHERE id = ? AND casa_id = ? AND perfil = 'responsavel' AND excluido_em IS NULL",
            (pessoa_id, casa_id_atual())).fetchone()
    else:
        return None
    return dict(row) if row else None


def _consentimento_ativo(conn, tipo_pessoa, pessoa_id):
    return conn.execute(
        'SELECT * FROM consentimentos_biometria WHERE casa_id = ? AND tipo_pessoa = ? '
        'AND pessoa_id = ? AND revogado_em IS NULL ORDER BY id DESC LIMIT 1',
        (casa_id_atual(), tipo_pessoa, pessoa_id)).fetchone()


def _criar_verificacao(conn, tipo_pessoa, pessoa, consentimento_id,
                       foto_documento, foto_rosto, presencial):
    """Roda a análise local e grava a verificação como 'pendente'."""
    analise = vid.analisar(os.path.join(IDENTIDADE_FOLDER, foto_documento),
                           os.path.join(IDENTIDADE_FOLDER, foto_rosto),
                           pessoa.get('cpf'))
    cur = conn.execute('''
        INSERT INTO verificacoes_identidade
            (casa_id, tipo_pessoa, pessoa_id, consentimento_id, foto_documento, foto_rosto,
             rosto_presencial, cpf_cadastro, cpf_cadastro_valido, cpf_documento,
             cpf_ocr_status, cpf_confere, resultado_facial, distancia_facial, motor, enviado_por)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (casa_id_atual(), tipo_pessoa, pessoa['id'], consentimento_id, foto_documento,
          foto_rosto, 1 if presencial else 0, cifrar_sensivel(pessoa.get('cpf')),
          analise['cpf_cadastro_valido'], cifrar_sensivel(analise['cpf_documento']),
          analise['cpf_ocr_status'],
          analise['cpf_confere'], analise['resultado_facial'], analise['distancia_facial'],
          analise['motor'], session.get('usuario_id')))
    verificacao_id = cur.lastrowid
    _registrar_acesso_identidade(conn, verificacao_id, 'enviar',
                                 f"{tipo_pessoa}:{pessoa['id']} facial={analise['resultado_facial']}")
    log.info('verificacao_identidade_enviada', extra={'gc_action': 'verificacao_enviar',
             'gc_user_id': session.get('usuario_id'), 'gc_casa_id': casa_id_atual()})
    return verificacao_id


def _receber_envio(conn, tipo_pessoa, pessoa, consentido_por_nome, relacao, presencial):
    """Valida e salva as duas fotos, registra o consentimento e cria a verificação.
    Devolve (verificacao_id, None) ou (None, mensagem_de_erro)."""
    arq_doc = request.files.get('foto_documento')
    arq_rosto = request.files.get('foto_rosto')
    if not arq_doc or not arq_doc.filename or not arq_rosto or not arq_rosto.filename:
        return None, 'Envie a foto do documento e a foto do rosto.'
    if request.form.get('aceite_termo') != 'sim':
        return None, 'É preciso registrar o consentimento antes de enviar as fotos.'
    if not consentido_por_nome or not relacao:
        return None, 'Informe quem deu o consentimento e a relação com a pessoa.'
    foto_documento = salvar_foto_identidade(arq_doc)
    foto_rosto = salvar_foto_identidade(arq_rosto)
    if not foto_documento or not foto_rosto:
        _apagar_arquivos_identidade(foto_documento, foto_rosto)
        return None, 'As fotos precisam ser imagens JPG, PNG ou WEBP.'

    consentimento = _consentimento_ativo(conn, tipo_pessoa, pessoa['id'])
    if consentimento:
        consentimento_id = consentimento['id']
    else:
        consentimento_id = conn.execute('''
            INSERT INTO consentimentos_biometria
                (casa_id, tipo_pessoa, pessoa_id, consentido_por_nome, relacao,
                 versao_termo, coletado_por)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (casa_id_atual(), tipo_pessoa, pessoa['id'], consentido_por_nome[:120],
              relacao[:60], VERSAO_TERMO_BIOMETRIA, session.get('usuario_id'))).lastrowid
    try:
        verificacao_id = _criar_verificacao(conn, tipo_pessoa, pessoa, consentimento_id,
                                            foto_documento, foto_rosto, presencial)
    except Exception:
        _apagar_arquivos_identidade(foto_documento, foto_rosto)
        raise
    return verificacao_id, None


def responsavel_verificado(conn, usuario_id):
    """True se a decisão mais recente da casa sobre este responsável foi 'aprovado'.
    Envio novo pendente não tira o acesso de quem já foi aprovado; uma recusa tira."""
    ultima = conn.execute(
        "SELECT status FROM verificacoes_identidade WHERE casa_id = ? AND "
        "tipo_pessoa = 'responsavel' AND pessoa_id = ? AND status != 'pendente' "
        "ORDER BY revisado_em DESC, id DESC LIMIT 1",
        (casa_id_atual(), usuario_id)).fetchone()
    return bool(ultima and ultima['status'] == 'aprovado')


def _verificacoes_da_pessoa(conn, tipo_pessoa, pessoa_id):
    return conn.execute(
        'SELECT * FROM verificacoes_identidade WHERE casa_id = ? AND tipo_pessoa = ? '
        'AND pessoa_id = ? ORDER BY id DESC',
        (casa_id_atual(), tipo_pessoa, pessoa_id)).fetchall()


def foto_rosto_paciente(conn, paciente_id):
    """Verificação cujo rosto aparece no topo da ficha: a aprovada mais recente,
    ou, se não houver, a pendente mais recente. Recusadas nunca aparecem."""
    return conn.execute('''
        SELECT id, status FROM verificacoes_identidade
        WHERE casa_id = ? AND tipo_pessoa = 'paciente' AND pessoa_id = ?
          AND status IN ('aprovado', 'pendente')
        ORDER BY (status = 'aprovado') DESC, id DESC LIMIT 1
    ''', (casa_id_atual(), paciente_id)).fetchone()


def apagar_verificacoes_da_pessoa(conn, tipo_pessoa, pessoa_id):
    for v in _verificacoes_da_pessoa(conn, tipo_pessoa, pessoa_id):
        _apagar_arquivos_identidade(v['foto_documento'], v['foto_rosto'])
        _registrar_acesso_identidade(conn, v['id'], 'excluir', 'exclusao_da_pessoa')
    conn.execute('DELETE FROM verificacoes_identidade WHERE casa_id = ? AND tipo_pessoa = ? '
                 'AND pessoa_id = ?', (casa_id_atual(), tipo_pessoa, pessoa_id))
    conn.execute('UPDATE consentimentos_biometria SET revogado_em = datetime(\'now\', \'localtime\') '
                 'WHERE casa_id = ? AND tipo_pessoa = ? AND pessoa_id = ? AND revogado_em IS NULL',
                 (casa_id_atual(), tipo_pessoa, pessoa_id))


@app.route('/repositorio')
@login_obrigatorio
@apenas_admin
def repositorio():
    filtro_status = request.args.get('status', 'pendente')
    if filtro_status not in ('pendente', 'aprovado', 'recusado', 'todos'):
        filtro_status = 'pendente'
    filtro_tipo = request.args.get('tipo', '')
    if filtro_tipo not in ('paciente', 'responsavel'):
        filtro_tipo = ''
    sql = '''
        SELECT v.*, COALESCE(p.nome, u.nome) AS pessoa_nome,
               pv.nome AS idoso_do_responsavel
        FROM verificacoes_identidade v
        LEFT JOIN pacientes p ON v.tipo_pessoa = 'paciente' AND p.id = v.pessoa_id
        LEFT JOIN usuarios u ON v.tipo_pessoa = 'responsavel' AND u.id = v.pessoa_id
        LEFT JOIN pacientes pv ON pv.id = u.paciente_id
        WHERE v.casa_id = ?
    '''
    params = [casa_id_atual()]
    if filtro_status != 'todos':
        sql += ' AND v.status = ?'
        params.append(filtro_status)
    if filtro_tipo:
        sql += ' AND v.tipo_pessoa = ?'
        params.append(filtro_tipo)
    sql += ' ORDER BY v.id DESC'
    with get_db() as conn:
        verificacoes = conn.execute(sql, params).fetchall()
        contagem = {r['status']: r['total'] for r in conn.execute(
            'SELECT status, COUNT(*) AS total FROM verificacoes_identidade '
            'WHERE casa_id = ? GROUP BY status', (casa_id_atual(),))}
        pacientes = conn.execute(
            'SELECT id, nome, contato_emergencia_nome, contato_emergencia_parentesco '
            'FROM pacientes WHERE casa_id = ? AND ativo = 1 ORDER BY nome',
            (casa_id_atual(),)).fetchall()
        responsaveis = conn.execute(
            "SELECT u.id, u.nome, p.nome AS paciente_nome FROM usuarios u "
            "LEFT JOIN pacientes p ON p.id = u.paciente_id "
            "WHERE u.casa_id = ? AND u.perfil = 'responsavel' AND u.excluido_em IS NULL "
            "ORDER BY u.nome",
            (casa_id_atual(),)).fetchall()
    return render_template(
        'repositorio.html', verificacoes=verificacoes, contagem=contagem,
        filtro_status=filtro_status, filtro_tipo=filtro_tipo,
        pacientes=pacientes, responsaveis=responsaveis,
        motor_facial_ok=vid.motor_facial().disponivel(),
        motor_ocr_ok=vid.motor_ocr().disponivel(),
        pre_tipo=request.args.get('novo_tipo', ''), pre_id=request.args.get('novo_id', ''))


@app.route('/repositorio/nova', methods=['POST'])
@login_obrigatorio
@apenas_admin
def repositorio_nova():
    # Campo único "pessoa" no formato "paciente:12" ou "responsavel:7".
    tipo_pessoa, _, id_texto = (request.form.get('pessoa') or '').partition(':')
    pessoa_id = int(id_texto) if id_texto.isdigit() else None
    with get_db() as conn:
        pessoa = _pessoa_da_casa(conn, tipo_pessoa, pessoa_id) if pessoa_id else None
        if not pessoa:
            flash('Escolha um idoso ou responsável desta casa.', 'erro')
            return redirect(url_for('repositorio'))
        verificacao_id, erro = _receber_envio(
            conn, tipo_pessoa, pessoa,
            (request.form.get('consentido_por_nome') or '').strip(),
            (request.form.get('relacao') or '').strip(),
            presencial=request.form.get('rosto_presencial') == 'sim')
    if erro:
        flash(erro, 'erro')
        return redirect(url_for('repositorio'))
    flash('Fotos recebidas. Confira a análise e decida.', 'sucesso')
    return redirect(url_for('repositorio_detalhe', verificacao_id=verificacao_id))


@app.route('/repositorio/<int:verificacao_id>')
@login_obrigatorio
@apenas_admin
def repositorio_detalhe(verificacao_id):
    with get_db() as conn:
        v = conn.execute('SELECT * FROM verificacoes_identidade WHERE id = ? AND casa_id = ?',
                         (verificacao_id, casa_id_atual())).fetchone()
        if not v:
            flash('Verificação não encontrada.', 'erro')
            return redirect(url_for('repositorio'))
        pessoa = _pessoa_da_casa(conn, v['tipo_pessoa'], v['pessoa_id']) or {}
        consentimento = conn.execute(
            'SELECT c.*, u.nome AS coletado_por_nome FROM consentimentos_biometria c '
            'LEFT JOIN usuarios u ON u.id = c.coletado_por WHERE c.id = ?',
            (v['consentimento_id'],)).fetchone()
        nomes = {r['id']: r['nome'] for r in conn.execute(
            'SELECT id, nome FROM usuarios WHERE id IN (?, ?)',
            (v['enviado_por'], v['revisado_por']))}
        acessos = conn.execute(
            'SELECT a.*, u.nome AS usuario_nome FROM acessos_identidade a '
            'LEFT JOIN usuarios u ON u.id = a.usuario_id '
            'WHERE a.verificacao_id = ? AND a.casa_id = ? ORDER BY a.id DESC LIMIT 30',
            (verificacao_id, casa_id_atual())).fetchall()
        _registrar_acesso_identidade(conn, verificacao_id, 'abrir_detalhe')
    return render_template('repositorio_detalhe.html', v=v, pessoa=pessoa,
                           consentimento=consentimento, nomes=nomes, acessos=acessos,
                           atencao=vid.precisa_atencao(dict(v)))


@app.route('/repositorio/<int:verificacao_id>/decidir', methods=['POST'])
@login_obrigatorio
@apenas_admin
def repositorio_decidir(verificacao_id):
    decisao = request.form.get('decisao')
    motivo = (request.form.get('motivo') or '').strip()[:500]
    if decisao not in ('aprovado', 'recusado'):
        flash('Escolha aprovar ou recusar.', 'erro')
        return redirect(url_for('repositorio_detalhe', verificacao_id=verificacao_id))
    with get_db() as conn:
        v = conn.execute('SELECT * FROM verificacoes_identidade WHERE id = ? AND casa_id = ?',
                         (verificacao_id, casa_id_atual())).fetchone()
        if not v:
            flash('Verificação não encontrada.', 'erro')
            return redirect(url_for('repositorio'))
        if not motivo and (decisao == 'recusado' or vid.precisa_atencao(dict(v))):
            flash('Escreva o motivo: ele é obrigatório para recusar e para aprovar '
                  'quando a análise automática apontou divergência.', 'erro')
            return redirect(url_for('repositorio_detalhe', verificacao_id=verificacao_id))
        conn.execute('''
            UPDATE verificacoes_identidade
            SET status = ?, motivo = ?, revisado_por = ?, revisado_em = datetime('now', 'localtime')
            WHERE id = ?
        ''', (decisao, motivo or None, session.get('usuario_id'), verificacao_id))
        _registrar_acesso_identidade(conn, verificacao_id, decisao, motivo or None)
    log.info('verificacao_identidade_decidida', extra={'gc_action': 'verificacao_decidir',
             'gc_user_id': session.get('usuario_id'), 'gc_decisao': decisao})
    flash('Verificação aprovada.' if decisao == 'aprovado' else 'Verificação recusada.', 'sucesso')
    return redirect(url_for('repositorio'))


@app.route('/repositorio/<int:verificacao_id>/excluir', methods=['POST'])
@login_obrigatorio
@apenas_admin
def repositorio_excluir(verificacao_id):
    with get_db() as conn:
        v = conn.execute('SELECT * FROM verificacoes_identidade WHERE id = ? AND casa_id = ?',
                         (verificacao_id, casa_id_atual())).fetchone()
        if v:
            conn.execute('DELETE FROM verificacoes_identidade WHERE id = ?', (verificacao_id,))
            _apagar_arquivos_identidade(v['foto_documento'], v['foto_rosto'])
            _registrar_acesso_identidade(conn, verificacao_id, 'excluir')
            flash('Fotos e verificação excluídas.', 'sucesso')
    return redirect(url_for('repositorio'))


@app.route('/identidade/arquivo/<int:verificacao_id>/<tipo>')
@login_obrigatorio
def servir_identidade(verificacao_id, tipo):
    """Única porta de saída das fotos. Regras:
    - admin da casa: documento e rosto de qualquer pessoa da casa;
    - enfermeiro da casa: só o rosto de idosos (para a ficha);
    - responsável: só as próprias fotos.
    Toda abertura fica registrada em acessos_identidade."""
    if tipo not in ('documento', 'rosto'):
        return 'Não encontrado.', 404
    perfil = session.get('usuario_perfil')
    with get_db() as conn:
        v = conn.execute('SELECT * FROM verificacoes_identidade WHERE id = ? AND casa_id = ?',
                         (verificacao_id, casa_id_atual())).fetchone()
        permitido = False
        if v:
            if perfil == 'admin':
                permitido = True
            elif perfil == 'enfermeiro':
                permitido = tipo == 'rosto' and v['tipo_pessoa'] == 'paciente' \
                    and v['status'] != 'recusado'
            elif perfil == 'responsavel':
                permitido = v['tipo_pessoa'] == 'responsavel' \
                    and v['pessoa_id'] == session.get('usuario_id')
        if not permitido:
            log.warning('acesso_negado_identidade', extra={'gc_action': 'servir_identidade',
                        'gc_user_id': session.get('usuario_id')})
            if v:
                _registrar_acesso_identidade(conn, verificacao_id, 'negado', tipo)
            return 'Acesso negado.', 403
        _registrar_acesso_identidade(conn, verificacao_id, 'ver_' + tipo)
        nome = v['foto_documento'] if tipo == 'documento' else v['foto_rosto']
    resposta = send_from_directory(IDENTIDADE_FOLDER, nome)
    resposta.headers['Cache-Control'] = 'private, no-store'
    return resposta


@app.route('/responsavel/verificacao', methods=['GET', 'POST'])
@login_obrigatorio
def verificacao_responsavel():
    """O responsável envia o próprio documento e uma selfie. Fica pendente até o admin decidir."""
    if session.get('usuario_perfil') != 'responsavel':
        flash('Acesso não autorizado.', 'erro')
        return redirect(url_for('index'))
    with get_db() as conn:
        pessoa = _pessoa_da_casa(conn, 'responsavel', session['usuario_id'])
        if not pessoa:
            return redirect(url_for('logout'))
        if request.method == 'POST':
            ja_pendente = conn.execute(
                "SELECT 1 FROM verificacoes_identidade WHERE casa_id = ? AND "
                "tipo_pessoa = 'responsavel' AND pessoa_id = ? AND status = 'pendente'",
                (casa_id_atual(), pessoa['id'])).fetchone()
            if ja_pendente:
                flash('Você já tem um envio aguardando a análise da casa.', 'erro')
                return redirect(url_for('verificacao_responsavel'))
            _, erro = _receber_envio(conn, 'responsavel', pessoa, pessoa['nome'], 'próprio',
                                     presencial=False)
            if erro:
                flash(erro, 'erro')
            else:
                flash('Fotos enviadas. A casa vai conferir e avisar o resultado aqui.', 'sucesso')
            return redirect(url_for('verificacao_responsavel'))
        verificacoes = _verificacoes_da_pessoa(conn, 'responsavel', pessoa['id'])
        liberado = responsavel_verificado(conn, pessoa['id'])
    return render_template('responsavel_verificacao.html', verificacoes=verificacoes,
                           liberado=liberado)


# ============================================================================
# NOTIFICAÇÕES PUSH
# ============================================================================

@app.route('/push/chave-publica')
@login_obrigatorio
def push_chave_publica():
    return jsonify({'publicKey': VAPID_PUBLIC_KEY})


@app.route('/push/inscrever', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def push_inscrever():
    dados = request.get_json(silent=True) or {}
    endpoint = dados.get('endpoint')
    keys = dados.get('keys') or {}
    p256dh = keys.get('p256dh')
    auth = keys.get('auth')
    if not endpoint or not p256dh or not auth:
        return jsonify({'erro': 'Dados de inscrição inválidos.'}), 400
    with get_db() as conn:
        conn.execute('''
            INSERT INTO push_subscriptions (usuario_id, endpoint, p256dh, auth)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                usuario_id = excluded.usuario_id,
                p256dh = excluded.p256dh,
                auth = excluded.auth
        ''', (session['usuario_id'], endpoint, p256dh, auth))
    return jsonify({'ok': True})


@app.route('/push/desinscrever', methods=['POST'])
@login_obrigatorio
@apenas_equipe
def push_desinscrever():
    dados = request.get_json(silent=True) or {}
    endpoint = dados.get('endpoint')
    if endpoint:
        with get_db() as conn:
            conn.execute('DELETE FROM push_subscriptions WHERE endpoint = ?', (endpoint,))
    return jsonify({'ok': True})


# ============================================================================
# AGENDA
# ============================================================================

@app.route('/agenda')
@login_obrigatorio
@apenas_equipe
def agenda_diaria():
    with get_db() as conn:
        dados = conn.execute('''
            SELECT h.horario, m.id as medicamento_id, m.nome as medicamento,
                   m.dosagem, m.via_administracao, m.instrucoes,
                   p.id as paciente_id, p.nome as paciente, p.quarto
            FROM horarios_medicamento h
            JOIN medicamentos m ON h.medicamento_id = m.id
            JOIN pacientes p ON m.paciente_id = p.id
            WHERE m.ativo = 1 AND p.ativo = 1 AND p.casa_id = ?
            ORDER BY h.horario, p.nome
        ''', (casa_id_atual(),)).fetchall()
        agenda = {}
        quartos = set()
        for d in dados:
            item = dict(d)
            if item.get('quarto'):
                quartos.add(str(item['quarto']).strip())
            h = item['horario']
            if h not in agenda:
                agenda[h] = []
            agenda[h].append(item)
    quartos_lista = sorted(quartos, key=lambda q: (len(q), q))
    return render_template('agenda.html', agenda=agenda, quartos_lista=quartos_lista)


# ============================================================================
# HOJE (início por exceção) e VISÕES GERAIS (somente leitura)
# ============================================================================

TOLERANCIA_DOSE_MIN = 30


def _doses_sem_registro(conn, casa, agora=None, janela_proximas_h=2):
    """Doses de hoje da casa que passaram do horário sem registro e as próximas.

    Mesma regra do portal da família: as doses registradas hoje cobrem os horários
    do remédio em ordem. O sistema só guarda doses dadas, então 'sem registro' não
    afirma que a dose foi pulada."""
    agora = agora or datetime.now()
    hoje = agora.strftime('%Y-%m-%d')
    limite_atraso = (agora - timedelta(minutes=TOLERANCIA_DOSE_MIN)).strftime('%H:%M')
    limite_proximas = (agora + timedelta(hours=janela_proximas_h)).strftime('%H:%M')
    # Virada do dia: nos primeiros 30 min nada está atrasado; nas últimas 2 h a janela vai até 23:59.
    if (agora - timedelta(minutes=TOLERANCIA_DOSE_MIN)).date() != agora.date():
        limite_atraso = ''
    if (agora + timedelta(hours=janela_proximas_h)).date() != agora.date():
        limite_proximas = '23:59'
    registros = {}
    for r in conn.execute(
            'SELECT d.medicamento_id AS mid, substr(d.horario_previsto, 12, 5) AS hora '
            'FROM doses_administradas d '
            'JOIN medicamentos m ON m.id = d.medicamento_id JOIN pacientes p ON p.id = m.paciente_id '
            'WHERE p.casa_id = ? AND substr(d.horario_previsto, 1, 10) = ? '
            'ORDER BY d.horario_previsto, d.id', (casa, hoje)).fetchall():
        registros.setdefault(r['mid'], []).append(r)
    linhas = conn.execute(
        'SELECT m.id AS med_id, m.nome AS medicamento, m.dosagem, h.horario, '
        'p.id AS paciente_id, p.nome AS paciente, p.quarto '
        'FROM horarios_medicamento h JOIN medicamentos m ON m.id = h.medicamento_id '
        'JOIN pacientes p ON p.id = m.paciente_id '
        'WHERE m.ativo = 1 AND p.ativo = 1 AND p.casa_id = ? '
        'ORDER BY m.id, h.horario', (casa,)).fetchall()
    horarios_med = {}
    for r in linhas:
        horarios_med.setdefault(r['med_id'], []).append((r['horario'] or '')[:5])
    cobertos = {}
    for med_id, horarios in horarios_med.items():
        cobertos[med_id] = {h for h, registro in zip(horarios, _casar_doses(horarios, registros.get(med_id, [])))
                            if registro is not None}
    atrasadas, proximas = [], []
    for r in linhas:
        h = (r['horario'] or '')[:5]
        if h in cobertos.get(r['med_id'], ()):
            continue  # já tem uma dose registrada para este horário
        item = dict(r)
        item['horario'] = h
        if h <= limite_atraso:
            atrasadas.append(item)
        elif h <= limite_proximas:  # dentro da tolerância ou nas próximas horas
            proximas.append(item)
    atrasadas.sort(key=lambda x: (x['horario'], _norm(x['paciente'])))
    proximas.sort(key=lambda x: (x['horario'], _norm(x['paciente'])))
    return atrasadas, proximas


@app.route('/hoje')
@login_obrigatorio
@apenas_equipe
def hoje():
    casa = casa_id_atual()
    agora = datetime.now()
    hoje_str = agora.strftime('%Y-%m-%d')
    with get_db() as conn:
        atrasadas, proximas = _doses_sem_registro(conn, casa, agora)
        antibioticos = conn.execute("""
            SELECT m.nome, m.data_fim_tratamento, p.id AS paciente_id, p.nome AS paciente, p.quarto
            FROM medicamentos m JOIN pacientes p ON p.id = m.paciente_id
            WHERE m.ativo = 1 AND p.ativo = 1 AND m.eh_antibiotico = 1 AND p.casa_id = ?
              AND m.data_fim_tratamento IS NOT NULL
              AND date(m.data_fim_tratamento) <= date('now', 'localtime', '+2 days')
            ORDER BY m.data_fim_tratamento LIMIT 10""", (casa,)).fetchall()
        total_antibioticos = conn.execute("""
            SELECT COUNT(*) FROM medicamentos m JOIN pacientes p ON p.id = m.paciente_id
            WHERE m.ativo = 1 AND p.ativo = 1 AND m.eh_antibiotico = 1 AND p.casa_id = ?
              AND m.data_fim_tratamento IS NOT NULL
              AND date(m.data_fim_tratamento) <= date('now', 'localtime', '+2 days')""", (casa,)).fetchone()[0]
        exames_pendentes = conn.execute("""
            SELECT COUNT(*) FROM exames e JOIN pacientes p ON p.id = e.paciente_id
            WHERE p.ativo = 1 AND p.casa_id = ? AND TRIM(COALESCE(e.resultado, '')) = ''
              AND TRIM(COALESCE(e.arquivo_nome, '')) = ''""", (casa,)).fetchone()[0]
        visitas_hoje = conn.execute("""
            SELECT COUNT(*) FROM visitas v JOIN pacientes p ON p.id = v.paciente_id
            WHERE p.ativo = 1 AND p.casa_id = ? AND v.data_visita = ?""", (casa, hoje_str)).fetchone()[0]
        total_pacientes = conn.execute(
            'SELECT COUNT(*) FROM pacientes WHERE ativo = 1 AND casa_id = ?', (casa,)).fetchone()[0]
        # Painel: progresso das doses do dia, exames à espera e o que aconteceu
        # nas últimas 24 h. Tudo leitura, sempre limitado à casa.
        doses_previstas = conn.execute('''
            SELECT COUNT(*) FROM horarios_medicamento h JOIN medicamentos m ON m.id = h.medicamento_id
            JOIN pacientes p ON p.id = m.paciente_id
            WHERE m.ativo = 1 AND p.ativo = 1 AND p.casa_id = ?''', (casa,)).fetchone()[0]
        doses_registradas = conn.execute('''
            SELECT COUNT(*) FROM doses_administradas d JOIN medicamentos m ON m.id = d.medicamento_id
            JOIN pacientes p ON p.id = m.paciente_id
            WHERE p.casa_id = ? AND substr(d.horario_previsto, 1, 10) = ?''', (casa, hoje_str)).fetchone()[0]
        exames_espera = conn.execute('''
            SELECT e.tipo_exame, e.data_exame, p.id AS paciente_id, p.nome AS paciente, p.quarto
            FROM exames e JOIN pacientes p ON p.id = e.paciente_id
            WHERE p.ativo = 1 AND p.casa_id = ? AND TRIM(COALESCE(e.resultado, '')) = ''
              AND TRIM(COALESCE(e.arquivo_nome, '')) = ''
            ORDER BY e.data_exame LIMIT 5''', (casa,)).fetchall()
        ocorrencias_recentes = conn.execute('''
            SELECT o.id, o.tipo, o.gravidade, o.ocorrido_em, o.vigilancia_devida,
                   o.vigilancia_comunicada_em, p.nome AS paciente, p.quarto
            FROM ocorrencias o JOIN pacientes p ON p.id = o.paciente_id
            WHERE o.casa_id = ? AND o.cancelada_em IS NULL
              AND datetime(o.ocorrido_em) >= datetime('now', 'localtime', '-1 day')
            ORDER BY o.ocorrido_em DESC LIMIT 5''', (casa,)).fetchall()
        vigilancia_pendente = conn.execute(
            'SELECT COUNT(*) FROM ocorrencias WHERE casa_id = ? AND vigilancia_devida = 1 '
            'AND vigilancia_comunicada_em IS NULL AND cancelada_em IS NULL', (casa,)).fetchone()[0]
        plantao, plantao_leituras, plantao_lido = _plantao_do_turno(conn, casa)
        documentos_vencendo = []
        if pode('administrar_casa'):
            documentos_vencendo = _documentos_a_vencer(conn, casa, limite=5)
            documentos_vencendo_total = len(_documentos_a_vencer(conn, casa))
        else:
            documentos_vencendo_total = 0
        atrasos_financeiro, atrasos_valor = [], 0
        if pode('gerir_financeiro'):
            atrasos_financeiro = _em_atraso(conn, limite=5)
            atrasos_valor = sum(i['falta'] for i in _em_atraso(conn))
        identidades_pendentes = 0
        if session.get('usuario_perfil') == 'admin':
            identidades_pendentes = conn.execute(
                "SELECT COUNT(*) FROM verificacoes_identidade WHERE casa_id = ? AND status = 'pendente'",
                (casa,)).fetchone()[0]
        atividade = conn.execute('''
            SELECT tipo, quem, oque, paciente_id, paciente,
                   strftime('%H:%M', quando, 'localtime') AS hora,
                   date(quando, 'localtime') = date('now', 'localtime') AS eh_hoje
            FROM (
              SELECT 'dose' AS tipo, d.horario_administrado AS quando, d.administrado_por AS quem,
                     m.nome || COALESCE(' ' || m.dosagem, '')
                       || CASE COALESCE(d.resultado, 'dada')
                            WHEN 'recusada' THEN ' (recusada)'
                            WHEN 'nao_dada' THEN ' (não administrada)'
                            ELSE '' END AS oque, p.id AS paciente_id, p.nome AS paciente
              FROM doses_administradas d JOIN medicamentos m ON m.id = d.medicamento_id
              JOIN pacientes p ON p.id = m.paciente_id WHERE p.casa_id = ?
              UNION ALL
              SELECT 'evolucao', e.data_cadastro, e.profissional, COALESCE(e.especialidade, 'Evolução'),
                     p.id, p.nome
              FROM evolucoes_medicas e JOIN pacientes p ON p.id = e.paciente_id WHERE p.casa_id = ?
              UNION ALL
              SELECT 'visita', v.data_cadastro, v.registrado_por,
                     v.visitante_nome || COALESCE(' (' || v.visitante_parentesco || ')', ''), p.id, p.nome
              FROM visitas v JOIN pacientes p ON p.id = v.paciente_id WHERE p.casa_id = ?
              UNION ALL
              SELECT 'exame', e.data_cadastro, NULL, e.tipo_exame, p.id, p.nome
              FROM exames e JOIN pacientes p ON p.id = e.paciente_id WHERE p.casa_id = ?
            ) WHERE datetime(quando) >= datetime('now', '-1 day')
            ORDER BY datetime(quando) DESC LIMIT 12''', (casa, casa, casa, casa)).fetchall()
        ids = [i for i in session.get('recentes', []) if isinstance(i, int)]
        recentes = []
        if ids:
            achados = {r['id']: r for r in conn.execute(
                'SELECT id, nome, quarto FROM pacientes WHERE ativo = 1 AND casa_id = ? AND id IN (%s)'
                % ','.join('?' * len(ids)), [casa] + ids).fetchall()}
            recentes = [achados[i] for i in ids if i in achados]
    ant = []
    for a in antibioticos:
        d = dict(a)
        try:
            d['dias'] = (datetime.strptime(d['data_fim_tratamento'][:10], '%Y-%m-%d').date() - agora.date()).days
        except ValueError:
            d['dias'] = None
        ant.append(d)
    # O painel Hoje muda de ordem conforme a função de quem abriu: a enfermagem
    # começa pelo cuidado, a administração pelo que espera decisão dela.
    painel_perfil = ('administracao' if session.get('usuario_perfil') in ('admin', 'superadmin')
                     else 'cuidado')
    return render_template('hoje.html', painel_perfil=painel_perfil,
                           atrasadas=atrasadas[:15], total_atrasadas=len(atrasadas),
                           proximas=proximas[:10], total_proximas=len(proximas),
                           antibioticos=ant, total_antibioticos=total_antibioticos,
                           exames_pendentes=exames_pendentes, visitas_hoje=visitas_hoje,
                           total_pacientes=total_pacientes, recentes=recentes,
                           doses_previstas=doses_previstas, doses_registradas=doses_registradas,
                           exames_espera=exames_espera, identidades_pendentes=identidades_pendentes,
                           atrasos_financeiro=atrasos_financeiro, atrasos_valor=atrasos_valor,
                           ocorrencias_recentes=ocorrencias_recentes,
                           plantao=plantao, plantao_leituras=plantao_leituras,
                           documentos_vencendo=documentos_vencendo,
                           documentos_vencendo_total=documentos_vencendo_total,
                           plantao_lido=plantao_lido,
                           vigilancia_pendente=vigilancia_pendente,
                           atividade=atividade, hoje_iso=hoje_str,
                           data_extenso=_data_extenso(agora),
                           hora=agora.strftime('%H:%M'), tolerancia=TOLERANCIA_DOSE_MIN)


_DIAS = ('segunda-feira', 'terça-feira', 'quarta-feira', 'quinta-feira', 'sexta-feira', 'sábado', 'domingo')
_MESES = ('janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho', 'agosto',
          'setembro', 'outubro', 'novembro', 'dezembro')


def _data_extenso(d):
    """'Segunda-feira, 30 de novembro' sem depender do locale do servidor."""
    return f'{_DIAS[d.weekday()].capitalize()}, {d.day} de {_MESES[d.month - 1]}'


def _visao(titulo, icone, subtitulo, filtros, linhas, total, pagina, por_pagina, vazio, endpoint, extra=None):
    paginas = max(1, -(-total // por_pagina))
    return render_template('visao_geral.html', titulo=titulo, icone=icone, subtitulo=subtitulo,
                           filtros=filtros, linhas=linhas, total=total, pagina=pagina, paginas=paginas,
                           vazio=vazio, endpoint=endpoint,
                           q=(request.args.get('q') or '').strip()[:80],
                           args={k: v for k, v in request.args.items() if k != 'pagina' and v}, extra=extra)


def _pagina_atual():
    try:
        return max(1, int(request.args.get('pagina', 1)))
    except ValueError:
        return 1


def _opcao(nome, padrao, validas):
    valor = request.args.get(nome, padrao)
    return valor if valor in validas else padrao


def _visao_sql(conn, select, tabela, where, params, ordem):
    """Contagem + página (25) de uma visão geral. Sempre limitada à casa por 'where'."""
    conn.create_function('norm', 1, _norm, deterministic=True)
    total = conn.execute(f'SELECT COUNT(*) FROM {tabela} WHERE {where}', params).fetchone()[0]
    pagina = min(_pagina_atual(), max(1, -(-total // POR_PAGINA)))
    linhas = conn.execute(
        f'SELECT {select} FROM {tabela} WHERE {where} ORDER BY {ordem} LIMIT ? OFFSET ?',
        params + [POR_PAGINA, (pagina - 1) * POR_PAGINA]).fetchall()
    return [dict(r) for r in linhas], total, pagina


def _base_visao():
    where, params = ['p.ativo = 1', 'p.casa_id = ?'], [casa_id_atual()]
    q = (request.args.get('q') or '').strip()[:80]
    if q:
        where.append("norm(p.nome) LIKE ? ESCAPE '\\'")
        params.append(_padrao_like(q))
    return where, params


@app.route('/exames')
@login_obrigatorio
@apenas_equipe
def visao_exames():
    where, params = _base_visao()
    situacao = _opcao('situacao', 'pendente', ('pendente', 'todos'))
    if situacao == 'pendente':
        where.append("TRIM(COALESCE(e.resultado, '')) = '' AND TRIM(COALESCE(e.arquivo_nome, '')) = ''")
    with get_db() as conn:
        linhas, total, pagina = _visao_sql(
            conn,
            'e.id, e.tipo_exame, e.data_exame, e.laboratorio, e.resultado, e.arquivo_nome, '
            'p.id AS paciente_id, p.nome AS paciente, p.quarto',
            'exames e JOIN pacientes p ON p.id = e.paciente_id', ' AND '.join(where), params,
            'e.data_exame DESC, e.id DESC')
    itens = [{'paciente_id': r['paciente_id'], 'paciente': r['paciente'], 'quarto': r['quarto'],
              'titulo': r['tipo_exame'], 'detalhe': r['laboratorio'] or '', 'data': r['data_exame'],
              'selo': 'Sem resultado' if not (r['resultado'] or '').strip() and not (r['arquivo_nome'] or '').strip() else '',
              'url': url_for('listar_exames', paciente_id=r['paciente_id'])} for r in linhas]
    return _visao('Exames', 'microscope', '',
                  [{'nome': 'situacao', 'rotulo': 'Mostrar', 'valor': situacao,
                    'opcoes': [('pendente', 'Sem resultado'), ('todos', 'Todos os exames')]}],
                  itens, total, pagina, POR_PAGINA, 'Nenhum exame com esse recorte.', 'visao_exames')


@app.route('/visitas')
@login_obrigatorio
@apenas_equipe
def visao_visitas():
    where, params = _base_visao()
    periodo = _opcao('periodo', 'hoje', ('hoje', '7d', 'todas'))
    hoje_d = date.today()
    if periodo == 'hoje':
        where.append('v.data_visita = ?'); params.append(hoje_d.isoformat())
    elif periodo == '7d':
        where.append('v.data_visita >= ?'); params.append((hoje_d - timedelta(days=6)).isoformat())
    with get_db() as conn:
        linhas, total, pagina = _visao_sql(
            conn,
            'v.id, v.visitante_nome, v.visitante_parentesco, v.data_visita, v.hora_entrada, v.hora_saida, '
            'p.id AS paciente_id, p.nome AS paciente, p.quarto',
            'visitas v JOIN pacientes p ON p.id = v.paciente_id', ' AND '.join(where), params,
            'v.data_visita DESC, v.hora_entrada DESC, v.id DESC')
    itens = [{'paciente_id': r['paciente_id'], 'paciente': r['paciente'], 'quarto': r['quarto'],
              'titulo': r['visitante_nome'] + (f" ({r['visitante_parentesco']})" if r['visitante_parentesco'] else ''),
              'detalhe': ' às '.join(x for x in [r['hora_entrada'], r['hora_saida']] if x) if r['hora_entrada'] else '',
              'data': r['data_visita'], 'selo': '',
              'url': url_for('listar_visitas', paciente_id=r['paciente_id'])} for r in linhas]
    return _visao('Visitas', 'users', '',
                  [{'nome': 'periodo', 'rotulo': 'Período', 'valor': periodo,
                    'opcoes': [('hoje', 'Hoje'), ('7d', 'Últimos 7 dias'), ('todas', 'Todas')]}],
                  itens, total, pagina, POR_PAGINA, 'Nenhuma visita nesse período.', 'visao_visitas')


@app.route('/evolucoes')
@login_obrigatorio
@apenas_equipe
def visao_evolucoes():
    where, params = _base_visao()
    periodo = _opcao('periodo', '24h', ('24h', '7d', 'todas'))
    hoje_d = date.today()
    if periodo == '24h':
        where.append('ev.data_evolucao >= ?'); params.append((hoje_d - timedelta(days=1)).isoformat())
    elif periodo == '7d':
        where.append('ev.data_evolucao >= ?'); params.append((hoje_d - timedelta(days=6)).isoformat())
    with get_db() as conn:
        linhas, total, pagina = _visao_sql(
            conn,
            'ev.id, ev.data_evolucao, ev.profissional, ev.especialidade, ev.descricao, '
            'p.id AS paciente_id, p.nome AS paciente, p.quarto',
            'evolucoes_medicas ev JOIN pacientes p ON p.id = ev.paciente_id', ' AND '.join(where), params,
            'ev.data_evolucao DESC, ev.id DESC')
    itens = [{'paciente_id': r['paciente_id'], 'paciente': r['paciente'], 'quarto': r['quarto'],
              'titulo': ' · '.join(x for x in [r['profissional'], r['especialidade']] if x) or 'Evolução',
              'detalhe': (r['descricao'] or '')[:160] + ('…' if len(r['descricao'] or '') > 160 else ''),
              'data': r['data_evolucao'], 'selo': '',
              'url': url_for('listar_evolucoes', paciente_id=r['paciente_id'])} for r in linhas]
    return _visao('Evoluções', 'clipboard-list', '',
                  [{'nome': 'periodo', 'rotulo': 'Período', 'valor': periodo,
                    'opcoes': [('24h', 'Últimas 24 horas'), ('7d', 'Últimos 7 dias'), ('todas', 'Todas')]}],
                  itens, total, pagina, POR_PAGINA, 'Nenhuma evolução nesse período.', 'visao_evolucoes')


@app.route('/medicamentos')
@login_obrigatorio
@apenas_equipe
def visao_medicamentos():
    visao = _opcao('visao', 'antibioticos', ('antibioticos', 'atrasadas', 'todos'))
    q = (request.args.get('q') or '').strip()[:80]
    filtros = [{'nome': 'visao', 'rotulo': 'Mostrar', 'valor': visao,
                'opcoes': [('antibioticos', 'Antibióticos em uso'), ('atrasadas', 'Doses sem registro hoje'),
                           ('todos', 'Todos os medicamentos ativos')]}]
    if visao == 'atrasadas':
        with get_db() as conn:
            atrasadas, _ = _doses_sem_registro(conn, casa_id_atual())
        if q:
            atrasadas = [a for a in atrasadas if _norm(q) in _norm(a['paciente'])]
        total = len(atrasadas)
        pagina = min(_pagina_atual(), max(1, -(-total // POR_PAGINA)))
        parte = atrasadas[(pagina - 1) * POR_PAGINA: pagina * POR_PAGINA]
        itens = [{'paciente_id': a['paciente_id'], 'paciente': a['paciente'], 'quarto': a['quarto'],
                  'titulo': a['medicamento'] + (f" {a['dosagem']}" if a['dosagem'] else ''),
                  'detalhe': 'Horário previsto ' + a['horario'], 'data': 'hoje', 'selo': 'Sem registro',
                  'url': url_for('detalhe_paciente', paciente_id=a['paciente_id'])} for a in parte]
        return _visao('Medicamentos', 'pill', '',
                      filtros, itens, total, pagina, POR_PAGINA, 'Nenhuma dose pendente agora.', 'visao_medicamentos')
    where, params = _base_visao()
    where.append('m.ativo = 1')
    if visao == 'antibioticos':
        where.append('m.eh_antibiotico = 1')
    with get_db() as conn:
        linhas, total, pagina = _visao_sql(
            conn,
            'm.id, m.nome, m.dosagem, m.via_administracao, m.eh_antibiotico, m.data_fim_tratamento, '
            'p.id AS paciente_id, p.nome AS paciente, p.quarto',
            'medicamentos m JOIN pacientes p ON p.id = m.paciente_id', ' AND '.join(where), params,
            'p.nome COLLATE NOCASE, m.nome COLLATE NOCASE')
    itens = [{'paciente_id': r['paciente_id'], 'paciente': r['paciente'], 'quarto': r['quarto'],
              'titulo': r['nome'] + (f" {r['dosagem']}" if r['dosagem'] else ''),
              'detalhe': r['via_administracao'] or '',
              'data': ('até ' + r['data_fim_tratamento']) if r['data_fim_tratamento'] else '',
              'selo': 'Antibiótico' if r['eh_antibiotico'] else '',
              'url': url_for('detalhe_paciente', paciente_id=r['paciente_id'])} for r in linhas]
    return _visao('Medicamentos', 'pill', '',
                  filtros, itens, total, pagina, POR_PAGINA, 'Nenhum medicamento com esse recorte.', 'visao_medicamentos')


@app.route('/registros')
@login_obrigatorio
@apenas_equipe
def registros():
    """Índice das visões gerais (a barra do celular só tem 4 destinos)."""
    casa = casa_id_atual()
    hoje_d = date.today()
    with get_db() as conn:
        def n(sql, *p):
            return conn.execute(sql, (casa, *p)).fetchone()[0]
        contagens = {
            'visao_exames': n("SELECT COUNT(*) FROM exames e JOIN pacientes p ON p.id = e.paciente_id "
                              "WHERE p.ativo = 1 AND p.casa_id = ? AND TRIM(COALESCE(e.resultado, '')) = '' "
                              "AND TRIM(COALESCE(e.arquivo_nome, '')) = ''"),
            'visao_visitas': n('SELECT COUNT(*) FROM visitas v JOIN pacientes p ON p.id = v.paciente_id '
                               'WHERE p.ativo = 1 AND p.casa_id = ? AND v.data_visita = ?', hoje_d.isoformat()),
            'visao_evolucoes': n('SELECT COUNT(*) FROM evolucoes_medicas ev JOIN pacientes p ON p.id = ev.paciente_id '
                                 'WHERE p.ativo = 1 AND p.casa_id = ? AND ev.data_evolucao >= ?',
                                 (hoje_d - timedelta(days=1)).isoformat()),
            'visao_medicamentos': n('SELECT COUNT(*) FROM medicamentos m JOIN pacientes p ON p.id = m.paciente_id '
                                    'WHERE p.ativo = 1 AND p.casa_id = ? AND m.ativo = 1 AND m.eh_antibiotico = 1'),
        }
    return render_template('registros.html', contagens=contagens)


# ============================================================================
# INICIALIZAÇÃO
# ============================================================================

if __name__ == '__main__':
    init_db()
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        iniciar_agendador()
    print("=" * 60)
    print("Sistema de Gestão - GestCare")
    print("=" * 60)
    print(f"Banco de dados: {DB_PATH}")
    print("Acesse: http://localhost:5000")
    print("Para parar: Ctrl+C")
    print("=" * 60)
    app.run(debug=False, host='0.0.0.0', port=5000)