"""A própria pessoa encerra sua conta, inclusive o responsável (LGPD, art. 18)."""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402

SENHA = 'segredo123'


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, 'IDENTIDADE_FOLDER', str(tmp_path / 'ident'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (1, 'Maria', '1940-01-01', 1)")
    senha = gc.hash_senha(SENHA)
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (1, 'Enf', 'e@a', ?, 'enfermeiro', 1)", (senha,))
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (2, 'Adm', 'a@a', ?, 'admin', 1)", (senha,))
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id, paciente_id) VALUES (3, 'Filha', 'f@a', ?, 'responsavel', 1, 1)", (senha,))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    c = gc.app.test_client()
    entrar(c, 1, 'enfermeiro')
    return c


def entrar(c, uid, perfil, paciente_id=None):
    with c.session_transaction() as s:
        s.clear()
        s.update(usuario_id=uid, usuario_nome='U', usuario_perfil=perfil, casa_id=1,
                 paciente_id=paciente_id, casa_slug='casa-a', csrf_token='tok')


def banco():
    con = sqlite3.connect(gc.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def excluir(c, **extra):
    dados = {'csrf_token': 'tok', 'senha_atual': SENHA, 'confirmar': 'sim'}
    dados.update(extra)
    return c.post('/meu-perfil/excluir', data=dados)


def test_enfermeiro_exclui_a_propria_conta_e_perde_o_acesso(cliente):
    excluir(cliente)
    u = banco().execute('SELECT * FROM usuarios WHERE id = 1').fetchone()
    assert u['ativo'] == 0 and u['excluido_em'] and u['excluido_por'] == 1
    with cliente.session_transaction() as s:
        assert 'usuario_id' not in s
    assert cliente.get('/hoje').status_code == 302
    # fica na lista de excluídos do administrador, pronto para restaurar
    entrar(cliente, 2, 'admin')
    assert 'Enf' in cliente.get('/usuarios?ver=excluidos').get_data(as_text=True)


def test_responsavel_exclui_a_propria_conta(cliente):
    entrar(cliente, 3, 'responsavel', paciente_id=1)
    assert 'Quero excluir minha conta' in cliente.get('/meu-perfil').get_data(as_text=True)
    excluir(cliente)
    con = banco()
    assert con.execute('SELECT ativo FROM usuarios WHERE id = 3').fetchone()[0] == 0
    # a ficha do idoso continua com a casa
    assert con.execute('SELECT COUNT(*) FROM pacientes WHERE id = 1').fetchone()[0] == 1
    assert con.execute("SELECT acao, entidade FROM historico_alteracoes").fetchone()[0] == 'excluir'


def test_senha_errada_nao_exclui(cliente):
    excluir(cliente, senha_atual='outra')
    assert banco().execute('SELECT ativo FROM usuarios WHERE id = 1').fetchone()[0] == 1


def test_sem_marcar_a_confirmacao_nao_exclui(cliente):
    excluir(cliente, confirmar='')
    assert banco().execute('SELECT ativo FROM usuarios WHERE id = 1').fetchone()[0] == 1


def test_unico_administrador_nao_pode_sair(cliente):
    entrar(cliente, 2, 'admin')
    html = cliente.get('/meu-perfil').get_data(as_text=True)
    assert 'único administrador' in html and 'Quero excluir minha conta' not in html
    excluir(cliente)
    assert banco().execute('SELECT ativo FROM usuarios WHERE id = 2').fetchone()[0] == 1


def test_administrador_sai_quando_existe_outro(cliente):
    con = banco()
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (4, 'Adm2', 'a2@a', ?, 'admin', 1)",
                (gc.hash_senha(SENHA),))
    con.commit()
    entrar(cliente, 2, 'admin')
    excluir(cliente)
    assert con.execute('SELECT ativo FROM usuarios WHERE id = 2').fetchone()[0] == 0


def test_suporte_da_plataforma_nao_exclui_a_propria_conta(cliente):
    con = banco()
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil) VALUES (9, 'Suporte', 's@s', ?, 'superadmin')",
                (gc.hash_senha(SENHA),))
    con.commit()
    with cliente.session_transaction() as s:
        s.clear()
        s.update(usuario_id=9, usuario_nome='S', usuario_perfil='superadmin', casa_id=None, csrf_token='tok')
    excluir(cliente)
    assert con.execute('SELECT ativo FROM usuarios WHERE id = 9').fetchone()[0] == 1


def test_responsavel_pode_apagar_as_proprias_fotos_ao_sair(cliente):
    os.makedirs(gc.IDENTIDADE_FOLDER, exist_ok=True)
    for nome in ('doc.jpg', 'rosto.jpg'):
        with open(os.path.join(gc.IDENTIDADE_FOLDER, nome), 'wb') as f:
            f.write(b'\xff\xd8\xff')
    con = banco()
    con.execute("INSERT INTO verificacoes_identidade (casa_id, tipo_pessoa, pessoa_id, foto_documento, foto_rosto, status) "
                "VALUES (1, 'responsavel', 3, 'doc.jpg', 'rosto.jpg', 'aprovado')")
    con.commit()
    entrar(cliente, 3, 'responsavel', paciente_id=1)
    excluir(cliente, apagar_identidade='sim')
    assert con.execute("SELECT COUNT(*) FROM verificacoes_identidade WHERE pessoa_id = 3").fetchone()[0] == 0
    assert not os.path.exists(os.path.join(gc.IDENTIDADE_FOLDER, 'doc.jpg'))


def test_sem_marcar_a_caixa_as_fotos_continuam(cliente):
    con = banco()
    con.execute("INSERT INTO verificacoes_identidade (casa_id, tipo_pessoa, pessoa_id, foto_documento, foto_rosto, status) "
                "VALUES (1, 'responsavel', 3, 'doc.jpg', 'rosto.jpg', 'aprovado')")
    con.commit()
    entrar(cliente, 3, 'responsavel', paciente_id=1)
    excluir(cliente)
    assert con.execute("SELECT COUNT(*) FROM verificacoes_identidade WHERE pessoa_id = 3").fetchone()[0] == 1
