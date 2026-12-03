"""Valida a seleção de diários e a leitura de PDFs sem usar serviços externos.

Os registros do banco e os objetos de armazenamento são simulados. Os casos conferem o
comportamento da paginação, a elegibilidade de downloads e a integridade dos bytes.
"""

import hashlib
import unittest
from contextlib import nullcontext
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from streamlit.testing.v1 import AppTest

from querido_diario.storage import StoragePDF, copia_confirmada
from querido_diario.tipos import Registro


def edicao() -> Registro:
    """Cria uma edição com referência confirmada ao PDF de teste.

    A fábrica fornece a mesma base para conferir filtro por UF e preparo de download.

    Returns:
        Registro de Vitória com metadados e referência de storage coerentes.
    """
    checksum = hashlib.sha256(b"%PDF-teste").hexdigest()
    return dict(
        id="a" * 64,
        municipio="Vitória",
        municipio_id="3205309",
        uf="ES",
        numero="1",
        publicada_em=date(2026, 11, 27),
        extra=False,
        url_original="https://example.org/1.pdf",
        pdf_disponivel=True,
        original_sha256=checksum,
        pdf_storage_endpoint="https://s3.test",
        pdf_storage_key=f"querido-diario/pdf/{checksum[:2]}/{checksum}.pdf",
        pdf_storage_bucket="diarios",
        pdf_storage_sha256=checksum,
    )


class CatalogoTest(unittest.TestCase):
    """Verifica navegação, isolamento do destino e integridade do download.

    Os registros do banco e os objetos de armazenamento são simulados. Os casos conferem o
    comportamento da paginação, a elegibilidade de downloads e a integridade dos bytes.
    """

    def test_download_valida_destino_referencia_e_conteudo(self) -> None:
        """Rejeita referências obsoletas e arquivos trocados e fecha o corpo recebido.

        Os registros do banco e os objetos de armazenamento são simulados.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        row = edicao()
        cliente = Mock()
        storage = StoragePDF(cliente, "https://s3.test", "diarios")
        for campo in (
            "pdf_storage_sha256",
            "pdf_storage_key",
            "pdf_storage_bucket",
            "pdf_storage_endpoint",
        ):
            with self.subTest(campo=campo), self.assertRaises(ValueError):
                storage.baixar({**row, campo: "outro"})
        cliente.get_object.assert_not_called()
        for bruto in (b"%PDF-teste", b"%PDF-outro"):
            corpo = BytesIO(bruto)
            cliente.get_object.return_value = {"Body": corpo, "ContentLength": len(bruto)}
            if bruto == b"%PDF-teste":
                self.assertEqual(storage.baixar(row), bruto)
            else:
                with self.assertRaises(ValueError):
                    storage.baixar(row)
            self.assertTrue(corpo.closed)
        cliente.get_object.assert_called_with(Bucket="diarios", Key=row["pdf_storage_key"])
        self.assertFalse(copia_confirmada({**row, "pdf_disponivel": False}))

    def test_painel_filtra_pagina_e_baixa_apenas_ao_selecionar(self) -> None:
        """Exercita o formulário real com consultas e storage simulados.

        Os registros do banco e os objetos de armazenamento são simulados.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        with (
            patch.dict("os.environ", {"DATABASE_URL": "teste"}),
            patch("querido_diario.banco.conectar", return_value=nullcontext(Mock())),
            patch("querido_diario.banco.catalogo_por_uf", return_value={"ES": 26, "GO": 1}),
            patch("querido_diario.banco.listar_catalogo", return_value=[edicao()]) as listar,
            patch.object(StoragePDF, "do_ambiente") as configurar,
        ):
            tela = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py")).run()
            abas = [aba.label for aba in tela.tabs]
            self.assertEqual(abas, ["🗞️ Diários Neon", "💬 Pergunte aos diários", "⚙️ Operações"])
            self.assertEqual(tela.expander[0].label, "Sobre o acervo")
            self.assertEqual(tela.tabs[0].selectbox[0].label, "Estado (UF)")
            self.assertTrue(tela.tabs[0].selectbox[0].proto.help)
            self.assertEqual(listar.call_args.args[1:], (None, 1, 25))
            tela.selectbox[0].select("ES").run()
            tela.number_input[0].set_value(2).run()
            self.assertEqual(listar.call_args.args[1:], ("ES", 2, 25))
            configurar.assert_not_called()
            configurar.return_value.baixar.return_value = b"%PDF-teste"
            tela.button[0].click().run()
            self.assertEqual(len(tela.get("download_button")), 1)
            listar.return_value = [{**edicao(), "pdf_storage_key": None}]
            tela.selectbox[0].select("GO").run()
            self.assertEqual(listar.call_args.args[1:], ("GO", 1, 25))
            self.assertEqual(len(tela.get("download_button")), 0)
            self.assertEqual(len(tela.dataframe), 1)

            listar.reset_mock()
            tela.session_state["operacao"] = abas[2]
            tela.run()
            rotinas = tela.tabs[2].tabs
            self.assertEqual(
                [aba.label for aba in rotinas],
                ["📥 Coletar edições", "📤 Enviar PDFs pendentes", "🕘 Histórico"],
            )
            self.assertEqual(rotinas[0].button[0].label, "Iniciar coleta")
            self.assertTrue(rotinas[0].text_input[0].proto.help)
            for indice, botao in ((1, "Enviar PDFs"), (2, "Consultar histórico")):
                tela.session_state["rotina_operacional"] = rotinas[indice].label
                tela.run()
                self.assertEqual(tela.tabs[2].tabs[indice].button[0].label, botao)
            listar.assert_not_called()
            self.assertFalse(tela.exception)

    def test_painel_de_consulta_desabilita_operacoes(self) -> None:
        """Mantém o catálogo e a conversa quando o deploy desabilita as operações."""
        with (
            patch.dict("os.environ", {"DATABASE_URL": "teste", "QD_HABILITAR_OPERACOES": "true"}),
            patch("querido_diario.banco.conectar", return_value=nullcontext(Mock())),
            patch("querido_diario.banco.catalogo_por_uf", return_value={}),
        ):
            tela = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
            tela.secrets["QD_HABILITAR_OPERACOES"] = "false"
            tela.run()
            self.assertEqual(
                [aba.label for aba in tela.tabs], ["🗞️ Diários Neon", "💬 Pergunte aos diários"]
            )
            self.assertEqual(tela.tabs[0].info[0].value, "Nenhuma edição cadastrada no Neon.")
            self.assertNotIn("rotina_operacional", tela.session_state)
            self.assertFalse(tela.exception)
