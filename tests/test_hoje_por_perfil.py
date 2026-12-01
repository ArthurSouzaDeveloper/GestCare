"""Fase 2, item 3: o painel Hoje se organiza pela função de quem abriu.

A enfermagem começa pelo cuidado (doses e antibióticos). A administração
começa pelo que espera decisão dela (documentos e exames sem laudo).
Ninguém perde informação: as duas funções veem os dois blocos.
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
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (1, 'Maria', '1940-01-01', 1)")
    con.execute("INSERT INTO medicamentos (id, paciente_id, nome) VALUES (1, 1, 'Losartana')")
    con.execute("INSERT INTO horarios_medicamento (medicamento_id, horario) VALUES (1, '00:01')")
    con.execute("INSERT INTO exames (paciente_id, tipo_exame, data_exame) VALUES (1, 'Hemograma', date('now'))")
    con.execute("INSERT INTO verificacoes_identidade (casa_id, tipo_pessoa, pessoa_id, foto_documento, foto_rosto, status) "
                "VALUES (1, 'responsavel', 9, 'd.jpg', 'r.jpg', 'pendente')")
    senha = gc.hash_senha('x')
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (1, 'Enf', 'e@a', ?, 'enfermeiro', 1)", (senha,))
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (2, 'Adm', 'a@a', ?, 'admin', 1)", (senha,))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    return gc.app.test_client()


def abrir_hoje(c, uid, perfil):
    with c.session_transaction() as s:
        s.clear()
        s.update(usuario_id=uid, usuario_nome='X', usuario_perfil=perfil,
                 casa_id=1, paciente_id=None, casa_slug='casa-a', csrf_token='tok')
    return c.get('/hoje').get_data(as_text=True)


def test_enfermagem_ve_o_cuidado_primeiro(cliente):
    html = abrir_hoje(cliente, 1, 'enfermeiro')
    assert html.index('Cuidado agora') < html.index('Administração')


def test_administracao_ve_o_que_espera_decisao_primeiro(cliente):
    html = abrir_hoje(cliente, 2, 'admin')
    assert html.index('Administração') < html.index('Cuidado agora')


def test_documentos_a_revisar_so_aparecem_para_a_administracao(cliente):
    assert 'Documentos aguardando revisão' in abrir_hoje(cliente, 2, 'admin')
    assert 'Documentos aguardando revisão' not in abrir_hoje(cliente, 1, 'enfermeiro')


def test_as_duas_funcoes_continuam_vendo_os_dois_blocos(cliente):
    for uid, perfil in ((1, 'enfermeiro'), (2, 'admin')):
        html = abrir_hoje(cliente, uid, perfil)
        assert 'Cuidado agora' in html and 'Administração' in html


def test_o_indicador_de_doses_sem_registro_e_da_enfermagem(cliente):
    assert 'Doses sem registro' in abrir_hoje(cliente, 1, 'enfermeiro')
    assert 'Doses sem registro' not in abrir_hoje(cliente, 2, 'admin')
