"""Operações do acervo para o painel e outros chamadores Python."""

import logging
import math
import os
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

import httpx
import psycopg

from . import banco, coleta, historico
from .fonte import (
    DEFAULT_API,
    ErroListagem,
    Fonte,
    carregar_manifesto,
    ler_manifesto,
    validar_edicao,
)
from .storage import StoragePDF, enviar_edicao, raiz_acervo
from .tipos import Conexao, Registro, ResumoCobertura, ResumoColeta, ResumoEnvio
from .vetores import BuscaVetorial, combinar

if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter

LOG = logging.getLogger("querido_diario")


def verificar_cancelamento(cancelamento: Event | None) -> None:
    """Interrompe a operação quando o chamador solicita cancelamento."""
    if cancelamento is not None and cancelamento.is_set():
        raise KeyboardInterrupt


def _municipios(codigos: Sequence[str]) -> list[str]:
    """Valida códigos IBGE e remove duplicatas preservando a ordem."""
    if any(
        len(codigo) != 7 or not codigo.isascii() or not codigo.isdecimal() for codigo in codigos
    ):
        raise ValueError("Informe um código IBGE de sete dígitos")
    return list(dict.fromkeys(codigos))


def validar_periodo(inicio: date | None, fim: date | None) -> None:
    """Rejeita um intervalo com data inicial posterior à final."""
    if inicio and fim and inicio > fim:
        raise ValueError("A data inicial deve ser igual ou anterior à final")


def intervalo_api() -> float:
    """Respeita o mesmo limite de taxa na consulta de cobertura e na coleta.

    Usa QD_REQUISICOES_POR_MINUTO, com padrão de 45 e faixa de 1 a 60. Um valor inválido
    levanta ValueError.

    Returns:
        Intervalo mínimo entre requisições, em segundos.
    """
    taxa = float(os.getenv("QD_REQUISICOES_POR_MINUTO", "45"))
    if not 1 <= taxa <= 60:
        raise ValueError("QD_REQUISICOES_POR_MINUTO deve estar entre 1 e 60")
    return 60 / taxa


def cobertura(
    municipios: Sequence[str], inicio: date, fim: date, *, cancelamento: Event | None = None
) -> ResumoCobertura:
    """Consulta exclusivamente a fonte pública, sem depender do Neon.

    Consulta cada município uma vez. Valida a ordem das datas e o timeout antes de abrir o
    cliente HTTP.

    Args:
        municipios: Códigos IBGE consultados.
        inicio: Data inicial inclusiva.
        fim: Data final inclusiva.
        cancelamento: Sinal verificado entre consultas.

    Returns:
        Resumo com período, resultado por município e número de consultas com falhas.
    """
    validar_periodo(inicio, fim)
    codigos = _municipios(municipios)
    if not codigos:
        raise ValueError("Informe pelo menos um código IBGE")
    mensagem = "QD_TIMEOUT_COBERTURA deve ser um número positivo e finito de segundos"
    try:
        timeout_leitura = float(os.getenv("QD_TIMEOUT_COBERTURA", "45"))
    except ValueError as exc:
        raise ValueError(mensagem) from exc
    if not math.isfinite(timeout_leitura) or timeout_leitura <= 0:
        raise ValueError(mensagem)
    with httpx.Client(timeout=httpx.Timeout(15, connect=8, read=timeout_leitura)) as http:
        fonte = Fonte(
            http,
            os.getenv("QD_API_URL", DEFAULT_API),
            intervalo_api(),
            cancelamento=cancelamento,
        )
        resultados = []
        for codigo in codigos:
            verificar_cancelamento(cancelamento)
            resultados.append(fonte.cobertura(codigo, inicio, fim))
        verificar_cancelamento(cancelamento)
    return {
        "inicio": inicio,
        "fim": fim,
        "cobertura": resultados,
        "falhas": sum(bool(row["erros"]) for row in resultados),
    }


