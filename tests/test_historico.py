"""Regressões da auditoria de coleta sem acessar serviços externos.

A coleta e o registro de eventos são simulados. Os casos conferem o estado da execução e a
associação entre diagnósticos, edições e retentativas.
"""

import tempfile
import unittest
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, Mock, patch

import httpx
import psycopg

from querido_diario import historico
from querido_diario.fonte import DEFAULT_API, Fonte
from querido_diario.operacoes import _processar, coletar
from querido_diario.tipos import ResumoColeta


class HistoricoTest(unittest.TestCase):
    """Verifica a atribuição de sucessos, falhas e retentativas à execução correta.

    A coleta e o registro de eventos são simulados. Os casos conferem o estado da execução e a
    associação entre diagnósticos, edições e retentativas.
    """

    def test_coleta_parcial_com_pdf_indisponivel(self) -> None:
        """Confirma metadados e registra o erro do original separadamente.

        A coleta e o registro de eventos são simulados.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        db = MagicMock()
        db.execute.return_value.fetchone.return_value = None
        fonte = Mock()
        url = "https://data.queridodiario.org.br/a.pdf"
        resposta = httpx.Response(503, request=httpx.Request("GET", url))
        fonte.baixar.side_effect = httpx.HTTPStatusError(
            "erro", request=resposta.request, response=resposta
        )
        row = {"territory_id": "3550308", "date": "2026-11-26", "url": url}
        resumo: ResumoColeta = {"edicoes": 0, "pdfs": 0, "textos": 0, "falhas": 0}
        with (
            tempfile.TemporaryDirectory() as pasta,
            patch("querido_diario.banco.exclusivo", return_value=nullcontext()),
            historico.registrar(db, "sync", {}, resumo) as tarefa,
        ):
            _processar(db, fonte, Path(pasta), [row], None, resumo, None, tarefa)
        eventos = [
            c.args[1]
            for c in db.execute.call_args_list
            if "INSERT INTO querido_diario.eventos" in c.args[0]
        ]
        self.assertEqual([e[1:3] for e in eventos], [("edicao", "inserida"), ("original", "falha")])
        self.assertEqual(eventos[0][0], tarefa.id)
        self.assertEqual(eventos[0][3], eventos[1][3])
        self.assertEqual(eventos[1][5], "503")
        self.assertEqual(db.execute.call_args.args[1][0], "com_falhas")
        self.assertEqual(resumo["execucao_id"], str(tarefa.id))

    def test_retentativa_listagem_recuperada(self) -> None:
        """Um 503 seguido de página vazia mantém a retentativa sem falha final.

        A coleta e o registro de eventos são simulados.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        avisar = Mock()
        respostas = iter(
            [httpx.Response(503), httpx.Response(200, json={"gazettes": [], "total_gazettes": 0})]
        )
        dia = date(2026, 11, 26)
        with (
            httpx.Client(transport=httpx.MockTransport(lambda _: next(respostas))) as cliente,
            patch("querido_diario.fonte.time.sleep"),
        ):
            fonte = Fonte(cliente, DEFAULT_API, 0, ao_repetir=avisar)
            self.assertEqual(list(fonte.edicoes("3550308", dia, dia, 25)), [])
        avisar.assert_called_once_with(
            "listagem", "3550308 em 2026-11-26, offset 0 HTTP 503, tentativa 1"
        )

    def test_queda_do_postgres_ao_registrar_retentativa(self) -> None:
        """Mostra onde a retentativa parou e preserva o primeiro erro do banco.

        A coleta e o registro de eventos são simulados.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        db = Mock()
        erro_original = psycopg.OperationalError("mensagem privada da conexão")
        db.execute.side_effect = [
            None,
            erro_original,
            psycopg.OperationalError("falha ao gravar erro"),
            psycopg.OperationalError("falha ao encerrar"),
        ]
        resposta = Mock(side_effect=httpx.ReadTimeout("timeout"))
        resumo: ResumoColeta = {"edicoes": 0, "pdfs": 0, "textos": 0, "falhas": 0}
        dia = date(2026, 1, 1)
        with (
            httpx.Client(transport=httpx.MockTransport(resposta)) as cliente,
            self.assertLogs("querido_diario", level="WARNING") as logs,
            self.assertRaises(psycopg.OperationalError) as erro,
            historico.registrar(db, "sync", {}, resumo) as tarefa,
        ):
            tarefa.etapa = "listagem"
            tarefa.municipio = "5300108"
            fonte = Fonte(cliente, DEFAULT_API, 0, ao_repetir=tarefa.retentativa)
            list(fonte.edicoes("5300108", dia, dia, 25))

        self.assertIs(erro.exception, erro_original)
        resposta.assert_called_once()
        mensagens = "\n".join(logs.output)
        self.assertIn("Falha ao registrar retentativa de listagem no Postgres", mensagens)
        self.assertIn("5300108 em 2026-01-01, offset 0 ReadTimeout", mensagens)
        self.assertNotIn("Nova tentativa", mensagens)
        self.assertNotIn("mensagem privada da conexão", mensagens)

    def test_interrupcao_encerra_a_execucao(self) -> None:
        """Interrompe a listagem sem repetir o HTTP e finaliza o histórico."""
        db = Mock()
        cancelamento = Event()

        def responder(request: httpx.Request) -> httpx.Response:
            """Solicita a interrupção durante a primeira chamada simulada."""
            cancelamento.set()
            return httpx.Response(503)

        dia = date(2026, 11, 26)
        transporte = Mock(side_effect=responder)
        cliente = httpx.Client(transport=httpx.MockTransport(transporte))
        with (
            tempfile.TemporaryDirectory() as pasta,
            patch("querido_diario.operacoes.raiz_acervo", return_value=Path(pasta)),
            patch("querido_diario.operacoes.httpx.Client", return_value=cliente),
            patch("querido_diario.operacoes.intervalo_api", return_value=0),
            patch("querido_diario.banco.iniciar"),
            self.assertRaises(KeyboardInterrupt),
        ):
            coletar(
                db,
                municipios=["3550308"],
                inicio=dia,
                fim=dia,
                sem_storage=True,
                origem="streamlit",
                cancelamento=cancelamento,
            )
        transporte.assert_called_once()
        self.assertEqual(db.execute.call_args_list[0].args[1][2], "streamlit")
        self.assertEqual(db.execute.call_args.args[1][0], "interrompida")
