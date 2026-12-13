"""Valida a busca lexical, a síntese citada e sua integração ao painel."""

import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from psycopg import OperationalError
from streamlit.testing.v1 import AppTest

from querido_diario import banco, perguntas_conteudo

RECORTE = banco.filtros("5208707", date(2026, 11, 1), date(2026, 11, 30))
FONTE = {
    "trecho_id": "t1",
    "edicao_id": "e1",
    "municipio_id": "5208707",
    "municipio": "Goiânia",
    "uf": "GO",
    "publicada_em": date(2026, 11, 10),
    "numero": "8912",
    "url_original": "https://diario.example/8912.pdf",
    "evidencia": "Foi homologado o contrato de serviços de asseio e conservação.",
}
AMBIENTE = {"OPENAI_API_KEY": "teste", "DATABASE_URL": "teste", "OPENAI_MODEL_NAME": "modelo-teste"}


class TestPerguntasConteudo(unittest.TestCase):
    """Exercita a recuperação, o modelo simulado e a ação real do formulário."""

    def test_busca_lexical_completa_oito_evidencias_depois_de_deduplicar(self) -> None:
        """Testa a alternativa após IDs ausentes e textos repetidos na consulta principal."""
        db = MagicMock()
        consultas = perguntas_conteudo.ConsultasLexicais(
            principal="limpeza", alternativas=["asseio", "higienização"]
        )
        principal = [f"t{i}" for i in range(1, 9)]
        alternativa = ["t1", "t8", "t9", "t10", "t11"]
        fontes = {
            trecho_id: dict(FONTE, trecho_id=trecho_id, evidencia=trecho_id)
            for trecho_id in [*principal, *alternativa]
        }
        fontes["t1"]["evidencia"] = "Texto integral"
        fontes["t2"]["evidencia"] = "  TEXTO\n integral "
        fontes["t9"].update(edicao_id="e2", evidencia="Texto integral")
        del fontes["t8"]
        with (
            patch.object(
                banco,
                "lexical",
                side_effect=[
                    [{"trecho_id": trecho_id} for trecho_id in ids]
                    for ids in [principal, alternativa]
                ],
            ) as lexical,
            patch.object(
                banco,
                "recuperar",
                side_effect=[
                    {i: fontes[i] for i in principal if i in fontes},
                    {i: fontes[i] for i in alternativa[2:]},
                ],
            ) as recuperar,
            patch.object(perguntas_conteudo, "BuscaVetorial") as vetorial,
        ):
            evidencias = perguntas_conteudo._recuperar(db, consultas, RECORTE)

        self.assertEqual(
            [r["trecho_id"] for r in evidencias],
            ["t1", "t3", "t4", "t5", "t6", "t7", "t9", "t10"],
        )
        self.assertEqual(
            lexical.call_args_list,
            [
                call(db, "limpeza", RECORTE, 8),
                call(db, "asseio", RECORTE, 8),
            ],
        )
        self.assertEqual(
            recuperar.call_args_list,
            [
                call(db, principal, RECORTE),
                call(db, alternativa[2:], RECORTE),
            ],
        )
        vetorial.assert_not_called()

    def test_busca_hibrida_aproveita_resultados_abaixo_da_oitava_posicao(self) -> None:
        """Percorre toda a união RRF quando o topo contém textos duplicados."""
        db = MagicMock()
        consultas = perguntas_conteudo.ConsultasLexicais(
            principal="limpeza", alternativas=["asseio"]
        )
        lexicais = [f"l{i}" for i in range(1, 9)]
        semanticos = [f"v{i}" for i in range(1, 9)]
        fontes = {
            trecho_id: dict(FONTE, trecho_id=trecho_id, evidencia=trecho_id)
            for trecho_id in [*lexicais, *semanticos]
        }
        fontes["v1"]["evidencia"] = " L1 "
        with (
            patch.object(banco, "lexical", return_value=[fontes[i] for i in lexicais]) as lexical,
            patch.object(perguntas_conteudo, "BuscaVetorial") as vetorial,
            patch.object(banco, "recuperar", return_value=fontes) as recuperar,
        ):
            vetorial.return_value.buscar.return_value = [fontes[i] for i in semanticos]
            evidencias = perguntas_conteudo._recuperar(db, consultas, RECORTE, "pergunta original")

        self.assertEqual(
            [r["trecho_id"] for r in evidencias],
            ["l1", "l2", "v2", "l3", "v3", "l4", "v4", "l5"],
        )
        lexical.assert_called_once_with(db, "limpeza", RECORTE, 8)
        vetorial.return_value.buscar.assert_called_once_with(db, "pergunta original", RECORTE, 8)
        recuperar.assert_called_once()
        self.assertEqual(set(recuperar.call_args.args[1]), set(lexicais + semanticos))

    def test_busca_hibrida_refaz_rrf_sem_recuperar_ids_repetidos(self) -> None:
        """Expande a busca por evidências únicas e promove um ID presente nos dois motores."""
        db = MagicMock()
        consultas = perguntas_conteudo.ConsultasLexicais(
            principal="limpeza", alternativas=["asseio", "higienização"]
        )
        principal = [f"t{i}" for i in range(1, 9)]
        alternativa = ["v1", "t8", "t9", "t10"]
        fontes = {
            trecho_id: dict(FONTE, trecho_id=trecho_id, evidencia=trecho_id)
            for trecho_id in [*principal, *alternativa]
        }
        fontes["t2"]["evidencia"] = " T1 "
        del fontes["t8"]
        with (
            patch.object(
                banco,
                "lexical",
                side_effect=[
                    [{"trecho_id": trecho_id} for trecho_id in ids]
                    for ids in [principal, alternativa]
                ],
            ) as lexical,
            patch.object(perguntas_conteudo, "BuscaVetorial") as vetorial,
            patch.object(
                banco,
                "recuperar",
                side_effect=[
                    {i: fontes[i] for i in [*principal[:7], "v1"]},
                    {i: fontes[i] for i in alternativa[2:]},
                ],
            ) as recuperar,
        ):
            vetorial.return_value.buscar.return_value = [fontes["v1"]]
            evidencias = perguntas_conteudo._recuperar(db, consultas, RECORTE, "pergunta original")

        self.assertEqual(
            [r["trecho_id"] for r in evidencias],
            ["v1", "t1", "t3", "t4", "t5", "t6", "t7", "t9"],
        )
        self.assertEqual(
            lexical.call_args_list,
            [
                call(db, "limpeza", RECORTE, 8),
                call(db, "asseio", RECORTE, 8),
            ],
        )
        vetorial.return_value.buscar.assert_called_once_with(db, "pergunta original", RECORTE, 8)
        self.assertEqual(
            recuperar.call_args_list,
            [
                call(db, ["t1", "v1", *principal[1:]], RECORTE),
                call(db, alternativa[2:], RECORTE),
            ],
        )

    def test_busca_alternativa_e_citacao_verificada(self) -> None:
        """Mantém o recorte, usa texto integral e descarta citações inventadas."""
        consultas = perguntas_conteudo.ConsultasLexicais(
            principal="limpeza", alternativas=['"asseio e conservação"', "asseio"]
        )
        afirmacao = perguntas_conteudo.Afirmacao
        sintese = perguntas_conteudo.Sintese(
            afirmacoes=[
                afirmacao(texto="Houve homologação.", fonte=1, excerto="Foi homologado o contrato"),
                afirmacao(texto="Fonte inventada.", fonte=10, excerto="Foi homologado o contrato"),
                afirmacao(texto="Data inventada.", fonte=1, excerto="Foi em 1 de dezembro"),
            ]
        )
        with (
            patch.dict("os.environ", AMBIENTE, clear=True),
            patch.object(perguntas_conteudo, "OpenAI") as openai,
            patch.object(banco, "conectar") as conectar,
            patch.object(banco, "lexical", side_effect=[[], [{"trecho_id": "t1"}], []]) as lexical,
            patch.object(banco, "recuperar", return_value={"t1": FONTE}) as integrais,
        ):
            parse = openai.return_value.__enter__.return_value.responses.parse
            parse.side_effect = [
                SimpleNamespace(output_parsed=consultas),
                SimpleNamespace(output_parsed=sintese),
            ]
            mensagem, citacoes = perguntas_conteudo.responder(
                "O que foi publicado?", RECORTE, "teste"
            )
        db = conectar.return_value.__enter__.return_value
        self.assertEqual([call.args[2] for call in lexical.call_args_list], [RECORTE] * 3)
        integrais.assert_called_once_with(db, ["t1"], RECORTE)
        self.assertIn(FONTE["evidencia"], parse.call_args.kwargs["input"])
        self.assertNotIn(FONTE["url_original"], parse.call_args.kwargs["input"])
        self.assertFalse(parse.call_args.kwargs["store"])
        self.assertEqual(mensagem, "")
        self.assertEqual(len(citacoes), 1)
        self.assertEqual(citacoes[0].url_original, FONTE["url_original"])
        self.assertEqual(citacoes[0].trecho_id, "t1")

    def test_busca_hibrida_usa_pergunta_original_e_recorte(self) -> None:
        """Funde os candidatos semânticos com os lexicais antes de recuperar as fontes."""
        consultas = perguntas_conteudo.ConsultasLexicais(principal="limpeza", alternativas=[])
        fonte_vetorial = dict(FONTE, trecho_id="t2", evidencia="Serviços de higienização.")
        with (
            patch.dict("os.environ", dict(AMBIENTE, QD_BUSCA_HIBRIDA="true"), clear=True),
            patch.object(perguntas_conteudo, "OpenAI") as openai,
            patch.object(perguntas_conteudo, "BuscaVetorial") as vetorial,
            patch.object(banco, "conectar") as conectar,
            patch.object(banco, "lexical", return_value=[{"trecho_id": "t1"}]),
            patch.object(
                banco, "recuperar", return_value={"t1": FONTE, "t2": fonte_vetorial}
            ) as recuperar,
        ):
            vetorial.return_value.buscar.return_value = [fonte_vetorial]
            parse = openai.return_value.__enter__.return_value.responses.parse
            parse.side_effect = [
                SimpleNamespace(output_parsed=consultas),
                SimpleNamespace(output_parsed=perguntas_conteudo.Sintese(afirmacoes=[])),
            ]
            perguntas_conteudo.responder("Quais serviços foram homologados?", RECORTE, "teste")
        db = conectar.return_value.__enter__.return_value
        vetorial.return_value.buscar.assert_called_once_with(
            db, "Quais serviços foram homologados?", RECORTE, perguntas_conteudo.LIMITE_TRECHOS
        )
        recuperar.assert_called_once_with(db, ["t1", "t2"], RECORTE)
        self.assertIn(fonte_vetorial["evidencia"], parse.call_args.kwargs["input"])

    def test_distingue_busca_vazia_falha_e_evidencia_insuficiente(self) -> None:
        """Evita síntese sem resultados e mantém separados os desfechos da interação."""
        consultas = perguntas_conteudo.ConsultasLexicais(principal="limpeza", alternativas=[])
        with (
            patch.dict("os.environ", AMBIENTE, clear=True),
            patch.object(perguntas_conteudo, "OpenAI") as openai,
            patch.object(banco, "conectar") as conectar,
            patch.object(banco, "lexical", return_value=[]),
        ):
            parse = openai.return_value.__enter__.return_value.responses.parse
            parse.return_value = SimpleNamespace(output_parsed=consultas)
            self.assertEqual(
                perguntas_conteudo.responder("Pergunta", RECORTE, "teste"),
                (perguntas_conteudo.SEM_RESULTADOS, []),
            )
            parse.assert_called_once()
            with self.assertLogs(level="WARNING"):
                conectar.side_effect = OperationalError("credencial privada")
                with self.assertRaisesRegex(perguntas_conteudo.ErroConteudo, "PostgreSQL"):
                    perguntas_conteudo.responder("Pergunta", RECORTE, "teste")
            conectar.side_effect = None
            parse.side_effect = [
                SimpleNamespace(output_parsed=consultas),
                SimpleNamespace(output_parsed=perguntas_conteudo.Sintese(afirmacoes=[])),
            ]
            with patch.object(perguntas_conteudo, "_recuperar", return_value=[FONTE]):
                self.assertEqual(
                    perguntas_conteudo.responder("Pergunta", RECORTE, "teste"),
                    (perguntas_conteudo.SEM_EVIDENCIA, []),
                )

    def test_painel_exibe_citacao_e_preserva_resposta_se_historico_falhar(self) -> None:
        """Envia o recorte pelo formulário e exibe o link mesmo sem gravar o desfecho."""
        citacao = perguntas_conteudo.EvidenciaCitada(
            "Houve homologação.",
            "Foi homologado o contrato",
            "t1",
            "Goiânia (GO) · 10/11/2026 · Edição 8912",
            FONTE["url_original"],
        )
        with (
            patch.dict("os.environ", AMBIENTE, clear=True),
            patch("dotenv.load_dotenv"),
            patch.object(
                perguntas_conteudo, "responder", return_value=("", [citacao])
            ) as responder,
            patch(
                "querido_diario.historico_agente.salvar_interacao",
                side_effect=OperationalError("credencial privada"),
            ) as salvar,
        ):
            tela = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
            tela.session_state["operacao"] = "💬 Pergunte aos diários"
            tela.run()
            tela.radio[0].set_value("Conteúdo dos diários").run()
            tela.text_area[0].set_value("O que foi homologado?")
            tela.selectbox[0].set_value("5208707")
            tela.date_input[0].set_value(RECORTE["inicio"])
            tela.date_input[1].set_value(RECORTE["fim"])
            with self.assertLogs(level="WARNING"):
                tela.button[0].click().run()
            self.assertFalse(tela.exception)
            self.assertIn("Houve homologação.", [item.value for item in tela.text])
            self.assertIn("histórico", tela.warning[0].value)
            self.assertEqual(tela.get("link_button")[0].proto.url, FONTE["url_original"])
            responder.assert_called_once_with("O que foi homologado?", RECORTE, "modelo-teste")
            interacao = salvar.call_args.args[0]
            self.assertEqual(interacao.recorte, RECORTE)
            self.assertEqual(interacao.trechos_citados, ["t1"])
            self.assertEqual(interacao.status, "respondida")