def coletar(
    db: Conexao,
    *,
    municipios: Sequence[str] = (),
    manifesto: Path | bytes | None = None,
    inicio: date | None = None,
    fim: date | None = None,
    dias: int = 7,
    pagina: int = 25,
    docling: bool = False,
    sem_storage: bool = False,
    origem: str = "python",
    cancelamento: Event | None = None,
) -> ResumoColeta:
    """Sincroniza recortes, preservando edições já gravadas em caso de interrupção.

    Processa uma edição por vez e mantém o histórico operacional. Um manifesto já define o
    recorte das edições.

    Args:
        db: Conexão com o acervo PostgreSQL.
        municipios: Códigos IBGE, quando a origem é a API.
        manifesto: Caminho ou bytes da resposta JSON salva da API.
        inicio: Data inicial inclusiva.
        fim: Data final inclusiva, com padrão de hoje em São Paulo.
        dias: Tamanho do período quando a data inicial é omitida.
        pagina: Quantidade máxima solicitada por página.
        docling: Usa extração local quando o TXT está indisponível.
        sem_storage: Desativa a cópia para o bucket.
        origem: Identifica o chamador no histórico.
        cancelamento: Sinal verificado entre edições e municípios.

    Returns:
        Resumo de edições, PDFs, textos, falhas e, quando aplicável, armazenamento.
    """
    codigos = _municipios(municipios)
    if bool(codigos) == (manifesto is not None):
        raise ValueError("Informe municípios ou um manifesto")
    if not 1 <= dias <= 366 or not 1 <= pagina <= 50:
        raise ValueError("Informe dias entre 1 e 366 e página entre 1 e 50")
    registros = None
    if manifesto is not None:
        if inicio or fim:
            raise ValueError("Use o manifesto com o recorte já selecionado")
        registros = (
            ler_manifesto(manifesto)
            if isinstance(manifesto, bytes)
            else carregar_manifesto(manifesto)
        )
    fim = fim or datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    inicio = inicio or fim - timedelta(days=dias - 1)
    validar_periodo(inicio, fim)
    verificar_cancelamento(cancelamento)
    resumo: ResumoColeta = {"edicoes": 0, "pdfs": 0, "textos": 0, "falhas": 0}
    if registros is None:
        resumo.update({"inicio": inicio, "fim": fim})
    parametros = {
        "municipios": codigos,
        "inicio": inicio.isoformat() if registros is None else None,
        "fim": fim.isoformat() if registros is None else None,
        "registros_manifesto": len(registros) if registros is not None else None,
        "docling": docling,
        "sem_storage": sem_storage,
    }
    banco.iniciar(db)
    with historico.registrar(db, "sync", parametros, resumo, origem=origem) as tarefa:
        raiz = raiz_acervo()
        storage = None if sem_storage else StoragePDF.do_ambiente()
        hosts = os.getenv("QD_HOSTS_ARQUIVOS", "").split()
        intervalo = intervalo_api()
        converter = None
        if docling:
            tarefa.etapa = "Docling"
            from docling.document_converter import DocumentConverter

            converter = DocumentConverter()
        if storage:
            resumo.update({"pdfs_no_storage": 0, "falhas_storage": 0})
        tarefa.etapa = "listagem"
        with httpx.Client(timeout=httpx.Timeout(45, connect=10), follow_redirects=False) as http:
            fonte = Fonte(
                http,
                os.getenv("QD_API_URL", DEFAULT_API),
                intervalo,
                hosts,
                ao_repetir=tarefa.retentativa,
                cancelamento=cancelamento,
            )
            if registros is not None:
                _processar(
                    db,
                    fonte,
                    raiz,
                    registros,
                    converter,
                    resumo,
                    storage,
                    tarefa,
                    cancelamento=cancelamento,
                )
            else:
                for codigo in codigos:
                    verificar_cancelamento(cancelamento)
                    try:
                        LOG.info("Consultando município %s de %s a %s.", codigo, inicio, fim)
                        tarefa.municipio = codigo
                        rows = fonte.edicoes(codigo, inicio, fim, pagina)
                        _processar(
                            db,
                            fonte,
                            raiz,
                            rows,
                            converter,
                            resumo,
                            storage,
                            tarefa,
                            cancelamento=cancelamento,
                        )
                    except ErroListagem as exc:
                        LOG.error("Não foi possível listar as edições de %s.", exc)
                        resumo["falhas"] += 1
                        tarefa.evento("listagem", "falha", municipio=codigo, detalhe=str(exc))
                    except (httpx.HTTPError, KeyError, ValueError) as exc:
                        LOG.error(
                            "Não foi possível listar as edições de %s (%s).",
                            codigo,
                            type(exc).__name__,
                        )
                        resumo["falhas"] += 1
                        tarefa.evento(
                            "listagem", "falha", municipio=codigo, detalhe=type(exc).__name__
                        )
    return resumo


