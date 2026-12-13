"""Persistência no Neon e busca lexical dos trechos em português.

Recebe conexões Psycopg e parâmetros tipados para ler ou gravar o acervo. As consultas de
recuperação devolvem registros com referências à edição. As operações de gravação coordenam
metadados, trechos e embeddings.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .tipos import Conexao, EdicaoFonte, Recorte, Registro, Trecho

SCHEMA = Path(__file__).with_name("schema.sql")
REFERENCIA = """
    t.id AS trecho_id, t.ordem, e.id AS edicao_id, e.municipio_id, e.municipio,
    e.uf, e.publicada_em, e.numero, e.extra, e.url_original, e.url_texto,
    e.original_caminho, e.texto_caminho, e.texto_origem, e.pdf_disponivel,
    CASE WHEN e.pdf_storage_sha256 = e.original_sha256 THEN e.pdf_storage_bucket END AS pdf_storage_bucket,
    CASE WHEN e.pdf_storage_sha256 = e.original_sha256 THEN e.pdf_storage_key END AS pdf_storage_key
"""


def conectar(dsn: str) -> Conexao:
    """Aceita URLs do Neon e o prefixo postgres do dialeto Psycopg no SQLAlchemy.

    O chamador controla o fechamento e usa transações explícitas quando precisa agrupar
    operações.

    Args:
        dsn: DSN PostgreSQL vindo da configuração local.

    Returns:
        Conexão Psycopg com resultados em dicionários, em autocommit.
    """
    dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    return psycopg.connect(dsn, connect_timeout=15, autocommit=True, row_factory=dict_row)


def iniciar(db: Conexao) -> None:
    """Cria as tabelas em uma transação, sem tocar em outros esquemas.

    A inicialização é transacional e mantém o esquema dedicado do projeto.

    Args:
        db: Conexão usada para aplicar o esquema do projeto.

    Returns:
        None. Aplica as definições SQL no Postgres.
    """
    with db.transaction():
        db.execute(SCHEMA.read_text(encoding="utf-8"), prepare=False)


@contextmanager
def exclusivo(db: Conexao, tarefa: str) -> Iterator[None]:
    """Mantém um bloqueio transacional, compatível com o pooler do Neon.

    Operações concorrentes para a mesma identidade são rejeitadas.

    Args:
        db: Conexão usada também nas operações protegidas pelo bloqueio.
        tarefa: Identidade da edição ou perfil que não deve executar em paralelo.

    Yields:
        Controle ao bloco protegido; confirma a transação ao sair sem erro.

    Raises:
        RuntimeError: Outra transação já possui o bloqueio. Não aguarda sua liberação.
        psycopg.Error: Falha no banco; a transação é revertida ao sair com erro.
    """
    with db.transaction():
        row = db.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS adquirido",
            ("querido_diario:" + tarefa,),
        ).fetchone()
        if not row or not row["adquirido"]:
            raise RuntimeError("Já existe uma execução concorrente para este item")
        yield


def salvar(db: Conexao, registro: Registro, trechos: Sequence[Trecho] | None) -> None:
    """Atualiza metadados e substitui trechos na mesma transação quando necessário.

    Os metadados e os trechos pertencentes à mesma edição são atualizados de forma atômica.

    Args:
        db: Conexão com o esquema já preparado.
        registro: Colunas da edição, incluindo metadados serializáveis em JSONB.
        trechos: Novos trechos ordenados; ``None`` preserva os existentes e uma
            sequência vazia os remove. A troca elimina os embeddings por cascata.

    Returns:
        None. Persiste edição e eventuais mudanças nos trechos.

    Raises:
        psycopg.Error: Falha de persistência; metadados e trechos são revertidos juntos.
    """
    valores = {**registro, "metadados": Jsonb(registro["metadados"])}
    with db.transaction():
        db.execute(
            """
            INSERT INTO querido_diario.edicoes (
                id, municipio_id, municipio, uf, publicada_em, coletada_na_fonte_em,
                numero, extra, checksum_fonte, url_original, url_texto, metadados,
                original_sha256, original_caminho, original_tipo, original_bytes,
                texto_sha256, texto_caminho, texto_origem
            ) VALUES (
                %(id)s, %(municipio_id)s, %(municipio)s, %(uf)s, %(publicada_em)s,
                %(coletada_na_fonte_em)s, %(numero)s, %(extra)s, %(checksum_fonte)s,
                %(url_original)s, %(url_texto)s, %(metadados)s, %(original_sha256)s,
                %(original_caminho)s, %(original_tipo)s, %(original_bytes)s,
                %(texto_sha256)s, %(texto_caminho)s, %(texto_origem)s
            ) ON CONFLICT (id) DO UPDATE SET
                municipio = EXCLUDED.municipio, uf = EXCLUDED.uf,
                coletada_na_fonte_em = EXCLUDED.coletada_na_fonte_em,
                numero = EXCLUDED.numero, extra = EXCLUDED.extra,
                checksum_fonte = EXCLUDED.checksum_fonte,
                url_original = EXCLUDED.url_original, url_texto = EXCLUDED.url_texto,
                metadados = EXCLUDED.metadados, original_sha256 = EXCLUDED.original_sha256,
                original_caminho = EXCLUDED.original_caminho, original_tipo = EXCLUDED.original_tipo,
                original_bytes = EXCLUDED.original_bytes, texto_sha256 = EXCLUDED.texto_sha256,
                texto_caminho = EXCLUDED.texto_caminho, texto_origem = EXCLUDED.texto_origem,
                atualizada_em = now()
        """,
            valores,
        )
        if trechos is not None:
            db.execute("DELETE FROM querido_diario.trechos WHERE edicao_id = %s", (registro["id"],))
            with db.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO querido_diario.trechos (id, edicao_id, ordem, texto)
                    VALUES (%s, %s, %s, %s)
                """,
                    trechos,
                )


