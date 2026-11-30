"""Painel local de coleta do Querido Diário, usando a CLI como executora."""

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

import psycopg
import streamlit as st
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

from querido_diario import banco
from querido_diario.capitais import CAPITAIS, rotulo_municipio
from querido_diario.storage import StoragePDF, copia_confirmada
from querido_diario.tipos import Registro

type EstadoExecucao = tuple[str, int | None, bool, Registro, str]

ROOT = Path(__file__).resolve().parent
# Não resolva o symlink: o caminho em .venv identifica o ambiente virtual.
PIPELINE_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DATE_ZONE = ZoneInfo("America/Sao_Paulo")
MAX_MANIFEST = 5 * 1024 * 1024


class Execucao:
    """Executa uma tarefa por vez e mantém o último relatório durante a sessão do servidor."""

    def __init__(self) -> None:
        """Cria a pasta temporária e o bloqueio compartilhado pelo servidor."""
        self.lock = Lock()
        self.pasta = tempfile.TemporaryDirectory(prefix="qd-painel-")
        self.raiz = Path(self.pasta.name)
        self.processo: subprocess.Popen[bytes] | None = None
        self.titulo = ""
        self.cancelada = False

    def iniciar(self, titulo: str, argumentos: list[str], manifesto: bytes | None = None) -> None:
        """Inicia a CLI sem shell, com a mesma configuração usada no terminal."""
        with self.lock:
            if self.processo and self.processo.poll() is None:
                raise ValueError("Já existe uma tarefa em execução.")
            if manifesto is not None:
                path = self.raiz / "manifesto.json"
                path.write_bytes(manifesto)
                argumentos = [*argumentos, "--manifesto", str(path)]
            python = PIPELINE_PYTHON if PIPELINE_PYTHON.is_file() else sys.executable
            with (
                (self.raiz / "resultado").open("wb") as saida,
                (self.raiz / "log").open("wb") as log,
            ):
                self.processo = subprocess.Popen(
                    [str(python), "-E", "-u", "-m", "querido_diario", *argumentos],
                    cwd=ROOT,
                    stdout=saida,
                    stderr=log,
                    env={**os.environ, "QD_LOG_LEVEL": "INFO", "QD_ORIGEM_EXECUCAO": "streamlit"},
                )
            self.titulo = titulo
            self.cancelada = False

    def cancelar(self) -> None:
        """Interrompe o processo e deixa os dados já confirmados disponíveis."""
        with self.lock:
            if self.processo and self.processo.poll() is None:
                try:
                    self.processo.terminate()
                except ProcessLookupError:
                    return
                self.cancelada = True

    def estado(self) -> EstadoExecucao | None:
        """Retorna status, resumo JSON e o fim do log, sem carregar logs grandes."""
        with self.lock:
            if self.processo is None:
                return None
            codigo = self.processo.poll()
            with (self.raiz / "log").open("rb") as log:
                log.seek(max(0, os.fstat(log.fileno()).st_size - 16000))
                mensagens = log.read().decode("utf-8", errors="replace")
            resumo: Registro = {}
            if codigo is not None:
                bruto = (self.raiz / "resultado").read_text(encoding="utf-8", errors="replace")
                try:
                    dados = json.loads(bruto)
                    if isinstance(dados, dict):
                        resumo = dados
                except ValueError:
                    pass
            return self.titulo, codigo, self.cancelada, resumo, mensagens


@st.cache_resource
def executor() -> Execucao:
    """Compartilha a execução entre abas do mesmo servidor local."""
    return Execucao()


def codigos(entrada: str, obrigatorio: bool) -> list[str]:
    """Aceita códigos IBGE separados por espaço, vírgula ou quebra de linha."""
    itens = list(dict.fromkeys(re.findall(r"[^\s,]+", entrada)))
    if obrigatorio and not itens:
        raise ValueError("Informe pelo menos um código IBGE.")
    if any(not re.fullmatch(r"[0-9]{7}", item) for item in itens):
        raise ValueError("Cada código IBGE deve ter sete dígitos.")
    return itens


