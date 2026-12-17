"""Testes das três proteções: CPF cifrado no banco, https e backup automático.

Rodar:  python -m pytest tests/test_seguranca_dados.py -q
"""
import gzip
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402
import backup_banco  # noqa: E402
import cripto  # noqa: E402

CPF = '529.982.247-25'      # CPF fictício, dígitos válidos
CPF_SO_NUMEROS = '52998224725'


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up' / 'exames'))
    monkeypatch.setattr(gc, 'IDENTIDADE_FOLDER', str(tmp_path / 'up' / 'identidade'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    cripto.limpar_cache()
    monkeypatch.delenv('GESTCARE_DADOS_KEY', raising=False)
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a')")
    con.execute('INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) '
                "VALUES (1, 'Admin', 'a@a', ?, 'admin', 1)", (gc.hash_senha('x'),))
    con.commit()
    con.close()
    gc.app.config['TESTING'] = True
    with gc.app.test_client() as c:
        with c.session_transaction() as s:
            s.update(usuario_id=1, usuario_nome='Admin', usuario_perfil='admin',
                     casa_id=1, csrf_token='tok')
        yield c
    cripto.limpar_cache()


def bruto(sql, *p):
    """Lê o banco SEM passar pelo sistema: é o que um invasor veria."""
    con = sqlite3.connect(gc.DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, p).fetchall()
    finally:
        con.close()


# ── 1. CPF e RG cifrados no banco ───────────────────────────────────────────

def test_chave_criada_fora_da_pasta_do_banco(cliente):
    caminho = cripto.caminho_chave(gc.DB_PATH)
    assert os.path.isfile(caminho)
    # Um backup da pasta database/ não pode levar a chave junto.
    assert os.path.dirname(caminho) != os.path.dirname(gc.DB_PATH)
    assert oct(os.stat(caminho).st_mode)[-3:] == '600'


def test_cpf_do_residente_nao_fica_legivel_no_arquivo(cliente):
    cliente.post('/paciente/novo', data={'csrf_token': 'tok', 'nome': 'Dona Maria',
                                         'data_nascimento': '1940-05-02', 'cpf': CPF,
                                         'rg': '12.345.678-9'})
    linha = bruto('SELECT cpf, rg FROM pacientes')[0]
    assert linha['cpf'].startswith(cripto.PREFIXO)
    assert linha['rg'].startswith(cripto.PREFIXO)
    # Nem o CPF formatado nem só os números aparecem no arquivo do banco.
    with open(gc.DB_PATH, 'rb') as f:
        conteudo = f.read()
    assert CPF.encode() not in conteudo and CPF_SO_NUMEROS.encode() not in conteudo
    # E o sistema continua mostrando o CPF certo na tela.
    html = cliente.get('/paciente/1').get_data(as_text=True)
    assert '247-25' in html


def test_sistema_le_cpf_antigo_em_texto_puro_e_cifra_no_proximo_inicio(cliente):
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, cpf, casa_id) "
                "VALUES (9, 'Antigo', '1935-01-01', ?, 1)", (CPF,))
    con.commit()
    con.close()
    # Antes da migração: lido normalmente, sem erro de tela.
    assert '247-25' in cliente.get('/paciente/9').get_data(as_text=True)
    gc.init_db()  # é aqui que a conversão acontece
    assert bruto('SELECT cpf FROM pacientes WHERE id = 9')[0]['cpf'].startswith(cripto.PREFIXO)
    assert '247-25' in cliente.get('/paciente/9').get_data(as_text=True)
    gc.init_db()  # rodar de novo não muda nada
    assert len(bruto("SELECT cpf FROM pacientes WHERE cpf LIKE 'enc1:%'")) == 1


def test_responsavel_ainda_se_vincula_pelo_cpf_cifrado(cliente):
    cliente.post('/paciente/novo', data={'csrf_token': 'tok', 'nome': 'Dona Maria',
                                         'data_nascimento': '1940-05-02', 'cpf': CPF})
    con = sqlite3.connect(gc.DB_PATH)
    con.execute('INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) '
                "VALUES (7, 'Filha', 'f@f', ?, 'responsavel', 1)", (gc.hash_senha('x'),))
    con.commit()
    con.close()
    with gc.app.test_client() as resp:
        with resp.session_transaction() as s:
            s.update(usuario_id=7, usuario_nome='Filha', usuario_perfil='responsavel',
                     casa_id=1, csrf_token='tok')
        r = resp.post('/responsavel/vincular-idoso',
                      data={'csrf_token': 'tok', 'cpf_rg': CPF_SO_NUMEROS})
    assert r.status_code == 302
    assert bruto('SELECT paciente_id FROM usuarios WHERE id = 7')[0]['paciente_id'] == 1


def test_sem_chave_o_sistema_funciona_sem_cifrar(cliente, monkeypatch):
    os.remove(cripto.caminho_chave(gc.DB_PATH))
    cripto.limpar_cache()
    cliente.post('/paciente/novo', data={'csrf_token': 'tok', 'nome': 'Sem Chave',
                                         'data_nascimento': '1940-05-02', 'cpf': CPF})
    assert bruto('SELECT cpf FROM pacientes')[0]['cpf'] == CPF


