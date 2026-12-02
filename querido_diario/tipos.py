"""Contratos compartilhados pela API, coleta e persistência.

``Registro`` representa linhas heterogêneas do Postgres ou metadados externos;
o ``Any`` fica nessa fronteira. Resultados controlados pelo pipeline têm tipos
específicos. As anotações não substituem a validação dos dados de entrada.

Os contratos nomeiam as entradas da fonte, os filtros das consultas, os campos de arquivos e
os resultados agregados. Eles servem como interface entre o código de coleta, o banco e a
apresentação.
"""

from datetime import date
from typing import Any, Literal, NotRequired, TypedDict

from psycopg import Connection

type Registro = dict[str, Any]
type Conexao = Connection[Registro]
type Trecho = tuple[str, str, int, str]


class EdicaoFonte(TypedDict):
    """Campos consumidos da API; os campos adicionais são preservados em JSONB.

    Attributes:
        territory_id: Código IBGE recebido como texto ou inteiro.
        date: Data de publicação na origem.
        url: Endereço do documento original.
        territory_name: Nome opcional do município.
        state_code: Sigla opcional da UF.
        edition: Número ou rótulo opcional da edição.
        is_extra_edition: Indicador opcional de edição extra.
        file_checksum: Hash informado pela fonte, quando disponível.
        txt_url: Link opcional do texto extraído.
        scraped_at: Instante de coleta informado pela fonte.
    """

    territory_id: str | int
    date: str
    url: str
    territory_name: NotRequired[str | None]
    state_code: NotRequired[str | None]
    edition: NotRequired[str | int | None]
    is_extra_edition: NotRequired[bool | None]
    file_checksum: NotRequired[str | None]
    txt_url: NotRequired[str | None]
    scraped_at: NotRequired[str | None]


class Recorte(TypedDict):
    """Filtros inclusivos; ``None`` significa ausência de filtro.

    Attributes:
        municipio: Código IBGE opcional.
        inicio: Primeira data incluída no filtro.
        fim: Última data incluída no filtro.
    """

    municipio: str | None
    inicio: date | None
    fim: date | None


class Cobertura(TypedDict):
    """Consulta da fonte; ``registros=None`` indica falha, não resultado vazio.

    Attributes:
        municipio_id: Código consultado.
        ultima_publicacao: Data mais recente informada, se conhecida.
        registros: Total do período, ou None quando a contagem falha.
        erros: Diagnósticos das consultas malsucedidas.
    """

    municipio_id: str
    ultima_publicacao: str | None
    registros: int | None
    erros: list[str]


class ResultadoColeta(TypedDict):
    """Disponibilidade local e nomes das etapas que falharam em uma edição.

    Attributes:
        acao: Operação aplicada à edição pelo coletor.
        pdf: Disponibilidade local do PDF ao fim da coleta.
        texto: Disponibilidade local do texto ao fim da coleta.
        falhas: Etapas com falha, mesmo quando a edição pôde ser registrada.
    """

    acao: Literal["inserida", "atualizada", "reutilizada"]
    pdf: bool
    texto: bool
    falhas: list[str]


class ResumoColeta(TypedDict):
    """Contadores da execução, com período e storage quando aplicáveis.

    Attributes:
        execucao_id: Identificador do histórico, quando registrado.
        edicoes: Quantidade de edições processadas.
        pdfs: Quantidade de edições com PDF disponível.
        textos: Quantidade de edições com texto disponível.
        falhas: Quantidade de falhas no processamento.
        inicio: Limite inicial do período, se a coleta usar datas.
        fim: Limite final do período, se a coleta usar datas.
        pdfs_no_storage: Cópias confirmadas quando há destino de armazenamento.
        falhas_storage: Falhas de envio registradas quando a integração está ativa.
    """

    execucao_id: NotRequired[str]
    edicoes: int
    pdfs: int
    textos: int
    falhas: int
    inicio: NotRequired[date]
    fim: NotRequired[date]
    pdfs_no_storage: NotRequired[int]
    falhas_storage: NotRequired[int]


class ResumoEnvio(TypedDict):
    """Destino e contadores do envio independente de PDFs.

    Attributes:
        execucao_id: Identificador da operação no histórico, quando presente.
        bucket: Destino dos PDFs, quando disponível.
        pdfs_no_storage: Quantidade de cópias confirmadas.
        falhas: Quantidade de falhas de envio.
    """

    execucao_id: NotRequired[str]
    bucket: NotRequired[str]
    pdfs_no_storage: int
    falhas: int


class ResumoCobertura(TypedDict):
    """Resultado agregado das consultas de atualização da fonte.

    Attributes:
        inicio: Primeira data considerada na contagem.
        fim: Última data considerada na contagem.
        cobertura: Dados individuais de cada município consultado.
        falhas: Quantidade de municípios com diagnóstico de falha.
    """

    inicio: date
    fim: date
    cobertura: list[Cobertura]
    falhas: int