def datas(inicio: date | None, fim: date | None) -> list[str]:
    """Converte datas opcionais para argumentos e valida a ordem do período."""
    if inicio and fim and inicio > fim:
        raise ValueError("A data inicial deve ser anterior ou igual à final.")
    return [
        item
        for nome, valor in (("--inicio", inicio), ("--fim", fim))
        if valor
        for item in (nome, valor.isoformat())
    ]


def coleta(painel: Execucao, em_execucao: bool) -> None:
    """Oferece coleta por municípios e datas ou por manifesto JSON."""
    origem = st.radio("Origem", ["Municípios e período", "Manifesto JSON"], horizontal=True)
    hoje = datetime.now(DATE_ZONE).date()
    with st.form("coleta", enter_to_submit=False):
        if origem == "Municípios e período":
            capitais = st.multiselect(
                "Capitais",
                options=list(CAPITAIS),
                format_func=rotulo_municipio,
                placeholder="Busque pelo nome ou código IBGE",
            )
            municipios = st.text_input(
                "Outros códigos IBGE (opcional)",
                placeholder="Ex.: 3509502",
            )
            esquerda, direita = st.columns(2)
            inicio = esquerda.date_input(
                "Data inicial", hoje - timedelta(days=6), format="DD/MM/YYYY"
            )
            fim = direita.date_input("Data final", hoje, format="DD/MM/YYYY")
            arquivo = None
        else:
            arquivo = st.file_uploader("Manifesto com a lista de edições", type=["json"])
        storage = st.checkbox("Enviar PDFs ao bucket configurado", value=True)
        docling = st.checkbox("Extrair texto com Docling quando o TXT estiver indisponível")
        iniciar = st.form_submit_button("Iniciar coleta", type="primary", disabled=em_execucao)
        verificar = origem == "Municípios e período" and st.form_submit_button(
            "Verificar cobertura",
            disabled=em_execucao,
        )
    if verificar:
        try:
            argumentos = ["cobertura", *datas(inicio, fim)]
            for codigo in codigos(" ".join([*capitais, municipios]), True):
                argumentos.extend(["--municipio", codigo])
            painel.iniciar("Cobertura no Querido Diário", argumentos)
        except (ValueError, OSError) as exc:
            st.error(str(exc))
        else:
            st.rerun()
    if iniciar:
        try:
            argumentos = ["sync"]
            if not storage:
                argumentos.append("--sem-storage")
            if docling:
                argumentos.append("--docling")
            manifesto = None
            if origem == "Municípios e período":
                for codigo in codigos(" ".join([*capitais, municipios]), True):
                    argumentos.extend(["--municipio", codigo])
                argumentos.extend(datas(inicio, fim))
            else:
                if arquivo is None or arquivo.size > MAX_MANIFEST:
                    raise ValueError("Selecione um manifesto JSON de até 5 MB.")
                manifesto = arquivo.getvalue()
                dados = json.loads(manifesto)
                if not isinstance(dados, dict) or not isinstance(dados.get("gazettes"), list):
                    raise ValueError("O manifesto precisa ter uma lista no campo gazettes.")
            painel.iniciar("Coleta de edições", argumentos, manifesto)
        except (ValueError, OSError) as exc:
            st.error(str(exc))
        else:
            st.rerun()


def enviar_pdfs(painel: Execucao, em_execucao: bool) -> None:
    """Permite reenviar os PDFs locais pendentes sem consultar a API de listagem."""
    st.write("Envie os PDFs já coletados que ainda aguardam uma cópia no bucket.")
    with st.form("envio", enter_to_submit=False):
        municipio = st.text_input("Código IBGE (opcional)", placeholder="Ex.: 5208707")
        esquerda, direita = st.columns(2)
        inicio = esquerda.date_input("Data inicial (opcional)", value=None, format="DD/MM/YYYY")
        fim = direita.date_input("Data final (opcional)", value=None, format="DD/MM/YYYY")
        maximo = st.number_input("Máximo de edições", min_value=1, max_value=100000, value=500)
        enviar = st.form_submit_button("Enviar PDFs", type="primary", disabled=em_execucao)
    if enviar:
        try:
            municipios = codigos(municipio, False)
            if len(municipios) > 1:
                raise ValueError("Informe um único código IBGE para filtrar o envio.")
            argumentos = ["enviar-pdfs", "--maximo", str(maximo), *datas(inicio, fim)]
            if municipios:
                argumentos.extend(["--municipio", municipios[0]])
            painel.iniciar("Envio de PDFs", argumentos)
        except (ValueError, OSError) as exc:
            st.error(str(exc))
        else:
            st.rerun()