def filtros(municipio: str | None, inicio: date | None, fim: date | None) -> Recorte:
    """Fornece filtros tipados compartilhados entre busca lexical e vetorial.

    A representação é reutilizada nas consultas lexical e vetorial.

    Args:
        municipio: Código IBGE opcional.
        inicio: Data inicial inclusiva, se fornecida.
        fim: Data final inclusiva, se fornecida.

    Returns:
        Recorte tipado com município e limites de publicação.
    """
    return {"municipio": municipio, "inicio": inicio, "fim": fim}


RECORTE = """
    (%(municipio)s::text IS NULL OR e.municipio_id = %(municipio)s)
    AND (%(inicio)s::date IS NULL OR e.publicada_em >= %(inicio)s)
    AND (%(fim)s::date IS NULL OR e.publicada_em <= %(fim)s)
"""


def lexical(db: Conexao, consulta: str, recorte: Recorte, limite: int) -> list[Registro]:
    """Classifica com ts_rank_cd e extrai evidência só dos resultados finais.

    A evidência curta é selecionada depois de ordenar e limitar os candidatos.

    Args:
        db: Conexão que acessa os trechos no Neon.
        consulta: Termos pesquisados pela configuração de texto em português.
        recorte: Filtros inclusivos de município e datas.
        limite: Número máximo de trechos retornados.

    Returns:
        Trechos ordenados por relevância com pontuação, evidência e campos de referência.
    """
    return db.execute(
        f"""
        WITH q AS (SELECT websearch_to_tsquery('pg_catalog.portuguese', %(consulta)s) AS termo),
        ranked AS MATERIALIZED (
            SELECT t.id, ts_rank_cd(t.busca, q.termo) AS score
            FROM querido_diario.trechos t JOIN querido_diario.edicoes e ON e.id = t.edicao_id
            CROSS JOIN q WHERE t.busca @@ q.termo AND ({RECORTE})
            ORDER BY score DESC, e.publicada_em DESC, t.id LIMIT %(limite)s
        )
        SELECT {REFERENCIA}, ranked.score,
            ts_headline('pg_catalog.portuguese', t.texto, q.termo,
                        'MaxFragments=2, MinWords=12, MaxWords=40, StartSel=[[, StopSel=]]') AS evidencia
        FROM ranked JOIN querido_diario.trechos t ON t.id = ranked.id
        JOIN querido_diario.edicoes e ON e.id = t.edicao_id CROSS JOIN q
        ORDER BY ranked.score DESC, e.publicada_em DESC, t.id
    """,
        dict(recorte, consulta=consulta, limite=limite),
    ).fetchall()


def recuperar(db: Conexao, ids: list[str], recorte: Recorte) -> dict[str, Registro]:
    """Recupera texto e citações no Neon e descarta IDs que já não existem.

    Um ID removido ou fora do recorte simplesmente fica ausente do mapa.

    Args:
        db: Conexão que lê trechos e dados da edição.
        ids: IDs de trechos a recuperar.
        recorte: Filtros de município e datas que também devem valer no Postgres.

    Returns:
        Mapa por ID de trecho, com texto integral e metadados das edições correspondentes.
    """
    if not ids:
        return {}
    rows = db.execute(
        f"""
        SELECT {REFERENCIA}, t.texto AS evidencia
        FROM querido_diario.trechos t JOIN querido_diario.edicoes e ON e.id = t.edicao_id
        WHERE t.id = ANY(%(ids)s) AND ({RECORTE})
    """,
        dict(recorte, ids=ids),
    ).fetchall()
    return {row["trecho_id"]: row for row in rows}


