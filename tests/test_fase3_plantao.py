"""Fase 3: passagem de plantão, com confirmação de leitura.

Regras que importam: quem cuida escreve e todo mundo da equipe lê; o texto
não é editado nem apagado (corrigir é escrever outra passagem); a leitura é
confirmada por conta, uma vez por pessoa; cancelar é só da administração e
não apaga o que foi escrito; nada atravessa a fronteira da casa.
"""
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402

HOJE = date.today().isoformat()
AMANHA = (date.today() + timedelta(days=1)).isoformat()


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, quarto, casa_id) "
                "VALUES (1, 'Maria', '1940-01-01', '12', 1)")
    senha = gc.hash_senha('x')
    for uid, perfil in ((1, 'admin'), (2, 'cuidador'), (3, 'enfermeiro'), (4, 'responsavel')):
        con.execute('INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (?,?,?,?,?,1)',
                    (uid, perfil.title(), f'{perfil}@a', senha, perfil))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    c = gc.app.test_client()
    entrar(c, 2, 'cuidador')
    return c


def entrar(c, uid, perfil):
    with c.session_transaction() as s:
        s.clear()
        s.update(usuario_id=uid, usuario_nome=perfil.title(), usuario_perfil=perfil, casa_id=1,
                 paciente_id=1 if perfil == 'responsavel' else None,
                 casa_slug='casa-a', csrf_token='tok')


def escrever(c, **extra):
    dados = {'csrf_token': 'tok', 'turno': 'noite', 'data_ref': HOJE,
             'texto': 'Noite tranquila. Dona Maria dormiu bem.'}
    dados.update(extra)
    return c.post('/plantao/novo', data=dados)


def linhas(tabela='plantoes'):
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    r = con.execute(f'SELECT * FROM {tabela} ORDER BY id').fetchall()
    con.close()
    return r


# ── escrever ──────────────────────────────────────────────────────────

def test_cuidador_escreve_e_fica_a_autoria(cliente):
    assert escrever(cliente).status_code == 302
    p = linhas()[0]
    assert p['turno'] == 'noite' and p['data_ref'] == HOJE and p['casa_id'] == 1
    assert p['registrado_por_id'] == 2 and p['registrado_por_nome'] == 'Cuidador'
    assert p['texto'].startswith('Noite tranquila')
    assert p['cancelada_em'] is None


def test_pendencias_guardadas_como_escritas(cliente):
    escrever(cliente, pendencias='Falta repor fralda do quarto 12.')
    assert linhas()[0]['pendencias'] == 'Falta repor fralda do quarto 12.'


def test_turno_invalido_recusado(cliente):
    assert escrever(cliente, turno='madrugada').status_code == 200
    assert linhas() == []


def test_dia_no_futuro_recusado(cliente):
    assert escrever(cliente, data_ref=AMANHA).status_code == 200
    assert linhas() == []


def test_texto_vazio_recusado(cliente):
    assert escrever(cliente, texto='   ').status_code == 200
    assert linhas() == []


def test_responsavel_nao_entra(cliente):
    entrar(cliente, 4, 'responsavel')
    assert cliente.get('/plantao').status_code == 302
    assert escrever(cliente).status_code == 302
    assert linhas() == []


# ── confirmação de leitura ────────────────────────────────────────────

def test_leitura_confirmada_uma_vez_por_pessoa(cliente):
    escrever(cliente)
    pid = linhas()[0]['id']
    cliente.post(f'/plantao/{pid}/li', data={'csrf_token': 'tok'})
    cliente.post(f'/plantao/{pid}/li', data={'csrf_token': 'tok'})
    leituras = linhas('plantao_leituras')
    assert len(leituras) == 1
    assert leituras[0]['usuario_id'] == 2 and leituras[0]['usuario_nome'] == 'Cuidador'


