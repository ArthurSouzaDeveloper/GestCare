"""Fase 3, parte 1: contrato e mensalidade de cada residente.

Regras que importam: só a administração vê e mexe; encerrar um contrato nunca
apaga a linha; o valor é guardado em centavos, sem número quebrado.
"""
import os
import sqlite3
import sys
from datetime import date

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
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a'), (2, 'Casa B', 'casa-b')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (1, 'Maria', '1940-01-01', 1)")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (2, 'João', '1940-01-01', 1)")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (3, 'De Fora', '1940-01-01', 2)")
    senha = gc.hash_senha('x')
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (1, 'Adm', 'a@a', ?, 'admin', 1)", (senha,))
    con.execute("INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (2, 'Enf', 'e@a', ?, 'enfermeiro', 1)", (senha,))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    c = gc.app.test_client()
    entrar(c, 1, 'admin')
    return c


def entrar(c, uid, perfil):
    with c.session_transaction() as s:
        s.clear()
        s.update(usuario_id=uid, usuario_nome='U', usuario_perfil=perfil, casa_id=1,
                 paciente_id=None, casa_slug='casa-a', csrf_token='tok')


def criar(c, paciente_id=1, **extra):
    dados = {'csrf_token': 'tok', 'responsavel_nome': 'Ana Filha', 'valor_mensal': '1.500,00',
             'dia_vencimento': '10', 'data_inicio': HOJE}
    dados.update(extra)
    return c.post(f'/paciente/{paciente_id}/contrato/novo', data=dados)


def contratos(cliente):
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    linhas = con.execute('SELECT * FROM contratos ORDER BY id').fetchall()
    con.close()
    return linhas


# ── leitura do valor ──────────────────────────────────────────────────

@pytest.mark.parametrize('texto,centavos', [
    ('1.500,00', 150000), ('1500', 150000), ('1500,50', 150050),
    ('R$ 2.340,90', 234090), ('0,99', 99), ('', None), ('abc', None),
])
def test_valor_digitado_de_varios_jeitos(texto, centavos):
    assert gc._centavos(texto) == centavos


def test_dinheiro_formata_com_ponto_de_milhar():
    assert gc.dinheiro(150000) == '1.500,00'
    assert gc.dinheiro(99) == '0,99'


# ── quem pode ─────────────────────────────────────────────────────────

def test_so_a_administracao_entra_no_financeiro(cliente):
    entrar(cliente, 2, 'enfermeiro')
    assert cliente.get('/financeiro/contratos').status_code == 403
    assert criar(cliente).status_code == 403
    assert contratos(cliente) == []


# ── contrato ──────────────────────────────────────────────────────────

def test_registrar_contrato_guarda_em_centavos(cliente):
    assert criar(cliente).status_code == 302
    linha = contratos(cliente)[0]
    assert linha['valor_mensal'] == 150000 and linha['dia_vencimento'] == 10
    assert linha['paciente_id'] == 1 and linha['casa_id'] == 1
    html = cliente.get('/financeiro/contratos').get_data(as_text=True)
    assert 'R$ 1.500,00' in html and 'Ana Filha' in html


def test_valor_ou_dia_sem_sentido_nao_salva(cliente):
    assert criar(cliente, valor_mensal='abc').status_code == 200
    assert criar(cliente, dia_vencimento='31').status_code == 200
    assert criar(cliente, responsavel_nome=' ').status_code == 200
    assert contratos(cliente) == []


def test_um_contrato_em_vigor_por_residente(cliente):
    criar(cliente)
    r = cliente.post('/paciente/1/contrato/novo', data={
        'csrf_token': 'tok', 'responsavel_nome': 'Outro', 'valor_mensal': '900',
        'dia_vencimento': '5', 'data_inicio': HOJE}, follow_redirects=True)
    assert 'já tem um contrato em vigor' in r.get_data(as_text=True)
    assert len(contratos(cliente)) == 1


def test_residente_de_outra_casa_nao_entra(cliente):
    r = criar(cliente, paciente_id=3, follow_redirects=True)
    assert contratos(cliente) == []


def test_editar_muda_o_valor_e_guarda_o_anterior_no_historico(cliente):
    criar(cliente)
    cid = contratos(cliente)[0]['id']
    r = cliente.post(f'/financeiro/contrato/{cid}/editar', data={
        'csrf_token': 'tok', 'responsavel_nome': 'Ana Filha', 'valor_mensal': '1.800,00',
        'dia_vencimento': '10', 'data_inicio': HOJE})
    assert r.status_code == 302
    assert contratos(cliente)[0]['valor_mensal'] == 180000
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    h = con.execute("SELECT * FROM historico_alteracoes WHERE entidade = 'contrato' "
                    "AND acao = 'alterou'").fetchone()
    con.close()
    assert '150000' in h['dados_antes']


def test_encerrar_nao_apaga_e_pede_motivo(cliente):
    criar(cliente)
    cid = contratos(cliente)[0]['id']
    cliente.post(f'/financeiro/contrato/{cid}/encerrar', data={'csrf_token': 'tok', 'motivo': ''})
    assert contratos(cliente)[0]['encerrado_em'] is None

    cliente.post(f'/financeiro/contrato/{cid}/encerrar',
                 data={'csrf_token': 'tok', 'motivo': 'residente desligado'})
    linha = contratos(cliente)[0]
    assert linha['encerrado_em'] and linha['encerrado_motivo'] == 'residente desligado'
    assert linha['valor_mensal'] == 150000  # o valor cobrado no passado continua lá

    # some de "em vigor", aparece em "encerrados"
    assert 'Ana Filha' not in cliente.get('/financeiro/contratos').get_data(as_text=True)
    assert 'Ana Filha' in cliente.get('/financeiro/contratos?ver=encerrados').get_data(as_text=True)
    # e o residente volta a poder ter contrato novo
    assert criar(cliente).status_code == 302


def test_lista_soma_a_receita_do_mes_e_mostra_quem_nao_tem(cliente):
    criar(cliente, paciente_id=1, valor_mensal='1.500,00')
    criar(cliente, paciente_id=2, valor_mensal='2.000,00')
    html = cliente.get('/financeiro/contratos').get_data(as_text=True)
    assert 'R$ 3.500,00' in html
    cid = contratos(cliente)[0]['id']
    cliente.post(f'/financeiro/contrato/{cid}/encerrar', data={'csrf_token': 'tok', 'motivo': 'saiu'})
    html = cliente.get('/financeiro/contratos').get_data(as_text=True)
    assert 'R$ 2.000,00' in html and 'Sem contrato' in html and 'Maria' in html


def test_ficha_do_residente_mostra_a_mensalidade_so_para_a_administracao(cliente):
    criar(cliente)
    assert 'R$ 1.500,00' in cliente.get('/paciente/1').get_data(as_text=True)
    entrar(cliente, 2, 'enfermeiro')
    html = cliente.get('/paciente/1').get_data(as_text=True)
    assert 'R$ 1.500,00' not in html and 'Mensalidade' not in html
