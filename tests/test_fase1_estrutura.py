"""Fase 1 da auditoria: formulário do paciente sem perda de dados, dose da Agenda
com data, desligamento do residente (só administrador, com motivo e reativação)
e histórico de exclusões de registros clínicos."""
import json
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
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up' / 'exames'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, quarto, casa_id) VALUES (1, 'Maria Souza', '1940-01-01', '12', 1)")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, quarto, casa_id) VALUES (3, 'Outra Casa', '1940-01-01', '1', 2)")
    con.execute("INSERT INTO medicamentos (id, paciente_id, nome) VALUES (1, 1, 'Losartana')")
    con.execute("INSERT INTO horarios_medicamento (medicamento_id, horario) VALUES (1, '00:01')")
    con.execute("INSERT INTO evolucoes_medicas (id, paciente_id, data_evolucao, profissional, descricao) VALUES (1, 1, ?, 'Dra. Lia', 'Dormiu bem')", (HOJE,))
    con.execute("INSERT INTO evolucoes_medicas (id, paciente_id, data_evolucao, profissional, descricao) VALUES (2, 3, ?, 'X', 'Outra casa')", (HOJE,))
    senha = gc.hash_senha('x')
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (1, 'Enf', 'e@a', ?, 'enfermeiro', 1)", (senha,))
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (2, 'Adm', 'a@a', ?, 'admin', 1)", (senha,))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    c = gc.app.test_client()
    entrar(c, 1, 'enfermeiro')
    return c


def entrar(c, uid, perfil):
    with c.session_transaction() as s:
        s.clear()
        s.update(usuario_id=uid, usuario_nome='Adm' if perfil == 'admin' else 'Enf', usuario_perfil=perfil,
                 casa_id=1, paciente_id=None, casa_slug='casa-a', csrf_token='tok')


