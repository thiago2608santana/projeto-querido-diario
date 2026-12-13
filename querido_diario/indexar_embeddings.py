"""Aplica a migração pgvector e indexa trechos pela linha de comando."""

import argparse
import logging

import psycopg
from dotenv import load_dotenv
from openai import OpenAIError

from . import banco
from .vetores import BATCH_SIZE, BuscaVetorial, exigir


def main() -> int:
    """Executa a etapa solicitada e informa falhas sem exibir credenciais."""
    parser = argparse.ArgumentParser(description=__doc__)
    comandos = parser.add_subparsers(dest="comando", required=True)
    comandos.add_parser("migrar", help="Habilita pgvector e cria a tabela de embeddings")
    indexar = comandos.add_parser("indexar", help="Gera e grava embeddings pendentes")
    indexar.add_argument("--lote", type=int, default=BATCH_SIZE, help=f"Entre 1 e {BATCH_SIZE}")
    indexar.add_argument("--maximo", type=int, help="Teto de trechos enviados ao modelo")
    args = parser.parse_args()
    if args.comando == "indexar" and (
        not 1 <= args.lote <= BATCH_SIZE or (args.maximo is not None and args.maximo < 1)
    ):
        parser.error(f"Use --lote entre 1 e {BATCH_SIZE} e --maximo positivo")

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logger = logging.getLogger(__name__)
    try:
        with banco.conectar(exigir("DATABASE_URL")) as db:
            if args.comando == "migrar":
                banco.migrar_embeddings(db)
                logger.info("Migração pgvector aplicada.")
            else:
                total = BuscaVetorial().indexar(db, maximo=args.maximo, lote=args.lote)
                logger.info("Embeddings gravados nesta execução: %d.", total)
    except psycopg.errors.UndefinedTable:
        logger.error("Tabela ausente. Confira o banco do acervo e aplique a migração pgvector.")
        return 1
    except psycopg.Error as erro:
        logger.error("Falha no PostgreSQL (SQLSTATE=%s).", erro.sqlstate)
        return 1
    except OpenAIError as erro:
        logger.error("Falha ao gerar embeddings (%s).", type(erro).__name__)
        return 1
    except (ValueError, RuntimeError) as erro:
        logger.error("%s", erro)
        return 1
    except KeyboardInterrupt:
        logger.warning("Carga interrompida. Execute novamente para retomar os pendentes.")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
