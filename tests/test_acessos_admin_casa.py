"""Tela de acessos da casa: o suporte vê o login do administrador e pode criar
uma senha provisória, com registro de quem consultou.

Rodar:  python -m pytest tests -q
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
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up' / 'exames'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    senha = gc.hash_senha('senha-antiga')
    for u in [(1, 'Admin A', 'admin.a@casa.com', 'admin', 1),
              (2, 'Enf A', 'enf.a@casa.com', 'enfermeiro', 1),
              (3, 'Admin B', 'admin.b@casa.com', 'admin', 2),
              (9, 'Suporte', 'suporte@gestcare.com', 'superadmin', None)]:
        con.execute('INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) '
                    'VALUES (?, ?, ?, ?, ?, ?)', (*u[:3], senha, *u[3:]))
    con.commit()
    con.close()
    gc.app.config['TESTING'] = True
    return gc.app.test_client()


def entrar(cliente, usuario_id=9, perfil='superadmin', casa_id=None):
    with cliente.session_transaction() as s:
        s.update(usuario_id=usuario_id, usuario_nome='Suporte', usuario_perfil=perfil,
                 casa_id=casa_id, csrf_token='tok')


def test_suporte_ve_o_login_do_admin_e_nao_o_de_outra_casa(cliente):
    entrar(cliente)
    corpo = cliente.get('/admin/casas/1/acessos').get_data(as_text=True)
    assert 'admin.a@casa.com' in corpo
    assert 'admin.b@casa.com' not in corpo
    # Só administração aparece: enfermeiro não é login de admin da casa.
    assert 'enf.a@casa.com' not in corpo


def test_abrir_a_tela_fica_registrado(cliente):
    entrar(cliente)
    cliente.get('/admin/casas/1/acessos')
    con = sqlite3.connect(gc.DB_PATH)
    linhas = con.execute('SELECT acao, suporte_nome, casa_id FROM acessos_admin_casa').fetchall()
    con.close()
    assert linhas == [('ver_login', 'Suporte', 1)]


def test_senha_provisoria_troca_a_senha_e_aparece_uma_vez(cliente):
    entrar(cliente)
    resposta = cliente.post('/admin/casas/1/acessos/1/senha-provisoria',
                            data={'csrf_token': 'tok'}, follow_redirects=True)
    corpo = resposta.get_data(as_text=True)
    assert 'Senha provisória de Admin A' in corpo

    con = sqlite3.connect(gc.DB_PATH)
    novo_hash = con.execute('SELECT senha FROM usuarios WHERE id = 1').fetchone()[0]
    acoes = [r[0] for r in con.execute('SELECT acao FROM acessos_admin_casa ORDER BY id')]
    con.close()
    assert not gc.verificar_senha('senha-antiga', novo_hash)
    assert 'senha_provisoria' in acoes

    # Recarregar a tela não mostra a senha de novo.
    corpo2 = cliente.get('/admin/casas/1/acessos').get_data(as_text=True)
    assert 'Senha provisória de Admin A' not in corpo2


def test_senha_provisoria_recusa_conta_de_outra_casa(cliente):
    entrar(cliente)
    cliente.post('/admin/casas/1/acessos/3/senha-provisoria', data={'csrf_token': 'tok'})
    con = sqlite3.connect(gc.DB_PATH)
    hash_b = con.execute('SELECT senha FROM usuarios WHERE id = 3').fetchone()[0]
    con.close()
    assert gc.verificar_senha('senha-antiga', hash_b)


def test_admin_da_casa_nao_entra_nessa_tela(cliente):
    entrar(cliente, usuario_id=1, perfil='admin', casa_id=1)
    resposta = cliente.get('/admin/casas/1/acessos')
    assert resposta.status_code == 302
    resposta2 = cliente.post('/admin/casas/1/acessos/1/senha-provisoria', data={'csrf_token': 'tok'})
    assert resposta2.status_code == 302
    con = sqlite3.connect(gc.DB_PATH)
    hash_a = con.execute('SELECT senha FROM usuarios WHERE id = 1').fetchone()[0]
    con.close()
    assert gc.verificar_senha('senha-antiga', hash_a)


def test_senha_provisoria_tem_formato_ditavel():
    senha = gc.gerar_senha_provisoria()
    assert len(senha) == 9 and senha[4] == '-'
    assert gc.gerar_senha_provisoria() != senha
    assert not set('0O1lI') & set(senha)