def catalogo() -> None:
    """Lista as edições do Neon por UF e oferece o PDF escolhido para download."""
    st.subheader("Diários no Neon")
    load_dotenv(ROOT / ".env", override=False)
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        st.error("Configure DATABASE_URL para consultar os diários.")
        return
    tamanho = 25
    try:
        with banco.conectar(dsn) as db:
            contagens = banco.catalogo_por_uf(db)
            if not contagens:
                st.info("Nenhuma edição cadastrada no Neon.")
                return
            uf = st.selectbox(
                "Estado (UF)",
                [None, *contagens],
                format_func=lambda sigla: "Todos os estados"
                if sigla is None
                else sigla or "Sem UF",
            )
            total = sum(contagens.values()) if uf is None else contagens[uf]
            paginas = (total + tamanho - 1) // tamanho
            st.caption(f"{total} edições · {paginas} página(s)")
            pagina = st.number_input(
                "Página",
                min_value=1,
                max_value=paginas,
                value=1,
                key=f"catalogo_pagina_{uf}_{paginas}",
            )
            rows = banco.listar_catalogo(db, uf, pagina, tamanho)
    except psycopg.Error:
        st.error(
            "Não foi possível consultar o catálogo. Confira a conexão e as permissões no Neon."
        )
        return
    if not rows:
        st.info("O catálogo mudou. Consulte a primeira página.")
        return
    st.dataframe(
        [
            {
                "Publicação": r["publicada_em"],
                "Município": r["municipio"],
                "UF": r["uf"],
                "Número": r["numero"],
                "Extra": r["extra"],
                "PDF no storage": copia_confirmada(r),
                "Fonte": r["url_original"],
            }
            for r in rows
        ],
        hide_index=True,
        column_config={"Fonte": st.column_config.LinkColumn("Fonte", display_text="Original")},
    )
    disponiveis = {r["id"]: r for r in rows if copia_confirmada(r)}
    if not disponiveis:
        st.caption("Nenhuma edição desta página tem PDF confirmado no storage.")
        return

    def rotulo(chave: str) -> str:
        """Distingue edições da mesma data e município pelo número e pelo ID."""
        r = disponiveis[chave]
        return f"{r['publicada_em']:%d/%m/%Y} · {r['municipio']} · nº {r['numero'] or '—'} · {chave[:10]}"

    selecionado = st.selectbox("Edição para download", list(disponiveis), format_func=rotulo)
    if st.button("Preparar PDF", key=f"preparar_{selecionado}"):
        row = disponiveis[selecionado]
        try:
            storage = StoragePDF.do_ambiente(obrigatorio=True)
            if storage is None:
                raise ValueError("Configure o Object Storage para baixar o PDF.")
            with st.spinner("Lendo o PDF do storage…"):
                dados = storage.baixar(row)
        except ValueError as exc:
            st.error(str(exc))
            return
        except (ClientError, BotoCoreError, OSError):
            st.error(
                "Não foi possível ler o PDF do bucket. Confira o objeto e a permissão de leitura."
            )
            return
        nome = f"diario-{row['municipio_id']}-{row['publicada_em']}-{selecionado[:10]}.pdf"
        st.download_button(
            "Baixar PDF", dados, file_name=nome, mime="application/pdf", on_click="ignore"
        )


