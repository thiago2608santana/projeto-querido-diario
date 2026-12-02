"""Interface de linha de comando. A saída JSON serve também como entrada de agentes.

Recebe comandos, opções e configuração do ambiente. Encaminha para coleta, cobertura,
histórico, armazenamento ou busca e imprime o resultado JSON em stdout. Diagnósticos
operacionais seguem para stderr.
"""

import argparse
import json
import logging
import math
import os
import signal
import sys
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import psycopg
from dotenv import load_dotenv

from . import banco, coleta, historico
from .fonte import DEFAULT_API, ErroListagem, Fonte, carregar_manifesto, validar_edicao
from .storage import StoragePDF, enviar_edicao, raiz_acervo
from .tipos import Conexao, Registro, ResumoCobertura, ResumoColeta, ResumoEnvio
from .vetores import BuscaVetorial, combinar, exigir

if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter

LOG = logging.getLogger("querido_diario")


def municipio(value: str) -> str:
    """Valida o formato do código IBGE antes de consultar a API.

    Rejeita valores diferentes de sete dígitos ASCII com ArgumentTypeError.

    Args:
        value: Valor textual recebido da linha de comando.

    Returns:
        O mesmo código, preservado como texto.
    """
    if len(value) != 7 or not value.isascii() or not value.isdecimal():
        raise argparse.ArgumentTypeError("Informe um código IBGE de sete dígitos")
    return value


def inteiro(minimo: int, maximo: int) -> Callable[[str], int]:
    """Define limites no ponto de entrada para controlar uso de API e memória.

    A validação é aplicada depois de converter o argumento em inteiro.

    Args:
        minimo: Menor inteiro aceito, inclusive.
        maximo: Maior inteiro aceito, inclusive.

    Returns:
        Validador que pode ser passado ao argparse.
    """

    def validar(value: str) -> int:
        """Converte o argumento e rejeita valores fora dos limites inclusivos.

        Um valor fora da faixa levanta ArgumentTypeError. Um texto não numérico falha na
        conversão.

        Args:
            value: Valor textual entregue pelo argparse.

        Returns:
            Inteiro convertido dentro do intervalo configurado.
        """
        numero = int(value)
        if not minimo <= numero <= maximo:
            raise argparse.ArgumentTypeError(f"Valor deve estar entre {minimo} e {maximo}")
        return numero

    return validar