def test_cada_pessoa_confirma_a_sua(cliente):
    escrever(cliente)
    pid = linhas()[0]['id']
    cliente.post(f'/plantao/{pid}/li', data={'csrf_token': 'tok'})
    entrar(cliente, 3, 'enfermeiro')
    cliente.post(f'/plantao/{pid}/li', data={'csrf_token': 'tok'})
    assert sorted(l['usuario_id'] for l in linhas('plantao_leituras')) == [2, 3]


def test_quem_leu_aparece_no_detalhe(cliente):
    escrever(cliente)
    pid = linhas()[0]['id']
    cliente.post(f'/plantao/{pid}/li', data={'csrf_token': 'tok'})
    html = cliente.get(f'/plantao/{pid}').get_data(as_text=True)
    assert 'Cuidador' in html and 'Você confirmou a leitura' in html


def test_passagem_aparece_no_hoje_com_botao_de_leitura(cliente):
    escrever(cliente)
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'Passagem de plantão' in html and 'Li a passagem' in html
    assert 'Noite tranquila' in html


def test_hoje_sem_passagem_convida_a_escrever(cliente):
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'Nenhuma passagem escrita nas últimas 24 horas' in html


def test_passagem_antiga_sai_do_hoje(cliente):
    escrever(cliente)
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("UPDATE plantoes SET criado_em = datetime('now', 'localtime', '-3 days')")
    con.commit(); con.close()
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'Nenhuma passagem escrita nas últimas 24 horas' in html
    assert 'Noite tranquila' not in html


# ── cancelar ──────────────────────────────────────────────────────────

def test_cuidador_nao_cancela(cliente):
    escrever(cliente)
    pid = linhas()[0]['id']
    cliente.post(f'/plantao/{pid}/cancelar', data={'csrf_token': 'tok', 'motivo': 'erro'})
    assert linhas()[0]['cancelada_em'] is None


def test_admin_cancela_sem_apagar_o_texto(cliente):
    escrever(cliente)
    pid = linhas()[0]['id']
    entrar(cliente, 1, 'admin')
    cliente.post(f'/plantao/{pid}/cancelar',
                 data={'csrf_token': 'tok', 'motivo': 'turno trocado'})
    p = linhas()[0]
    assert p['cancelada_em'] and p['cancelada_motivo'] == 'turno trocado'
    assert p['texto'].startswith('Noite tranquila')


def test_cancelar_sem_motivo_nao_cancela(cliente):
    escrever(cliente)
    pid = linhas()[0]['id']
    entrar(cliente, 1, 'admin')
    cliente.post(f'/plantao/{pid}/cancelar', data={'csrf_token': 'tok', 'motivo': '  '})
    assert linhas()[0]['cancelada_em'] is None


def test_cancelada_nao_aceita_leitura_nem_aparece_no_hoje(cliente):
    escrever(cliente)
    pid = linhas()[0]['id']
    entrar(cliente, 1, 'admin')
    cliente.post(f'/plantao/{pid}/cancelar', data={'csrf_token': 'tok', 'motivo': 'erro'})
    entrar(cliente, 3, 'enfermeiro')
    cliente.post(f'/plantao/{pid}/li', data={'csrf_token': 'tok'})
    assert linhas('plantao_leituras') == []
    assert 'Nenhuma passagem escrita' in cliente.get('/hoje').get_data(as_text=True)


# ── fronteira da casa ─────────────────────────────────────────────────

def test_passagem_de_outra_casa_nao_e_vista(cliente):
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO plantoes (casa_id, turno, data_ref, texto) "
                "VALUES (2, 'manha', ?, 'Coisa da outra casa')", (HOJE,))
    con.commit(); con.close()
    outra = linhas()[0]['id']
    assert cliente.get(f'/plantao/{outra}').status_code == 302
    html = cliente.get('/plantao').get_data(as_text=True)
    assert 'Coisa da outra casa' not in html
    assert 'Nenhuma passagem escrita' in cliente.get('/hoje').get_data(as_text=True)
