"""Perguntas, medição e leitura dos resultados dos agentes do Neon.

Os notebooks fornecem o agente, a configuração e uma função que executa uma pergunta. O módulo
mede cada execução, grava as rodadas em arquivos JSON distintos e entrega registros para as
tabelas de comparação.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from typing import Any, Literal

from agents import AgentsException

Agente = Literal["sql", "mcp"]
PERGUNTAS = {
    "esquema": "Quais colunas de querido_diario.edicoes indicam a data de publicação "
    "e o link original? Informe também o tipo de cada coluna.",
    "contagem": "Quantas edições do município de código IBGE 5208707 estão catalogadas "
    "de 2026-01-01 a 2026-11-30, inclusive? Informe o recorte consultado.",
    "mais_recente": "Qual foi a edição mais recente do município de código IBGE 5208707 "
    "entre 2026-01-01 e 2026-11-30, inclusive? Informe a data, o ID e o link original.",
}


def chamadas_do_agente(resultado: Any) -> list[dict[str, object]]:
    """Extrai em ordem as chamadas de ferramentas registradas pelo SDK.

    Itens do SDK que não representam chamadas de função ficam fora da tabela.

    Args:
        resultado: Resultado do Agents SDK com os itens da execução.

    Returns:
        Chamadas de funções com nome e argumentos decodificados na ordem do SDK.
    """
    return [
        {"ferramenta": item.raw_item.name, "argumentos": json.loads(item.raw_item.arguments)}
        for item in resultado.new_items
        if item.type == "tool_call_item" and item.raw_item.type == "function_call"
    ]


async def executar_rodada(
    pasta: Path,
    agente: Agente,
    configuracao: dict[str, object],
    executar_pergunta: Callable[[str], Awaitable[Any]],
) -> dict[str, Any]:
    """Executa as perguntas em ordem e grava a rodada completa em JSON.

    Mede até a conclusão do agente. Substitui de forma atômica o resultado anterior daquele
    agente.

    Args:
        pasta: Diretório que receberá o JSON da rodada.
        agente: Identificador do agente, SQL ou MCP.
        configuracao: Configuração comparável do modelo, tempo de espera e turnos.
        executar_pergunta: Função assíncrona que recebe uma pergunta e executa o agente.

    Returns:
        Registro da rodada com respostas, chamadas, tempos e falhas por pergunta.
    """
    resultados = []
    inicio_rodada = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for identificador, pergunta in PERGUNTAS.items():
        inicio = perf_counter()
        try:
            resultado = await executar_pergunta(pergunta)
        except (AgentsException, RuntimeError) as erro:
            segundos = perf_counter() - inicio
            causa = erro.__context__ if type(erro) is RuntimeError and erro.__context__ else erro
            tipo_erro = type(causa).__name__
            print(f"{identificador}: falha após {segundos:.2f} s ({tipo_erro}).")
            registro = {"resposta": None, "chamadas": None, "erro": tipo_erro}
        else:
            segundos = perf_counter() - inicio
            print(f"{identificador}: {segundos:.2f} s.")
            registro = {
                "resposta": resultado.final_output,
                "chamadas": chamadas_do_agente(resultado),
                "erro": None,
            }
        resultados.append({"id": identificador, "pergunta": pergunta, "segundos": segundos, **registro})

    rodada = {
        "versao": 1,
        "agente": agente,
        "inicio_utc": inicio_rodada,
        "configuracao": configuracao,
        "resultados": resultados,
    }
    pasta.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=pasta, delete=False) as arquivo:
        temporario = Path(arquivo.name)
        try:
            json.dump(rodada, arquivo, ensure_ascii=False, indent=2)
            arquivo.write("\n")
            arquivo.close()
            temporario.replace(pasta / f"{agente}.json")
        finally:
            temporario.unlink(missing_ok=True)
    return rodada


def carregar_rodadas(pasta: Path) -> dict[Agente, dict[str, Any]]:
    """Carrega as rodadas locais disponíveis.

    Um arquivo ausente indica que aquele agente ainda não tem uma rodada disponível.

    Args:
        pasta: Diretório em que os resultados dos agentes são gravados.

    Returns:
        Mapa com as rodadas SQL e MCP que já existem em disco.
    """
    rodadas = {}
    for agente in ("sql", "mcp"):
        arquivo = pasta / f"{agente}.json"
        if arquivo.is_file():
            with arquivo.open(encoding="utf-8") as entrada:
                rodadas[agente] = json.load(entrada)
    return rodadas


def comparar_rodadas(
    rodadas: dict[Agente, dict[str, Any]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Compara rodadas feitas com as perguntas e condições atuais.

    Verifica configuração e roteiro antes de comparar. A diferença de tempo fica vazia quando
    alguma execução da pergunta falha.

    Args:
        rodadas: Rodadas dos dois agentes, com perguntas, configurações e resultados.

    Returns:
        Par de listas para as tabelas de tempos e de respostas com ferramentas.
    """
    sql, mcp = rodadas["sql"], rodadas["mcp"]
    if sql["configuracao"] != mcp["configuracao"]:
        raise ValueError("As rodadas usaram configurações diferentes de modelo, timeout ou turnos.")
    tempos = []
    detalhes = []
    for nome, rodada in rodadas.items():
        perguntas = [(item["id"], item["pergunta"]) for item in rodada["resultados"]]
        if rodada["versao"] != 1 or rodada["agente"] != nome or perguntas != list(PERGUNTAS.items()):
            raise ValueError("Uma rodada usa perguntas ou formato diferentes. Execute a comparação novamente.")

    for linha_sql, linha_mcp in zip(sql["resultados"], mcp["resultados"], strict=True):
        tempo_sql, tempo_mcp = linha_sql["segundos"], linha_mcp["segundos"]
        tempos.append({
            "pergunta": linha_sql["id"],
            "SQL (s)": round(tempo_sql, 3),
            "MCP (s)": round(tempo_mcp, 3),
            "MCP - SQL (s)": round(tempo_mcp - tempo_sql, 3)
            if not linha_sql["erro"] and not linha_mcp["erro"] else None,
        })
        for agente, linha in (("SQL", linha_sql), ("MCP", linha_mcp)):
            detalhes.append({
                "caso": linha["id"],
                "pergunta": linha["pergunta"],
                "agente": agente,
                "resposta": linha["resposta"],
                "chamadas em ordem": linha["chamadas"],
                "erro": linha["erro"],
            })
    return tempos, detalhes
