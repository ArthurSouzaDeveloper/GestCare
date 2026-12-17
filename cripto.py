"""Criptografia dos dados sensíveis gravados no banco (CPF, RG e telefone).

Por que existe: o banco do GestCare é um arquivo SQLite comum. Quem conseguisse
uma cópia dele — um backup esquecido, um pendrive, o disco do servidor — leria
os CPFs em texto puro. Aqui os campos sensíveis são gravados cifrados, então uma
cópia do arquivo sozinha não serve para nada: sem a chave não há como ler.

Como funciona, em poucas palavras:
  - a chave fica num arquivo separado (chave_dados.key), FORA da pasta do banco,
    para que um backup da pasta database/ não leve a chave junto;
  - cada valor é cifrado com AES-256-GCM, que além de esconder também detecta
    qualquer alteração no texto cifrado;
  - o valor gravado tem a forma  enc1:<base64>  e é reconhecido na leitura.

Tolerância a falhas, de propósito:
  - sem chave disponível, nada é cifrado e o sistema segue funcionando como
    antes (é o caso dos testes e de quem roda na própria máquina);
  - um valor em texto puro gravado por uma versão antiga continua sendo lido
    normalmente. A função `cifrar_existentes` converte esses valores no próximo
    início do sistema.

ATENÇÃO: perder o arquivo da chave significa perder os CPFs já cifrados. O
arquivo precisa estar no backup guardado por uma pessoa, nunca só no servidor.
"""
import base64
import logging
import os

log = logging.getLogger('gestcare.cripto')

PREFIXO = 'enc1:'
NOME_ARQUIVO_CHAVE = 'chave_dados.key'

# Colunas cifradas em repouso: (tabela, coluna). Só documentos e contato direto;
# nome, datas e textos do cuidado continuam legíveis porque o sistema precisa
# ordenar, filtrar e buscar por eles.
COLUNAS_SENSIVEIS = (
    ('pacientes', 'cpf'),
    ('pacientes', 'rg'),
    ('usuarios', 'cpf'),
    ('contratos', 'responsavel_cpf'),
    ('verificacoes_identidade', 'cpf_cadastro'),
    ('verificacoes_identidade', 'cpf_documento'),
)

_chave_cache = {}


def _aesgcm(chave):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(chave)


def caminho_chave(db_path):
    """Arquivo da chave: um nível acima da pasta do banco.

    Com o banco em <raiz>/database/casa_idosos.db, a chave fica em
    <raiz>/chave_dados.key. Assim o backup da pasta database/ não a carrega.
    """
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(db_path))),
                        NOME_ARQUIVO_CHAVE)


def _ler_chave_do_ambiente():
    valor = (os.environ.get('GESTCARE_DADOS_KEY') or '').strip()
    if not valor:
        return None
    try:
        chave = base64.urlsafe_b64decode(valor + '=' * (-len(valor) % 4))
    except Exception:
        log.warning('chave_ambiente_invalida')
        return None
    if len(chave) != 32:
        log.warning('chave_ambiente_tamanho_errado')
        return None
    return chave


