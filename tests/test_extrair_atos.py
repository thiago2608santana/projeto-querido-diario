"""Valida extração de atos e rastreabilidade sem usar serviços externos.

As entradas combinam textos de exemplo e respostas estruturadas simuladas. Os casos conferem o
que foi validado, rejeitado ou preservado quando ocorre uma falha.
"""

import hashlib
import json
import unittest
from unittest.mock import Mock, patch

import httpx
from openai import APIConnectionError, AuthenticationError, OpenAI

from tools.extrair_atos import ErroExtracao, _dividir, extrair_atos

TEXTO = (
    "AVISO DE LICITAÇÃO\nSecretaria Municipal de Educação\n"
    "Processo administrativo 123/2026. Objeto: aquisição de alimentos.\n"
    "Abertura: 20/11/2026 às 9h. Valor estimado: R$ 50.000,00."
)


def ato(evidencia: str = TEXTO) -> dict[str, object]:
    """Produz campos do aviso de teste, todos sustentados pela mesma passagem.

    Permite alterar a evidência sem alterar os campos que o teste pretende conferir.

    Args:
        evidencia: Passagem de origem que deve sustentar os campos preenchidos.

    Returns:
        Dicionário de exemplo no formato dos candidatos da API.
    """
    return {
        "tipo_ato": "aviso_de_licitacao",
        "orgao": "Secretaria Municipal de Educação",
        "numero_processo": "123/2026",
        "objeto": "aquisição de alimentos",
        "prazos": ["Abertura: 20/11/2026 às 9h"],
        "valores": ["Valor estimado: R$ 50.000,00"],
        "evidencia": evidencia,
    }


def cliente_simulado(atos: list[dict[str, object]]) -> Mock:
    """Retorna um cliente que entrega uma saída estruturada sem rede.

    A lista pode ser vazia para verificar o tratamento de páginas sem atos.

    Args:
        atos: Atos que a resposta da API deve entregar ao pipeline.

    Returns:
        Mock que reproduz o formato de retorno usado na extração.
    """
    cliente = Mock(spec=OpenAI)
    cliente.responses.create.return_value = Mock(
        status="completed", output_text=json.dumps({"atos": atos})
    )
    return cliente


