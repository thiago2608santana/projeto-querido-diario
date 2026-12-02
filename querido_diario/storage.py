"""Copia PDFs locais para o Neon Object Storage e confirma a referência no Postgres.

Recebe PDFs locais e seus hashes ou referências remotas já confirmadas. Os métodos devolvem
chaves de objetos ou bytes do PDF depois das verificações correspondentes.
"""

import hashlib
import logging
import os
import re
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from . import banco
from .fonte import MAX_FILE
from .tipos import Conexao, Registro

LOG = logging.getLogger(__name__)
AWS_VARS = ("AWS_ENDPOINT_URL_S3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION")


def raiz_acervo() -> Path:
    """Resolve a mesma pasta de acervo para coleta e envio de arquivos antigos.

    Lê QD_ACERVO e usa data/acervo quando a configuração está ausente.

    Returns:
        Caminho absoluto do acervo local.
    """
    return Path(os.getenv("QD_ACERVO", "data/acervo")).expanduser().resolve()


def copia_confirmada(row: Registro) -> bool:
    """Verifica se a referência remota corresponde ao PDF atual da edição.

    A verificação usa metadados locais do Neon e não abre o objeto remoto.

    Args:
        row: Registro de edição com referência original e campos de armazenamento remoto.

    Returns:
        True quando os metadados confirmados apontam para o mesmo PDF. False se faltam dados
        ou há divergência.
    """
    checksum = row["original_sha256"] or ""
    return bool(
        row["pdf_disponivel"]
        and re.fullmatch(r"[0-9a-f]{64}", checksum)
        and row["pdf_storage_sha256"] == checksum
        and row["pdf_storage_endpoint"]
        and row["pdf_storage_bucket"]
        and row["pdf_storage_key"] == f"querido-diario/pdf/{checksum[:2]}/{checksum}.pdf"
    )


