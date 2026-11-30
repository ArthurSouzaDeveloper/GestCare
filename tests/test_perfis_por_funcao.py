"""Perfis por função: cuidador, técnico de enfermagem, enfermeiro e administração.

O que importa aqui: quem já tinha conta não perde nada (enfermeiro e admin
continuam iguais) e os perfis novos registram o cuidado do dia sem poder mexer
em prescrição nem no cadastro do residente.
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
    con.execute("INSERT INTO casas (id, nome, slug) VALUES (1, 'Casa A', 'casa-a')")
    con.execute("INSERT INTO pacientes (id, nome, data_nascimento, casa_id) VALUES (1, 'Maria', '1940-01-01', 1)")
    con.execute("INSERT INTO medicamentos (id, paciente_id, nome, dosagem) VALUES (1, 1, 'Losartana', '50mg')")
    con.execute("INSERT INTO horarios_medicamento (medicamento_id, horario) VALUES (1, '08:00')")
    senha = gc.hash_senha('x')
    for uid, perfil in ((1, 'cuidador'), (2, 'tecnico'), (3, 'enfermeiro'), (4, 'admin')):
        con.execute('INSERT INTO usuarios (id, nome, email, senha, perfil, casa_id) VALUES (?,?,?,?,?,1)',
                    (uid, perfil, f'{perfil}@a', senha, perfil))
    con.commit(); con.close()
    gc.app.config['TESTING'] = True
    return gc.app.test_client()


def entrar(c, uid, perfil):
    with c.session_transaction() as s:
        s.clear()
        s.update(usuario_id=uid, usuario_nome=perfil, usuario_perfil=perfil, casa_id=1,
                 paciente_id=None, casa_slug='casa-a', csrf_token='tok')


PERFIS = {'cuidador': 1, 'tecnico': 2, 'enfermeiro': 3, 'admin': 4}


def test_perfis_novos_sao_aceitos_no_cadastro_de_usuario():
    assert gc.PERFIS_DA_CASA == ('cuidador', 'tecnico', 'enfermeiro', 'admin', 'responsavel')


def test_enfermeiro_e_admin_nao_perderam_nada():
    # as permissões de quem já tinha conta continuam sendo as de antes
    for permissao in ('ver_residentes', 'registrar_dose', 'registrar_visita', 'registrar_evolucao',
                      'registrar_exame', 'editar_ficha_clinica', 'prescrever_medicamento',
                      'cadastrar_residente'):
        assert gc.pode(permissao, 'enfermeiro'), permissao
        assert gc.pode(permissao, 'admin'), permissao
    assert gc.pode('administrar_casa', 'admin')
    assert not gc.pode('administrar_casa', 'enfermeiro')


def test_cuidador_registra_o_cuidado_do_dia(cliente):
    entrar(cliente, PERFIS['cuidador'], 'cuidador')
    assert cliente.get('/hoje').status_code == 200
    assert cliente.get('/').status_code == 200
    r = cliente.post('/medicamento/1/administrar',
                     data={'horario_previsto': f'{HOJE}T08:00:00', 'resultado': 'dada', 'csrf_token': 'tok'})
    assert r.status_code == 302
    r = cliente.post('/paciente/1/visita/nova',
                     data={'visitante_nome': 'Ana', 'data_visita': HOJE, 'csrf_token': 'tok'})
    assert r.status_code == 302


def test_cuidador_nao_mexe_em_prescricao_nem_no_cadastro(cliente):
    entrar(cliente, PERFIS['cuidador'], 'cuidador')
    assert cliente.post('/paciente/1/medicamento/novo',
                        data={'nome': 'X', 'csrf_token': 'tok'}).status_code == 403
    assert cliente.get('/paciente/novo').status_code == 403
    assert cliente.post('/paciente/1/exame/novo',
                        data={'tipo_exame': 'X', 'data_exame': HOJE, 'csrf_token': 'tok'}).status_code == 403
    assert cliente.post('/paciente/1/condicao/nova',
                        data={'nome': 'X', 'csrf_token': 'tok'}).status_code == 403


def test_tecnico_cuida_da_ficha_clinica_mas_nao_prescreve(cliente):
    entrar(cliente, PERFIS['tecnico'], 'tecnico')
    assert cliente.post('/paciente/1/condicao/nova',
                        data={'nome': 'Diabetes', 'csrf_token': 'tok'}).status_code == 302
    assert cliente.post('/paciente/1/medicamento/novo',
                        data={'nome': 'X', 'csrf_token': 'tok'}).status_code == 403
    assert cliente.get('/paciente/novo').status_code == 403


def test_enfermeiro_continua_podendo_tudo_do_cuidado(cliente):
    entrar(cliente, PERFIS['enfermeiro'], 'enfermeiro')
    assert cliente.get('/paciente/novo').status_code == 200
    assert cliente.post('/paciente/1/medicamento/novo',
                        data={'nome': 'Dipirona', 'csrf_token': 'tok'}).status_code == 302
    # administração continua sendo só do admin
    assert cliente.get('/usuarios').status_code == 302


def test_botao_de_cadastrar_some_para_quem_nao_pode(cliente):
    entrar(cliente, PERFIS['cuidador'], 'cuidador')
    assert 'Cadastrar paciente' not in cliente.get('/hoje').get_data(as_text=True)
    entrar(cliente, PERFIS['enfermeiro'], 'enfermeiro')
    assert 'Cadastrar paciente' in cliente.get('/hoje').get_data(as_text=True)
