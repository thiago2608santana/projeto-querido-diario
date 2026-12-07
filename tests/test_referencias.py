"""Protege a resolução de referências da migração antes do bloqueio da edição.

Os casos usam edições e referências de origem controladas. As asserções verificam identidade,
reprocessamento e isolamento entre documentos distintos.
"""

import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from querido_diario import coleta
from querido_diario.operacoes import _processar
from querido_diario.tipos import EdicaoFonte, ResumoColeta

CAMINHO = "3205309/2026-01-02/" + "a" * 40 + ".pdf"
URL = "https://data.queridodiario.ok.org.br/" + CAMINHO
LEGADO = "s3://okbr-qd-migration//" + CAMINHO


class ReferenciasTest(unittest.TestCase):
    """Verifica que as origens compartilham identidade sem unir edições extras.

    Os casos usam edições e referências de origem controladas. As asserções verificam
    identidade, reprocessamento e isolamento entre documentos distintos.
    """

    def test_ordens_e_bloqueios(self) -> None:
        """Exercita a entrada de sync com duas ordens e uma edição extra.

        Os casos usam edições e referências de origem controladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        base: EdicaoFonte = {"territory_id": "3205309", "date": "2026-01-02", "url": URL}
        antiga: EdicaoFonte = {**base, "url": LEGADO, "txt_url": LEGADO[:-4] + ".txt"}
        extra: EdicaoFonte = {**base, "is_extra_edition": True}
        correta = coleta.chave_edicao(base)
        self.assertEqual(coleta.referencia_https(antiga)["txt_url"], URL[:-4] + ".txt")
        for rows in ([base, antiga, extra], [antiga, base, extra]):
            resumo: ResumoColeta = {"edicoes": 0, "falhas": 0, "pdfs": 0, "textos": 0}
            db = Mock()
            db.execute.return_value.fetchone.side_effect = [None, {"edicao_id": correta}]
            with (
                patch("querido_diario.banco.exclusivo", return_value=nullcontext()) as bloquear,
                patch(
                    "querido_diario.coleta.coletar_edicao",
                    return_value={"pdf": True, "texto": True, "falhas": [], "acao": "reutilizada"},
                ) as coletar,
            ):
                _processar(db, Mock(), Path("."), rows, None, resumo, None, Mock())
            self.assertEqual(
                [c.args[1] for c in bloquear.call_args_list],
                ["edicao:" + correta, "edicao:" + correta, "edicao:" + coleta.chave_edicao(extra)],
            )
            self.assertNotEqual(correta, coleta.chave_edicao(extra))
            self.assertTrue(all(c.args[3]["url"] == URL for c in coletar.call_args_list))
            self.assertEqual(resumo["falhas"], 0)

    def test_outros_caminhos_mantem_identidade(self) -> None:
        """Não trata outro bucket, arquivo ou recorte como referência equivalente.

        Os casos usam edições e referências de origem controladas.

        Returns:
            None. As asserções sinalizam divergências no comportamento descrito.
        """
        for url in [
            LEGADO.replace("migration", "outro"),
            LEGADO.replace("01-02", "01-03"),
            LEGADO + "?v=1",
        ]:
            row: EdicaoFonte = {"territory_id": "3205309", "date": "2026-01-02", "url": url}
            self.assertIs(coleta.referencia_https(row), row)
