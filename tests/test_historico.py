"""Regressões da auditoria de coleta sem acessar serviços externos."""

import tempfile
import unittest
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import httpx

from querido_diario import historico
from querido_diario.__main__ import _processar
from querido_diario.fonte import DEFAULT_API, Fonte
from querido_diario.tipos import ResumoColeta


class HistoricoTest(unittest.TestCase):
    """Verifica a atribuição de sucessos, falhas e retentativas à execução correta."""

    def test_coleta_parcial_com_pdf_indisponivel(self) -> None:
        """Confirma metadados e registra o erro do original separadamente."""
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
        """Um 503 seguido de página vazia mantém a retentativa sem falha final."""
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

    def test_interrupcao_encerra_a_execucao(self) -> None:
        """Preserva a interrupção e marca o estado da operação."""
        db = Mock()
        resumo: ResumoColeta = {"edicoes": 0, "pdfs": 0, "textos": 0, "falhas": 0}
        with self.assertRaises(KeyboardInterrupt), historico.registrar(db, "sync", {}, resumo):
            raise KeyboardInterrupt
        self.assertEqual(db.execute.call_args.args[1][0], "interrompida")
