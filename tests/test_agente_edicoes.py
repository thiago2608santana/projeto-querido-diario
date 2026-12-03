"""Valida o chat e as consultas de edições sem acessar serviços externos.

As perguntas, as ferramentas MCP e as respostas do modelo são controladas no teste. As
asserções conferem o SQL produzido ou a conversa exibida pelo Streamlit.
"""

import json
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agents import Agent, MaxTurnsExceeded, ModelBehaviorError, RunConfig
from agents.tool_context import ToolContext
from mcp.types import CallToolResult, TextContent, Tool
from streamlit.testing.v1 import AppTest

from tools import agente_edicoes

ROOT = Path(__file__).resolve().parents[1]


class AgenteEdicoesTest(unittest.IsolatedAsyncioTestCase):
    """Exercita a integração com ferramentas do SDK e transporte simulado.

    As perguntas, as ferramentas MCP e as respostas do modelo são controladas no teste. As
    asserções conferem o SQL produzido ou a conversa exibida pelo Streamlit.
    """

    async def test_primeira_edicao_consulta_data_mais_antiga(self) -> None:
        """Confere a operação disponível ao modelo para buscar a primeira edição.

        O transporte simula uma edição no acervo de Goiânia. A consulta deve usar
        a data em ordem crescente e buscar uma única linha.

        Returns:
            None. Valida o SQL, o limite e a data devolvida pela ferramenta.
        """
        servidor = AsyncMock()
        linha = {"publicada_em": "2020-01-02", "url_original": "https://example.org/edicao"}
        servidor.call_tool.return_value = CallToolResult(
            content=[TextContent(type="text", text=json.dumps([linha]))]
        )
        ferramenta = next(
            t
            for t in agente_edicoes.montar_ferramentas_edicoes(
                servidor, {"database_name": "acervo"}
            )
            if t.name == "consultar_edicoes"
        )
        self.assertIn("primeira", ferramenta.params_json_schema["properties"]["operacao"]["enum"])
        argumentos = json.dumps({"operacao": "primeira", "municipio_id": "5208707"})
        contexto = ToolContext(
            context=None, tool_name=ferramenta.name, tool_call_id="local", tool_arguments=argumentos
        )
        self.assertEqual(await ferramenta.on_invoke_tool(contexto, argumentos), [linha])
        servidor.call_tool.assert_awaited_once_with(
            "run_sql",
            {
                "database_name": "acervo",
                "max_rows": 1,
                "sql": f"SELECT {agente_edicoes.COLUNAS_EDICAO} FROM querido_diario.edicoes "
                "WHERE municipio_id = '5208707' ORDER BY publicada_em ASC, id ASC LIMIT 1",
            },
        )

    async def test_diagnostico_distingue_falhas_do_sdk(self) -> None:
        """Preserva a categoria de erro do SDK no diagnóstico exibido pelo painel.

        Os casos simulam excesso de turnos e argumentos inválidos. Os detalhes
        brutos fornecidos pela exceção ficam fora da mensagem.

        Returns:
            None. Valida a mensagem pública de cada caso.
        """
        servidor = AsyncMock()
        mensagens: list[agente_edicoes.MensagemEdicoes] = [
            {"role": "user", "content": "Qual a data do primeiro diário oficial de Goiânia?"}
        ]
        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": "local"}, clear=True),
            patch.object(agente_edicoes, "_servidor_neon", return_value=(servidor, {})),
            patch.object(agente_edicoes, "_preparar_destino", new=AsyncMock(return_value={})),
        ):
            for classe, texto in (
                (MaxTurnsExceeded, "limite de 6 turnos"),
                (ModelBehaviorError, "ferramenta de forma inválida"),
            ):
                with (
                    self.subTest(classe=classe.__name__),
                    patch.object(
                        agente_edicoes.Runner,
                        "run",
                        new=AsyncMock(side_effect=classe("detalhes internos")),
                    ),
                    self.assertRaises(agente_edicoes.ErroAgenteEdicoes) as captura,
                ):
                    await agente_edicoes.responder_edicoes(mensagens, date(2026, 12, 2))
                self.assertIn(texto, str(captura.exception))
                self.assertIn(classe.__name__, str(captura.exception))
                self.assertNotIn("detalhes internos", str(captura.exception))

    async def test_contagem_de_goiania_sem_periodo(self) -> None:
        """Conta o histórico do município em um projeto fixo em modo de leitura.

        As perguntas, as ferramentas MCP e as respostas do modelo são controladas no teste.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        campos = {"sql": {}, "max_rows": {}, "database_name": {}, "branch_id": {}}
        descoberta = Tool(name="run_sql", input_schema={"properties": campos})
        resultado_mcp = CallToolResult(content=[TextContent(type="text", text='[{"total": 42}]')])
        pergunta = [{"role": "user", "content": "Quantos diários existem para Goiânia?"}]
        ambiente = {
            "NEON_API_KEY": "local",
            "NEON_PROJECT_ID": "projeto-local",
            "NEON_DATABASE_NAME": "acervo",
            "NEON_BRANCH_ID": "br-local",
            "OPENAI_API_KEY": "local",
        }

        async def executar(
            agente: Agent[None],
            entrada: list[dict[str, str]],
            *,
            run_config: RunConfig,
            max_turns: int,
        ) -> SimpleNamespace:
            """Executa no SDK somente a ferramenta escolhida pela simulação.

            A simulação evita o modelo e usa o SDK para conferir o despacho da ferramenta de
            contagem.

            Args:
                agente: Agente com as ferramentas registradas.
                entrada: Histórico de mensagens enviado ao Runner.
                run_config: Configuração da execução simulada.
                max_turns: Teto de turnos da execução.

            Returns:
                Objeto com a resposta fabricada a partir da ferramenta realmente invocada.
            """
            self.assertEqual(entrada, pergunta)
            self.assertTrue(run_config.tracing_disabled)
            self.assertEqual(max_turns, 6)
            self.assertIn("Goiânia (GO) 5208707", str(agente.instructions))
            ferramenta = next(t for t in agente.tools if t.name == "consultar_edicoes")
            argumentos = json.dumps({"operacao": "contar", "municipio_id": "5208707"})
            contexto = ToolContext(
                context=None,
                tool_name=ferramenta.name,
                tool_call_id="local",
                tool_arguments=argumentos,
            )
            linhas = await ferramenta.on_invoke_tool(contexto, argumentos)
            return SimpleNamespace(
                final_output=f"Goiânia tem {linhas[0]['total']} edições no acervo."
            )

        with (
            patch.dict("os.environ", ambiente, clear=True),
            patch.object(agente_edicoes.MCPServerStreamableHttp, "connect", new=AsyncMock()),
            patch.object(agente_edicoes.MCPServerStreamableHttp, "cleanup", new=AsyncMock()),
            patch.object(
                agente_edicoes.MCPServerStreamableHttp,
                "list_tools",
                new=AsyncMock(return_value=[descoberta]),
            ),
            patch.object(
                agente_edicoes.MCPServerStreamableHttp,
                "call_tool",
                new=AsyncMock(return_value=resultado_mcp),
            ) as consulta,
            patch.object(agente_edicoes.Runner, "run", new=AsyncMock(side_effect=executar)),
        ):
            servidor, _ = agente_edicoes._servidor_neon()
            self.assertIn("readonly=true", servidor.params["url"])
            self.assertIn("projectId=projeto-local", servidor.params["url"])
            resposta = await agente_edicoes.responder_edicoes(pergunta, date(2026, 12, 2))
        self.assertIn("42 edições", resposta)
        consulta.assert_awaited_once_with(
            "run_sql",
            {
                "database_name": "acervo",
                "branch_id": "br-local",
                "max_rows": 1,
                "sql": "SELECT count(*) AS total FROM querido_diario.edicoes WHERE municipio_id = '5208707'",
            },
        )


class ConversaEdicoesTest(unittest.TestCase):
    """Exercita a aba de conversa pelo ponto de entrada normal do painel.

    As perguntas, as ferramentas MCP e as respostas do modelo são controladas no teste. As
    asserções conferem o SQL produzido ou a conversa exibida pelo Streamlit.
    """

    def test_envio_e_continuacao_da_conversa(self) -> None:
        """Mantém o contexto ao enviar uma segunda pergunta e permite limpá-lo.

        As perguntas, as ferramentas MCP e as respostas do modelo são controladas no teste.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        resposta = AsyncMock(side_effect=["Há 42 edições no acervo.", "Em novembro, há 3."])
        with (
            patch.object(agente_edicoes, "responder_edicoes", new=resposta),
            patch("dotenv.load_dotenv"),
            patch("querido_diario.banco.conectar") as conectar_banco,
        ):
            tela = AppTest.from_file(str(ROOT / "app.py"))
            tela.session_state["operacao"] = "💬 Pergunte aos diários"
            tela.run()
            resposta.assert_not_awaited()
            for pergunta in ("Quantos diários existem para Goiânia?", "E em novembro?"):
                tela.text_area[0].set_value(pergunta)
                next(botao for botao in tela.button if botao.label == "Perguntar").click().run()
                self.assertFalse(tela.exception)
            self.assertEqual(
                resposta.await_args.args[0],
                [
                    {"role": "user", "content": "Quantos diários existem para Goiânia?"},
                    {"role": "assistant", "content": "Há 42 edições no acervo."},
                    {"role": "user", "content": "E em novembro?"},
                ],
            )
            self.assertIn("Em novembro, há 3.", [item.value for item in tela.markdown])
            next(botao for botao in tela.button if botao.label == "Nova conversa").click().run()
            self.assertEqual(tela.session_state["conversa_edicoes"], [])
            conectar_banco.assert_not_called()