def _processar(
    db: Conexao,
    fonte: Fonte,
    raiz: Path,
    rows: Iterable[object],
    converter: "DocumentConverter | None",
    resumo: ResumoColeta,
    storage: StoragePDF | None,
    tarefa: historico.Execucao,
    *,
    cancelamento: Event | None = None,
) -> None:
    """Isola falhas por edição e soma apenas etapas concluídas no resumo.

    Valida cada item antes de processá-lo. Problemas de uma edição podem ser registrados sem
    invalidar o lote inteiro.

    Args:
        db: Conexão com o acervo.
        fonte: Cliente da fonte das edições e dos arquivos.
        raiz: Pasta que recebe os arquivos locais.
        rows: Iterável de registros de edição vindos da API ou do manifesto.
        converter: Conversor opcional usado quando o TXT não está disponível.
        resumo: Dicionário de contadores atualizado durante o processamento.
        storage: Cliente opcional de Object Storage.
        tarefa: Execução usada para registrar eventos.
        cancelamento: Sinal verificado antes de processar cada edição.

    Returns:
        None. Atualiza contadores e histórico, persistindo as edições que chegam ao fim de
        cada etapa.
    """
    for posicao, valor in enumerate(rows, 1):
        verificar_cancelamento(cancelamento)
        chave, codigo = None, None
        etapa = "validacao"
        try:
            bruto = validar_edicao(valor)
            row = coleta.referencia_https(bruto)
            origem = coleta.chave_edicao(bruto)
            chave = coleta.chave_edicao(row)
            if origem != chave:
                chave = banco.resolver_referencia(db, origem, chave)
            codigo = str(row["territory_id"])
            tarefa.edicao = chave
            tarefa.municipio = codigo
            etapa = "coleta"
            with banco.exclusivo(db, "edicao:" + chave):
                result = coleta.coletar_edicao(
                    db, fonte, raiz, row, converter, alternativa=row is not bruto
                )
                if origem != chave:
                    banco.registrar_referencia(db, origem, chave, bruto)
                tarefa.evento(
                    "edicao",
                    result["acao"],
                    chave,
                    codigo,
                    origem_id=origem if origem != chave else None,
                )
                for falha in result["falhas"]:
                    nome, _, detalhe = falha.partition(": ")
                    tarefa.evento(nome, "falha", chave, codigo, detalhe or None)
            resumo["edicoes"] += 1
            resumo["pdfs"] += result["pdf"]
            resumo["textos"] += result["texto"]
            falha_storage = False
            if storage and result["pdf"]:
                etapa = "storage"
                enviado = _enviar_auditado(db, storage, raiz, chave, tarefa, codigo)
                resumo["pdfs_no_storage"] += enviado
                falha_storage = not enviado
                resumo["falhas_storage"] += falha_storage
            resumo["falhas"] += bool(result["falhas"]) or falha_storage
            LOG.info(
                "Edição de %s processada (%s). Total: %s.",
                row["territory_id"],
                row["date"],
                resumo["edicoes"],
            )
        except (KeyError, TypeError, ValueError, RuntimeError, OSError, psycopg.Error) as exc:
            if isinstance(exc, psycopg.Error) and etapa == "coleta":
                etapa = "postgres"
            tarefa.etapa = etapa
            tarefa.evento(etapa, "falha", chave, codigo, f"Item {posicao}: {type(exc).__name__}")
            LOG.error("Uma edição não pôde ser processada (%s).", type(exc).__name__)
            resumo["falhas"] += 1
        finally:
            tarefa.edicao = None
            tarefa.etapa = "listagem"


def _enviar_auditado(
    db: Conexao,
    storage: StoragePDF,
    raiz: Path,
    chave: str,
    tarefa: historico.Execucao,
    municipio_id: str | None = None,
) -> bool:
    """Confirma a referência e o evento de storage na mesma transação.

    O histórico acompanha a confirmação do objeto. O resultado pode ser reavaliado em uma nova
    execução.

    Args:
        db: Conexão na qual a confirmação será persistida.
        storage: Cliente do bucket de destino.
        raiz: Pasta do acervo local.
        chave: ID da edição selecionada para envio.
        tarefa: Execução que receberá o evento operacional.
        municipio_id: Código IBGE associado ao evento.

    Returns:
        True se uma cópia foi enviada e confirmada. False se não houve confirmação ou envio.
    """
    with db.transaction():
        enviado = enviar_edicao(db, storage, raiz, chave)
        tarefa.evento("storage", "confirmado" if enviado else "falha", chave, municipio_id)
    return enviado


