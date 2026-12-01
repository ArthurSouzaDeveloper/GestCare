"""Fase 2, item 2: a mesma informação não é mais digitada em dois lugares.

As doenças ficam em Condições e os remédios em Medicamentos. O texto solto
que já existia não é apagado: fica visível como anotação antiga até alguém
mover, e o sistema não converte nada sozinho.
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
    con.execute("INSERT INTO comorbidades_dieta (paciente_id, comorbidades, dieta_especifica) "
                "VALUES (1, 'Obesidade, Insuficiência renal; Osteoporose', 'Dieta livre')")
    con.execute("INSERT INTO ficha_psicologica (paciente_id, antecedentes, diagnosticos_mentais, medicacao_psiquiatrica) "
                "VALUES (1, 'Nada', 'Depressão, Ansiedade', 'Sertralina')")
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (1, 'Enf', 'e@a', ?, 'enfermeiro', 1)",
                (gc.hash_senha('x'),))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    c = gc.app.test_client()
    with c.session_transaction() as s:
        s.update(usuario_id=1, usuario_nome='Enf', usuario_perfil='enfermeiro',
                 casa_id=1, paciente_id=None, casa_slug='casa-a', csrf_token='tok')
    return c


def banco():
    con = sqlite3.connect(gc.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def condicoes():
    return [r['nome'] for r in banco().execute(
        'SELECT nome FROM condicoes WHERE paciente_id = 1 ORDER BY id')]


def test_texto_vira_uma_condicao_por_item(cliente):
    cliente.post('/paciente/1/condicoes/importar', data={'csrf_token': 'tok', 'origem': 'comorbidades'})
    assert condicoes() == ['Obesidade', 'Insuficiência renal', 'Osteoporose']
    assert banco().execute('SELECT comorbidades FROM comorbidades_dieta WHERE paciente_id = 1').fetchone()[0] is None


def test_diagnosticos_psiquiatricos_tambem_viram_condicao(cliente):
    cliente.post('/paciente/1/condicoes/importar', data={'csrf_token': 'tok', 'origem': 'diagnosticos_mentais'})
    assert condicoes() == ['Depressão', 'Ansiedade']
    assert banco().execute(
        'SELECT diagnosticos_mentais FROM ficha_psicologica WHERE paciente_id = 1').fetchone()[0] is None


def test_condicao_que_ja_existe_nao_vira_duplicata(cliente):
    con = banco()
    con.execute("INSERT INTO condicoes (paciente_id, nome) VALUES (1, 'obesidade')")
    con.commit()
    cliente.post('/paciente/1/condicoes/importar', data={'csrf_token': 'tok', 'origem': 'comorbidades'})
    assert condicoes() == ['obesidade', 'Insuficiência renal', 'Osteoporose']


def test_origem_inventada_nao_mexe_em_nada(cliente):
    cliente.post('/paciente/1/condicoes/importar', data={'csrf_token': 'tok', 'origem': 'qualquer'})
    assert condicoes() == []
    assert banco().execute('SELECT comorbidades FROM comorbidades_dieta WHERE paciente_id = 1').fetchone()[0]


def test_a_importacao_fica_no_historico(cliente):
    cliente.post('/paciente/1/condicoes/importar', data={'csrf_token': 'tok', 'origem': 'comorbidades'})
    linha = banco().execute("SELECT * FROM historico_alteracoes WHERE acao = 'mover'").fetchone()
    assert linha is not None
    assert 'Obesidade' in linha['dados_antes']


def test_salvar_dieta_nao_apaga_a_anotacao_antiga(cliente):
    # O formulário novo não manda mais o campo comorbidades.
    cliente.post('/paciente/1/dieta/salvar', data={
        'csrf_token': 'tok', 'dieta_especifica': 'Dieta hipossódica', 'consistencia_alimento': 'Pastosa'})
    linha = banco().execute('SELECT * FROM comorbidades_dieta WHERE paciente_id = 1').fetchone()
    assert linha['comorbidades'] == 'Obesidade, Insuficiência renal; Osteoporose'
    assert linha['dieta_especifica'] == 'Dieta hipossódica'


def test_salvar_psicologico_nao_apaga_as_anotacoes_antigas(cliente):
    cliente.post('/paciente/1/psicologico/salvar', data={
        'csrf_token': 'tok', 'antecedentes': 'Revisado', 'comportamento': 'Calma'})
    linha = banco().execute('SELECT * FROM ficha_psicologica WHERE paciente_id = 1').fetchone()
    assert linha['diagnosticos_mentais'] == 'Depressão, Ansiedade'
    assert linha['medicacao_psiquiatrica'] == 'Sertralina'
    assert linha['antecedentes'] == 'Revisado'
