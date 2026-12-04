"""Backup automático do GestCare.

Faz uma cópia do banco de dados (e, se pedido, das fotos e dos exames),
guarda num lugar só, apaga as cópias velhas e escreve uma linha de registro.

Como rodar à mão:
    python backup_banco.py                      # só o banco
    python backup_banco.py --com-arquivos       # banco + uploads (fotos e exames)
    python backup_banco.py --manter 30          # guarda 30 dias em vez de 14
    python backup_banco.py --para /mnt/externo  # guarda em outro lugar

No servidor isto roda sozinho todos os dias, pelo temporizador do systemd
(deploy/gestcare-backup.service e deploy/gestcare-backup.timer).

Por que não `cp`: o banco está em modo WAL, então parte do que foi gravado
pode estar num arquivo ao lado. Copiar só o arquivo principal gera um backup
que parece bom e vem incompleto. Aqui a cópia usa a função de backup do
próprio SQLite, que fecha um retrato consistente mesmo com o sistema em uso.

A CHAVE DOS DADOS NÃO ENTRA NO BACKUP de propósito (chave_dados.key). O backup
leva os CPFs cifrados; sem a chave ninguém os lê. Guarde uma cópia da chave
num lugar separado e seguro — sem ela, um backup restaurado fica sem os CPFs.
"""
import argparse
import datetime
import gzip
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile

RAIZ = os.path.dirname(os.path.abspath(__file__))
DB_PADRAO = os.path.join(RAIZ, 'database', 'casa_idosos.db')
DESTINO_PADRAO = os.path.join(RAIZ, 'backup', 'automatico')
UPLOADS = os.path.join(RAIZ, 'uploads')
DIAS_PADRAO = 14


def _agora():
    return datetime.datetime.now().strftime('%Y-%m-%d_%H%M')


def copiar_banco(db_path, destino_gz):
    """Retrato consistente do banco, comprimido, usando a API do SQLite."""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f'banco não encontrado: {db_path}')
    temporario = tempfile.mkstemp(prefix='gestcare-backup-', suffix='.db')[1]
    try:
        origem = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
        try:
            copia = sqlite3.connect(temporario)
            try:
                origem.backup(copia)
            finally:
                copia.close()
        finally:
            origem.close()
        with open(temporario, 'rb') as entrada, gzip.open(destino_gz, 'wb') as saida:
            shutil.copyfileobj(entrada, saida)
    finally:
        try:
            os.remove(temporario)
        except OSError:
            pass
    os.chmod(destino_gz, 0o600)
    return os.path.getsize(destino_gz)


def copiar_arquivos(destino_tgz):
    """Fotos de documento/rosto e arquivos de exame, num único pacote."""
    if not os.path.isdir(UPLOADS):
        return 0
    with tarfile.open(destino_tgz, 'w:gz') as tar:
        tar.add(UPLOADS, arcname='uploads')
    os.chmod(destino_tgz, 0o600)
    return os.path.getsize(destino_tgz)


def apagar_antigos(pasta, dias):
    """Apaga backups com mais de `dias` dias. Sempre deixa os 3 mais recentes.

    A garantia dos 3 evita o pior caso: se o sistema ficar semanas sem rodar e
    depois rodar uma vez, a limpeza não deixaria nenhuma cópia.
    """
    arquivos = sorted(
        (os.path.join(pasta, n) for n in os.listdir(pasta)
         if n.startswith('gestcare-') and (n.endswith('.db.gz') or n.endswith('.tar.gz'))),
        key=os.path.getmtime, reverse=True)
    limite = datetime.datetime.now().timestamp() - dias * 86400
    apagados = []
    for caminho in arquivos[3:]:
        if os.path.getmtime(caminho) < limite:
            try:
                os.remove(caminho)
                apagados.append(os.path.basename(caminho))
            except OSError:
                pass
    return apagados


def registrar(pasta, linha):
    with open(os.path.join(pasta, 'backups.log'), 'a', encoding='utf-8') as f:
        f.write(f'{datetime.datetime.now().isoformat(timespec="seconds")} {linha}\n')


def main(argv=None):
    p = argparse.ArgumentParser(description='Backup do banco do GestCare.')
    p.add_argument('--banco', default=os.environ.get('GESTCARE_DB', DB_PADRAO))
    p.add_argument('--para', default=os.environ.get('GESTCARE_BACKUP_DIR', DESTINO_PADRAO))
    p.add_argument('--manter', type=int, default=int(os.environ.get('GESTCARE_BACKUP_DIAS', DIAS_PADRAO)),
                   help='dias de backup guardados (padrão: 14)')
    p.add_argument('--com-arquivos', action='store_true',
                   help='inclui a pasta uploads/ (fotos de documento e exames)')
    args = p.parse_args(argv)

    os.makedirs(args.para, exist_ok=True)
    os.chmod(args.para, 0o700)
    marca = _agora()

    destino_db = os.path.join(args.para, f'gestcare-{marca}.db.gz')
    tamanho = copiar_banco(args.banco, destino_db)
    partes = [f'banco={os.path.basename(destino_db)} ({tamanho // 1024} KB)']

    if args.com_arquivos:
        destino_tgz = os.path.join(args.para, f'gestcare-{marca}-arquivos.tar.gz')
        tamanho_arq = copiar_arquivos(destino_tgz)
        if tamanho_arq:
            partes.append(f'arquivos={os.path.basename(destino_tgz)} ({tamanho_arq // 1024} KB)')

    apagados = apagar_antigos(args.para, args.manter)
    if apagados:
        partes.append(f'apagados={len(apagados)}')

    linha = 'ok ' + ' '.join(partes)
    registrar(args.para, linha)
    print(f'Backup pronto em {args.para}')
    print('  ' + '\n  '.join(partes))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as erro:  # noqa: BLE001 - o temporizador precisa da mensagem
        print(f'FALHOU: {type(erro).__name__}: {erro}', file=sys.stderr)
        try:
            pasta = os.environ.get('GESTCARE_BACKUP_DIR', DESTINO_PADRAO)
            os.makedirs(pasta, exist_ok=True)
            registrar(pasta, f'FALHOU {type(erro).__name__}: {erro}')
        except Exception:
            pass
        sys.exit(1)