def banco():
    con = sqlite3.connect(gc.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


# ── Formulário do paciente ──────────────────────────────────────────────

def test_remover_o_primeiro_remedio_no_cadastro_nao_descarta_os_outros(cliente):
    cliente.post('/paciente/novo', data={
        'csrf_token': 'tok', 'nome': 'Ana', 'data_nascimento': '1940-01-01',
        'med_nome_1': 'Metformina', 'med_horario_1[]': '08:00',
        'med_nome_3': 'Sinvastatina', 'med_horario_3[]': ['20:00', '22:00'],
        'prof_nome_2': 'Dr. B', 'exame_tipo_5': 'Glicemia'})
    con = banco()
    pid = con.execute("SELECT id FROM pacientes WHERE nome = 'Ana'").fetchone()[0]
    nomes = [r[0] for r in con.execute('SELECT nome FROM medicamentos WHERE paciente_id = ? ORDER BY nome', (pid,))]
    assert nomes == ['Metformina', 'Sinvastatina']
    assert con.execute('SELECT COUNT(*) FROM horarios_medicamento h JOIN medicamentos m ON m.id = h.medicamento_id '
                       'WHERE m.paciente_id = ?', (pid,)).fetchone()[0] == 3
    assert con.execute('SELECT COUNT(*) FROM profissionais_consultados WHERE paciente_id = ?', (pid,)).fetchone()[0] == 1
    assert con.execute('SELECT COUNT(*) FROM exames WHERE paciente_id = ?', (pid,)).fetchone()[0] == 1


def test_editar_remove_so_o_profissional_retirado_e_guarda_no_historico(cliente):
    con = banco()
    con.execute("INSERT INTO profissionais_consultados (paciente_id, nome, especialidade) VALUES (1, 'Dr. A', 'Cardio'), (1, 'Dr. B', 'Geriatra')")
    con.commit()
    # O primeiro (índice 0) foi removido na tela; só o índice 1 chega.
    cliente.post('/paciente/1/editar', data={'csrf_token': 'tok', 'nome': 'Maria Souza', 'data_nascimento': '1940-01-01',
                                             'prof_nome_1': 'Dr. B', 'prof_especialidade_1': 'Geriatra'})
    assert [r[0] for r in con.execute('SELECT nome FROM profissionais_consultados WHERE paciente_id = 1')] == ['Dr. B']
    h = con.execute("SELECT * FROM historico_alteracoes WHERE entidade = 'profissional'").fetchall()
    assert len(h) == 1 and json.loads(h[0]['dados_antes'])['nome'] == 'Dr. A'


def test_editar_grava_remedio_novo_e_mostra_os_antigos_so_para_leitura(cliente):
    html = cliente.get('/paciente/1/editar').get_data(as_text=True)
    assert 'Losartana' in html
    assert 'name="med_nome_0"' not in html  # remédio existente não é mais um campo que finge salvar
    cliente.post('/paciente/1/editar', data={'csrf_token': 'tok', 'nome': 'Maria Souza', 'data_nascimento': '1940-01-01',
                                             'med_nome_0': 'Dipirona', 'med_horario_0[]': '14:00'})
    con = banco()
    nomes = sorted(r[0] for r in con.execute('SELECT nome FROM medicamentos WHERE paciente_id = 1 AND ativo = 1'))
    assert nomes == ['Dipirona', 'Losartana']


def test_indices_do_form_acha_os_blocos_com_buracos():
    assert gc.indices_do_form({'med_nome_3': 'a', 'med_nome_0': 'b', 'med_nomeX': 'c', 'med_nome_10': ''},
                              'med_nome_') == [0, 3, 10]


# ── Dose registrada pela Agenda ─────────────────────────────────────────

def test_hora_sozinha_ganha_a_data_de_hoje():
    agora = datetime(2026, 11, 30, 9, 15)
    assert gc.normalizar_horario_previsto('08:00', agora) == '2026-11-30T08:00'
    assert gc.normalizar_horario_previsto('08:00:00', agora) == '2026-11-30T08:00'
    assert gc.normalizar_horario_previsto('2026-11-29T20:00:00', agora) == '2026-11-29T20:00:00'
    assert gc.normalizar_horario_previsto('', agora) == agora.isoformat()


def test_dose_pela_agenda_some_das_pendencias_do_hoje(cliente):
    cliente.post('/medicamento/1/administrar', data={'csrf_token': 'tok', 'horario_previsto': '00:01'})
    con = banco()
    assert con.execute('SELECT horario_previsto FROM doses_administradas').fetchone()[0] == HOJE + 'T00:01'
    with gc.get_db() as conn:
        atrasadas, proximas = gc._doses_sem_registro(conn, 1)
    assert not [a for a in atrasadas + proximas if a['medicamento'] == 'Losartana']


def test_doses_antigas_da_agenda_sao_corrigidas_ao_iniciar(cliente):
    con = banco()
    con.execute("INSERT INTO doses_administradas (medicamento_id, horario_previsto, horario_administrado) "
                "VALUES (1, '08:00', '2026-11-20 11:05:00')")
    con.execute("INSERT INTO doses_administradas (medicamento_id, horario_previsto, horario_administrado) "
                "VALUES (1, '2026-11-21T09:00:00', '2026-11-21 12:00:00')")
    con.commit()
    gc.init_db()
    gc.init_db()  # rodar de novo não muda nada
    valores = [r[0] for r in con.execute('SELECT horario_previsto FROM doses_administradas ORDER BY id')]
    assert valores[0].endswith('T08:00') and len(valores[0]) == 16
    assert valores[1] == '2026-11-21T09:00:00'


# ── Desligamento do residente ───────────────────────────────────────────

def test_enfermeiro_nao_desliga_residente(cliente):
    cliente.post('/paciente/1/excluir', data={'csrf_token': 'tok', 'motivo': 'alta'})
    assert banco().execute('SELECT ativo FROM pacientes WHERE id = 1').fetchone()[0] == 1
    assert 'Desligar residente' not in cliente.get('/paciente/1').get_data(as_text=True)


def test_admin_desliga_com_motivo_e_reativa(cliente):
    entrar(cliente, 2, 'admin')
    assert 'Desligar residente' in cliente.get('/paciente/1').get_data(as_text=True)
    cliente.post('/paciente/1/excluir', data={'csrf_token': 'tok'})  # sem motivo
    assert banco().execute('SELECT ativo FROM pacientes WHERE id = 1').fetchone()[0] == 1

    cliente.post('/paciente/1/excluir', data={'csrf_token': 'tok', 'motivo': 'transferencia',
                                              'data_desligamento': '2026-11-28', 'obs_desligamento': 'Foi para Casa Sol'})
    p = banco().execute('SELECT * FROM pacientes WHERE id = 1').fetchone()
    assert p['ativo'] == 0 and p['motivo_desligamento'] == 'transferencia'
    assert p['data_desligamento'] == '2026-11-28' and p['desligado_por'] == 2
    # dados clínicos continuam no banco
    assert banco().execute('SELECT COUNT(*) FROM medicamentos WHERE paciente_id = 1').fetchone()[0] == 1
    html = cliente.get('/pacientes/desligados').get_data(as_text=True)
    assert 'Maria Souza' in html and 'Transferência' in html and 'Outra Casa' not in html

    cliente.post('/paciente/1/reativar', data={'csrf_token': 'tok'})
    p = banco().execute('SELECT * FROM pacientes WHERE id = 1').fetchone()
    assert p['ativo'] == 1 and p['motivo_desligamento'] is None
    acoes = [r[0] for r in banco().execute('SELECT acao FROM historico_alteracoes ORDER BY id')]
    assert acoes == ['desligar', 'reativar']


def test_desligados_e_historico_so_para_admin(cliente):
    for url in ('/pacientes/desligados', '/historico'):
        r = cliente.get(url)
        assert r.status_code == 302
    entrar(cliente, 2, 'admin')
    assert cliente.get('/pacientes/desligados').status_code == 200
    assert cliente.get('/historico').status_code == 200


def test_admin_nao_reativa_paciente_de_outra_casa(cliente):
    con = banco()
    con.execute('UPDATE pacientes SET ativo = 0 WHERE id = 3'); con.commit()
    entrar(cliente, 2, 'admin')
    cliente.post('/paciente/3/reativar', data={'csrf_token': 'tok'})
    assert con.execute('SELECT ativo FROM pacientes WHERE id = 3').fetchone()[0] == 0


# ── Histórico de exclusões ──────────────────────────────────────────────

def test_apagar_evolucao_guarda_copia_no_historico(cliente):
    cliente.post('/evolucao/1/excluir', data={'csrf_token': 'tok'})
    con = banco()
    assert con.execute('SELECT COUNT(*) FROM evolucoes_medicas WHERE id = 1').fetchone()[0] == 0
    h = con.execute("SELECT * FROM historico_alteracoes WHERE entidade = 'evolucao'").fetchone()
    assert h['usuario_id'] == 1 and h['paciente_id'] == 1 and h['casa_id'] == 1
    assert json.loads(h['dados_antes'])['descricao'] == 'Dormiu bem'
    entrar(cliente, 2, 'admin')
    assert 'Dormiu bem' in cliente.get('/historico').get_data(as_text=True)


def test_nao_apaga_evolucao_de_outra_casa(cliente):
    cliente.post('/evolucao/2/excluir', data={'csrf_token': 'tok'})
    con = banco()
    assert con.execute('SELECT COUNT(*) FROM evolucoes_medicas WHERE id = 2').fetchone()[0] == 1
    assert con.execute('SELECT COUNT(*) FROM historico_alteracoes').fetchone()[0] == 0


def test_suspender_remedio_vai_para_o_historico(cliente):
    cliente.post('/medicamento/1/excluir', data={'csrf_token': 'tok'})
    con = banco()
    assert con.execute('SELECT ativo FROM medicamentos WHERE id = 1').fetchone()[0] == 0
    assert con.execute("SELECT acao FROM historico_alteracoes WHERE entidade = 'medicamento'").fetchone()[0] == 'suspender'


def test_apagar_exame_guarda_o_arquivo(cliente):
    os.makedirs(gc.UPLOAD_FOLDER, exist_ok=True)
    caminho = os.path.join(gc.UPLOAD_FOLDER, 'abc.pdf')
    with open(caminho, 'wb') as f:
        f.write(b'%PDF-1.4')
    con = banco()
    con.execute("INSERT INTO exames (id, paciente_id, tipo_exame, data_exame, arquivo_nome) VALUES (9, 1, 'Raio-X', ?, 'abc.pdf')", (HOJE,))
    con.commit()
    cliente.post('/exame/9/excluir', data={'csrf_token': 'tok'})
    assert con.execute('SELECT COUNT(*) FROM exames WHERE id = 9').fetchone()[0] == 0
    assert os.path.exists(caminho)
    # sem a linha do exame, o arquivo não abre para ninguém
    assert cliente.get('/exame/arquivo/abc.pdf').status_code == 403


def test_suporte_da_plataforma_nao_abre_exame_de_casa(cliente):
    os.makedirs(gc.UPLOAD_FOLDER, exist_ok=True)
    with open(os.path.join(gc.UPLOAD_FOLDER, 'x.pdf'), 'wb') as f:
        f.write(b'%PDF-1.4')
    con = banco()
    con.execute("INSERT INTO exames (paciente_id, tipo_exame, data_exame, arquivo_nome) VALUES (1, 'Raio-X', ?, 'x.pdf')", (HOJE,))
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil) VALUES (9, 'Suporte', 's@s', 'x', 'superadmin')")
    con.commit()
    with cliente.session_transaction() as s:
        s.clear()
        s.update(usuario_id=9, usuario_nome='Suporte', usuario_perfil='superadmin', casa_id=None, csrf_token='tok')
    assert cliente.get('/exame/arquivo/x.pdf').status_code == 403
    entrar(cliente, 1, 'enfermeiro')
    assert cliente.get('/exame/arquivo/x.pdf').status_code == 200


def test_campo_vazio_no_editar_nao_vira_none(cliente):
    html = cliente.get('/paciente/1/editar').get_data(as_text=True)
    assert 'value="None"' not in html and '>None<' not in html
