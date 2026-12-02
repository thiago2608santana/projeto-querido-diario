"""Verifica timeout configurável e distinção entre indisponibilidade e ausência de dados.

O transporte simulado controla respostas HTTP e falhas de leitura em cada tentativa. Os testes
verificam aplicação dos limites e preservação do diagnóstico de cobertura.
"""

import argparse
import os
import unittest
from datetime import date
from unittest.mock import patch

import httpx

from querido_diario.__main__ import cobertura


class TimeoutCoberturaTest(unittest.TestCase):
    """Exercita cobertura com transporte HTTP simulado, sem banco ou rede.

    O transporte simulado controla respostas HTTP e falhas de leitura em cada tentativa. Os
    testes verificam aplicação dos limites e preservação do diagnóstico de cobertura.
    """

    def argumentos(self) -> argparse.Namespace:
        """Fornece um município e um período inclusivo para as duas consultas.

        As duas consultas da cobertura compartilham o mesmo código IBGE.

        Returns:
            Namespace para executar a cobertura de um município em um recorte fixo.
        """
        return argparse.Namespace(
            municipio=["5208707"], inicio=date(2026, 11, 1), fim=date(2026, 11, 3)
        )

    def test_padrao_e_valor_personalizado(self) -> None:
        """Aplica o timeout de leitura às consultas da última edição e do período.

        O transporte simulado controla respostas HTTP e falhas de leitura em cada tentativa.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        for ambiente, esperado in (({}, 45.0), ({"QD_TIMEOUT_COBERTURA": "62.5"}, 62.5)):
            with self.subTest(ambiente=ambiente):

                def responder(request: httpx.Request) -> httpx.Response:
                    """Retorna ausência válida de edições sem rede.

                    A resposta não depende da fonte pública.

                    Args:
                        request: Requisição HTTP feita pelo cliente de cobertura.

                    Returns:
                        Resposta válida vazia quando o cenário permite. Em um cenário de
                        timeout, levanta a exceção simulada.
                    """
                    self.assertEqual(request.extensions["timeout"]["read"], esperado)
                    return httpx.Response(200, json={"gazettes": [], "total_gazettes": 0})

                client_type = httpx.Client
                with (
                    patch.dict(os.environ, ambiente, clear=True),
                    patch(
                        "querido_diario.__main__.httpx.Client",
                        side_effect=lambda **kwargs: client_type(
                            transport=httpx.MockTransport(responder), **kwargs
                        ),
                    ) as criar,
                    patch("querido_diario.__main__.intervalo_api", return_value=0),
                ):
                    resultado = cobertura(self.argumentos())
                timeout = criar.call_args.kwargs["timeout"]
                self.assertEqual(timeout.read, esperado)
                self.assertEqual(timeout.connect, 8)
                self.assertEqual(resultado["cobertura"][0]["registros"], 0)
                self.assertEqual(resultado["falhas"], 0)

    def test_configuracao_invalida_falha_antes_do_cliente(self) -> None:
        """Rejeita valores vazios, não numéricos, não finitos e não positivos.

        O transporte simulado controla respostas HTTP e falhas de leitura em cada tentativa.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        for valor in ("", "abc", "0", "-1", "NaN", "inf", "-inf"):
            with (
                self.subTest(valor=valor),
                patch.dict(os.environ, {"QD_TIMEOUT_COBERTURA": valor}, clear=True),
                patch("querido_diario.__main__.httpx.Client") as criar,
            ):
                with self.assertRaisesRegex(ValueError, "QD_TIMEOUT_COBERTURA"):
                    cobertura(self.argumentos())
                criar.assert_not_called()

    def test_timeout_e_falha_com_retentativas(self) -> None:
        """Mantém contagem desconhecida e sinaliza erro após as quatro tentativas.

        O transporte simulado controla respostas HTTP e falhas de leitura em cada tentativa.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        chamadas = 0

        def responder(request: httpx.Request) -> httpx.Response:
            """Simula o esgotamento do tempo de leitura em cada requisição.

            A resposta não depende da fonte pública.

            Args:
                request: Requisição HTTP feita pelo cliente de cobertura.

            Returns:
                Resposta válida vazia quando o cenário permite. Em um cenário de timeout,
                levanta a exceção simulada.
            """
            nonlocal chamadas
            chamadas += 1
            raise httpx.ReadTimeout("Timeout simulado", request=request)

        cliente = httpx.Client(transport=httpx.MockTransport(responder))
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("querido_diario.__main__.httpx.Client", return_value=cliente),
            patch("querido_diario.__main__.intervalo_api", return_value=0),
            patch("querido_diario.fonte.time.sleep"),
            self.assertLogs("querido_diario.fonte", level="WARNING"),
        ):
            resultado = cobertura(self.argumentos())
        self.assertEqual(chamadas, 8)
        self.assertEqual(resultado["falhas"], 1)
        self.assertIsNone(resultado["cobertura"][0]["registros"])
        self.assertEqual(len(resultado["cobertura"][0]["erros"]), 2)