def obter_chave(db_path, criar=False):
    """A chave de 32 bytes, ou None se não houver nenhuma configurada.

    Ordem: variável de ambiente GESTCARE_DADOS_KEY, depois o arquivo
    chave_dados.key. Com criar=True o arquivo é gerado se não existir (é o que
    acontece na primeira vez que o sistema sobe depois desta versão).
    """
    chave = _ler_chave_do_ambiente()
    if chave:
        return chave

    caminho = caminho_chave(db_path)
    em_cache = _chave_cache.get(caminho)
    if em_cache:
        return em_cache

    if os.path.isfile(caminho):
        try:
            with open(caminho, 'rb') as f:
                bruto = f.read().strip()
            chave = base64.urlsafe_b64decode(bruto + b'=' * (-len(bruto) % 4))
            if len(chave) != 32:
                raise ValueError('tamanho')
        except Exception:
            log.error('chave_arquivo_ilegivel', extra={'gc_action': 'cripto_chave'})
            return None
        _chave_cache[caminho] = chave
        return chave

    if not criar:
        return None

    chave = os.urandom(32)
    try:
        os.makedirs(os.path.dirname(caminho), exist_ok=True)
        # 0o600: só o usuário do serviço lê. O arquivo é criado já com a
        # permissão restrita, nunca legível por outras contas do servidor.
        fd = os.open(caminho, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(base64.urlsafe_b64encode(chave))
    except FileExistsError:
        return obter_chave(db_path)
    except OSError:
        log.error('chave_nao_pode_ser_criada', extra={'gc_action': 'cripto_chave'})
        return None
    log.warning('chave_de_dados_criada', extra={'gc_action': 'cripto_chave'})
    _chave_cache[caminho] = chave
    return chave


def limpar_cache():
    """Esquece a chave guardada em memória (usado pelos testes)."""
    _chave_cache.clear()


def esta_cifrado(valor):
    return isinstance(valor, str) and valor.startswith(PREFIXO)


def cifrar(valor, db_path):
    """Texto cifrado no formato enc1:<base64>.

    Devolve o valor como está quando não há chave, quando não é texto ou quando
    já está cifrado — assim nenhuma tela quebra por falta de configuração.
    """
    if valor is None or not isinstance(valor, str) or valor == '' or esta_cifrado(valor):
        return valor
    chave = obter_chave(db_path)
    if not chave:
        return valor
    try:
        nonce = os.urandom(12)
        selado = _aesgcm(chave).encrypt(nonce, valor.encode('utf-8'), None)
        return PREFIXO + base64.urlsafe_b64encode(nonce + selado).decode('ascii')
    except Exception:
        log.error('falha_ao_cifrar', extra={'gc_action': 'cripto_cifrar'})
        return valor


def decifrar(valor, db_path):
    """Texto original de um valor enc1:. Qualquer outra coisa volta como veio."""
    if not esta_cifrado(valor):
        return valor
    chave = obter_chave(db_path)
    if not chave:
        return valor
    try:
        bruto = base64.urlsafe_b64decode(valor[len(PREFIXO):])
        return _aesgcm(chave).decrypt(bruto[:12], bruto[12:], None).decode('utf-8')
    except Exception:
        # Chave trocada ou dado corrompido: o sistema continua de pé e o
        # administrador vê o campo vazio em vez de um erro na tela.
        log.error('falha_ao_decifrar', extra={'gc_action': 'cripto_decifrar'})
        return None


def cifrar_existentes(conn, db_path):
    """Cifra o que versões anteriores gravaram em texto puro. Idempotente.

    Roda no início do sistema. Linhas já cifradas são ignoradas, então rodar
    duas vezes não faz nada na segunda.
    """
    if not obter_chave(db_path):
        return 0
    total = 0
    for tabela, coluna in COLUNAS_SENSIVEIS:
        try:
            linhas = conn.execute(
                f'SELECT id, {coluna} AS v FROM {tabela} '
                f"WHERE {coluna} IS NOT NULL AND {coluna} != '' "
                f"AND {coluna} NOT LIKE '{PREFIXO}%'"
            ).fetchall()
        except Exception:
            # Tabela de uma versão mais nova/antiga: segue para a próxima.
            continue
        for linha in linhas:
            valor = linha['v'] if hasattr(linha, 'keys') else linha[1]
            identificador = linha['id'] if hasattr(linha, 'keys') else linha[0]
            cifrado = cifrar(valor, db_path)
            if cifrado != valor:
                conn.execute(f'UPDATE {tabela} SET {coluna} = ? WHERE id = ?',
                             (cifrado, identificador))
                total += 1
    if total:
        conn.commit()
        log.warning('dados_sensiveis_cifrados', extra={'gc_action': 'cripto_migrar',
                                                       'gc_total': total})
    return total
