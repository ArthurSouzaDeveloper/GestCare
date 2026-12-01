"""Fase 3, parte 2: cobranças do mês e recebimentos.

Regras que importam: gerar o mês duas vezes não duplica nem altera o que já
existe; pagamento parcial não vira "paga"; cancelar e estornar guardam motivo
e não apagam nada; só a administração entra.
"""
import os
import sqlite3
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as gc  # noqa: E402

HOJE = date.today()
MES = HOJE.strftime('%Y-%m')


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (1, 'Maria', '1940-01-01', 1)")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (2, 'João', '1940-01-01', 1)")
    con.execute("INSERT INTO contratos (id, casa_id, paciente_id, responsavel_nome, valor_mensal, "
                "dia_vencimento, data_inicio) VALUES (1, 1, 1, 'Ana', 150000, 10, '2026-01-01')")
    con.execute("INSERT INTO contratos (id, casa_id, paciente_id, responsavel_nome, valor_mensal, "
                "dia_vencimento, data_inicio) VALUES (2, 1, 2, 'Carlos', 200000, 5, '2026-01-01')")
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
        s.update(usuario_id=uid, usuario_nome='Ana Gestora', usuario_perfil=perfil, casa_id=1,
                 paciente_id=None, casa_slug='casa-a', csrf_token='tok')


def linhas(tabela):
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    r = con.execute(f'SELECT * FROM {tabela} ORDER BY id').fetchall()
    con.close()
    return r


def gerar(c, mes=MES):
    return c.post('/financeiro/gerar', data={'csrf_token': 'tok', 'mes': mes})


def receber(c, cobranca_id, valor, **extra):
    dados = {'csrf_token': 'tok', 'valor': valor}
    dados.update(extra)
    return c.post(f'/financeiro/cobranca/{cobranca_id}/receber', data=dados)


# ── geração do mês ────────────────────────────────────────────────────

def test_gerar_cria_uma_cobranca_por_contrato_em_vigor(cliente):
    gerar(cliente)
    cobrancas = linhas('cobrancas')
    assert len(cobrancas) == 2
    assert {c['valor'] for c in cobrancas} == {150000, 200000}
    assert {c['vencimento'] for c in cobrancas} == {f'{MES}-10', f'{MES}-05'}
    assert all(c['competencia'] == MES for c in cobrancas)


def test_gerar_duas_vezes_nao_duplica_nem_altera(cliente):
    gerar(cliente)
    con = sqlite3.connect(gc.DB_PATH)
    con.execute('UPDATE cobrancas SET valor = 999 WHERE id = 1'); con.commit(); con.close()
    gerar(cliente)
    cobrancas = linhas('cobrancas')
    assert len(cobrancas) == 2
    assert cobrancas[0]['valor'] == 999  # o que já existia não foi mexido


def test_contrato_encerrado_nao_gera_cobranca(cliente):
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("UPDATE contratos SET encerrado_em = '2026-01-05' WHERE id = 2")
    con.commit(); con.close()
    gerar(cliente)
    assert len(linhas('cobrancas')) == 1


# ── recebimento ───────────────────────────────────────────────────────

def test_pagamento_parcial_nao_vira_paga(cliente):
    gerar(cliente)
    receber(cliente, 1, '500,00')
    html = cliente.get(f'/financeiro?mes={MES}').get_data(as_text=True)
    assert 'Falta parte' in html and 'R$ 1.000,00' in html
    receber(cliente, 1, '1.000,00')
    html = cliente.get(f'/financeiro?mes={MES}').get_data(as_text=True)
    assert 'Paga' in html


def test_recebimento_guarda_quem_registrou_e_a_forma(cliente):
    gerar(cliente)
    receber(cliente, 1, '1.500,00', forma='dinheiro', data_recebimento='2026-05-02')
    r = linhas('recebimentos')[0]
    assert r['valor'] == 150000 and r['forma'] == 'dinheiro'
    assert r['data_recebimento'] == '2026-05-02' and r['registrado_por_nome'] == 'Ana Gestora'


def test_valor_sem_sentido_nao_registra(cliente):
    gerar(cliente)
    receber(cliente, 1, 'abc')
    assert linhas('recebimentos') == []


# ── estorno e cancelamento ────────────────────────────────────────────

def test_estornar_pede_motivo_nao_apaga_e_para_de_contar(cliente):
    gerar(cliente)
    receber(cliente, 1, '1.500,00')
    rid = linhas('recebimentos')[0]['id']
    cliente.post(f'/financeiro/recebimento/{rid}/estornar', data={'csrf_token': 'tok', 'motivo': ''})
    assert linhas('recebimentos')[0]['estornado_em'] is None

    cliente.post(f'/financeiro/recebimento/{rid}/estornar',
                 data={'csrf_token': 'tok', 'motivo': 'lançado no residente errado'})
    r = linhas('recebimentos')[0]
    assert r['estornado_em'] and r['estorno_motivo'] == 'lançado no residente errado'
    assert r['valor'] == 150000
    html = cliente.get('/financeiro/cobranca/1').get_data(as_text=True)
    assert 'Estornado' in html and 'lançado no residente errado' in html
    # e a cobrança volta a aparecer como não paga
    assert 'Paga' not in cliente.get(f'/financeiro?mes={MES}').get_data(as_text=True)


def test_cancelar_cobranca_pede_motivo_e_sai_da_conta_do_mes(cliente):
    gerar(cliente)
    cliente.post('/financeiro/cobranca/1/cancelar', data={'csrf_token': 'tok', 'motivo': ''})
    assert linhas('cobrancas')[0]['cancelada_em'] is None

    cliente.post('/financeiro/cobranca/1/cancelar',
                 data={'csrf_token': 'tok', 'motivo': 'acordo com a família'})
    c = linhas('cobrancas')[0]
    assert c['cancelada_em'] and c['cancelada_motivo'] == 'acordo com a família'
    html = cliente.get(f'/financeiro?mes={MES}').get_data(as_text=True)
    assert 'Cancelada' in html and 'R$ 2.000,00' in html  # previsto só com a que sobrou


def test_cobranca_cancelada_nao_recebe(cliente):
    gerar(cliente)
    cliente.post('/financeiro/cobranca/1/cancelar', data={'csrf_token': 'tok', 'motivo': 'acordo'})
    receber(cliente, 1, '1.500,00')
    assert linhas('recebimentos') == []


# ── atraso e permissão ────────────────────────────────────────────────

def test_cobranca_vencida_sem_pagamento_aparece_como_atrasada(cliente):
    gerar(cliente)
    ontem = (HOJE - timedelta(days=1)).isoformat()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute('UPDATE cobrancas SET vencimento = ? WHERE id = 1', (ontem,))
    con.commit(); con.close()
    assert 'Atrasada' in cliente.get(f'/financeiro?mes={MES}').get_data(as_text=True)


def test_so_a_administracao_entra(cliente):
    gerar(cliente)
    entrar(cliente, 2, 'enfermeiro')
    assert cliente.get('/financeiro').status_code == 403
    assert cliente.get('/financeiro/cobranca/1').status_code == 403
    assert gerar(cliente).status_code == 403
    assert receber(cliente, 1, '100').status_code == 403
    assert linhas('recebimentos') == []
