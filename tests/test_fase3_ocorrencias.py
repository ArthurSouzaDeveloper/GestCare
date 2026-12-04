"""Fase 3: ocorrências (queda, lesão, intercorrência).

Regras que importam: todo mundo que cuida registra; o sistema não decide nada
clínico; queda com lesão só MARCA que a notificação à vigilância é devida, e
quem notifica é a casa; cancelar não apaga.
"""
import os
import sqlite3
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402

AGORA = datetime.now()
HA_UMA_HORA = (AGORA - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')
FUTURO = (AGORA + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M')


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, quarto, casa_id) VALUES (1, 'Maria', '1940-01-01', '12', 1)")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (2, 'De Fora', '1940-01-01', 2)")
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


def registrar(c, paciente_id=1, **extra):
    dados = {'csrf_token': 'tok', 'tipo': 'queda', 'gravidade': 'leve',
             'ocorrido_em': HA_UMA_HORA, 'descricao': 'Escorregou no banheiro'}
    dados.update(extra)
    return c.post(f'/paciente/{paciente_id}/ocorrencia/nova', data=dados)


def linhas():
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    r = con.execute('SELECT * FROM ocorrencias ORDER BY id').fetchall()
    con.close()
    return r


# ── registro ──────────────────────────────────────────────────────────

def test_cuidador_registra_e_fica_a_autoria(cliente):
    assert registrar(cliente).status_code == 302
    o = linhas()[0]
    assert o['tipo'] == 'queda' and o['paciente_id'] == 1 and o['casa_id'] == 1
    assert o['registrado_por_id'] == 2 and o['registrado_por_nome'] == 'Cuidador'
    assert o['descricao'] == 'Escorregou no banheiro'


def test_formulario_incompleto_ou_no_futuro_nao_salva(cliente):
    assert registrar(cliente, tipo='').status_code == 200
    assert registrar(cliente, descricao='oi').status_code == 200
    assert registrar(cliente, ocorrido_em=FUTURO).status_code == 200
    assert registrar(cliente, ocorrido_em='').status_code == 200
    assert linhas() == []


def test_residente_de_outra_casa_nao_entra(cliente):
    registrar(cliente, paciente_id=2)
    assert linhas() == []


def test_responsavel_nao_registra_nem_ve(cliente):
    entrar(cliente, 4, 'responsavel')
    assert cliente.get('/ocorrencias').status_code == 302
    assert registrar(cliente).status_code == 302
    assert linhas() == []


# ── vigilância sanitária ──────────────────────────────────────────────

def test_queda_com_lesao_marca_que_a_vigilancia_e_devida(cliente):
    registrar(cliente, houve_lesao='1')
    o = linhas()[0]
    assert o['houve_lesao'] == 1 and o['vigilancia_devida'] == 1
    # marcado como devido, mas nada foi comunicado pelo sistema
    assert o['vigilancia_comunicada_em'] is None


def test_queda_sem_lesao_e_outro_tipo_com_lesao_nao_marcam(cliente):
    registrar(cliente)
    registrar(cliente, tipo='intercorrencia', houve_lesao='1')
    assert [o['vigilancia_devida'] for o in linhas()] == [0, 0]


def test_so_a_administracao_registra_a_notificacao_a_vigilancia(cliente):
    registrar(cliente, houve_lesao='1')
    oid = linhas()[0]['id']
    # o cuidador não pode
    cliente.post(f'/ocorrencia/{oid}/vigilancia', data={'csrf_token': 'tok', 'quando': '2026-12-01'})
    assert linhas()[0]['vigilancia_comunicada_em'] is None
    entrar(cliente, 1, 'admin')
    cliente.post(f'/ocorrencia/{oid}/vigilancia', data={'csrf_token': 'tok', 'quando': ''})
    assert linhas()[0]['vigilancia_comunicada_em'] is None  # sem data, não grava
    cliente.post(f'/ocorrencia/{oid}/vigilancia',
                 data={'csrf_token': 'tok', 'quando': '2026-12-01', 'protocolo': 'VS-123'})
    o = linhas()[0]
    assert o['vigilancia_comunicada_em'] == '2026-12-01' and o['vigilancia_protocolo'] == 'VS-123'


def test_pendencia_de_vigilancia_aparece_no_hoje_da_administracao(cliente):
    registrar(cliente, houve_lesao='1')
    entrar(cliente, 1, 'admin')
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'esperando notificação à vigilância' in html or 'notificação à vigilância' in html


# ── família, cancelamento e listagem ──────────────────────────────────

def test_marcar_familia_avisada_guarda_quando(cliente):
    registrar(cliente)
    oid = linhas()[0]['id']
    assert linhas()[0]['familia_avisada_em'] is None
    cliente.post(f'/ocorrencia/{oid}/familia', data={'csrf_token': 'tok'})
    assert linhas()[0]['familia_avisada_em'] is not None


def test_cancelar_pede_motivo_nao_apaga_e_e_so_do_admin(cliente):
    registrar(cliente)
    oid = linhas()[0]['id']
    cliente.post(f'/ocorrencia/{oid}/cancelar', data={'csrf_token': 'tok', 'motivo': 'errado'})
    assert linhas()[0]['cancelada_em'] is None  # cuidador não cancela
    entrar(cliente, 1, 'admin')
    cliente.post(f'/ocorrencia/{oid}/cancelar', data={'csrf_token': 'tok', 'motivo': ''})
    assert linhas()[0]['cancelada_em'] is None  # sem motivo, não cancela
    cliente.post(f'/ocorrencia/{oid}/cancelar',
                 data={'csrf_token': 'tok', 'motivo': 'residente errado'})
    o = linhas()[0]
    assert o['cancelada_em'] and o['cancelada_motivo'] == 'residente errado'
    assert o['descricao'] == 'Escorregou no banheiro'  # o texto continua lá
    assert 'Cancelada' in cliente.get('/ocorrencias').get_data(as_text=True)


def test_lista_filtra_por_tipo_e_hoje_mostra_as_ultimas_24h(cliente):
    registrar(cliente)
    registrar(cliente, tipo='engasgo', descricao='Engasgou no almoço')
    html = cliente.get('/ocorrencias?tipo=engasgo').get_data(as_text=True)
    assert 'Engasgou no almoço' in html and 'Escorregou no banheiro' not in html
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'Ocorrências das últimas 24 horas' in html


def test_ocorrencia_antiga_nao_aparece_no_hoje(cliente):
    registrar(cliente)
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("UPDATE ocorrencias SET ocorrido_em = '2026-01-01T10:00'")
    con.commit(); con.close()
    assert 'Ocorrências das últimas 24 horas' not in cliente.get('/hoje').get_data(as_text=True)