def argumentos() -> argparse.Namespace:
    """Expõe comandos independentes para ingestão, inspeção e recuperação.

    A origem da coleta é obrigatória e mutuamente exclusiva entre uma lista de municípios e um
    manifesto.

    Returns:
        Namespace com o comando selecionado, filtros e opções validados pelo argparse.
    """
    parser = argparse.ArgumentParser(prog="python -m querido_diario", description=__doc__)
    sub = parser.add_subparsers(dest="comando", required=True)
    sub.add_parser("init", help="Criar esquema e tabelas no Neon")
    sync = sub.add_parser("sync", help="Coletar edições e preencher o índice textual")
    origem = sync.add_mutually_exclusive_group(required=True)
    origem.add_argument("--municipio", type=municipio, action="append")
    origem.add_argument(
        "--manifesto", type=Path, help="Ler uma resposta JSON de /gazettes salva em disco"
    )
    sync.add_argument("--inicio", type=date.fromisoformat)
    sync.add_argument("--fim", type=date.fromisoformat)
    sync.add_argument("--dias", type=inteiro(1, 366), default=7)
    sync.add_argument("--pagina", type=inteiro(1, 50), default=25)
    sync.add_argument(
        "--docling", action="store_true", help="Extrair texto quando o TXT não está disponível"
    )
    sync.add_argument(
        "--sem-storage", action="store_true", help="Coletar sem copiar PDFs ao bucket"
    )
    cobertura = sub.add_parser("cobertura", help="Consultar atualização e registros na fonte")
    cobertura.add_argument("--municipio", type=municipio, action="append", required=True)
    cobertura.add_argument("--inicio", type=date.fromisoformat, required=True)
    cobertura.add_argument("--fim", type=date.fromisoformat, required=True)
    envio = sub.add_parser("enviar-pdfs", help="Copiar PDFs pendentes do acervo local ao bucket")
    envio.add_argument("--municipio", type=municipio)
    envio.add_argument("--inicio", type=date.fromisoformat)
    envio.add_argument("--fim", type=date.fromisoformat)
    envio.add_argument("--maximo", type=inteiro(1, 100000), default=500)
    hist = sub.add_parser("historico", help="Consultar as execuções e as edições processadas")
    hist.add_argument("--id", type=UUID, help="Consultar os eventos de uma execução")
    index = sub.add_parser("indexar", help="Enviar ao Pinecone os trechos ainda pendentes")
    index.add_argument("--maximo", type=inteiro(1, 100000), default=500)
    busca = sub.add_parser("buscar", help="Retornar trechos, pontuação e citações em JSON")
    busca.add_argument("consulta")
    busca.add_argument("--modo", choices=["lexical", "semantica", "hibrida"], default="lexical")
    busca.add_argument("--municipio", type=municipio)
    busca.add_argument("--inicio", type=date.fromisoformat)
    busca.add_argument("--fim", type=date.fromisoformat)
    busca.add_argument("--limite", type=inteiro(1, 100), default=10)
    show = sub.add_parser("edicao", help="Consultar os metadados completos de uma edição no Neon")
    show.add_argument("id")
    return parser.parse_args()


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


def cobertura(args: argparse.Namespace) -> ResumoCobertura:
    """Consulta exclusivamente a fonte pública, sem depender do Neon.

    Consulta cada município uma vez. Valida a ordem das datas e o timeout antes de abrir o
    cliente HTTP.

    Args:
        args: Argumentos com municípios e datas inicial e final inclusivas.

    Returns:
        Resumo com período, resultado por município e número de consultas com falhas.
    """
    if args.inicio > args.fim:
        raise ValueError("A data inicial deve ser igual ou anterior à final")
    mensagem = "QD_TIMEOUT_COBERTURA deve ser um número positivo e finito de segundos"
    try:
        timeout_leitura = float(os.getenv("QD_TIMEOUT_COBERTURA", "45"))
    except ValueError as exc:
        raise ValueError(mensagem) from exc
    if not math.isfinite(timeout_leitura) or timeout_leitura <= 0:
        raise ValueError(mensagem)
    with httpx.Client(timeout=httpx.Timeout(15, connect=8, read=timeout_leitura)) as http:
        fonte = Fonte(http, os.getenv("QD_API_URL", DEFAULT_API), intervalo_api())
        resultados = [
            fonte.cobertura(codigo, args.inicio, args.fim)
            for codigo in dict.fromkeys(args.municipio)
        ]
    return {
        "inicio": args.inicio,
        "fim": args.fim,
        "cobertura": resultados,
        "falhas": sum(bool(row["erros"]) for row in resultados),
    }