def interface() -> None:
    """Renderiza os controles e acompanha a última tarefa com atualização periódica."""
    st.set_page_config(page_title="Querido Diário · Coleta", page_icon="📄", layout="centered")
    st.image(ROOT / "assets" / "banner.png", width="stretch", alt="")
    st.title("Querido Diário")
    st.caption("Coleta e consulta de diários municipais")
    acao = st.radio(
        "Operação",
        ["Coletar edições", "Enviar PDFs pendentes", "Histórico", "Diários no Neon"],
        horizontal=True,
    )
    if acao == "Diários no Neon":
        catalogo()
        return
    painel = executor()

    @st.fragment(run_every=1 if (estado := painel.estado()) and estado[1] is None else None)
    def controles() -> None:
        """Atualiza formulários, status, cobertura e o log da última tarefa."""
        estado_atual = painel.estado()
        executando = bool(estado_atual and estado_atual[1] is None)
        if estado and estado[1] is None and not executando:
            st.rerun()
        if acao == "Coletar edições":
            coleta(painel, executando)
        elif acao == "Histórico":
            with st.form("historico", enter_to_submit=False):
                alvo = st.text_input("ID da execução (deixe vazio para listar as 50 mais recentes)")
                consultar = st.form_submit_button("Consultar histórico", disabled=executando)
            if consultar:
                try:
                    painel.iniciar(
                        "Histórico de execuções",
                        ["historico", *(["--id", alvo.strip()] if alvo.strip() else [])],
                    )
                except (OSError, ValueError) as exc:
                    st.error(str(exc))
                else:
                    st.rerun()
        else:
            enviar_pdfs(painel, executando)
        if not estado_atual:
            return
        titulo, codigo, cancelada, resumo, log = estado_atual
        st.divider()
        st.subheader(titulo)
        if codigo is None:
            st.info("Em andamento…" if not cancelada else "Interrompendo…")
            if st.button("Interromper execução", disabled=cancelada):
                painel.cancelar()
                st.rerun()
        elif cancelada:
            st.warning("Execução interrompida. Os dados já confirmados foram preservados.")
        elif codigo == 0:
            st.success("Execução concluída.")
        elif resumo:
            st.warning("Execução concluída com falhas. Consulte o registro abaixo.")
        else:
            st.error("A execução falhou antes de gerar um resumo.")
        if identificador := resumo.get("execucao_id"):
            st.text(f"ID da execução: {identificador}")
        if "execucoes" in resumo:
            if resumo["execucoes"]:
                st.dataframe(resumo["execucoes"], hide_index=True)
            else:
                st.info("Nenhuma execução registrada.")
        if "execucao" in resumo:
            st.json(resumo["execucao"], expanded=True)
            st.dataframe(resumo["eventos"], hide_index=True)
        if "cobertura" in resumo:
            inicio = resumo["inicio"]
            st.caption(
                f"Período consultado: {inicio} a {resumo['fim']}. "
                "As datas refletem o acervo do Querido Diário."
            )
            for row in resumo["cobertura"]:
                st.markdown(f"**{rotulo_municipio(row['municipio_id'])}**")
                ultima = row["ultima_publicacao"]
                registros = row["registros"]
                if ultima:
                    st.write(f"Última publicação no acervo: {ultima}")
                elif not any(erro.startswith("última publicação") for erro in row["erros"]):
                    st.write("Nenhuma edição encontrada no acervo.")
                if registros is not None:
                    st.write(f"Registros no período: {registros}")
                    if registros == 0 and ultima and ultima < inicio:
                        st.warning("A última edição no acervo é anterior ao período selecionado.")
                for erro in row["erros"]:
                    st.error(erro)
        indicadores = [
            ("edicoes", "Edições"),
            ("pdfs", "PDFs locais"),
            ("textos", "Textos"),
            ("pdfs_no_storage", "PDFs no bucket"),
            ("falhas", "Falhas"),
        ]
        visiveis = [(chave, label) for chave, label in indicadores if chave in resumo]
        if visiveis:
            for coluna, (chave, label) in zip(st.columns(len(visiveis)), visiveis, strict=True):
                coluna.metric(label, resumo[chave])
            with st.expander("Resumo completo"):
                st.json(resumo)
        with st.expander("Registro da execução", expanded=executando or bool(codigo)):
            if log:
                st.code(log, language=None)
            else:
                st.caption("Nenhuma mensagem registrada.")

    controles()


if __name__ == "__main__":
    interface()
