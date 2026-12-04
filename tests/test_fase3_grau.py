"""Fase 3: grau de dependência e conta de cuidadores por turno.

Regras que importam: o grau é avaliação de gente, nunca deduzido pelo
sistema; mudar o grau não apaga o anterior; quem não tem grau não entra na
conta; a conta arredonda para cima ("ou fração"); os números por cuidador
vêm preenchidos com os do art. 16, II da RDC 502/2021 e a casa pode mudar;
a conta não afirma que a casa está regular.
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES "
                "(1, 'Maria', '1940-01-01', 1), (2, 'João', '1938-02-02', 1),"
                "(3, 'Cecília', '1935-03-03', 1), (4, 'De Fora', '1940-01-01', 2)")
    senha = gc.hash_senha('x')
    for uid, perfil in ((1, 'admin'), (2, 'cuidador'), (3, 'enfermeiro'), (4, 'responsavel')):
        con.execute('INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (?,?,?,?,?,1)',
                    (uid, perfil.title(), f'{perfil}@a', senha, perfil))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    c = gc.app.test_client()
    entrar(c, 1, 'admin')
    return c


def entrar(c, uid, perfil):
    with c.session_transaction() as s:
        s.clear()
        s.update(usuario_id=uid, usuario_nome=perfil.title(), usuario_perfil=perfil, casa_id=1,
                 paciente_id=1 if perfil == 'responsavel' else None,
                 casa_slug='casa-a', csrf_token='tok')


def ler(tabela, onde=''):
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    r = con.execute(f'SELECT * FROM {tabela} {onde}').fetchall()
    con.close()
    return r


def avaliar(c, paciente_id=1, grau='II', observacao=''):
    return c.post(f'/paciente/{paciente_id}/grau',
                  data={'csrf_token': 'tok', 'grau': grau, 'observacao': observacao})


def muitos(grau, quantos, casa=1):
    con = sqlite3.connect(gc.DB_PATH)
    for i in range(quantos):
        con.execute('INSERT INTO pacientes (nome, data_nascimento, casa_id, grau_dependencia) '
                    "VALUES (?, '1940-01-01', ?, ?)", (f'Pessoa {grau}{i}', casa, grau))
    con.commit(); con.close()


# ── avaliação do grau ─────────────────────────────────────────────────

def test_grau_registrado_com_autoria(cliente):
    assert avaliar(cliente, 1, 'III', 'depende para tudo').status_code == 302
    assert ler('pacientes', 'WHERE id = 1')[0]['grau_dependencia'] == 'III'
    a = ler('avaliacoes_grau')[0]
    assert a['grau_antes'] is None and a['grau_depois'] == 'III'
    assert a['quem_id'] == 1 and a['observacao'] == 'depende para tudo'


def test_mudar_o_grau_guarda_o_anterior(cliente):
    avaliar(cliente, 1, 'I')
    avaliar(cliente, 1, 'III')
    linhas = sorted(ler('avaliacoes_grau'), key=lambda a: a['id'])
    assert [(a['grau_antes'], a['grau_depois']) for a in linhas] == [(None, 'I'), ('I', 'III')]
    assert ler('pacientes', 'WHERE id = 1')[0]['grau_dependencia'] == 'III'


def test_grau_invalido_recusado(cliente):
    avaliar(cliente, 1, 'IV')
    assert ler('pacientes', 'WHERE id = 1')[0]['grau_dependencia'] is None
    assert ler('avaliacoes_grau') == []


def test_cuidador_nao_avalia_grau(cliente):
    entrar(cliente, 2, 'cuidador')
    avaliar(cliente, 1, 'II')
    assert ler('pacientes', 'WHERE id = 1')[0]['grau_dependencia'] is None


def test_enfermeiro_avalia_grau(cliente):
    entrar(cliente, 3, 'enfermeiro')
    avaliar(cliente, 1, 'II')
    assert ler('pacientes', 'WHERE id = 1')[0]['grau_dependencia'] == 'II'


def test_residente_de_outra_casa_nao_e_avaliado(cliente):
    avaliar(cliente, 4, 'III')
    assert ler('pacientes', 'WHERE id = 4')[0]['grau_dependencia'] is None


# ── a conta ───────────────────────────────────────────────────────────

def test_conta_comeca_com_os_numeros_da_rdc(cliente):
    html = cliente.get('/equipe').get_data(as_text=True)
    assert 'value="20"' in html and 'value="10"' in html and 'value="6"' in html
    assert 'RDC 502/2021' in html


def test_conta_arredonda_para_cima(cliente):
    muitos('II', 11)
    with gc.app.test_request_context():
        pass
    with gc.get_db() as conn:
        conta = gc._conta_equipe(conn, 1)
    linha = next(l for l in conta['linhas'] if l['grau'] == 'II')
    assert linha['residentes'] == 11 and linha['cuidadores'] == 2


def test_conta_soma_os_graus(cliente):
    muitos('I', 20); muitos('II', 10); muitos('III', 6)
    with gc.get_db() as conn:
        conta = gc._conta_equipe(conn, 1)
    assert conta['total_cuidadores'] == 3


def test_quem_nao_tem_grau_fica_de_fora_da_conta(cliente):
    muitos('III', 6)
    with gc.get_db() as conn:
        conta = gc._conta_equipe(conn, 1)
    assert conta['total_cuidadores'] == 1
    assert conta['sem_grau'] == 3
    html = cliente.get('/equipe').get_data(as_text=True)
    assert 'Sem grau avaliado' in html and 'Maria' in html


def test_conta_nao_atravessa_a_casa(cliente):
    muitos('III', 6, casa=2)
    with gc.get_db() as conn:
        conta = gc._conta_equipe(conn, 1)
    assert conta['total_cuidadores'] == 0


def test_conta_nao_conta_desligado(cliente):
    muitos('III', 6)
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("UPDATE pacientes SET ativo = 0 WHERE nome = 'Pessoa III0'")
    con.commit(); con.close()
    with gc.get_db() as conn:
        conta = gc._conta_equipe(conn, 1)
    linha = next(l for l in conta['linhas'] if l['grau'] == 'III')
    assert linha['residentes'] == 5 and linha['cuidadores'] == 1


def test_a_pagina_nao_declara_conformidade(cliente):
    html = cliente.get('/equipe').get_data(as_text=True)
    assert 'não diz que a casa' in html and 'está regular' in html


# ── parâmetros da casa ────────────────────────────────────────────────

def test_casa_muda_os_numeros_e_a_conta_muda(cliente):
    muitos('III', 6)
    cliente.post('/equipe/parametros', data={'csrf_token': 'tok', 'por_cuidador_i': '20',
                                             'por_cuidador_ii': '10', 'por_cuidador_iii': '3'})
    with gc.get_db() as conn:
        conta = gc._conta_equipe(conn, 1)
    assert conta['total_cuidadores'] == 2
    p = ler('parametros_equipe')[0]
    assert p['por_cuidador_iii'] == 3 and p['atualizado_por'] == 'Admin'


def test_numero_fora_da_faixa_recusado(cliente):
    cliente.post('/equipe/parametros', data={'csrf_token': 'tok', 'por_cuidador_i': '0',
                                             'por_cuidador_ii': '10', 'por_cuidador_iii': '6'})
    assert ler('parametros_equipe') == []


def test_so_administracao_ve_e_muda(cliente):
    entrar(cliente, 3, 'enfermeiro')
    assert cliente.get('/equipe').status_code == 403
    cliente.post('/equipe/parametros', data={'csrf_token': 'tok', 'por_cuidador_i': '5',
                                             'por_cuidador_ii': '5', 'por_cuidador_iii': '5'})
    assert ler('parametros_equipe') == []
