"""Valida a busca lexical, a síntese citada e sua integração ao painel."""

import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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


class TestRecuperacaoEvidencias(unittest.TestCase):
    """Regressões da parada por evidências únicas nos dois modos."""

    def test_completa_contexto_sem_ampliar_recorte(self) -> None:
        for hibrida in (False, True):
            for ausentes in (False, True):
                with self.subTest(hibrida=hibrida, ausentes=ausentes):
                    db = object()
                    consultas = perguntas_conteudo.ConsultasLexicais(
                        principal="limpeza", alternativas=["asseio", "conservação"]
                    )
                    ids = [f"t{i:02}" for i in range(12)]
                    fontes = {
                        id_: dict(FONTE, trecho_id=id_, evidencia=f"Texto {i // 2 if i < 8 else i}")
                        for i, id_ in enumerate(ids)
                        if not ausentes or i >= 4
                    }
                    if ausentes:
                        for id_, fonte in fontes.items():
                            fonte["evidencia"] = id_

                    def recuperar(conexao, candidatos, recorte):
                        self.assertIs(conexao, db)
                        self.assertEqual(recorte, RECORTE)
                        return {id_: fontes[id_] for id_ in reversed(candidatos) if id_ in fontes}

                    with (
                        patch.object(banco, "lexical", side_effect=[
                            [{"trecho_id": id_} for id_ in ids[:8]],
                            [{"trecho_id": id_} for id_ in ids[8:]],
                            [],
                        ]) as lexical,
                        patch.object(banco, "recuperar", side_effect=recuperar),
                        patch.object(perguntas_conteudo, "BuscaVetorial") as vetorial,
                    ):
                        vetorial.return_value.buscar.return_value = []
                        resultado = perguntas_conteudo._recuperar(
                            db, consultas, RECORTE, "pergunta" if hibrida else ""
                        )
                    esperados = ids[4:] if ausentes else ids[:8:2] + ids[8:]
                    self.assertEqual([r["trecho_id"] for r in resultado], esperados)
                    self.assertEqual(lexical.call_count, 3 if hibrida else 2)
                    for chamada in lexical.call_args_list:
                        self.assertEqual(chamada.args[2:], (RECORTE, 8))
                    if hibrida:
                        vetorial.return_value.buscar.assert_called_once_with(
                            db, "pergunta", RECORTE, 8
                        )
                    else:
                        vetorial.assert_not_called()

    def test_para_com_oito_fontes_lexicais_unicas(self) -> None:
        db = object()
        consultas = perguntas_conteudo.ConsultasLexicais(
            principal="limpeza", alternativas=["asseio"]
        )
        fontes = {
            str(i): dict(FONTE, trecho_id=str(i), evidencia=str(i))
            for i in range(8)
        }
        with (
            patch.object(banco, "lexical", return_value=[
                {"trecho_id": id_} for id_ in fontes
            ]) as lexical,
            patch.object(banco, "recuperar", return_value=fontes) as recuperar,
        ):
            resultado = perguntas_conteudo._recuperar(db, consultas, RECORTE)
        self.assertEqual(resultado, list(fontes.values()))
        lexical.assert_called_once_with(db, "limpeza", RECORTE, 8)
        recuperar.assert_called_once_with(db, list(fontes), RECORTE)
