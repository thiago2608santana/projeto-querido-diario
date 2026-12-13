"""Geração de embeddings, indexação e busca de trechos no Neon."""

import json
import logging
import math
import os

from openai import OpenAI

from . import banco
from .tipos import Conexao, Recorte, Registro

MODELO = "text-embedding-3-small"
DIMENSAO = 1536
BATCH_SIZE = 32


def exigir(nome: str) -> str:
    """Lê configuração sem imprimir o valor, mesmo em caso de erro.

    Valor ausente levanta ValueError contendo o nome da variável.

    Args:
        nome: Nome da variável de ambiente obrigatória.

    Returns:
        Valor da configuração pronto para uso pelo cliente.
    """
    valor = os.getenv(nome, "").strip()
    if not valor:
        raise ValueError(f"Configure {nome} no ambiente ou .env")
    return valor


class BuscaVetorial:
    """Gera embeddings com o mesmo modelo para trechos e consultas."""

    def __init__(self) -> None:
        """Configura o cliente a partir da chave de API do ambiente."""
        self.embed_client = OpenAI(api_key=exigir("OPENAI_API_KEY"), timeout=45)

    def embeddings(self, textos: list[str]) -> list[list[float]]:
        """Gera e valida um vetor por texto, na ordem de entrada."""
        if not textos:
            return []
        result = self.embed_client.embeddings.create(model=MODELO, input=textos)
        itens = sorted(result.data, key=lambda item: item.index)
        if [item.index for item in itens] != list(range(len(textos))):
            raise ValueError("O provedor retornou índices de embeddings inconsistentes")
        valores = [item.embedding for item in itens]
        if any(len(v) != DIMENSAO for v in valores):
            raise ValueError(f"O modelo deve produzir vetores de dimensão {DIMENSAO}")
        if any(not any(v) or not all(map(math.isfinite, v)) for v in valores):
            raise ValueError("O provedor retornou vetor nulo ou com valores não finitos")
        return valores

    def indexar(self, db: Conexao, maximo: int | None = None, lote: int = BATCH_SIZE) -> int:
        """Processa pendências em lotes atômicos e retorna a contagem de novas linhas.

        Em uma nova execução, a seleção ignora os vetores já confirmados. O teto
        opcional limita os textos enviados, inclusive se um trecho for removido
        durante a geração. Use uma conexão dedicada e em autocommit.
        """
        if not 1 <= lote <= BATCH_SIZE or (maximo is not None and maximo < 1):
            raise ValueError(f"Use lote de 1 a {BATCH_SIZE} e máximo positivo quando informado")
        gravados = processados = 0
        depois = ""
        while maximo is None or processados < maximo:
            limite = lote if maximo is None else min(lote, maximo - processados)
            with banco.exclusivo(db, "embeddings:" + MODELO):
                pendentes = banco.pendentes(db, MODELO, depois, limite)
                if not pendentes:
                    break
                vetores = self.embeddings([row["texto"] for row in pendentes])
                gravados += banco.gravar_embeddings(
                    db,
                    MODELO,
                    [(row["id"], json.dumps(v)) for row, v in zip(pendentes, vetores, strict=True)],
                )
            depois = pendentes[-1]["id"]
            processados += len(pendentes)
            logging.getLogger(__name__).info(
                "Trechos processados: %d. Embeddings gravados: %d.", processados, gravados
            )
        return gravados

    def buscar(self, db: Conexao, consulta: str, recorte: Recorte, limite: int) -> list[Registro]:
        """Gera o embedding da consulta e recupera os trechos similares no Neon."""
        vetor = self.embeddings([consulta])[0]
        return banco.semantica(db, MODELO, json.dumps(vetor), recorte, limite)


def combinar(lexicais: list[Registro], semanticos: list[Registro], limite: int) -> list[Registro]:
    """Funde posições com RRF, sem misturar escalas de pontuação dos dois motores.

    Um mesmo ID contribui com sua posição em cada motor. O valor resultante serve para
    ordenar, não para medir probabilidade.

    Args:
        lexicais: Ranking lexical, em ordem decrescente de relevância.
        semanticos: Ranking semântico, também ordenado.
        limite: Quantidade máxima de resultados após a fusão.

    Returns:
        Trechos ordenados pela soma ponderada das posições nos rankings.
    """
    grupos: dict[str, Registro] = {}
    for origem, lista in (("lexical", lexicais), ("semantica", semanticos)):
        for posicao, row in enumerate(lista, 1):
            key = row["trecho_id"]
            if key not in grupos:
                grupos[key] = dict(row, score=0.0, fontes=[])
            grupos[key]["fontes"].append(origem)
            grupos[key]["score"] += 1 / (60 + posicao)
    return sorted(grupos.values(), key=lambda item: (-item["score"], item["trecho_id"]))[:limite]