def sync(db: Conexao, args: argparse.Namespace) -> ResumoColeta:
    """Sincroniza recortes, preservando edições já gravadas em caso de interrupção.

    Processa uma edição por vez e mantém o histórico operacional. Um manifesto já define o
    recorte das edições.

    Args:
        db: Conexão com o acervo PostgreSQL.
        args: Argumentos de coleta, com manifesto ou municípios, período e opções de extração
            e armazenamento.

    Returns:
        Resumo de edições, PDFs, textos, falhas e, quando aplicável, armazenamento.
    """
    manifesto: list[object] | None = None
    if args.manifesto:
        if args.inicio or args.fim:
            raise ValueError("Use o manifesto com o recorte já selecionado")
        manifesto = carregar_manifesto(args.manifesto)
    fim = args.fim or datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    inicio = args.inicio or fim - timedelta(days=args.dias - 1)
    if inicio > fim:
        raise ValueError("A data inicial deve ser igual ou anterior à final")
    resumo: ResumoColeta = {"edicoes": 0, "pdfs": 0, "textos": 0, "falhas": 0}
    if manifesto is None:
        resumo.update({"inicio": inicio, "fim": fim})
    parametros = {
        "municipios": list(dict.fromkeys(args.municipio or [])),
        "inicio": inicio.isoformat() if manifesto is None else None,
        "fim": fim.isoformat() if manifesto is None else None,
        "registros_manifesto": len(manifesto) if manifesto is not None else None,
        "docling": args.docling,
        "sem_storage": args.sem_storage,
    }
    banco.iniciar(db)
    with historico.registrar(db, "sync", parametros, resumo) as tarefa:
        raiz = raiz_acervo()
        storage = None if args.sem_storage else StoragePDF.do_ambiente()
        hosts = os.getenv("QD_HOSTS_ARQUIVOS", "").split()
        intervalo = intervalo_api()
        converter = None
        if args.docling:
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
            )
            if manifesto is not None:
                _processar(db, fonte, raiz, manifesto, converter, resumo, storage, tarefa)
            else:
                for codigo in dict.fromkeys(args.municipio):
                    try:
                        LOG.info("Consultando município %s de %s a %s.", codigo, inicio, fim)
                        tarefa.municipio = codigo
                        rows = fonte.edicoes(codigo, inicio, fim, args.pagina)
                        _processar(db, fonte, raiz, rows, converter, resumo, storage, tarefa)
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

    Returns:
        None. Atualiza contadores e histórico, persistindo as edições que chegam ao fim de
        cada etapa.
    """
    for posicao, valor in enumerate(rows, 1):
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


def enviar_pdfs(db: Conexao, args: argparse.Namespace) -> ResumoEnvio:
    """Envia PDFs já coletados, sem depender da API de listagem do Querido Diário.

    Considera os arquivos já baixados e percorre os candidatos pendentes no banco.

    Args:
        db: Conexão que mantém as referências das edições.
        args: Argumentos com filtros opcionais e número máximo de candidatos.

    Returns:
        Resumo do destino, dos PDFs confirmados e das falhas.
    """
    if args.inicio and args.fim and args.inicio > args.fim:
        raise ValueError("A data inicial deve ser igual ou anterior à final")
    parametros = {
        "municipio": args.municipio,
        "inicio": str(args.inicio) if args.inicio else None,
        "fim": str(args.fim) if args.fim else None,
        "maximo": args.maximo,
    }
    resumo: ResumoEnvio = {"pdfs_no_storage": 0, "falhas": 0}
    banco.iniciar(db)
    with historico.registrar(db, "enviar-pdfs", parametros, resumo) as tarefa:
        storage = StoragePDF.do_ambiente(obrigatorio=True)
        if storage is None:
            raise ValueError("Configure o Object Storage para enviar PDFs")
        recorte = banco.filtros(args.municipio, args.inicio, args.fim)
        raiz = raiz_acervo()
        resumo["bucket"] = storage.bucket
        tarefa.etapa = "storage"
        cursor = ""
        for _ in range(0, args.maximo, 100):
            processados = resumo["pdfs_no_storage"] + resumo["falhas"]
            lote = banco.pdfs_pendentes(
                db, *storage.destino, recorte, cursor, min(100, args.maximo - processados)
            )
            if not lote:
                break
            for row in lote:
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


def buscar(db: Conexao, args: argparse.Namespace) -> list[Registro]:
    """Executa busca por termos, similaridade ou fusão de rankings.

    O modo híbrido combina as posições da busca lexical e da busca semântica.

    Args:
        db: Conexão que fornece texto, metadados e citações.
        args: Argumentos com consulta, modalidade, filtros e limite.

    Returns:
        Registros com trechos ranqueados e campos de referência.
    """
    if not args.consulta.strip() or len(args.consulta) > 2000:
        raise ValueError("Informe uma consulta com até 2000 caracteres")
    if args.inicio and args.fim and args.inicio > args.fim:
        raise ValueError("A data inicial deve ser igual ou anterior à final")
    recorte = banco.filtros(args.municipio, args.inicio, args.fim)
    if args.modo == "lexical":
        return banco.lexical(db, args.consulta, recorte, args.limite)
    vetorial = BuscaVetorial()
    if args.modo == "semantica":
        return vetorial.buscar(db, args.consulta, recorte, args.limite)
    candidatos = min(args.limite * 3, 100)
    return combinar(
        banco.lexical(db, args.consulta, recorte, candidatos),
        vetorial.buscar(db, args.consulta, recorte, candidatos),
        args.limite,
    )


def main() -> int:
    """Mantém resultados no stdout e erros no stderr, sem expor o DSN.

    Lê configuração da raiz, encaminha o subcomando e escreve o resultado JSON em stdout.

    Returns:
        Código de saída da CLI. Zero indica que o comando terminou com sucesso.
    """
    args = argumentos()
    load_dotenv(Path.cwd() / ".env", override=False)
    nivel = logging.INFO if os.getenv("QD_LOG_LEVEL") == "INFO" else logging.WARNING
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    LOG.setLevel(nivel)
    resultado: object

    def interromper(sinal: int, quadro: FrameType | None) -> None:
        """Permite encerrar o histórico quando o painel envia SIGTERM.

        Permite ao gerenciador do histórico registrar que a operação foi interrompida.

        Args:
            sinal: Número do sinal recebido pelo processo.
            quadro: Quadro de execução fornecido pelo Python ao tratador do sinal.

        Returns:
            None. O tratador interrompe o fluxo levantando KeyboardInterrupt.
        """
        raise KeyboardInterrupt

    anterior = (
        signal.signal(signal.SIGTERM, interromper)
        if args.comando in ("sync", "enviar-pdfs")
        else None
    )
    try:
        if args.comando == "cobertura":
            resultado = cobertura(args)
        else:
            with banco.conectar(exigir("DATABASE_URL")) as db:
                if args.comando == "init":
                    banco.iniciar(db)
                    resultado = {"schema": "querido_diario"}
                elif args.comando == "sync":
                    resultado = sync(db, args)
                elif args.comando == "enviar-pdfs":
                    resultado = enviar_pdfs(db, args)
                elif args.comando == "historico":
                    resultado = historico.consultar(db, args.id)
                elif args.comando == "indexar":
                    resultado = {"indexados": BuscaVetorial().indexar(db, args.maximo)}
                elif args.comando == "buscar":
                    resultado = buscar(db, args)
                else:
                    resultado = db.execute(
                        """SELECT * FROM querido_diario.edicoes WHERE id = coalesce(
                           (SELECT edicao_id FROM querido_diario.referencias_edicao WHERE origem_id=%s), %s)""",
                        (args.id, args.id),
                    ).fetchone()
        print(json.dumps(resultado, default=str, ensure_ascii=False, indent=2))
        falhas = resultado.get("falhas", 0) if isinstance(resultado, dict) else 0
        return int(bool(falhas) or resultado is None)
    except KeyboardInterrupt:
        LOG.warning("Execução interrompida.")
        return 130
    except psycopg.Error as exc:
        LOG.error(
            "Falha no Postgres (%s). Confira DATABASE_URL, permissões e se o esquema foi criado.",
            exc.sqlstate or type(exc).__name__,
        )
        return 1
    except (ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 1
    except Exception as exc:
        LOG.error(
            "Falha ao executar %s (%s). Confira a configuração dos serviços.",
            args.comando,
            type(exc).__name__,
        )
        return 1

    finally:
        if anterior is not None:
            signal.signal(signal.SIGTERM, anterior)


if __name__ == "__main__":
    sys.exit(main())
