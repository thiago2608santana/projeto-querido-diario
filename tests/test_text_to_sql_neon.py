"""Testa a validação PostgreSQL e a aprovação humana com serviços simulados."""

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from agents.testing import ScriptedModel, assistant_message, function_call

from notebooks.text_to_sql_neon import (
    SQLForaDoEscopo,
    executar_text_to_sql,
    preparar_sql,
)

SQL_CONTAGEM = "SELECT COUNT(DISTINCT municipio_id) AS total FROM querido_diario.edicoes"
SQL_MESES_GOIANIA = (
    "SELECT CAST(pg_catalog.date_trunc('month', publicada_em) AS pg_catalog.date) AS mes, "
    "pg_catalog.count(*) AS edicoes FROM ONLY querido_diario.edicoes "
    "WHERE municipio_id OPERATOR(pg_catalog.=) 5208707 "
    "AND publicada_em OPERATOR(pg_catalog.>=) CAST('2026-01-01' AS pg_catalog.date) "
    "AND publicada_em OPERATOR(pg_catalog.<) CAST('2027-01-01' AS pg_catalog.date) "
    "GROUP BY CAST(pg_catalog.date_trunc('month', publicada_em) AS pg_catalog.date) "
    "ORDER BY edicoes DESC, mes ASC LIMIT 51"
)