def migrar_embeddings(db: Conexao) -> None:
    """Habilita pgvector e cria a tabela de embeddings em uma transação."""
    with exclusivo(db, "migrar_embeddings"):
        schema = SCHEMA.with_name("schema_embeddings.sql")
        db.execute(schema.read_text(encoding="utf-8"), prepare=False)


def pendentes(db: Conexao, modelo: str, depois: str, limite: int) -> list[Registro]:
    """Lê o próximo lote de trechos ainda sem embedding para o modelo."""
    return db.execute(
        """
        SELECT t.id, t.texto
        FROM querido_diario.trechos t
        WHERE t.id > %s
          AND NOT EXISTS (
              SELECT 1 FROM querido_diario.trechos_embeddings v
              WHERE v.trecho_id = t.id AND v.modelo = %s
          )
        ORDER BY t.id LIMIT %s
        """,
        (depois, modelo, limite),
    ).fetchall()


def gravar_embeddings(db: Conexao, modelo: str, lote: Sequence[tuple[str, str]]) -> int:
    """Grava o lote em uma transação e ignora trechos removidos ou já gravados."""
    with db.transaction(), db.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO querido_diario.trechos_embeddings (trecho_id, modelo, embedding)
            SELECT id, %s, %s::vector
            FROM querido_diario.trechos WHERE id = %s FOR KEY SHARE
            ON CONFLICT (trecho_id, modelo) DO NOTHING
            """,
            [(modelo, vetor, trecho_id) for trecho_id, vetor in lote],
        )
        return cursor.rowcount


def semantica(
    db: Conexao, modelo: str, vetor: str, recorte: Recorte, limite: int
) -> list[Registro]:
    """Ordena por distância cosseno e devolve os textos integrais com suas referências."""
    return db.execute(
        f"""
        SELECT {REFERENCIA}, t.texto AS evidencia,
               1 - (v.embedding <=> %(vetor)s::vector) AS score
        FROM querido_diario.trechos_embeddings v
        JOIN querido_diario.trechos t ON t.id = v.trecho_id
        JOIN querido_diario.edicoes e ON e.id = t.edicao_id
        WHERE v.modelo = %(modelo)s AND ({RECORTE})
        ORDER BY v.embedding <=> %(vetor)s::vector, t.id
        LIMIT %(limite)s
        """,
        dict(recorte, modelo=modelo, vetor=vetor, limite=limite),
    ).fetchall()


def consultar_edicao(db: Conexao, edicao_id: str) -> Registro | None:
    """Retorna os metadados de uma edição pelo ID canônico ou alternativo."""
    return db.execute(
        """SELECT * FROM querido_diario.edicoes WHERE id = coalesce(
           (SELECT edicao_id FROM querido_diario.referencias_edicao WHERE origem_id=%s), %s)""",
        (edicao_id, edicao_id),
    ).fetchone()


def pdf_para_envio(db: Conexao, edicao_id: str) -> Registro | None:
    """Busca a referência local e o estado da última cópia confirmada.

    O registro inclui a referência local e os dados da cópia anteriormente confirmada.

    Args:
        db: Conexão que lê os metadados de arquivos.
        edicao_id: Identificador da edição.

    Returns:
        Metadados para avaliar o envio do PDF, ou None se a edição não existir.
    """
    return db.execute(
        """
        SELECT pdf_disponivel, original_caminho, original_sha256, pdf_storage_endpoint,
               pdf_storage_bucket, pdf_storage_key, pdf_storage_sha256
        FROM querido_diario.edicoes WHERE id = %s
    """,
        (edicao_id,),
    ).fetchone()


def pdfs_pendentes(
    db: Conexao,
    endpoint: str,
    bucket: str,
    recorte: Recorte,
    depois: str,
    limite: int,
) -> list[Registro]:
    """Pagina por ID para que uma falha não impeça o envio das demais edições.

    A paginação permite passar por um candidato com falha sem bloquear os demais.

    Args:
        db: Conexão que lê candidatos ao envio.
        endpoint: Endpoint esperado do armazenamento.
        bucket: Bucket de destino.
        recorte: Filtros inclusivos de município e data.
        depois: Cursor de paginação. Apenas IDs posteriores a ele são considerados.
        limite: Número máximo de edições da página.

    Returns:
        Candidatos pendentes em ordem de ID.
    """
    return db.execute(
        f"""
        SELECT e.id FROM querido_diario.edicoes e
        WHERE e.pdf_disponivel AND e.id > %(depois)s AND ({RECORTE})
          AND (e.pdf_storage_endpoint IS DISTINCT FROM %(endpoint)s
            OR e.pdf_storage_bucket IS DISTINCT FROM %(bucket)s OR e.pdf_storage_key IS NULL
            OR e.pdf_storage_sha256 IS DISTINCT FROM e.original_sha256)
        ORDER BY e.id LIMIT %(limite)s
    """,
        dict(recorte, endpoint=endpoint, bucket=bucket, depois=depois, limite=limite),
    ).fetchall()


def confirmar_pdf(
    db: Conexao,
    edicao_id: str,
    endpoint: str,
    bucket: str,
    key: str,
    checksum: str,
) -> None:
    """Registra a cópia somente após a confirmação pelo Object Storage.

    O chamador deve confirmar o envio ou a existência do objeto antes de registrar a
    referência.

    Args:
        db: Conexão que registra a referência.
        edicao_id: ID da edição confirmada.
        endpoint: Endpoint do armazenamento remoto.
        bucket: Bucket que contém o PDF.
        key: Chave do objeto no bucket.
        checksum: SHA-256 associado ao objeto confirmado.

    Returns:
        None. Atualiza os metadados da cópia remota vinculada ao PDF.
    """
    db.execute(
        """
        UPDATE querido_diario.edicoes
        SET pdf_storage_endpoint = %s, pdf_storage_bucket = %s, pdf_storage_key = %s,
            pdf_storage_sha256 = %s, pdf_storage_enviado_em = now()
        WHERE id = %s
    """,
        (endpoint, bucket, key, checksum, edicao_id),
    )


def catalogo_por_uf(db: Conexao) -> dict[str, int]:
    """Conta as edições de cada UF, agrupando registros sem sigla na chave vazia.

    A contagem inclui edições que têm somente metadados.

    Args:
        db: Conexão de leitura do catálogo.

    Returns:
        Totais de edições por sigla. A chave vazia agrupa edições sem UF.
    """
    rows = db.execute("""
        SELECT coalesce(upper(trim(uf)), '') AS estado, count(*) AS total
        FROM querido_diario.edicoes GROUP BY 1 ORDER BY 1
    """).fetchall()
    return {r["estado"]: r["total"] for r in rows}


def listar_catalogo(db: Conexao, uf: str | None, pagina: int, tamanho: int = 25) -> list[Registro]:
    """Lê uma página ordenada por publicação e ID; None inclui todas as UFs.

    A ordem secundária por ID permite distinguir edições com a mesma data.

    Args:
        db: Conexão que acessa as edições.
        uf: UF a filtrar, None para todas ou string vazia para sem UF.
        pagina: Número da página, começando em um.
        tamanho: Máximo de edições por página.

    Returns:
        Edições ordenadas pela data da publicação e pelo ID, com campos de catálogo e storage.
    """
    if pagina < 1 or not 1 <= tamanho <= 100:
        raise ValueError("Página ou tamanho inválido.")
    return db.execute(
        """
        SELECT id, municipio_id, municipio, uf, publicada_em, numero, extra, url_original,
               pdf_disponivel, original_sha256, pdf_storage_endpoint, pdf_storage_bucket,
               pdf_storage_key, pdf_storage_sha256
        FROM querido_diario.edicoes
        WHERE (%s::text IS NULL OR coalesce(upper(trim(uf)), '') = %s)
        ORDER BY publicada_em DESC, id LIMIT %s OFFSET %s
    """,
        (uf, uf, tamanho, (pagina - 1) * tamanho),
    ).fetchall()


def resolver_referencia(db: Conexao, origem: str, esperada: str) -> str:
    """Confere o destino já registrado antes de bloquear a edição principal.

    Uma associação incompatível com o destino esperado é tratada como erro.

    Args:
        db: Conexão que consulta os vínculos existentes.
        origem: ID derivado da referência de origem.
        esperada: ID canônico esperado para a edição.

    Returns:
        Identidade principal que deve ser usada para processamento.
    """
    ref = db.execute(
        "SELECT edicao_id FROM querido_diario.referencias_edicao WHERE origem_id=%s", (origem,)
    ).fetchone()
    if ref and ref["edicao_id"] != esperada:
        raise ValueError("Referência alternativa aponta para outra edição")
    return ref["edicao_id"] if ref else esperada


def registrar_referencia(db: Conexao, origem: str, destino: str, dados: EdicaoFonte) -> None:
    """Guarda o ID antigo e o registro bruto na transação da edição principal.

    O vínculo permite reprocessar referências legadas sem duplicar a edição canônica.

    Args:
        db: Conexão da transação da edição principal.
        origem: ID legado ou alternativo.
        destino: ID principal da edição.
        dados: Dados brutos que deram origem à associação.

    Returns:
        None. Persiste a referência de origem.
    """
    db.execute(
        """INSERT INTO querido_diario.referencias_edicao (origem_id,edicao_id,metadados)
                  VALUES (%s,%s,%s) ON CONFLICT (origem_id) DO NOTHING""",
        (origem, destino, Jsonb(dados)),
    )
    resolver_referencia(db, origem, destino)
