"""Persistência do histórico operacional das coletas e dos envios de PDFs."""

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from .tipos import Conexao, Registro, ResumoColeta, ResumoEnvio

LOG = logging.getLogger("querido_diario")


@dataclass
class Execucao:
    """Contexto de uma operação com eventos persistidos à medida que ela avança."""

    db: Conexao
    id: UUID
    etapa: str = "configuracao"

    edicao: str | None = None
    municipio: str | None = None

    def retentativa(self, etapa: str, detalhe: str) -> None:
        """Registra falha transitória sem incrementar o contador de falhas finais."""
        try:
            self.evento(etapa, "retentativa", self.edicao, self.municipio, detalhe)
        except psycopg.Error as exc:
            LOG.error(
                "Falha ao registrar retentativa de %s no Postgres (%s). Motivo HTTP: %s.",
                etapa,
                exc.sqlstate or type(exc).__name__,
                detalhe,
            )
            raise

    def evento(
        self,
        etapa: str,
        resultado: str,
        edicao: str | None = None,
        municipio: str | None = None,
        detalhe: str | None = None,
        *,
        origem_id: str | None = None,
    ) -> None:
        """Registra uma ocorrência na transação atual, inclusive antes de existir a edição."""
        self.db.execute(
            """INSERT INTO querido_diario.eventos_execucao
               (execucao_id, etapa, resultado, edicao_id, municipio_id, detalhe, edicao_origem_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (self.id, etapa, resultado, edicao, municipio, detalhe, origem_id),
        )


@contextmanager
def registrar(
    db: Conexao, operacao: str, parametros: Registro, resumo: ResumoColeta | ResumoEnvio
) -> Iterator[Execucao]:
    """Abre o histórico antes do trabalho e registra seu encerramento quando possível."""
    tarefa = Execucao(db, uuid4())
    origem = "streamlit" if os.getenv("QD_ORIGEM_EXECUCAO") == "streamlit" else "cli"
    db.execute(
        """INSERT INTO querido_diario.execucoes(id, operacao, origem, parametros)
                  VALUES (%s,%s,%s,%s)""",
        (tarefa.id, operacao, origem, Jsonb(parametros)),
    )
    resumo["execucao_id"] = str(tarefa.id)
    LOG.info("Execução %s iniciada.", tarefa.id)
    estado = "falhou"
    try:
        yield tarefa
        estado = "com_falhas" if resumo["falhas"] else "concluida"
    except KeyboardInterrupt:
        estado = "interrompida"
        raise
    except Exception as exc:
        try:
            tarefa.evento(tarefa.etapa, "falha", detalhe=type(exc).__name__)
        except psycopg.Error as falha:
            LOG.warning(
                "Falha ao registrar o erro de %s no histórico (%s).",
                tarefa.id,
                falha.sqlstate or type(falha).__name__,
            )
        raise
    finally:
        try:
            db.execute(
                """UPDATE querido_diario.execucoes SET encerrada_em=clock_timestamp(),
                          estado=%s, resumo=%s WHERE id=%s""",
                (
                    estado,
                    Jsonb(
                        {k: v.isoformat() if isinstance(v, date) else v for k, v in resumo.items()}
                    ),
                    tarefa.id,
                ),
            )
        except psycopg.Error as falha:
            if estado not in ("falhou", "interrompida"):
                raise
            LOG.warning(
                "Falha ao encerrar a execução %s no histórico (%s).",
                tarefa.id,
                falha.sqlstate or type(falha).__name__,
            )


def consultar(db: Conexao, identificador: UUID | None) -> Registro:
    """Lista as 50 operações recentes ou todos os eventos de uma execução."""
    if identificador is None:
        return {
            "execucoes": db.execute(
                "SELECT * FROM querido_diario.execucoes ORDER BY iniciada_em DESC LIMIT 50"
            ).fetchall()
        }
    linha = db.execute(
        "SELECT * FROM querido_diario.execucoes WHERE id=%s", (identificador,)
    ).fetchone()
    if linha is None:
        raise ValueError("Execução não encontrada.")
    eventos = db.execute(
        """SELECT v.*, e.municipio, e.publicada_em, e.numero, e.url_original
                            FROM querido_diario.eventos_execucao v
                            LEFT JOIN querido_diario.edicoes e ON e.id=v.edicao_id
                            WHERE v.execucao_id=%s ORDER BY v.id""",
        (identificador,),
    ).fetchall()
    return {"execucao": linha, "eventos": eventos}