class ValidacaoTextToSQLTest(unittest.TestCase):
    """Verifica a fronteira de leitura com o parser usado no notebook."""

    def test_carrega_experimento_com_kernel_na_pasta_notebooks(self) -> None:
        """Reproduz o diretório de trabalho do Jupyter sem depender de PYTHONPATH."""
        pasta = Path(__file__).resolve().parents[1] / "notebooks"
        codigo = """
import json
from pathlib import Path
from runpy import run_path

notebook = json.loads(Path("exploracao_agente_neon_mcp.ipynb").read_text())
configuracao = next(c for c in notebook["cells"] if c["id"] == "configuracao")
exec("".join(configuracao["source"]))
experimento = run_path(str(raiz / "notebooks" / "text_to_sql_neon.py"))
assert callable(experimento["executar_text_to_sql"])
"""
        processo = subprocess.run(
            [sys.executable, "-I", "-c", codigo],
            cwd=pasta,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(processo.returncode, 0, processo.stderr)

    def test_aceita_agregacao_por_mes_e_preserva_ordem_e_limite(self) -> None:
        """Aceita agregação, recorte por data e ordenação por alias de saída."""
        consulta = preparar_sql(
            "SELECT date_trunc('month', publicada_em) AS mes, COUNT(*) AS total "
            "FROM querido_diario.edicoes "
            "WHERE publicada_em BETWEEN DATE '2026-01-01' AND DATE '2026-12-31' "
            "GROUP BY 1 ORDER BY total DESC LIMIT 5"
        )
        self.assertIn("FROM ONLY querido_diario.edicoes", consulta)
        self.assertIn("pg_catalog.date_trunc", consulta)
        self.assertTrue(consulta.endswith("ORDER BY total DESC LIMIT 5"))

    def test_normaliza_codigo_ibge_na_consulta_mensal_de_goiania(self) -> None:
        """Preserva o recorte e corrige a comparação textual na consulta observada."""
        esperado = SQL_MESES_GOIANIA.replace(
            "OPERATOR(pg_catalog.=) 5208707", "OPERATOR(pg_catalog.=) '5208707'"
        )
        self.assertEqual(preparar_sql(SQL_MESES_GOIANIA), esperado)
        self.assertEqual(preparar_sql(esperado), esperado)

    def test_normaliza_somente_literais_inequivocos_em_filtros_ibge(self) -> None:
        """Converte códigos qualificados e listas e preserva os zeros do texto explícito."""
        consulta = preparar_sql(
            "SELECT e.uf FROM querido_diario.edicoes AS e "
            "WHERE 5208707 = e.municipio_id OR e.municipio_id IN (3304557, '0123456')"
        )
        self.assertIn("'5208707' OPERATOR(pg_catalog.=) e.municipio_id", consulta)
        self.assertIn("e.municipio_id IN ('3304557', '0123456')", consulta)
        for literal in ("520870", "5.208707e6"):
            with self.subTest(literal=literal), self.assertRaises(SQLForaDoEscopo):
                preparar_sql(
                    f"SELECT uf FROM querido_diario.edicoes WHERE municipio_id = {literal}"
                )

    def test_rejeita_estruturas_fora_da_tabela_e_das_colunas_permitidas(self) -> None:
        """Recusa operações que fogem do contrato antes de acessar serviços."""
        for sql in (
            "SELECT * FROM querido_diario.edicoes",
            "SELECT metadados FROM querido_diario.edicoes",
            "SELECT municipio FROM querido_diario.trechos",
            "SELECT uf FROM querido_diario.edicoes FOR UPDATE",
            "SELECT uf FROM querido_diario.edicoes UNION SELECT uf FROM querido_diario.edicoes",
            "SELECT uf FROM querido_diario.edicoes; SELECT 1",
            "SELECT (SELECT 1) FROM querido_diario.edicoes",
            "WITH dados AS (SELECT uf FROM querido_diario.edicoes) SELECT uf FROM dados",
            "SELECT current_user FROM querido_diario.edicoes",
            "SELECT uf AS metadados FROM querido_diario.edicoes ORDER BY COALESCE(metadados, '')",
            "UPDATE querido_diario.edicoes SET uf = 'GO'",
        ):
            with self.subTest(sql=sql), self.assertRaises(SQLForaDoEscopo):
                preparar_sql(sql)


class AprovacaoTextToSQLTest(unittest.IsolatedAsyncioTestCase):
    """Exercita a pausa e retomada com o Agents SDK real e clientes simulados."""

    async def test_envia_ao_mcp_somente_o_sql_revisado(self) -> None:
        """O SQL revisado e o SQL enviado são idênticos e a ferramenta roda uma vez."""
        modelo = ScriptedModel(
            [
                [
                    function_call(
                        "consultar_catalogo", {"sql": SQL_MESES_GOIANIA}, call_id="consulta"
                    )
                ],
                [assistant_message("Novembro teve 3 edições.")],
            ]
        )
        linhas = [{"mes": "2026-11-01", "edicoes": 3}]
        ler = AsyncMock(return_value=linhas)
        revisada = []

        def revisar(sql: str) -> bool:
            """Confere o plano antes de liberar a execução."""
            ler.assert_not_awaited()
            self.assertIn("municipio_id OPERATOR(pg_catalog.=) '5208707'", sql)
            self.assertTrue(sql.endswith("LIMIT 51"))
            revisada.append(sql)
            return True

        resultado = await executar_text_to_sql(
            "Em quais meses de 2026 Goiânia teve mais edições?", modelo, revisar, ler
        )
        assert resultado is not None
        self.assertEqual(resultado.linhas, linhas)
        self.assertEqual(resultado.resposta, "Novembro teve 3 edições.")
        self.assertEqual(len(revisada), 1)
        ler.assert_awaited_once_with(revisada[0], 51)

    async def test_recusa_e_sql_invalido_preservam_o_mcp_sem_chamadas(self) -> None:
        """Bloqueia tanto uma recusa explícita quanto uma proposta fora do catálogo."""
        ler = AsyncMock()
        for sql in (SQL_CONTAGEM, "SELECT texto FROM querido_diario.trechos"):
            modelo = ScriptedModel(
                [[function_call("consultar_catalogo", {"sql": sql}, call_id="consulta")]]
            )
            revisar = Mock(return_value=False)
            if sql == SQL_CONTAGEM:
                self.assertIsNone(await executar_text_to_sql("Consulta", modelo, revisar, ler))
                revisar.assert_called_once()
            else:
                with self.assertRaises(SQLForaDoEscopo):
                    await executar_text_to_sql("Consulta", modelo, revisar, ler)
                revisar.assert_not_called()
        ler.assert_not_awaited()