class StoragePDF:
    """Envia um PDF sob uma chave determinística derivada de seu conteúdo.

    Reúne o cliente S3, o endpoint e o bucket. O upload recebe um arquivo com seu hash e
    devolve a chave de armazenamento. O download usa uma referência confirmada e devolve os
    bytes verificados.
    """

    def __init__(self, client: Any, endpoint: str, bucket: str) -> None:
        """Recebe o cliente S3 dinâmico do boto3 ou um substituto para testes.

        A inicialização só armazena a configuração recebida.

        Args:
            client: Cliente compatível com operações S3.
            endpoint: Endpoint HTTPS do destino.
            bucket: Nome do bucket de destino.

        Returns:
            None. Guarda os componentes da conexão e o destino.
        """
        self.client = client
        self.endpoint = endpoint
        self.bucket = bucket

    @classmethod
    def do_ambiente(cls, *, obrigatorio: bool = False) -> "StoragePDF | None":
        """Usa o bucket explícito ou descobre o destino se houver um único bucket.

        Valida o endpoint e pode consultar a lista de buckets se o destino não foi indicado.

        Args:
            obrigatorio: Indica se ausência total de configuração deve ser tratada como erro.

        Returns:
            Instância configurada ou None quando o uso é opcional e o ambiente está vazio.
        """
        config = {nome: os.getenv(nome, "").strip() for nome in AWS_VARS}
        bucket = os.getenv("QD_STORAGE_BUCKET", "").strip()
        if not obrigatorio and not bucket and not any(config.values()):
            return None
        ausentes = [nome for nome, valor in config.items() if not valor]
        if ausentes:
            raise ValueError("Configure o Object Storage: " + ", ".join(ausentes))
        endpoint = config["AWS_ENDPOINT_URL_S3"].rstrip("/")
        url = urlsplit(endpoint)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "AWS_ENDPOINT_URL_S3 deve ser um endpoint HTTPS sem credenciais ou parâmetros"
            )
        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name=config["AWS_REGION"],
            aws_access_key_id=config["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=config["AWS_SECRET_ACCESS_KEY"],
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"mode": "standard", "total_max_attempts": 4},
                connect_timeout=10,
                read_timeout=60,
            ),
        )
        if not bucket:
            try:
                resposta = client.list_buckets()
            except ClientError as exc:
                raise ValueError(
                    "Configure QD_STORAGE_BUCKET para evitar a descoberta de buckets"
                ) from exc
            buckets = resposta.get("Buckets", [])
            if len(buckets) != 1 or resposta.get("ContinuationToken"):
                raise ValueError("Configure QD_STORAGE_BUCKET com o nome do bucket de destino")
            bucket = buckets[0]["Name"]
        return cls(client, endpoint, bucket)

    @property
    def destino(self) -> tuple[str, str]:
        """Retorna os campos que identificam o destino confirmado no Neon.

        Os campos são comparados às referências no Neon antes de uma operação de leitura.

        Returns:
            Par com endpoint e nome do bucket.
        """
        return self.endpoint, self.bucket

    def baixar(self, row: Registro) -> bytes:
        """Lê um PDF confirmado do destino configurado e confere seu SHA-256.

        Valida o endpoint e o bucket antes da leitura. Divergência no conteúdo produz
        ValueError.

        Args:
            row: Metadados da edição com a referência confirmada do objeto e o SHA-256
                original.

        Returns:
            Bytes completos do PDF, após conferir tamanho e hash.
        """
        if not copia_confirmada(row):
            raise ValueError("Esta edição não tem uma cópia confirmada do PDF atual.")
        if (row["pdf_storage_endpoint"], row["pdf_storage_bucket"]) != self.destino:
            raise ValueError("O PDF pertence a outro endpoint ou bucket. Confira a configuração.")
        resposta = self.client.get_object(Bucket=self.bucket, Key=row["pdf_storage_key"])
        with closing(resposta["Body"]) as corpo:
            tamanho = resposta["ContentLength"]
            if not 0 < tamanho <= MAX_FILE:
                raise ValueError("Tamanho do PDF fora do limite do acervo.")
            dados: bytes = corpo.read(tamanho + 1)
        if len(dados) != tamanho or hashlib.sha256(dados).hexdigest() != row["original_sha256"]:
            raise ValueError("O arquivo recebido diverge do PDF registrado no Neon.")
        return dados

    def enviar(self, path: Path, checksum: str) -> str:
        """Confere o arquivo local e reaproveita objetos idênticos em retentativas.

        Usa uma chave derivada do hash para permitir repetir a operação.

        Args:
            path: PDF local que será lido e enviado.
            checksum: SHA-256 esperado, em hexadecimal minúsculo.

        Returns:
            Chave S3 após upload bem-sucedido ou confirmação de objeto compatível.

        Raises:
            ValueError: Hash local inválido ou objeto remoto com metadados divergentes.
            OSError: Falha ao abrir ou ler o PDF.
            ClientError: A consulta ou gravação no bucket foi rejeitada.
            BotoCoreError: Falha de transporte ou configuração do cliente S3.
        """
        if not re.fullmatch(r"[0-9a-f]{64}", checksum or ""):
            raise ValueError("SHA-256 inválido para o PDF")
        key = f"querido-diario/pdf/{checksum[:2]}/{checksum}.pdf"
        with path.open("rb") as arquivo:
            if hashlib.file_digest(arquivo, "sha256").hexdigest() != checksum:
                raise ValueError("O PDF local não corresponde ao SHA-256 registrado")
            tamanho = os.fstat(arquivo.fileno()).st_size
            arquivo.seek(0)
            try:
                remoto = self.client.head_object(Bucket=self.bucket, Key=key)
            except ClientError as exc:
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status != 404:
                    raise
            else:
                if (
                    remoto["ContentLength"] != tamanho
                    or remoto.get("Metadata", {}).get("sha256") != checksum
                ):
                    raise ValueError(
                        "O objeto existente tem tamanho ou SHA-256 diferente do PDF local"
                    )
                return key
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=arquivo,
                ContentLength=tamanho,
                ContentType="application/pdf",
                Metadata={"sha256": checksum},
            )
        return key


def enviar_edicao(db: Conexao, storage: StoragePDF, raiz: Path, edicao_id: str) -> bool:
    """Confirma o upload após sucesso. Falhas deixam a edição disponível para reenvio.

    A confirmação no banco é posterior à validação do arquivo e ao sucesso no armazenamento.

    Args:
        db: Conexão que lê a referência e confirma o destino.
        storage: Cliente de Object Storage já configurado.
        raiz: Diretório raiz dos PDFs locais.
        edicao_id: ID da edição escolhida para envio.

    Returns:
        True se a cópia foi confirmada. False quando não houve PDF elegível para enviar.
    """
    try:
        with banco.exclusivo(db, "edicao:" + edicao_id):
            row = banco.pdf_para_envio(db, edicao_id)
            if not row or not row["pdf_disponivel"]:
                return False
            endpoint, bucket = storage.destino
            if (
                row["pdf_storage_endpoint"] == endpoint
                and row["pdf_storage_bucket"] == bucket
                and row["pdf_storage_key"]
                and row["pdf_storage_sha256"] == row["original_sha256"]
            ):
                return True
            if not row["original_caminho"]:
                raise ValueError("A edição não tem caminho local para o PDF")
            raiz = raiz.resolve()
            path = (raiz / row["original_caminho"]).resolve()
            if not path.is_relative_to(raiz):
                raise ValueError("Caminho do PDF fora do acervo")
            key = storage.enviar(path, row["original_sha256"])
            banco.confirmar_pdf(db, edicao_id, endpoint, bucket, key, row["original_sha256"])
            return True
    except (BotoCoreError, ClientError, OSError, ValueError, RuntimeError) as exc:
        codigo = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
        LOG.error(
            "PDF da edição %s não enviado ao bucket (%s).", edicao_id, codigo or type(exc).__name__
        )
        return False
