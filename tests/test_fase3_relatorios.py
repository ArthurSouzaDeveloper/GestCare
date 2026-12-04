"""Fase 3: os três relatórios (ocupação, ocorrências do mês, doses).

Regras que importam: relatório é leitura — nada é escrito no banco;
ocorrência cancelada fica fora da conta mas aparece à parte; o relatório de
doses mostra o que a equipe registrou, não procura dose que ninguém
registrou; nada atravessa a fronteira da casa; e tudo baixa em CSV.
"""
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402

MES = date.today().strftime('%Y-%m')
AGORA = datetime.now()
HA_UMA_HORA = (AGORA - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id, grau_dependencia) "
                "VALUES (1, 'Maria', '1940-01-01', 1, 'III'), (2, 'João', '1938-02-02', 1, NULL),"
                "(3, 'De Fora', '1940-01-01', 2, 'I')")
    senha = gc.hash_senha('x')
    for uid, perfil in ((1, 'admin'), (3, 'enfermeiro')):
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
                 casa_slug='casa-a', csrf_token='tok')


def sql(*comandos):
    con = sqlite3.connect(gc.DB_PATH)
    for c in comandos:
        con.execute(c)
    con.commit(); con.close()


def ocorrencia(paciente=1, tipo='queda', gravidade='grave', casa=1, cancelada=False, lesao=1):
    sql("INSERT INTO ocorrencias (casa_id, paciente_id, tipo, gravidade, ocorrido_em, descricao,"
        " houve_lesao, vigilancia_devida, cancelada_em, cancelada_motivo) VALUES "
        f"({casa}, {paciente}, '{tipo}', '{gravidade}', '{HA_UMA_HORA}', 'caiu no banho', {lesao},"
        f" {lesao}, {'datetime(\'now\')' if cancelada else 'NULL'},"
        f" {chr(39) + 'engano' + chr(39) if cancelada else 'NULL'})")


def dose(resultado='nao_dada', motivo='recusou', paciente=1):
    sql(f"INSERT INTO medicamentos (paciente_id, nome, dosagem, ativo) VALUES ({paciente}, 'Losartana', '50mg', 1)")
    con = sqlite3.connect(gc.DB_PATH)
    mid = con.execute('SELECT MAX(id) FROM medicamentos').fetchone()[0]
    con.execute("INSERT INTO doses_administradas (medicamento_id, horario_previsto, "
                "horario_administrado, administrado_por, resultado, motivo) VALUES (?,?,?,?,?,?)",
                (mid, AGORA.strftime('%Y-%m-%dT08:00'), AGORA.strftime('%Y-%m-%d %H:%M'),
                 'Enf. Carla', resultado, motivo))
    con.commit(); con.close()


def contar_tudo():
    con = sqlite3.connect(gc.DB_PATH)
    tabelas = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
    total = {t: con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in tabelas}
    con.close()
    return total


# ── relatório é leitura ───────────────────────────────────────────────

def test_abrir_os_relatorios_nao_escreve_nada(cliente):
    ocorrencia(); dose()
    antes = contar_tudo()
    for rota in ('/relatorios', '/relatorios/ocupacao', '/relatorios/ocorrencias',
                 '/relatorios/doses'):
        assert cliente.get(f'{rota}?mes={MES}').status_code == 200
    assert contar_tudo() == antes


def test_so_administracao_abre(cliente):
    entrar(cliente, 3, 'enfermeiro')
    for rota in ('/relatorios', '/relatorios/ocupacao', '/relatorios/ocorrencias',
                 '/relatorios/doses'):
        assert cliente.get(rota).status_code == 403


def test_mes_invalido_vira_o_atual(cliente):
    with gc.app.test_request_context('/relatorios?mes=2026-13'):
        assert gc._mes_do_pedido() == MES
    with gc.app.test_request_context('/relatorios?mes=banana'):
        assert gc._mes_do_pedido() == MES
    with gc.app.test_request_context('/relatorios?mes=2026-03'):
        assert gc._mes_do_pedido() == '2026-03'


# ── ocupação ──────────────────────────────────────────────────────────

def test_ocupacao_conta_leitos_e_graus(cliente):
    sql("INSERT INTO quartos (id, casa_id, nome) VALUES (1, 1, '12')",
        "INSERT INTO leitos (id, quarto_id, nome) VALUES (1, 1, 'A'), (2, 1, 'B')",
        'UPDATE pacientes SET leito_id = 1 WHERE id = 1')
    html = cliente.get(f'/relatorios/ocupacao?mes={MES}').get_data(as_text=True)
    assert 'Quarto 12' in html
    assert '50%' in html          # 1 de 2 leitos
    assert 'Sem grau avaliado' in html   # o João não foi avaliado


