"""Regressões do controlador local e dos filtros usados pelo painel.

Os dados de entrada representam escolhas do usuário e estados de operações
simuladas. Os casos conferem as saídas oferecidas pelo painel e seus validadores.
"""

import logging
import unittest
from datetime import date
from threading import Event
from unittest.mock import patch

from app import Execucao, TarefaPainel, codigos
from querido_diario.capitais import CAPITAIS, rotulo_municipio
from querido_diario.operacoes import validar_periodo, verificar_cancelamento


class PainelTest(unittest.TestCase):
    """Valida os filtros e o executor do painel sem acessar serviços."""

    def test_capitais_e_codigos_manuais_sem_duplicatas(self) -> None:
        """Combina os códigos selecionados preservando a ordem e o formato IBGE.

        Os dados de entrada representam escolhas e argumentos do usuário ou estados de
        processos simulados.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        self.assertEqual(len(CAPITAIS), 27)
        self.assertEqual(
            codigos("3550308 3106200,3550308\n3509502", True), ["3550308", "3106200", "3509502"]
        )
        self.assertEqual(rotulo_municipio("3550308"), "São Paulo (SP) · 3550308")
        for valor in ("", "abc", "355030", "３５５０３０８"):
            with self.subTest(valor=valor), self.assertRaises(ValueError):
                codigos(valor, True)

    def test_datas_opcionais_e_invertidas(self) -> None:
        """Valida recortes com extremos opcionais."""
        dia = date(2026, 8, 24)
        validar_periodo(None, dia)
        validar_periodo(None, None)
        with self.assertRaises(ValueError):
            validar_periodo(dia, date(2026, 8, 23))

    def test_controlador_nao_aceita_duas_execucoes(self) -> None:
        """Rejeita concorrência e confirma o cancelamento na thread de trabalho."""
        painel = Execucao()
        comecou = Event()
        terminou = Event()
        iniciar = painel._executar

        def acompanhar(tarefa: TarefaPainel) -> None:
            """Sinaliza quando o controlador já publicou o desfecho."""
            try:
                iniciar(tarefa)
            finally:
                terminou.set()

        def executar(cancelamento: Event) -> dict[str, object]:
            """Aguarda a solicitação e interrompe a operação simulada."""
            comecou.set()
            cancelamento.wait(2)
            verificar_cancelamento(cancelamento)
            return {}

        with patch.object(painel, "_executar", side_effect=acompanhar):
            painel.iniciar("Coleta", executar)
            try:
                self.assertTrue(comecou.wait(2))
                with self.assertRaises(ValueError):
                    painel.iniciar("Outra", executar)
            finally:
                painel.cancelar()
                self.assertTrue(terminou.wait(2))
        estado = painel.estado()
        assert estado is not None
        self.assertEqual(estado[1], "interrompida")
        self.assertTrue(estado[2])

    def test_publica_resultado_estruturado_e_log(self) -> None:
        """Preserva datas e informa falha parcial sem serialização intermediária."""
        painel = Execucao()
        dia = date(2026, 8, 24)

        def executar(cancelamento: Event) -> dict[str, object]:
            """Simula cobertura parcialmente bem-sucedida."""
            logging.getLogger("querido_diario.fonte").warning("falha simulada")
            return {"inicio": dia, "falhas": 1}

        painel._executar(executar)
        painel.titulo = "Cobertura"
        estado = painel.estado()
        assert estado is not None
        self.assertEqual(estado[1], "com_falhas")
        self.assertEqual(estado[3], {"inicio": dia, "falhas": 1})
        self.assertIn("falha simulada", estado[4])
