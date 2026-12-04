"""
Servidor de produção — usa waitress (estável, sem modo debug).
Execute este arquivo para rodar o sistema em produção.
"""
import os, sys
# Garante que o diretório do servidor seja o diretório de trabalho
os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from waitress import serve
from app import app, init_db, iniciar_agendador

if __name__ == '__main__':
    init_db()
    iniciar_agendador()
    # Com o nginx na frente (https), o sistema deve ouvir SÓ no próprio
    # servidor: GESTCARE_HOST=127.0.0.1. Assim ninguém chega pela porta 5000
    # por fora, sem proteção. Sem nginx, continua como era (0.0.0.0).
    host = os.environ.get('GESTCARE_HOST', '0.0.0.0')
    porta = int(os.environ.get('GESTCARE_PORTA', '5000'))
    print("=" * 60)
    print("  GestCare — Sistema de Gestão da Casa de Idosos")
    print("=" * 60)
    print("  Servidor iniciado com sucesso!")
    print(f"  Acesse pelo navegador: http://localhost:{porta}")
    if host != '127.0.0.1':
        print(f"  Na rede local:         http://<IP-do-computador>:{porta}")
    print("  Para parar o servidor: feche esta janela")
    print("=" * 60)
    serve(app, host=host, port=porta, threads=4)