def test_ocupacao_sem_leitos_nao_inventa_taxa(cliente):
    html = cliente.get(f'/relatorios/ocupacao?mes={MES}').get_data(as_text=True)
    assert 'Sem leitos cadastrados' in html


def test_ocupacao_mostra_entradas_e_saidas_do_mes(cliente):
    sql("UPDATE pacientes SET ativo = 0, desligado_em = datetime('now', 'localtime'), "
        "data_desligamento = date('now', 'localtime'), motivo_desligamento = 'foi para a família' "
        'WHERE id = 2')
    html = cliente.get(f'/relatorios/ocupacao?mes={MES}').get_data(as_text=True)
    assert 'João' in html and 'foi para a família' in html


def test_ocupacao_csv(cliente):
    sql("INSERT INTO quartos (id, casa_id, nome) VALUES (1, 1, '12')",
        "INSERT INTO leitos (id, quarto_id, nome) VALUES (1, 1, 'A')")
    r = cliente.get(f'/relatorios/ocupacao?mes={MES}&csv=1')
    assert r.status_code == 200 and 'text/csv' in r.headers['Content-Type']
    texto = r.get_data(as_text=True)
    assert 'Quarto;Leitos;Ocupados;Livres' in texto and 'TOTAL' in texto


# ── ocorrências ───────────────────────────────────────────────────────

def test_ocorrencias_conta_por_tipo_e_gravidade(cliente):
    ocorrencia(tipo='queda', gravidade='grave')
    ocorrencia(tipo='engasgo', gravidade='leve', lesao=0)
    html = cliente.get(f'/relatorios/ocorrencias?mes={MES}').get_data(as_text=True)
    assert '2 ocorrências registradas' in html
    assert 'Engasgo ou broncoaspiração' in html


def test_cancelada_fica_fora_da_conta_mas_aparece(cliente):
    ocorrencia()
    ocorrencia(cancelada=True)
    html = cliente.get(f'/relatorios/ocorrencias?mes={MES}').get_data(as_text=True)
    assert '1 ocorrência registrada' in html
    assert 'Canceladas' in html and 'engano' in html


def test_vigilancia_pendente_no_relatorio(cliente):
    ocorrencia(lesao=1)
    html = cliente.get(f'/relatorios/ocorrencias?mes={MES}').get_data(as_text=True)
    assert 'Ainda sem notificação registrada' in html


def test_ocorrencia_de_outra_casa_fica_de_fora(cliente):
    ocorrencia(paciente=3, casa=2)
    html = cliente.get(f'/relatorios/ocorrencias?mes={MES}').get_data(as_text=True)
    assert '0 ocorrências registradas' in html
    assert 'De Fora' not in html


def test_ocorrencias_csv(cliente):
    ocorrencia()
    r = cliente.get(f'/relatorios/ocorrencias?mes={MES}&csv=1')
    texto = r.get_data(as_text=True)
    assert 'Quando;Residente;Tipo' in texto and 'Maria' in texto


# ── doses ─────────────────────────────────────────────────────────────

def test_doses_lista_so_o_que_foi_registrado_como_nao_dado(cliente):
    dose(resultado='nao_dada', motivo='sem_estoque')
    dose(resultado='dada', motivo=None)
    html = cliente.get(f'/relatorios/doses?mes={MES}').get_data(as_text=True)
    assert '1 de 2 doses registradas no mês' in html
    assert 'Remédio em falta' in html


def test_doses_recusada_entra_com_o_rotulo_certo(cliente):
    dose(resultado='recusada', motivo=None)
    html = cliente.get(f'/relatorios/doses?mes={MES}').get_data(as_text=True)
    assert 'Recusada' in html


def test_doses_de_outra_casa_ficam_de_fora(cliente):
    dose(paciente=3)
    html = cliente.get(f'/relatorios/doses?mes={MES}').get_data(as_text=True)
    assert '0 de 0 doses registradas no mês' in html


def test_doses_diz_que_nao_procura_dose_sem_registro(cliente):
    html = cliente.get(f'/relatorios/doses?mes={MES}').get_data(as_text=True)
    assert 'não procura dose que ninguém registrou' in html


def test_doses_csv(cliente):
    dose()
    r = cliente.get(f'/relatorios/doses?mes={MES}&csv=1')
    texto = r.get_data(as_text=True)
    assert 'Horário previsto;Registrado em;Residente' in texto and 'Losartana' in texto
