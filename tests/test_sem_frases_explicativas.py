"""As telas não trazem mais as frases explicativas em cinza embaixo do título.
O que carrega informação de verdade (nome da casa, contagens, datas) continua.
"""
import os
import sys
import glob

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FRASES_REMOVIDAS = [
    'Documentos e fotos de rosto para validar idosos e responsáveis',
    'Visões gerais da casa. Cada uma abre pedindo o paciente',
    'Medicamentos organizados por horário.',
    'O login do administrador, para reenviar quando ele esquecer',
    'A casa confere seu documento e sua foto antes de liberar',
    'Cadastre a instituição e seu primeiro administrador',
    'Cadastre um novo acesso ao sistema',
    'Gerencie as instituições que usam o GestCare',
    'Quem apagou, suspendeu, desligou ou reativou o quê',
    'Atualize seus dados de acesso',
    'Nada aqui foi apagado: a ficha, os remédios',
    'A senha é guardada de forma cifrada e não pode ser mostrada',
    'Quem está aqui não tem acesso ao sistema',
    'Comece pelo nome do paciente ou veja os exames',
    'Quem visitou e quando. Abre mostrando as visitas de hoje.',
    'Registros clínicos recentes de toda a casa.',
    'Visão geral de remédios da casa. Só leitura',
]


def _todo_o_codigo():
    textos = []
    for caminho in glob.glob(os.path.join(RAIZ, 'templates', '**', '*.html'), recursive=True):
        textos.append(open(caminho, encoding='utf-8').read())
    textos.append(open(os.path.join(RAIZ, 'app.py'), encoding='utf-8').read())
    return '\n'.join(textos)


def test_as_frases_explicativas_sairam():
    codigo = _todo_o_codigo()
    sobraram = [f for f in FRASES_REMOVIDAS if f in codigo]
    assert sobraram == []


def test_as_linhas_com_informacao_ficaram():
    codigo = _todo_o_codigo()
    # contagem de moradores na lista de residentes e nome da casa no Hoje
    assert "morador{{ 'es' if total_casa != 1 }}" in codigo
    assert "session.get('casa_nome', 'Casa')" in codigo
