"""Fase 3, parte 3: inadimplência.

A lista só soma o que foi registrado: cobrança vencida e não paga por inteiro.
Nada é escrito no cadastro do residente, e cancelada ou paga não entra.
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
ONTEM = (HOJE - timedelta(days=1)).isoformat()
DEZ_DIAS = (HOJE - timedelta(days=10)).isoformat()
AMANHA = (HOJE + timedelta(days=1)).isoformat()


@pytest.fixture
def cliente(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, 'DB_PATH', str(tmp_path / 'db' / 'teste.db'))
    monkeypatch.setattr(gc, 'UPLOAD_FOLDER', str(tmp_path / 'up'))
    monkeypatch.setattr(gc, '_UPLOAD_FOLDER_ANTIGO', str(tmp_path / 'nao_existe'))
    gc.init_db()
    con = sqlite3.connect(gc.DB_PATH)
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a')")
    for pid, nome in ((1, 'Maria'), (2, 'João'), (3, 'Cecília')):
        con.execute('INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (?,?,?,1)',
                    (pid, nome, '1940-01-01'))
        con.execute('INSERT INTO contratos (id, casa_id, paciente_id, responsavel_nome, '
                    'responsavel_telefone, valor_mensal, dia_vencimento, data_inicio) '
                    "VALUES (?,1,?,?,'(11) 90000-0000',100000,10,'2026-01-01')",
                    (pid, pid, f'Resp {nome}'))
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
        s.update(usuario_id=uid, usuario_nome='Ana', usuario_perfil=perfil, casa_id=1,
                 paciente_id=None, casa_slug='casa-a', csrf_token='tok')


def cobranca(contrato_id, vencimento, valor=100000, cancelada=False):
    con = sqlite3.connect(gc.DB_PATH)
    cur = con.execute('INSERT INTO cobrancas (casa_id, contrato_id, paciente_id, competencia, valor, '
                      'vencimento, cancelada_em, cancelada_motivo) VALUES (1,?,?,?,?,?,?,?)',
                      (contrato_id, contrato_id, MES, valor, vencimento,
                       '2026-01-01' if cancelada else None, 'acordo' if cancelada else None))
    cid = cur.lastrowid
    con.commit(); con.close()
    return cid


def pagar(cobranca_id, valor, estornado=False):
    con = sqlite3.connect(gc.DB_PATH)
    con.execute('INSERT INTO recebimentos (casa_id, cobranca_id, valor, data_recebimento, forma, '
                'estornado_em, estorno_motivo) VALUES (1,?,?,?,?,?,?)',
                (cobranca_id, valor, HOJE.isoformat(), 'pix',
                 '2026-01-01' if estornado else None, 'errado' if estornado else None))
    con.commit(); con.close()


def pagina(cliente):
    return cliente.get('/financeiro/atrasos').get_data(as_text=True)


def test_vencida_sem_pagamento_entra_com_dias_e_responsavel(cliente):
    cobranca(1, DEZ_DIAS)
    html = pagina(cliente)
    assert 'Maria' in html and '10 dias' in html
    assert 'R$ 1.000,00' in html and 'Resp Maria' in html


def test_vencida_com_pagamento_parcial_entra_so_pelo_que_falta(cliente):
    cid = cobranca(1, ONTEM)
    pagar(cid, 60000)
    html = pagina(cliente)
    assert 'Falta R$ 400,00' in html


def test_paga_por_inteiro_nao_entra(cliente):
    cid = cobranca(1, ONTEM)
    pagar(cid, 100000)
    assert 'Maria' not in pagina(cliente)


def test_pagamento_estornado_volta_a_contar_como_atraso(cliente):
    cid = cobranca(1, ONTEM)
    pagar(cid, 100000, estornado=True)
    assert 'Maria' in pagina(cliente)


def test_cancelada_e_a_vencer_nao_entram(cliente):
    cobranca(1, ONTEM, cancelada=True)
    cobranca(2, AMANHA)
    html = pagina(cliente)
    assert 'Maria' not in html and 'João' not in html
    assert 'Nenhuma cobrança vencida em aberto' in html


def test_lista_soma_o_total_em_atraso(cliente):
    cobranca(1, ONTEM)
    cobranca(2, DEZ_DIAS, valor=50000)
    assert 'R$ 1.500,00' in pagina(cliente)


def test_hoje_da_administracao_mostra_o_atraso_e_o_da_enfermagem_nao(cliente):
    cobranca(1, DEZ_DIAS)
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'Mensalidades em atraso' in html and 'Mensalidade de Maria' in html
    entrar(cliente, 2, 'enfermeiro')
    html = cliente.get('/hoje').get_data(as_text=True)
    assert 'Mensalidades em atraso' not in html and 'em atraso' not in html


def test_so_a_administracao_entra(cliente):
    entrar(cliente, 2, 'enfermeiro')
    assert cliente.get('/financeiro/atrasos').status_code == 403


def test_nada_e_escrito_no_cadastro_do_residente(cliente):
    cobranca(1, DEZ_DIAS)
    pagina(cliente)
    con = sqlite3.connect(gc.DB_PATH); con.row_factory = sqlite3.Row
    paciente = con.execute('SELECT * FROM pacientes WHERE id = 1').fetchone()
    historico = con.execute('SELECT COUNT(*) FROM historico_alteracoes').fetchone()[0]
    con.close()
    assert paciente['ativo'] == 1 and historico == 0
