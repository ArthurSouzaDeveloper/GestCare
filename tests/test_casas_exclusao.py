"""Exclusão de casa pelo suporte: some da lista (reversível), restaurar e
apagar de vez com tudo o que é da casa.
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
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES "
                "(1, 'Idoso A', '1940-01-01', 1), (2, 'Idoso B', '1940-01-01', 2)")
    con.execute("INSERT INTO evolucoes_medicas (paciente_id, data_evolucao, descricao) VALUES "
                "(1, '2026-01-01', 'nota A'), (2, '2026-01-01', 'nota B')")
    senha = gc.hash_senha('senha123')
    for u in [(1, 'Admin A', 'a@a', 'admin', 1), (2, 'Admin B', 'a@b', 'admin', 2),
              (9, 'Suporte', 's@s', 'superadmin', None)]:
        con.execute('INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) '
                    'VALUES (?, ?, ?, ?, ?, ?)', (*u[:3], senha, *u[3:]))
    con.commit()
    con.close()
    gc.app.config['TESTING'] = True
    return gc.app.test_client()


def entrar(cliente, perfil='superadmin', usuario_id=9, casa_id=None):
    with cliente.session_transaction() as s:
        s.update(usuario_id=usuario_id, usuario_nome='Suporte', usuario_perfil=perfil,
                 casa_id=casa_id, csrf_token='tok')


def consulta(sql, *params):
    con = sqlite3.connect(gc.DB_PATH)
    linhas = con.execute(sql, params).fetchall()
    con.close()
    return linhas


def test_excluir_tira_da_lista_sem_apagar_nada(cliente):
    entrar(cliente)
    cliente.post('/admin/casas/1/excluir', data={'csrf_token': 'tok'})
    assert consulta('SELECT ativo, excluida_em IS NOT NULL FROM casas WHERE id = 1')[0] == (0, 1)
    # nada foi apagado
    assert consulta('SELECT COUNT(*) FROM pacientes WHERE casa_id = 1')[0][0] == 1
    assert consulta('SELECT COUNT(*) FROM usuarios WHERE casa_id = 1')[0][0] == 1

    corpo = cliente.get('/admin/casas').get_data(as_text=True)
    assert '/admin/casas/1/acessos' not in corpo
    assert '/admin/casas/2/acessos' in corpo
    corpo_ex = cliente.get('/admin/casas?ver=excluidas').get_data(as_text=True)
    assert '/admin/casas/1/restaurar' in corpo_ex
    assert '/admin/casas/2/restaurar' not in corpo_ex


def test_restaurar_devolve_o_acesso(cliente):
    entrar(cliente)
    cliente.post('/admin/casas/1/excluir', data={'csrf_token': 'tok'})
    cliente.post('/admin/casas/1/restaurar', data={'csrf_token': 'tok'})
    assert consulta('SELECT ativo, excluida_em FROM casas WHERE id = 1')[0] == (1, None)


def test_apagar_de_vez_exige_casa_excluida_e_o_nome_certo(cliente):
    entrar(cliente)
    # ainda não está em "Excluídas"
    cliente.post('/admin/casas/1/apagar', data={'csrf_token': 'tok', 'confirmacao': 'Casa A'})
    assert consulta('SELECT COUNT(*) FROM casas WHERE id = 1')[0][0] == 1

    cliente.post('/admin/casas/1/excluir', data={'csrf_token': 'tok'})
    # nome errado não apaga
    cliente.post('/admin/casas/1/apagar', data={'csrf_token': 'tok', 'confirmacao': 'casa a'})
    assert consulta('SELECT COUNT(*) FROM casas WHERE id = 1')[0][0] == 1


def test_apagar_de_vez_leva_os_dados_da_casa_e_so_dela(cliente):
    entrar(cliente)
    cliente.post('/admin/casas/1/excluir', data={'csrf_token': 'tok'})
    cliente.post('/admin/casas/1/apagar', data={'csrf_token': 'tok', 'confirmacao': 'Casa A'})

    assert consulta('SELECT COUNT(*) FROM casas WHERE id = 1')[0][0] == 0
    assert consulta('SELECT COUNT(*) FROM pacientes WHERE casa_id = 1')[0][0] == 0
    assert consulta('SELECT COUNT(*) FROM usuarios WHERE casa_id = 1')[0][0] == 0
    assert consulta('SELECT COUNT(*) FROM evolucoes_medicas WHERE paciente_id = 1')[0][0] == 0
    # a outra casa continua inteira
    assert consulta('SELECT COUNT(*) FROM casas WHERE id = 2')[0][0] == 1
    assert consulta('SELECT COUNT(*) FROM pacientes WHERE casa_id = 2')[0][0] == 1
    assert consulta('SELECT COUNT(*) FROM evolucoes_medicas WHERE paciente_id = 2')[0][0] == 1


def test_admin_da_casa_nao_exclui_casa(cliente):
    entrar(cliente, perfil='admin', usuario_id=1, casa_id=1)
    for rota in ('/admin/casas/1/excluir', '/admin/casas/1/restaurar', '/admin/casas/1/apagar'):
        assert cliente.post(rota, data={'csrf_token': 'tok', 'confirmacao': 'Casa A'}).status_code == 302
    assert consulta('SELECT ativo, excluida_em FROM casas WHERE id = 1')[0] == (1, None)


def test_quem_e_da_casa_excluida_nao_entra(cliente):
    entrar(cliente)
    cliente.post('/admin/casas/1/excluir', data={'csrf_token': 'tok'})
    with cliente.session_transaction() as s:
        s.clear()
        s['csrf_token'] = 'tok'
    resposta = cliente.post('/login', data={'email': 'a@a', 'senha': 'senha123', 'csrf_token': 'tok'},
                            follow_redirects=True)
    assert 'temporariamente desativado' in resposta.get_data(as_text=True)
    with cliente.session_transaction() as s:
        assert 'usuario_id' not in s
