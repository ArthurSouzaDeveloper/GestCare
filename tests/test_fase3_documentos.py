"""Fase 3: documentos com validade (alvará, AVCB, contrato, laudo).

Regras que importam: sem data de validade o sistema não inventa uma;
vencido e a vencer aparecem no Hoje da administração; renovar guarda a data
nova sem apagar a antiga do histórico; excluir é reversível, pede motivo e
não apaga o arquivo; o arquivo só é servido à administração da casa dona.
"""
import io
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402

HOJE = date.today()
ONTEM = (HOJE - timedelta(days=1)).isoformat()
DAQUI_10 = (HOJE + timedelta(days=10)).isoformat()
DAQUI_200 = (HOJE + timedelta(days=200)).isoformat()

PDF = b'%PDF-1.4\n%fake\n'


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    os.makedirs(tmp_path / 'up', exist_ok=True)
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES "
                "(1, 'Maria', '1940-01-01', 1), (2, 'De Fora', '1940-01-01', 2)")
    senha = gc.hash_senha('x')
    for uid, perfil in ((1, 'admin'), (2, 'cuidador'), (3, 'enfermeiro'), (4, 'responsavel')):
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
                 paciente_id=1 if perfil == 'responsavel' else None,
                 casa_slug='casa-a', csrf_token='tok')


def ler(onde=''):
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    r = con.execute(f'SELECT * FROM documentos {onde} ORDER BY id').fetchall()
    con.close()
    return r


def guardar(c, **extra):
    dados = {'csrf_token': 'tok', 'escopo': 'casa', 'tipo': 'alvara', 'vence_em': DAQUI_200}
    dados.update(extra)
    return c.post('/documentos/novo', data=dados,
                  content_type='multipart/form-data' if 'arquivo' in dados else None)


# ── guardar ───────────────────────────────────────────────────────────

def test_documento_da_casa_guardado_com_autoria(cliente):
    guardar(cliente, descricao='Prefeitura')
    d = ler()[0]
    assert d['escopo'] == 'casa' and d['tipo'] == 'alvara' and d['casa_id'] == 1
    assert d['paciente_id'] is None and d['vence_em'] == DAQUI_200
    assert d['enviado_por_id'] == 1 and d['descricao'] == 'Prefeitura'


def test_documento_de_residente_exige_residente_da_casa(cliente):
    guardar(cliente, escopo='residente', tipo='contrato')
    assert ler() == []
    guardar(cliente, escopo='residente', tipo='contrato', paciente_id='2')
    assert ler() == []
    guardar(cliente, escopo='residente', tipo='contrato', paciente_id='1')
    assert ler()[0]['paciente_id'] == 1


def test_tipo_invalido_recusado(cliente):
    guardar(cliente, tipo='inventado')
    assert ler() == []


def test_validade_antes_da_emissao_recusada(cliente):
    guardar(cliente, emitido_em=DAQUI_200, vence_em=ONTEM)
    assert ler() == []


def test_sem_validade_o_sistema_nao_inventa_data(cliente):
    guardar(cliente, vence_em='')
    assert ler()[0]['vence_em'] is None
    html = cliente.get('/documentos').get_data(as_text=True)
    assert 'Sem validade' in html


def test_arquivo_guardado_e_servido(cliente, tmp_path):
    guardar(cliente, arquivo=(io.BytesIO(PDF), 'alvara.pdf'))
    d = ler()[0]
    assert d['arquivo_nome'] and d['arquivo_original'] == 'alvara.pdf'
    assert os.path.exists(os.path.join(gc.UPLOAD_FOLDER, d['arquivo_nome']))
    assert cliente.get(f'/documento/{d["id"]}/arquivo').status_code == 200


def test_arquivo_de_tipo_proibido_recusado(cliente):
    guardar(cliente, arquivo=(io.BytesIO(b'MZ...'), 'virus.exe'))
    assert ler() == []


# ── validade ──────────────────────────────────────────────────────────