class ExtrairAtosTest(unittest.TestCase):
    """Protege os campos ausentes, evidências, limites e tratamento de falhas.

    As entradas combinam textos de exemplo e respostas estruturadas simuladas. Os casos
    conferem o que foi validado, rejeitado ou preservado quando ocorre uma falha.
    """

    def test_sdk_real_com_transporte_simulado(self) -> None:
        """Exercita Responses com JSON Schema estrito e preserva offsets e valores.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        pedidos: list[dict[str, object]] = []

        def responder(request: httpx.Request) -> httpx.Response:
            """Inspeciona a requisição serializada e simula o protocolo da OpenAI.

            Confere o contrato enviado ao transporte sem precisar de uma chave externa.

            Args:
                request: Requisição HTTP serializada pelo cliente OpenAI.

            Returns:
                Resposta HTTP simulada com JSON compatível com o SDK.
            """
            pedidos.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "resp_teste",
                    "object": "response",
                    "created_at": 0,
                    "status": "completed",
                    "model": "gpt-4.1-mini",
                    "output": [
                        {
                            "type": "message",
                            "id": "msg_teste",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps({"atos": [ato()]}),
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "parallel_tool_calls": False,
                    "tool_choice": "auto",
                    "tools": [],
                },
            )

        texto = "Cabeçalho da edição\n" + TEXTO + "\nRodapé"
        with OpenAI(
            api_key="teste", http_client=httpx.Client(transport=httpx.MockTransport(responder))
        ) as cliente:
            resultado = extrair_atos(texto, cliente=cliente, edicao_id="edicao-teste")
        self.assertEqual(resultado.status, "completa")
        self.assertEqual(resultado.blocos_processados, resultado.blocos)
        self.assertEqual(resultado.falhas, [])
        encontrado = resultado.atos[0]
        self.assertEqual(texto[encontrado.inicio : encontrado.fim], TEXTO)
        self.assertEqual(encontrado.valores, ["Valor estimado: R$ 50.000,00"])
        self.assertEqual(resultado.edicao_id, "edicao-teste")
        self.assertEqual(resultado.texto_sha256, hashlib.sha256(texto.encode()).hexdigest())
        self.assertEqual(len(resultado.model_dump(mode="json")["atos"]), 1)
        self.assertFalse(pedidos[0]["store"])
        self.assertEqual(pedidos[0]["truncation"], "disabled")
        esquema = pedidos[0]["text"]["format"]["schema"]
        self.assertFalse(esquema["additionalProperties"])
        campos = esquema["$defs"]["AtoExtraido"]
        self.assertFalse(campos["additionalProperties"])
        self.assertEqual(set(campos["required"]), set(campos["properties"]))

    def test_campos_ausentes_e_edicao_sem_atos(self) -> None:
        """Mantém None para informações ausentes e aceita uma lista vazia de atos.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        parcial = dict.fromkeys(ato())
        parcial["evidencia"] = "Aviso de licitação"
        resultado = extrair_atos("Aviso de licitação", cliente=cliente_simulado([parcial]))
        self.assertIsNone(resultado.atos[0].numero_processo)
        self.assertIsNone(resultado.atos[0].prazos)
        self.assertIsNone(resultado.atos[0].valores)
        vazio = extrair_atos("Expediente", cliente=cliente_simulado([]))
        self.assertEqual(vazio.atos, [])
        self.assertEqual(vazio.status, "completa")

    def test_espacos_normalizados_remetem_ao_texto_original(self) -> None:
        """Aceita espaços normalizados na citação e devolve a passagem original.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        resultado = extrair_atos(TEXTO, cliente=cliente_simulado([ato(" ".join(TEXTO.split()))]))
        self.assertEqual(resultado.atos[0].evidencia, TEXTO)
        self.assertEqual(resultado.atos[0].fim, len(TEXTO))

    def test_rejeita_campos_inventados_ou_emprestados_de_outro_ato(self) -> None:
        """Confere cada campo na evidência específica do ato ao qual foi associado.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        for campo, valor in (
            ("numero_processo", "999/2026"),
            ("objeto", ""),
            ("prazos", ["prazo inexistente"]),
            ("valores", ["R$ 999,00"]),
        ):
            with self.subTest(campo=campo):
                resultado = extrair_atos(
                    TEXTO + "\nOutro processo 999/2026",
                    cliente=cliente_simulado([{**ato(), campo: valor}]),
                )
                self.assertEqual(resultado.status, "incompleta")
                self.assertEqual(resultado.atos, [])
                falha = resultado.falhas[0]
                self.assertEqual(falha.motivo, "campo_sem_correspondencia")
                self.assertEqual(falha.campo, campo + ("[0]" if isinstance(valor, list) else ""))
                self.assertEqual(falha.candidato.model_dump()[campo], valor)

    def test_rejeita_citacao_ausente_ou_ambigua(self) -> None:
        """Distingue citação vazia, ausente e repetida, guardando o candidato.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        for texto, evidencia, motivo in (
            (TEXTO, "", "evidencia_vazia"),
            (TEXTO, "Passagem inventada", "evidencia_ausente"),
            (TEXTO + "\n" + TEXTO, TEXTO, "evidencia_ambigua"),
        ):
            with self.subTest(evidencia=evidencia):
                resultado = extrair_atos(texto, cliente=cliente_simulado([ato(evidencia)]))
                self.assertEqual(resultado.status, "incompleta")
                self.assertEqual(resultado.atos, [])
                falha = resultado.falhas[0]
                self.assertEqual(falha.motivo, motivo)
                self.assertEqual(falha.candidato.evidencia, evidencia)
                self.assertEqual((falha.inicio_bloco, falha.fim_bloco), (0, len(texto)))
                self.assertEqual(falha.bloco, 1)
                dados = json.loads(resultado.model_dump_json())
                self.assertEqual(dados["falhas"][0]["candidato"]["evidencia"], evidencia)

    def test_sobreposicao_cobre_texto_e_deduplica_mesma_ocorrencia(self) -> None:
        """Remove apenas a duplicata com campos e offsets idênticos entre dois blocos.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        texto = "x" * 1450 + " ".join(TEXTO.split()) + "y" * 1000
        intervalos = _dividir(texto, 2000, 800, 64)
        self.assertEqual(intervalos[0][0], 0)
        self.assertEqual(intervalos[-1][1], len(texto))
        for anterior, seguinte in zip(intervalos, intervalos[1:]):
            self.assertLessEqual(seguinte[0], anterior[1])
            self.assertEqual(anterior[1] - seguinte[0], 800)
        resultado = extrair_atos(
            texto, cliente=cliente_simulado([ato()]), caracteres_por_bloco=2000, sobreposicao=800
        )
        self.assertEqual(resultado.blocos, 2)
        self.assertEqual(len(resultado.atos), 1)
        self.assertEqual(resultado.atos[0].inicio, 1450)

    def test_preserva_mais_de_oito_atos_e_eventos_do_mesmo_processo(self) -> None:
        """Mantém dez ocorrências, incluindo aviso e suspensão do mesmo processo.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        partes = [f"{TEXTO}\nIdentificação da publicação {i}." for i in range(10)]
        atos = [ato(parte) for parte in partes]
        partes[1] = partes[1].replace("AVISO DE LICITAÇÃO", "SUSPENSÃO")
        atos[1] = {**ato(partes[1]), "tipo_ato": "suspensao"}
        resultado = extrair_atos("\n\n".join(partes), cliente=cliente_simulado(atos))
        self.assertEqual(len(resultado.atos), 10)
        self.assertEqual(resultado.atos[1].tipo_ato, "suspensao")

    def test_limites_invalidos_nao_fazem_chamadas(self) -> None:
        """Valida parâmetros e número total de blocos antes de criar o cliente.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        with patch("tools.extrair_atos.OpenAI") as criar:
            for parametros in (
                {"texto": " "},
                {"texto": TEXTO, "max_blocos": 0},
                {"texto": TEXTO, "sobreposicao": 6000},
                {"texto": TEXTO, "caracteres_por_bloco": True},
                {"texto": TEXTO, "max_output_tokens": 0},
                {
                    "texto": "x" * 4000,
                    "caracteres_por_bloco": 2000,
                    "sobreposicao": 100,
                    "max_blocos": 1,
                },
            ):
                with self.subTest(parametros=parametros), self.assertRaises(ValueError):
                    extrair_atos(**parametros)
            criar.assert_not_called()

    def test_resposta_incompleta_recusada_e_json_invalido(self) -> None:
        """Registra falhas de resposta sem confundir lista vazia com sucesso.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        cliente = cliente_simulado([ato()])
        for status, conteudo, motivo in (
            ("incomplete", "{}", "resposta_incompleta"),
            ("completed", "", "resposta_incompleta"),
            ("completed", "{}", "resposta_invalida"),
            ("completed", "JSON inválido", "resposta_invalida"),
        ):
            with self.subTest(status=status, conteudo=conteudo):
                cliente.responses.create.return_value = Mock(status=status, output_text=conteudo)
                resultado = extrair_atos(TEXTO, cliente=cliente)
                self.assertEqual(resultado.status, "incompleta")
                self.assertEqual(resultado.atos, [])
                self.assertEqual(resultado.blocos_processados, 1)
                self.assertEqual(resultado.falhas[0].motivo, motivo)
                self.assertIsNone(resultado.falhas[0].candidato)

    def test_preserva_atos_antes_e_depois_de_rejeicao_e_continua_blocos(self) -> None:
        """Uma evidência inválida não perde atos nem impede os próximos blocos.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        partes = [" ".join(TEXTO.split()) + f" Publicação {i}." for i in range(3)]
        texto = (partes[0] + " " + partes[1]).ljust(2000, " ") + partes[2]
        cliente = cliente_simulado([])
        cliente.responses.create.side_effect = [
            Mock(
                status="completed",
                output_text=json.dumps(
                    {"atos": [ato(partes[1]), ato("citação inventada"), ato(partes[0])]}
                ),
            ),
            Mock(status="completed", output_text=json.dumps({"atos": [ato(partes[2])]})),
        ]
        resultado = extrair_atos(texto, cliente=cliente, caracteres_por_bloco=2000, sobreposicao=0)
        self.assertEqual(resultado.status, "incompleta")
        self.assertEqual(resultado.blocos_processados, 2)
        self.assertEqual(cliente.responses.create.call_count, 2)
        self.assertEqual([item.evidencia for item in resultado.atos], partes)
        self.assertEqual(len(resultado.falhas), 1)
        for item in resultado.atos:
            self.assertEqual(texto[item.inicio : item.fim], item.evidencia)

    def test_falha_de_resposta_preserva_anterior_e_continua_proximo(self) -> None:
        """Falha no segundo bloco mantém o primeiro e ainda processa o terceiro.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        passagem = " ".join(TEXTO.split())
        ultima = passagem + " Último aviso."
        texto = passagem.ljust(4000, " ") + ultima
        for status, conteudo in (("incomplete", ""), ("completed", "{}")):
            with self.subTest(status=status):
                cliente = cliente_simulado([])
                cliente.responses.create.side_effect = [
                    Mock(status="completed", output_text=json.dumps({"atos": [ato()]})),
                    Mock(status=status, output_text=conteudo),
                    Mock(status="completed", output_text=json.dumps({"atos": [ato(ultima)]})),
                ]
                resultado = extrair_atos(
                    texto, cliente=cliente, caracteres_por_bloco=2000, sobreposicao=0
                )
                self.assertEqual(resultado.status, "incompleta")
                self.assertEqual(resultado.blocos_processados, 3)
                self.assertEqual(len(resultado.atos), 2)
                self.assertEqual(resultado.falhas[0].bloco, 2)
                self.assertEqual(resultado.falhas[0].inicio_bloco, 2000)
                self.assertEqual(resultado.falhas[0].fim_bloco, 4000)

    def test_falha_api_interrompe_com_resultado_parcial(self) -> None:
        """Preserva progresso e causa original sem insistir após falha do SDK.

        As entradas combinam textos de exemplo e respostas estruturadas simuladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        request = httpx.Request("POST", "https://example.test/responses")
        erros = [
            APIConnectionError(request=request),
            AuthenticationError(
                "Chave inválida", response=httpx.Response(401, request=request), body=None
            ),
        ]
        for erro in erros:
            for bloco_falha in (1, 2):
                with self.subTest(erro=type(erro).__name__, bloco=bloco_falha):
                    cliente = cliente_simulado([])
                    cliente.responses.create.side_effect = [
                        *(
                            [Mock(status="completed", output_text=json.dumps({"atos": [ato()]}))]
                            if bloco_falha == 2
                            else []
                        ),
                        erro,
                    ]
                    with self.assertRaises(ErroExtracao) as capturada:
                        extrair_atos(
                            " ".join(TEXTO.split()).ljust(6000, " "),
                            cliente=cliente,
                            caracteres_por_bloco=2000,
                            sobreposicao=0,
                        )
                    resultado = capturada.exception.resultado_parcial
                    self.assertIs(capturada.exception.__cause__, erro)
                    self.assertEqual(resultado.status, "incompleta")
                    self.assertEqual(resultado.blocos, 3)
                    self.assertEqual(resultado.blocos_processados, bloco_falha - 1)
                    self.assertEqual(len(resultado.atos), bloco_falha - 1)
                    self.assertEqual(resultado.falhas[-1].motivo, "erro_api")
                    self.assertEqual(resultado.falhas[-1].bloco, bloco_falha)
                    self.assertEqual(cliente.responses.create.call_count, bloco_falha)