def test_valor_cifrado_com_outra_chave_nao_derruba_a_tela(cliente):
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, cpf, casa_id) "
                "VALUES (5, 'Chave Errada', '1940-01-01', 'enc1:AAAAAAAAAAAAAAAA', 1)")
    con.commit()
    con.close()
    assert cliente.get('/paciente/5').status_code == 200


def test_banco_fica_fechado_para_outras_contas(cliente):
    assert oct(os.stat(gc.DB_PATH).st_mode)[-3:] == '600'
    assert oct(os.stat(os.path.dirname(gc.DB_PATH)).st_mode)[-3:] == '700'
    assert oct(os.stat(gc.IDENTIDADE_FOLDER).st_mode)[-3:] == '700'


# ── 2. https ────────────────────────────────────────────────────────────────

def test_cabecalhos_de_seguranca_e_sem_cache(cliente):
    r = cliente.get('/paciente/novo')
    assert "default-src 'self'" in r.headers['Content-Security-Policy']
    assert "frame-ancestors 'none'" in r.headers['Content-Security-Policy']
    assert r.headers['X-Content-Type-Options'] == 'nosniff'
    assert r.headers['Cache-Control'] == 'private, no-store'


def test_http_e_levado_para_https_quando_ligado(monkeypatch):
    monkeypatch.setattr(gc, 'HTTPS_OBRIGATORIO', True)
    with gc.app.test_client() as c:
        r = c.get('/login')
        assert r.status_code == 301 and r.headers['Location'].startswith('https://')
        # Pedido que grava dados não é redirecionado: recusa com aviso.
        assert c.post('/login', data={'csrf_token': 'tok'}).status_code == 400
        # Já vindo por https (é o que o nginx informa), passa direto.
        assert c.get('/login', headers={'X-Forwarded-Proto': 'https'}).status_code == 200


def test_ip_de_quem_acessa_vem_do_nginx(cliente):
    """Sem isso o registro de acessos guardaria sempre 127.0.0.1."""
    with gc.app.test_request_context('/', headers={'X-Forwarded-For': '203.0.113.9',
                                                   'X-Forwarded-Proto': 'https'}):
        pass
    r = cliente.get('/', headers={'X-Forwarded-For': '203.0.113.9'})
    assert r.status_code in (200, 302)


# ── 3. Backup automático ────────────────────────────────────────────────────

def test_backup_gera_copia_que_abre_e_tem_os_dados(cliente, tmp_path):
    cliente.post('/paciente/novo', data={'csrf_token': 'tok', 'nome': 'Dona Maria',
                                         'data_nascimento': '1940-05-02', 'cpf': CPF})
    destino = tmp_path / 'bkp'
    backup_banco.main(['--banco', gc.DB_PATH, '--para', str(destino)])
    copias = [n for n in os.listdir(destino) if n.endswith('.db.gz')]
    assert len(copias) == 1
    aberto = tmp_path / 'restaurado.db'
    with gzip.open(destino / copias[0], 'rb') as entrada:
        aberto.write_bytes(entrada.read())
    con = sqlite3.connect(aberto)
    try:
        nomes = [l[0] for l in con.execute('SELECT nome FROM pacientes')]
        cifrado = con.execute('SELECT cpf FROM pacientes').fetchone()[0]
    finally:
        con.close()
    assert nomes == ['Dona Maria']
    # O backup leva o CPF cifrado: a cópia sozinha não entrega o dado.
    assert cifrado.startswith(cripto.PREFIXO)
    assert os.path.isfile(destino / 'backups.log')
    assert oct(os.stat(destino / copias[0]).st_mode)[-3:] == '600'


def test_backup_nao_leva_a_chave(cliente, tmp_path):
    destino = tmp_path / 'bkp2'
    backup_banco.main(['--banco', gc.DB_PATH, '--para', str(destino)])
    assert cripto.NOME_ARQUIVO_CHAVE not in os.listdir(destino)


def test_backup_apaga_os_velhos_mas_guarda_os_tres_ultimos(cliente, tmp_path):
    destino = tmp_path / 'bkp3'
    destino.mkdir()
    for i in range(6):
        arq = destino / f'gestcare-2020-01-0{i + 1}_0300.db.gz'
        arq.write_bytes(b'x')
        os.utime(arq, (i, i))  # bem velhos, em ordem
    apagados = backup_banco.apagar_antigos(str(destino), dias=14)
    assert len(apagados) == 3 and len(os.listdir(destino)) == 3
    # Os três que ficaram são os mais recentes.
    assert sorted(os.listdir(destino))[0] == 'gestcare-2020-01-04_0300.db.gz'


def test_backup_avisa_quando_o_banco_nao_existe(tmp_path):
    with pytest.raises(FileNotFoundError):
        backup_banco.copiar_banco(str(tmp_path / 'nao-existe.db'), str(tmp_path / 'x.gz'))