def test_situacao_por_data():
    assert gc._situacao_documento(None)[0] == 'sem_data'
    assert gc._situacao_documento(ONTEM)[0] == 'vencido'
    assert gc._situacao_documento(HOJE.isoformat())[0] == 'vence_hoje'
    assert gc._situacao_documento(DAQUI_10)[0] == 'vence_perto'
    assert gc._situacao_documento(DAQUI_200)[0] == 'em_dia'


def test_vencido_e_a_vencer_aparecem_no_hoje(cliente):
    guardar(cliente, tipo='alvara', vence_em=ONTEM)
    guardar(cliente, tipo='bombeiros', vence_em=DAQUI_10)
    guardar(cliente, tipo='seguro', vence_em=DAQUI_200)
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'Alvará de funcionamento' in html
    assert 'bombeiros' in html.lower()
    assert 'Seguro' not in html


def test_equipe_sem_administrar_casa_nao_ve_nada_disso(cliente):
    guardar(cliente, vence_em=ONTEM)
    entrar(cliente, 3, 'enfermeiro')
    assert cliente.get('/documentos').status_code == 403
    assert 'Alvará de funcionamento' not in cliente.get('/hoje').get_data(as_text=True)


def test_nova_validade_guarda_a_nova_data(cliente):
    guardar(cliente, vence_em=ONTEM)
    did = ler()[0]['id']
    cliente.post(f'/documento/{did}/validade', data={'csrf_token': 'tok', 'vence_em': DAQUI_200})
    assert ler()[0]['vence_em'] == DAQUI_200


def test_nova_validade_vazia_nao_muda_nada(cliente):
    guardar(cliente, vence_em=ONTEM)
    did = ler()[0]['id']
    cliente.post(f'/documento/{did}/validade', data={'csrf_token': 'tok', 'vence_em': ' '})
    assert ler()[0]['vence_em'] == ONTEM


# ── excluir e restaurar ───────────────────────────────────────────────

def test_excluir_pede_motivo_e_nao_apaga_o_arquivo(cliente):
    guardar(cliente, arquivo=(io.BytesIO(PDF), 'alvara.pdf'))
    d = ler()[0]
    caminho = os.path.join(gc.UPLOAD_FOLDER, d['arquivo_nome'])
    cliente.post(f'/documento/{d["id"]}/excluir', data={'csrf_token': 'tok', 'motivo': '  '})
    assert ler()[0]['excluido_em'] is None
    cliente.post(f'/documento/{d["id"]}/excluir', data={'csrf_token': 'tok', 'motivo': 'duplicado'})
    depois = ler()[0]
    assert depois['excluido_em'] and depois['excluido_motivo'] == 'duplicado'
    assert os.path.exists(caminho)


def test_excluido_sai_do_hoje_e_volta_ao_restaurar(cliente):
    guardar(cliente, vence_em=ONTEM)
    did = ler()[0]['id']
    cliente.post(f'/documento/{did}/excluir', data={'csrf_token': 'tok', 'motivo': 'erro'})
    assert 'Alvará de funcionamento' not in cliente.get('/hoje').get_data(as_text=True)
    cliente.post(f'/documento/{did}/restaurar', data={'csrf_token': 'tok'})
    assert ler()[0]['excluido_em'] is None
    assert 'Alvará de funcionamento' in cliente.get('/hoje').get_data(as_text=True)


# ── fronteira da casa ─────────────────────────────────────────────────

def test_documento_de_outra_casa_nao_e_visto_nem_aberto(cliente):
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO documentos (id, casa_id, escopo, tipo, arquivo_nome, vence_em) "
                "VALUES (90, 2, 'casa', 'alvara', 'x.pdf', ?)", (ONTEM,))
    con.commit(); con.close()
    html = cliente.get('/documentos').get_data(as_text=True)
    assert 'Documento da casa' not in html
    assert cliente.get('/documento/90/arquivo').status_code == 403
    cliente.post('/documento/90/excluir', data={'csrf_token': 'tok', 'motivo': 'nada'})
    assert ler('WHERE id = 90')[0]['excluido_em'] is None
