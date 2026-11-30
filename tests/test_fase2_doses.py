"""Fase 2, itens 1 e 2: resultado de cada dose (dada, recusada, não dada com
motivo) e autoria por conta nas evoluções e nas visitas.

Antes desta versão o sistema só guardava dose dada: recusa e dose não dada
ficavam iguais a "sem registro", e ninguém sabia o que tinha acontecido.
"""
import os
import sqlite3
import sys
from datetime import date, datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402

HOJE = date.today().isoformat()


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (1, 'Maria Souza', '1940-01-01', 1)")
    con.execute("INSERT INTO medicamentos (id, paciente_id, nome) VALUES (1, 1, 'Losartana')")
    con.execute("INSERT INTO horarios_medicamento (medicamento_id, horario) VALUES (1, '08:00'), (1, '20:00')")
    senha = gc.hash_senha('x')
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (1, 'Enf', 'e@a', ?, 'enfermeiro', 1)", (senha,))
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


def doses():
    return banco().execute('SELECT * FROM doses_administradas ORDER BY id').fetchall()


# ── Resultado de cada dose ──────────────────────────────────────────────

def test_dose_dada_continua_um_clique(cliente):
    cliente.post('/medicamento/1/administrar',
                 data={'csrf_token': 'tok', 'horario_previsto': '08:00', 'resultado': 'dada'})
    linha = doses()[0]
    assert linha['resultado'] == 'dada'
    assert linha['motivo'] is None
    assert linha['registrado_por_id'] == 1
    assert linha['horario_previsto'] == f'{HOJE}T08:00'


def test_dose_sem_resultado_no_formulario_vale_como_dada(cliente):
    cliente.post('/medicamento/1/administrar', data={'csrf_token': 'tok', 'horario_previsto': '08:00'})
    assert doses()[0]['resultado'] == 'dada'


def test_recusa_grava_resultado_e_motivo(cliente):
    cliente.post('/medicamento/1/administrar', data={
        'csrf_token': 'tok', 'horario_previsto': '08:00',
        'resultado': 'recusada', 'motivo': 'recusou', 'observacoes': 'cuspiu o comprimido'})
    linha = doses()[0]
    assert (linha['resultado'], linha['motivo']) == ('recusada', 'recusou')
    assert linha['observacoes'] == 'cuspiu o comprimido'


def test_nao_dada_sem_motivo_nao_grava_nada(cliente):
    cliente.post('/medicamento/1/administrar', data={
        'csrf_token': 'tok', 'horario_previsto': '08:00', 'resultado': 'nao_dada'})
    assert doses() == []


def test_resultado_inventado_nao_grava_nada(cliente):
    cliente.post('/medicamento/1/administrar', data={
        'csrf_token': 'tok', 'horario_previsto': '08:00', 'resultado': 'qualquer'})
    assert doses() == []


def test_motivo_inventado_nao_grava_nada(cliente):
    cliente.post('/medicamento/1/administrar', data={
        'csrf_token': 'tok', 'horario_previsto': '08:00',
        'resultado': 'nao_dada', 'motivo': 'porque_eu_quis'})
    assert doses() == []


# ── Cada dose casa com o horário que ela traz ───────────────────────────

def test_dose_das_20h_nao_marca_o_horario_das_8h(cliente):
    cliente.post('/medicamento/1/administrar',
                 data={'csrf_token': 'tok', 'horario_previsto': '20:00', 'resultado': 'dada'})
    with gc.get_db() as conn:
        remedio = gc._remedios_do_paciente(conn, 1, datetime.combine(date.today(), datetime.min.time()).replace(hour=21))[0]
    assert [(d['horario'], d['situacao']) for d in remedio['doses_hoje']] == [
        ('08:00', 'sem_registro'), ('20:00', 'dado')]


def test_dose_registrada_pela_ficha_preenche_o_horario_que_sobrou(cliente):
    # Sem horario_previsto, a dose não aponta para um horário: preenche o primeiro livre.
    cliente.post('/medicamento/1/administrar', data={'csrf_token': 'tok', 'resultado': 'dada'})
    with gc.get_db() as conn:
        remedio = gc._remedios_do_paciente(conn, 1, datetime.combine(date.today(), datetime.min.time()).replace(hour=21))[0]
    assert [d['situacao'] for d in remedio['doses_hoje']] == ['dado', 'sem_registro']


def test_recusa_aparece_para_a_equipe_como_recusada(cliente):
    cliente.post('/medicamento/1/administrar', data={
        'csrf_token': 'tok', 'horario_previsto': '08:00', 'resultado': 'recusada', 'motivo': 'recusou'})
    with gc.get_db() as conn:
        remedio = gc._remedios_do_paciente(conn, 1, datetime.combine(date.today(), datetime.min.time()).replace(hour=9))[0]
    dose = remedio['doses_hoje'][0]
    assert (dose['situacao'], dose['motivo']) == ('recusada', 'recusou')


def test_horario_ja_registrado_sai_das_doses_sem_registro(cliente):
    cliente.post('/medicamento/1/administrar', data={
        'csrf_token': 'tok', 'horario_previsto': '08:00', 'resultado': 'recusada', 'motivo': 'recusou'})
    with gc.get_db() as conn:
        atrasadas, _ = gc._doses_sem_registro(
            conn, 1, datetime.combine(date.today(), datetime.min.time()).replace(hour=12))
    assert [a['horario'] for a in atrasadas] == []


def test_dose_antiga_sem_resultado_continua_valendo_como_dada(cliente):
    con = banco()
    con.execute('UPDATE doses_administradas SET resultado = NULL')
    con.execute('INSERT INTO doses_administradas (medicamento_id, horario_previsto, administrado_por, resultado) '
                'VALUES (1, ?, ?, NULL)', (f'{HOJE}T08:00', 'Enf'))
    con.commit()
    with gc.get_db() as conn:
        remedio = gc._remedios_do_paciente(conn, 1, datetime.combine(date.today(), datetime.min.time()).replace(hour=9))[0]
    assert remedio['doses_hoje'][0]['situacao'] == 'dado'


# ── O que a família vê ──────────────────────────────────────────────────

def test_portal_da_familia_nao_diz_que_o_idoso_recusou():
    assert gc._dose_para_familia({'situacao': 'recusada', 'motivo': 'recusou'}) == {
        'situacao': 'nao_dada', 'motivo': ''}
    assert gc._dose_para_familia({'situacao': 'dado', 'motivo': ''})['situacao'] == 'dado'


# ── Autoria por conta ───────────────────────────────────────────────────

def test_evolucao_guarda_a_conta_que_registrou(cliente):
    cliente.post('/paciente/1/evolucao/nova', data={
        'csrf_token': 'tok', 'data_evolucao': HOJE, 'profissional': 'Dra. Lia',
        'especialidade': 'Clínica', 'descricao': 'Dormiu bem'})
    linha = banco().execute('SELECT * FROM evolucoes_medicas ORDER BY id DESC').fetchone()
    assert linha['profissional'] == 'Dra. Lia'
    assert (linha['conta_id'], linha['conta_nome']) == (1, 'Enf')


def test_visita_guarda_a_conta_que_registrou(cliente):
    cliente.post('/paciente/1/visita/nova', data={
        'csrf_token': 'tok', 'visitante_nome': 'Filha', 'data_visita': HOJE})
    linha = banco().execute('SELECT * FROM visitas ORDER BY id DESC').fetchone()
    assert (linha['conta_id'], linha['conta_nome']) == (1, 'Enf')
