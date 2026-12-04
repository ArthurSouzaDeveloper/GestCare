"""Fase 3: quartos e leitos, com ocupação calculada e histórico de mudança.

Regras que importam: a ocupação é sempre contada de quem está em cada leito,
nunca um número guardado; o quarto escrito na ficha continua valendo para
quem não foi colocado num leito; tirar quarto ou leito de uso exige motivo,
não apaga e não acontece com alguém dentro; toda mudança de lugar fica
registrada com de onde, para onde, por quê e por quem.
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
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, quarto, casa_id) VALUES "
                "(1, 'Maria', '1940-01-01', '12', 1),"
                "(2, 'João', '1938-02-02', '12', 1),"
                "(3, 'Cecília', '1935-03-03', '21', 1),"
                "(4, 'De Fora', '1940-01-01', '99', 2)")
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


def ler(tabela, onde=''):
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    r = con.execute(f'SELECT * FROM {tabela} {onde} ORDER BY id').fetchall()
    con.close()
    return r


def criar_quarto(c, nome='12', observacao=''):
    return c.post('/quartos/novo', data={'csrf_token': 'tok', 'nome': nome,
                                         'observacao': observacao})


def criar_leito(c, quarto_id, nome=''):
    return c.post(f'/quarto/{quarto_id}/leito/novo', data={'csrf_token': 'tok', 'nome': nome})


# ── estrutura ─────────────────────────────────────────────────────────

def test_admin_cria_quarto_e_leitos(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A')
    criar_leito(cliente, qid, 'B')
    assert [l['nome'] for l in ler('leitos')] == ['A', 'B']


def test_leito_sem_nome_recebe_o_proximo_numero(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid)
    criar_leito(cliente, qid)
    assert [l['nome'] for l in ler('leitos')] == ['1', '2']


def test_quarto_repetido_recusado(cliente):
    criar_quarto(cliente, '12')
    criar_quarto(cliente, '12')
    assert len(ler('quartos')) == 1


def test_cuidador_nao_cria_quarto(cliente):
    entrar(cliente, 2, 'cuidador')
    criar_quarto(cliente, '12')
    assert ler('quartos') == []


def test_responsavel_nao_entra(cliente):
    entrar(cliente, 4, 'responsavel')
    assert cliente.get('/quartos').status_code == 302


# ── ocupação, sempre calculada ────────────────────────────────────────

def test_ocupacao_vem_de_quem_esta_no_leito(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A'); criar_leito(cliente, qid, 'B')
    lid = ler('leitos')[0]['id']
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    html = cliente.get('/quartos').get_data(as_text=True)
    assert '1 leito ocupado' in html and '1 livre' in html
    assert 'Maria' in html


def test_leito_ocupado_nao_aceita_outra_pessoa(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A')
    lid = ler('leitos')[0]['id']
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    cliente.post('/paciente/2/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    ocupantes = ler('pacientes', f'WHERE leito_id = {lid}')
    assert [p['id'] for p in ocupantes] == [1]


def test_quem_nao_tem_leito_aparece_na_lista_de_fora(cliente):
    html = cliente.get('/quartos').get_data(as_text=True)
    assert 'Ainda sem leito' in html
    assert 'Maria' in html and 'João' in html and 'De Fora' not in html


# ── mudança de lugar ──────────────────────────────────────────────────

def test_mudanca_guarda_de_onde_para_onde_e_por_quem(cliente):
    criar_quarto(cliente, '12'); criar_quarto(cliente, '21')
    q12, q21 = [q['id'] for q in ler('quartos')]
    criar_leito(cliente, q12, 'A'); criar_leito(cliente, q21, 'A')
    l12, l21 = [l['id'] for l in ler('leitos')]
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(l12)})
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(l21),
                                            'motivo': 'perto do banheiro'})
    m = ler('mudancas_leito')
    assert len(m) == 2
    assert m[1]['onde_antes'] == 'Quarto 12 · leito A'
    assert m[1]['onde_depois'] == 'Quarto 21 · leito A'
    assert m[1]['motivo'] == 'perto do banheiro'
    assert m[1]['quem_id'] == 1 and m[1]['quem_nome'] == 'Admin'


def test_mudanca_acerta_o_quarto_da_ficha(cliente):
    criar_quarto(cliente, '21')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A')
    lid = ler('leitos')[0]['id']
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    assert ler('pacientes', 'WHERE id = 1')[0]['quarto'] == '21'


def test_tirar_do_leito_nao_apaga_o_quarto_da_ficha(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A')
    lid = ler('leitos')[0]['id']
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': 'nenhum'})
    p = ler('pacientes', 'WHERE id = 1')[0]
    assert p['leito_id'] is None and p['quarto'] == '12'
    assert ler('mudancas_leito')[-1]['onde_depois'] == 'Sem leito'


def test_cuidador_nao_muda_de_leito(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A')
    lid = ler('leitos')[0]['id']
    entrar(cliente, 2, 'cuidador')
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    assert ler('pacientes', 'WHERE id = 1')[0]['leito_id'] is None


def test_leito_de_outra_casa_recusado(cliente):
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO quartos (id, casa_id, nome) VALUES (99, 2, '99')")
    con.execute("INSERT INTO leitos (id, quarto_id, nome) VALUES (99, 99, 'A')")
    con.commit(); con.close()
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': '99'})
    assert ler('pacientes', 'WHERE id = 1')[0]['leito_id'] is None


# ── tirar de uso, sem apagar ──────────────────────────────────────────

def test_quarto_ocupado_nao_sai_de_uso(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A')
    lid = ler('leitos')[0]['id']
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    cliente.post(f'/quarto/{qid}/desativar', data={'csrf_token': 'tok', 'motivo': 'reforma'})
    assert ler('quartos')[0]['desativado_em'] is None


def test_quarto_vazio_sai_de_uso_com_motivo_e_volta(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    cliente.post(f'/quarto/{qid}/desativar', data={'csrf_token': 'tok', 'motivo': 'reforma'})
    q = ler('quartos')[0]
    assert q['desativado_em'] and q['desativado_motivo'] == 'reforma' and q['nome'] == '12'
    cliente.post(f'/quarto/{qid}/voltar', data={'csrf_token': 'tok'})
    assert ler('quartos')[0]['desativado_em'] is None


def test_sem_motivo_nao_tira_de_uso(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    cliente.post(f'/quarto/{qid}/desativar', data={'csrf_token': 'tok', 'motivo': '  '})
    assert ler('quartos')[0]['desativado_em'] is None


def test_leito_ocupado_nao_sai_de_uso(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A')
    lid = ler('leitos')[0]['id']
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    cliente.post(f'/leito/{lid}/desativar', data={'csrf_token': 'tok', 'motivo': 'cama quebrada'})
    assert ler('leitos')[0]['desativado_em'] is None


def test_leito_fora_de_uso_nao_conta_e_nao_e_oferecido(cliente):
    criar_quarto(cliente, '12')
    qid = ler('quartos')[0]['id']
    criar_leito(cliente, qid, 'A'); criar_leito(cliente, qid, 'B')
    lid = ler('leitos')[0]['id']
    cliente.post(f'/leito/{lid}/desativar', data={'csrf_token': 'tok', 'motivo': 'cama quebrada'})
    html = cliente.get('/quartos').get_data(as_text=True)
    assert '0 leitos ocupados' in html and '1 livre' in html
    cliente.post('/paciente/1/leito', data={'csrf_token': 'tok', 'leito_id': str(lid)})
    assert ler('pacientes', 'WHERE id = 1')[0]['leito_id'] is None


# ── organizar a partir do que já está escrito ─────────────────────────

def test_importar_cria_quartos_e_coloca_cada_um_no_leito(cliente):
    cliente.post('/quartos/importar', data={'csrf_token': 'tok'})
    assert sorted(q['nome'] for q in ler('quartos')) == ['12', '21']
    pacientes = ler('pacientes', 'WHERE casa_id = 1')
    assert all(p['leito_id'] for p in pacientes)
    # Duas pessoas no quarto 12 ⇒ dois leitos lá; uma no 21 ⇒ um leito.
    assert len(ler('leitos')) == 3
    assert len(ler('mudancas_leito')) == 3


def test_importar_duas_vezes_nao_duplica(cliente):
    cliente.post('/quartos/importar', data={'csrf_token': 'tok'})
    cliente.post('/quartos/importar', data={'csrf_token': 'tok'})
    assert len(ler('quartos')) == 2 and len(ler('leitos')) == 3


def test_importar_nao_mexe_na_outra_casa(cliente):
    cliente.post('/quartos/importar', data={'csrf_token': 'tok'})
    assert ler('pacientes', 'WHERE id = 4')[0]['leito_id'] is None
    assert '99' not in [q['nome'] for q in ler('quartos')]
