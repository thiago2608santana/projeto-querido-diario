"""Migração pontual e repetível das duas referências de Vitória de 02/01/2026.

Ferramenta para um par identificado de referências da mesma edição. Opera em uma conexão
fornecida pelo chamador e contabiliza os eventos transferidos à identidade canônica.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

from querido_diario import banco, coleta
from querido_diario.fonte import validar_edicao
from querido_diario.tipos import Conexao

HTTPS = "eb14c791e15e0406871d1b99af60b8e64a421beafdeac1b5f4a362768f0fdb3a"
S3 = "cee03754c87b2301e999d00eca1ded7be842d79b24ee558b744791211379ffd2"


def consolidar(db: Conexao) -> int:
    """Consolida o par fixo em uma transação e devolve o número de eventos movidos.

    A alteração envolve um par conhecido de referências e é feita em uma única transação.

    Args:
        db: Conexão com o acervo onde os IDs fixos do par serão verificados.

    Returns:
        Quantidade de eventos associados movidos para a edição principal.

    Raises:
        ValueError: Identidade, arquivos, trechos ou dependências incompatíveis.
    """
    with banco.exclusivo(db, "edicao:" + HTTPS), banco.exclusivo(db, "edicao:" + S3):
        linhas = db.execute(
            """SELECT * FROM querido_diario.edicoes WHERE id IN (%s,%s)
               AND municipio_id='3205309' AND publicada_em=DATE '2026-01-02' FOR UPDATE""",
            (HTTPS, S3),
        ).fetchall()
        par = {r["id"]: r for r in linhas}
        if HTTPS not in par:
            raise ValueError("Edição principal ausente.")
        if S3 not in par:
            ref = db.execute(
                "SELECT edicao_id FROM querido_diario.referencias_edicao WHERE origem_id=%s", (S3,)
            ).fetchone()
            if ref and ref["edicao_id"] == HTTPS:
                return 0
            raise ValueError("Edição alternativa e referência ausentes.")
        antigo, principal = par[S3], par[HTTPS]
        bruto = validar_edicao(antigo["metadados"])
        normal = coleta.referencia_https(bruto)
        if (
            coleta.chave_edicao(bruto) != S3
            or coleta.chave_edicao(normal) != HTTPS
            or normal["url"] != principal["url_original"]
            or normal.get("txt_url") != principal["url_texto"]
        ):
            raise ValueError("Os registros não identificam o mesmo par de arquivos.")
        campos = (
            "original_sha256",
            "texto_sha256",
            "original_caminho",
            "texto_caminho",
            "pdf_storage_key",
            "pdf_storage_bucket",
            "pdf_storage_endpoint",
            "pdf_storage_sha256",
        )
        if any(not antigo[c] or antigo[c] != principal[c] for c in campos):
            raise ValueError("As referências dos arquivos divergem.")
        if principal["pdf_storage_sha256"] != principal["original_sha256"]:
            raise ValueError("O bucket não corresponde ao original.")
        trechos = db.execute(
            """SELECT edicao_id, ordem, texto FROM querido_diario.trechos
                                WHERE edicao_id IN (%s,%s) ORDER BY ordem FOR UPDATE""",
            (HTTPS, S3),
        ).fetchall()
        originais = [(r["ordem"], r["texto"]) for r in trechos if r["edicao_id"] == HTTPS]
        antigos = [(r["ordem"], r["texto"]) for r in trechos if r["edicao_id"] == S3]
        if len(originais) != 87 or antigos != originais:
            raise ValueError("Os 87 trechos não são equivalentes.")
        if db.execute(
            """SELECT 1 FROM querido_diario.vetores v JOIN querido_diario.trechos t
                       ON t.id=v.trecho_id WHERE t.edicao_id=%s LIMIT 1""",
            (S3,),
        ).fetchone():
            raise ValueError("Há vetores confirmados para a edição alternativa.")
        banco.registrar_referencia(db, S3, HTTPS, bruto)
        eventos = db.execute(
            """UPDATE querido_diario.eventos_execucao
                                SET edicao_origem_id=coalesce(edicao_origem_id, edicao_id), edicao_id=%s
                                WHERE edicao_id=%s""",
            (HTTPS, S3),
        ).rowcount
        db.execute("DELETE FROM querido_diario.edicoes WHERE id=%s", (S3,))
        return eventos


if __name__ == "__main__":
    load_dotenv(Path.cwd() / ".env", override=False)
    with banco.conectar(os.environ["DATABASE_URL"]) as db:
        banco.iniciar(db)
        print(f"Consolidação verificada. Eventos transferidos: {consolidar(db)}.")
