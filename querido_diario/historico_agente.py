"""Persiste as interações do painel por uma conexão independente do agente."""

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from . import banco
from .tipos import Conexao, Recorte

SCHEMA = Path(__file__).with_name("schema_historico_agente.sql")


@dataclass
class InteracaoAgente:
    """Mantém a proposta e o resultado da mesma pergunta sob um único ID."""

    pergunta: str
    modelo: str
    criada_em: datetime
    modo: Literal["predefinido", "text_to_sql", "conteudo"]
    id: UUID = field(default_factory=uuid4)
    sql_proposto: str | None = None
    sql_executados: list[str] = field(default_factory=list)
    resposta: str | None = None
    status: Literal["pendente", "respondida", "recusada", "falhou"] = "pendente"
    recorte: Recorte | None = None
    trechos_citados: list[str] = field(default_factory=list)

    def registrar_proposta(self, sql: str) -> None:
        """Guarda o SQL gerado pelo modelo antes da validação local."""
        self.sql_proposto = sql


def criar_tabela(db: Conexao) -> None:
    """Aplica a migração isolada do histórico.

    Args:
        db: Conexão de administração com permissão para criar o esquema e a tabela.
    """
    with db.transaction():
        db.execute(SCHEMA.read_text(encoding="utf-8"), prepare=False)


def _serializar_recorte(recorte: Recorte) -> str:
    """Converte datas em ISO para preservar o recorte no histórico."""
    return json.dumps(recorte, default=str)


def salvar_interacao(interacao: InteracaoAgente) -> None:
    """Grava o estado da pergunta por uma conexão que fica fora das ferramentas do agente.

    Args:
        interacao: Dados da pergunta, do SQL e da resposta exibida no painel.

    Raises:
        ValueError: Nenhuma URL PostgreSQL de gravação está configurada.
        psycopg.Error: O histórico não pôde ser gravado.
    """
    dsn = os.getenv("NEON_HISTORICO_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not dsn:
        raise ValueError("Configure NEON_HISTORICO_DATABASE_URL ou DATABASE_URL.")
    with banco.conectar(dsn) as db:
        db.execute(
            """
            INSERT INTO observabilidade.interacoes_agente AS historico
                (id, criada_em, modo, pergunta, modelo, sql_proposto, sql_executados,
                 resposta, status, recorte, trechos_citados)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET sql_proposto = EXCLUDED.sql_proposto,
                sql_executados = EXCLUDED.sql_executados, resposta = EXCLUDED.resposta,
                status = EXCLUDED.status, recorte = EXCLUDED.recorte,
                trechos_citados = EXCLUDED.trechos_citados
            WHERE historico.status = 'pendente'
            """,
            (
                interacao.id,
                interacao.criada_em,
                interacao.modo,
                interacao.pergunta,
                interacao.modelo,
                interacao.sql_proposto,
                Jsonb(interacao.sql_executados),
                interacao.resposta,
                interacao.status,
                Jsonb(interacao.recorte, dumps=_serializar_recorte)
                if interacao.recorte is not None
                else None,
                Jsonb(interacao.trechos_citados),
            ),
        )