def enviar_pdfs(
    db: Conexao,
    *,
    municipio: str | None = None,
    inicio: date | None = None,
    fim: date | None = None,
    maximo: int = 500,
    origem: str = "python",
    cancelamento: Event | None = None,
) -> ResumoEnvio:
    """Envia PDFs já coletados, sem depender da API de listagem do Querido Diário.

    Considera os arquivos já baixados e percorre os candidatos pendentes no banco.

    Args:
        db: Conexão que mantém as referências das edições.
        municipio: Código IBGE opcional.
        inicio: Data inicial inclusiva.
        fim: Data final inclusiva.
        maximo: Número máximo de candidatos.
        origem: Identifica o chamador no histórico.
        cancelamento: Sinal verificado entre envios.

    Returns:
        Resumo do destino, dos PDFs confirmados e das falhas.
    """
    validar_periodo(inicio, fim)
    if municipio is not None:
        _municipios([municipio])
    if not 1 <= maximo <= 100000:
        raise ValueError("O máximo deve estar entre 1 e 100000")
    verificar_cancelamento(cancelamento)
    parametros = {
        "municipio": municipio,
        "inicio": str(inicio) if inicio else None,
        "fim": str(fim) if fim else None,
        "maximo": maximo,
    }
    resumo: ResumoEnvio = {"pdfs_no_storage": 0, "falhas": 0}
    banco.iniciar(db)
    with historico.registrar(db, "enviar-pdfs", parametros, resumo, origem=origem) as tarefa:
        storage = StoragePDF.do_ambiente(obrigatorio=True)
        if storage is None:
            raise ValueError("Configure o Object Storage para enviar PDFs")
        recorte = banco.filtros(municipio, inicio, fim)
        raiz = raiz_acervo()
        resumo["bucket"] = storage.bucket
        tarefa.etapa = "storage"
        cursor = ""
        for _ in range(0, maximo, 100):
            verificar_cancelamento(cancelamento)
            processados = resumo["pdfs_no_storage"] + resumo["falhas"]
            lote = banco.pdfs_pendentes(
                db, *storage.destino, recorte, cursor, min(100, maximo - processados)
            )
            if not lote:
                break
            for row in lote:
                verificar_cancelamento(cancelamento)
                cursor = row["id"]
                enviado = _enviar_auditado(db, storage, raiz, cursor, tarefa)
                resumo["pdfs_no_storage"] += enviado
                resumo["falhas"] += not enviado
                LOG.info(
                    "Envio de PDFs: %s confirmados, %s falhas.",
                    resumo["pdfs_no_storage"],
                    resumo["falhas"],
                )
    return resumo


def buscar(
    db: Conexao,
    consulta: str,
    *,
    modo: Literal["lexical", "semantica", "hibrida"] = "lexical",
    municipio: str | None = None,
    inicio: date | None = None,
    fim: date | None = None,
    limite: int = 10,
) -> list[Registro]:
    """Executa busca por termos, similaridade ou fusão de rankings.

    O modo híbrido combina as posições da busca lexical e da busca semântica.

    Args:
        db: Conexão que fornece texto, metadados e citações.
        consulta: Termos ou pergunta para pesquisar.
        modo: Modalidade de busca.
        municipio: Código IBGE opcional.
        inicio: Data inicial inclusiva.
        fim: Data final inclusiva.
        limite: Número máximo de trechos retornados.

    Returns:
        Registros com trechos ranqueados e campos de referência.
    """
    if not consulta.strip() or len(consulta) > 2000:
        raise ValueError("Informe uma consulta com até 2000 caracteres")
    validar_periodo(inicio, fim)
    if municipio is not None:
        _municipios([municipio])
    if modo not in ("lexical", "semantica", "hibrida"):
        raise ValueError("Modo de busca inválido")
    if not 1 <= limite <= 100:
        raise ValueError("O limite deve estar entre 1 e 100")
    recorte = banco.filtros(municipio, inicio, fim)
    if modo == "lexical":
        return banco.lexical(db, consulta, recorte, limite)
    vetorial = BuscaVetorial()
    if modo == "semantica":
        return vetorial.buscar(db, consulta, recorte, limite)
    candidatos = min(limite * 3, 100)
    return combinar(
        banco.lexical(db, consulta, recorte, candidatos),
        vetorial.buscar(db, consulta, recorte, candidatos),
        limite,
    )
