"""Painel local de operações, catálogo e perguntas do Querido Diário."""

import asyncio
import logging
import os
import re
from collections import deque
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event, Lock, Thread, get_ident
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
import streamlit as st
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

from querido_diario import banco, historico, historico_agente, perguntas_conteudo
from querido_diario import operacoes as pipeline
from querido_diario.capitais import CAPITAIS, rotulo_municipio
from querido_diario.fonte import MAX_MANIFEST, ler_manifesto
from querido_diario.storage import StoragePDF, copia_confirmada
from querido_diario.tipos import Conexao, Recorte, Registro
from tools import agente_edicoes

type Situacao = Literal["concluida", "com_falhas", "falhou", "interrompida"]
type EstadoExecucao = tuple[str, Situacao | None, bool, Registro, str]
type TarefaPainel = Callable[[Event], Mapping[str, object]]

ROOT = Path(__file__).resolve().parent
DATE_ZONE = ZoneInfo("America/Sao_Paulo")


class _LogExecucao(logging.Handler):
    """Guarda as mensagens recentes da thread que executa a tarefa."""

    def __init__(self) -> None:
        """Restringe o buffer à thread atual."""
        super().__init__()
        self.thread_id = get_ident()
        self.mensagens: deque[str] = deque(maxlen=100)
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        """Adiciona ao buffer somente mensagens da operação atual."""
        if record.thread == self.thread_id:
            self.mensagens.append(self.format(record)[-2000:])

    def texto(self) -> str:
        """Copia o fim do registro enquanto o pipeline pode estar escrevendo."""
        self.acquire()
        try:
            return "\n".join(self.mensagens)[-16000:]
        finally:
            self.release()


class Execucao:
    """Executa uma tarefa por vez e conserva o último resultado no servidor local."""

    def __init__(self) -> None:
        """Inicializa o estado compartilhado entre as abas."""
        self.lock = Lock()
        self.titulo = ""
        self.situacao: Situacao | None = None
        self.cancelamento = Event()
        self.resumo: Registro = {}
        self.log: _LogExecucao | None = None

    def iniciar(self, titulo: str, tarefa: TarefaPainel) -> None:
        """Inicia uma função em segundo plano e rejeita uma execução concorrente."""
        with self.lock:
            if self.titulo and self.situacao is None:
                raise ValueError("Já existe uma tarefa em execução.")
            self.titulo = titulo
            self.situacao = None
            self.cancelamento = Event()
            self.resumo = {}
            self.log = None
            worker = Thread(target=self._executar, args=(tarefa,), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self.situacao = "falhou"
                raise ValueError("Não foi possível iniciar a tarefa.") from None

    def _executar(self, tarefa: TarefaPainel) -> None:
        """Executa a função, coleta diagnósticos e publica seu desfecho."""
        logger = logging.getLogger("querido_diario")
        log = _LogExecucao()
        with self.lock:
            self.log = log
        logger.addHandler(log)
        resumo: Registro = {}
        situacao: Situacao = "falhou"
        try:
            pipeline.verificar_cancelamento(self.cancelamento)
            resumo = dict(tarefa(self.cancelamento))
            situacao = "com_falhas" if resumo.get("falhas") else "concluida"
        except KeyboardInterrupt:
            situacao = "interrompida"
            logger.warning("Execução interrompida.")
        except psycopg.Error as exc:
            logger.error(
                "Falha no Postgres (%s). Confira a conexão e as permissões.",
                exc.sqlstate or type(exc).__name__,
            )
        except ValueError as exc:
            logger.error("%s", exc)
        except Exception as exc:
            logger.error(
                "Falha na execução (%s). Confira a configuração dos serviços.",
                type(exc).__name__,
            )
        finally:
            logger.removeHandler(log)
            with self.lock:
                self.resumo = resumo
                self.situacao = situacao

    def cancelar(self) -> None:
        """Solicita cancelamento no próximo ponto seguro da tarefa."""
        with self.lock:
            if self.titulo and self.situacao is None:
                self.cancelamento.set()

    def estado(self) -> EstadoExecucao | None:
        """Retorna uma cópia do estado, do resumo e das mensagens recentes."""
        with self.lock:
            if not self.titulo:
                return None
            return (
                self.titulo,
                self.situacao,
                self.cancelamento.is_set(),
                self.resumo.copy(),
                self.log.texto() if self.log else "",
            )


def _com_banco(tarefa: Callable[[Conexao], Mapping[str, object]]) -> Mapping[str, object]:
    """Abre e fecha uma conexão no próprio contexto de execução da tarefa."""
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise ValueError("Configure DATABASE_URL para acessar o Neon.")
    with banco.conectar(dsn) as db:
        return tarefa(db)


@st.cache_resource
def executor() -> Execucao:
    """Compartilha a execução entre abas do mesmo servidor local.

    O recurso é compartilhado no processo do servidor e evita iniciar tarefas concorrentes
    entre sessões.

    Returns:
        A instância de Execucao mantida pelo cache do Streamlit.
    """
    logging.getLogger("querido_diario").setLevel(logging.INFO)
    return Execucao()


def codigos(entrada: str, obrigatorio: bool) -> list[str]:
    """Aceita códigos IBGE separados por espaço, vírgula ou quebra de linha.

    Valores malformados ou ausência de código obrigatório levantam ValueError.

    Args:
        entrada: Texto com os códigos digitados ou selecionados.
        obrigatorio: Indica se pelo menos um código precisa ser informado.

    Returns:
        Códigos IBGE de sete dígitos, sem duplicatas e na ordem de entrada.
    """
    itens = list(dict.fromkeys(re.findall(r"[^\s,]+", entrada)))
    if obrigatorio and not itens:
        raise ValueError("Informe pelo menos um código IBGE.")
    if any(not re.fullmatch(r"[0-9]{7}", item) for item in itens):
        raise ValueError("Cada código IBGE deve ter sete dígitos.")
    return itens


def coleta(painel: Execucao, em_execucao: bool) -> None:
    """Oferece coleta por municípios e datas ou por manifesto JSON.

    A coleta usa recorte ou manifesto. A verificação de cobertura passa pela fonte pública.

    Args:
        painel: Controlador que dispara a operação e guarda seu estado.
        em_execucao: Indica se já existe uma operação em andamento.

    Returns:
        None. Renderiza o formulário e encaminha as ações ao pipeline.
    """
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
                help="Digite códigos municipais de sete dígitos separados por vírgula ou espaço.",
            )
            esquerda, direita = st.columns(2)
            inicio = esquerda.date_input(
                "Data inicial", hoje - timedelta(days=6), format="DD/MM/YYYY"
            )
            fim = direita.date_input("Data final", hoje, format="DD/MM/YYYY")
            arquivo = None
        else:
            arquivo = st.file_uploader(
                "Manifesto com a lista de edições",
                type=["json"],
                help="Use um arquivo JSON de até 5 MB com a lista de edições no campo `gazettes`.",
            )
        storage = st.checkbox("Enviar PDFs ao bucket configurado", value=True)
        docling = st.checkbox("Extrair texto com Docling quando o TXT estiver indisponível")
        iniciar = st.form_submit_button("Iniciar coleta", type="primary", disabled=em_execucao)
        verificar = origem == "Municípios e período" and st.form_submit_button(
            "Verificar cobertura",
            disabled=em_execucao,
            help="Verifica a disponibilidade na API pública do Querido Diário sem coletar edições.",
        )
    if verificar:
        try:
            pipeline.validar_periodo(inicio, fim)
            municipios_cobertura = codigos(" ".join([*capitais, municipios]), True)
            painel.iniciar(
                "Cobertura no Querido Diário",
                lambda cancelar: pipeline.cobertura(
                    municipios_cobertura, inicio, fim, cancelamento=cancelar
                ),
            )
        except (ValueError, OSError) as exc:
            st.error(str(exc))
        else:
            st.rerun()
    if iniciar:
        try:
            manifesto = None
            selecionados: list[str] = []
            inicio_coleta: date | None = None
            fim_coleta: date | None = None
            if origem == "Municípios e período":
                selecionados = codigos(" ".join([*capitais, municipios]), True)
                pipeline.validar_periodo(inicio, fim)
                inicio_coleta, fim_coleta = inicio, fim
            else:
                if arquivo is None or arquivo.size > MAX_MANIFEST:
                    raise ValueError("Selecione um manifesto JSON de até 5 MB.")
                manifesto = arquivo.getvalue()
                ler_manifesto(manifesto)
            painel.iniciar(
                "Coleta de edições",
                lambda cancelar: _com_banco(
                    lambda db: pipeline.coletar(
                        db,
                        municipios=selecionados,
                        manifesto=manifesto,
                        inicio=inicio_coleta,
                        fim=fim_coleta,
                        sem_storage=not storage,
                        docling=docling,
                        origem="streamlit",
                        cancelamento=cancelar,
                    )
                ),
            )
        except (ValueError, OSError) as exc:
            st.error(str(exc))
        else:
            st.rerun()


def enviar_pdfs(painel: Execucao, em_execucao: bool) -> None:
    """Permite reenviar os PDFs locais pendentes sem consultar a API de listagem.

    O recorte é opcional. O pipeline lê o acervo local e registra o resultado da tentativa.

    Args:
        painel: Controlador que dispara a operação de envio.
        em_execucao: Indica se os botões devem ficar desabilitados.

    Returns:
        None. Renderiza o formulário e solicita o envio quando confirmado.
    """
    st.write("Envie os PDFs já coletados que ainda aguardam uma cópia no bucket.")
    with st.form("envio", enter_to_submit=False):
        municipio = st.text_input(
            "Código IBGE (opcional)",
            placeholder="Ex.: 5208707",
            help="Digite um código municipal de sete dígitos ou deixe em branco para incluir todos.",
        )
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
            pipeline.validar_periodo(inicio, fim)
            painel.iniciar(
                "Envio de PDFs",
                lambda cancelar: _com_banco(
                    lambda db: pipeline.enviar_pdfs(
                        db,
                        municipio=municipios[0] if municipios else None,
                        inicio=inicio,
                        fim=fim,
                        maximo=maximo,
                        origem="streamlit",
                        cancelamento=cancelar,
                    )
                ),
            )
        except (ValueError, OSError) as exc:
            st.error(str(exc))
        else:
            st.rerun()


def catalogo() -> None:
    """Lista as edições do Neon por UF e oferece o PDF escolhido para download.

    Lê o DATABASE_URL, pagina por UF e usa o Object Storage apenas se houver solicitação de
    download.

    Returns:
        None. Renderiza a página do catálogo e a opção de baixar um PDF confirmado.
    """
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
                help="A opção Sem UF reúne as edições cadastradas sem sigla de estado.",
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
        """Distingue edições da mesma data e município pelo número e pelo ID.

        A data é formatada para exibição em português.

        Args:
            chave: ID de uma edição disponível para download na página atual.

        Returns:
            Rótulo com data, município, número e prefixo do ID.
        """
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


type EstadoTurno = Literal["respondida", "recusada", "falhou"]
type TurnoEdicoes = tuple[str, str, EstadoTurno | bool]
type ConsultaPendente = tuple[
    historico_agente.InteracaoAgente, list[agente_edicoes.MensagemEdicoes], str
]
CHAVE_CONSULTA_PENDENTE = "edicoes_consulta_pendente"
DIAGNOSTICOS_HISTORICO = {
    "25006": "A conexão PostgreSQL está em modo somente leitura.",
    "28P01": "O PostgreSQL rejeitou as credenciais da conexão de gravação.",
    "28000": "O PostgreSQL rejeitou a autenticação da conexão de gravação.",
    "3D000": "O banco indicado na conexão de gravação não foi encontrado.",
    "3F000": "O esquema de histórico não existe no banco selecionado.",
    "42501": "O usuário PostgreSQL da conexão de gravação não tem acesso ao histórico.",
    "42P01": "A tabela de histórico não existe no banco selecionado.",
    "42703": "A tabela de histórico tem uma estrutura diferente da esperada pelo painel.",
}


def _salvar_interacao(interacao: historico_agente.InteracaoAgente) -> None:
    """Persiste o histórico e informa falhas de gravação sem expor dados de conexão.

    Args:
        interacao: Estado atual da pergunta, mantido na sessão mesmo se a gravação falhar.
    """
    try:
        historico_agente.salvar_interacao(interacao)
    except ValueError:
        codigo = "configuração ausente"
        detalhe = "Configure a conexão de gravação em NEON_HISTORICO_DATABASE_URL ou DATABASE_URL."
    except psycopg.Error as erro:
        codigo = erro.sqlstate or "sem SQLSTATE"
        if erro.sqlstate:
            detalhe = DIAGNOSTICOS_HISTORICO.get(
                codigo, f"O PostgreSQL retornou o código {codigo}."
            )
        else:
            detalhe = "Verifique a URL, as credenciais e o acesso à conexão PostgreSQL de gravação."
    else:
        return

    logging.getLogger(__name__).warning(
        "Falha no histórico do agente (id=%s, estado=%s, diagnóstico=%s). %s",
        interacao.id,
        interacao.status,
        codigo,
        detalhe,
    )
    st.warning(f"O histórico desta interação não pôde ser gravado no Neon. {detalhe}")


def _exibir_resposta(resposta: str, estado: EstadoTurno | bool) -> None:
    """Apresenta a resposta, a recusa ou o erro na mensagem do assistente."""
    with st.chat_message("assistant"):
        if estado == "falhou" or estado is True:
            st.error(resposta)
        elif estado == "recusada":
            st.info(resposta)
        else:
            st.markdown(resposta)


def _concluir_interacao(
    interacao: historico_agente.InteracaoAgente,
    conversas: list[TurnoEdicoes],
    resposta: str,
    estado: EstadoTurno,
) -> None:
    """Registra o desfecho e atualiza a conversa para exibição nos próximos ciclos."""
    interacao.resposta = resposta
    interacao.status = estado
    conversas.append((interacao.pergunta, resposta, estado))
    _salvar_interacao(interacao)


def _revisar_consulta(pendente: ConsultaPendente, conversas: list[TurnoEdicoes]) -> bool:
    """Aguarda a decisão e executa uma vez a consulta aprovada na sessão.

    Returns:
        True quando já houve uma decisão. False quando a revisão segue pendente.
    """
    interacao, mensagens, sql = pendente
    revisao = st.empty()
    with st.chat_message("user"):
        st.text(interacao.pergunta)
    with revisao.container():
        st.markdown("**Revise a consulta**")
        st.code(sql, language="sql")
        executar = st.button("Executar consulta", type="primary", key="edicoes_aprovar_sql")
        cancelar = st.button("Cancelar consulta", key="edicoes_recusar_sql")
    if not (executar or cancelar):
        return False

    st.session_state.pop(CHAVE_CONSULTA_PENDENTE, None)
    revisao.empty()
    estado: EstadoTurno
    if cancelar:
        resposta, estado = "Consulta cancelada.", "recusada"
    else:
        try:
            with st.spinner("Consultando as edições…"):
                resultado = asyncio.run(
                    agente_edicoes.responder_sql_aprovado(
                        mensagens, interacao.modelo, sql, interacao.sql_executados.append
                    )
                )
        except agente_edicoes.ErroAgenteEdicoes as erro:
            resposta, estado = str(erro), "falhou"
        else:
            resposta, estado = resultado.resposta, "respondida"
            with st.expander("Resultado da consulta"):
                if resultado.linhas:
                    st.dataframe(resultado.linhas, hide_index=True)
                else:
                    st.info("Nenhuma linha no recorte.")
                if resultado.truncado:
                    st.caption("Exibindo as primeiras 50 linhas.")
    _exibir_resposta(resposta, estado)
    _concluir_interacao(interacao, conversas, resposta, estado)
    return True


def conversa_edicoes() -> None:
    """Renderiza as perguntas, o histórico da sessão e a revisão de SQL exploratório."""
    st.caption(
        "Consulte datas, municípios e links do catálogo. Perguntas e respostas são "
        "registradas para avaliação do agente."
    )
    conversas: list[TurnoEdicoes] = st.session_state.setdefault("conversa_edicoes", [])
    pendente: ConsultaPendente | None = st.session_state.get(CHAVE_CONSULTA_PENDENTE)
    if (conversas or pendente is not None) and st.button(
        "Nova conversa", key="edicoes_nova_conversa"
    ):
        if pendente is not None:
            st.session_state.pop(CHAVE_CONSULTA_PENDENTE, None)
            _concluir_interacao(pendente[0], conversas, "Consulta cancelada.", "recusada")
        conversas.clear()
        pendente = None

    historico = st.container()
    with historico:
        for pergunta, resposta, estado in conversas:
            with st.chat_message("user"):
                st.text(pergunta)
            _exibir_resposta(resposta, estado)
        if pendente is not None and not _revisar_consulta(pendente, conversas):
            return

    with st.form("edicoes_pergunta", clear_on_submit=True, enter_to_submit=False):
        entrada = st.text_area(
            "Sua pergunta",
            placeholder="Quantos diários existem para Goiânia?",
            max_chars=1500,
        )
        direta, exploratoria = st.columns(2)
        with direta:
            enviar = st.form_submit_button("Perguntar", type="primary", width="stretch")
            st.markdown(
                "Use para contar ou listar edições e municípios. "
                "A resposta aparece direto na conversa.\n\n"
                "**Exemplo:** Quantos municípios existem no acervo?"
            )
        with exploratoria:
            explorar = st.form_submit_button("Explorar com SQL", width="stretch")
            st.markdown(
                "Use para comparar períodos ou agrupar resultados. "
                "Você revisa e aprova o SQL antes da execução.\n\n"
                "**Exemplo:** Em quais meses de 2026 Goiânia teve mais edições?",
                help=(
                    "Text-to-SQL transforma sua pergunta em uma consulta SQL para buscar "
                    "dados no catálogo de edições. O agente prepara a consulta, você "
                    "revisa e aprova, e o painel usa os resultados para responder."
                ),
            )
    if not (enviar or explorar):
        return
    pergunta = entrada.strip()
    if not pergunta:
        st.info("Digite uma pergunta sobre as edições cadastradas.")
        return

    mensagens: list[agente_edicoes.MensagemEdicoes] = []
    for anterior, resposta_anterior, estado in conversas[-6:]:
        if estado == "respondida" or estado is False:
            mensagens.extend(
                [
                    {"role": "user", "content": anterior},
                    {"role": "assistant", "content": resposta_anterior},
                ]
            )
    mensagens.append({"role": "user", "content": pergunta})
    interacao = historico_agente.InteracaoAgente(
        pergunta,
        agente_edicoes.nome_modelo_edicoes(),
        datetime.now(DATE_ZONE),
        "text_to_sql" if explorar else "predefinido",
    )
    with historico:
        with st.chat_message("user"):
            st.text(pergunta)
        estado_final: EstadoTurno
        try:
            if explorar:
                with st.spinner("Preparando SQL para revisão…"):
                    sql = asyncio.run(
                        agente_edicoes.propor_sql_edicoes(
                            mensagens,
                            interacao.criada_em.date(),
                            interacao.modelo,
                            interacao.registrar_proposta,
                        )
                    )
                st.session_state[CHAVE_CONSULTA_PENDENTE] = (interacao, mensagens, sql)
                _salvar_interacao(interacao)
                st.rerun()
            with st.spinner("Consultando as edições…"):
                resposta = asyncio.run(
                    agente_edicoes.responder_edicoes(
                        mensagens,
                        interacao.criada_em.date(),
                        modelo=interacao.modelo,
                        registrar_sql=interacao.sql_executados.append,
                    )
                )
        except agente_edicoes.ErroAgenteEdicoes as erro:
            resposta, estado_final = str(erro), "falhou"
        else:
            estado_final = "respondida"
        _exibir_resposta(resposta, estado_final)
        _concluir_interacao(interacao, conversas, resposta, estado_final)


type TurnoConteudo = tuple[str, Recorte, str, list[perguntas_conteudo.EvidenciaCitada], bool]


def _exibir_turno_conteudo(turno: TurnoConteudo) -> None:
    """Mostra a resposta e suas fontes como texto e links provenientes do acervo."""
    pergunta, recorte, mensagem, citacoes, falhou = turno
    with st.chat_message("user"):
        st.text(pergunta)
        st.caption(
            f"{rotulo_municipio(recorte['municipio'] or '')} · "
            f"{recorte['inicio']:%d/%m/%Y} a {recorte['fim']:%d/%m/%Y}"
        )
    with st.chat_message("assistant"):
        if falhou:
            st.error(mensagem)
        elif mensagem:
            st.info(mensagem)
        for citacao in citacoes:
            st.text(citacao.afirmacao)
            with st.expander(f"Fonte · {citacao.edicao}"):
                st.text(citacao.excerto)
                st.link_button("Abrir edição original", citacao.url_original)


def conversa_conteudo() -> None:
    """Pesquisa textos do acervo em um recorte explícito e mantém a conversa na sessão."""
    conversas: list[TurnoConteudo] = st.session_state.setdefault("conversa_conteudo", [])
    if conversas and st.button("Nova conversa", key="conteudo_nova_conversa"):
        conversas.clear()
    for turno in conversas:
        _exibir_turno_conteudo(turno)

    with st.form("conteudo_pergunta", enter_to_submit=False):
        pergunta = st.text_area(
            "Sua pergunta sobre o conteúdo",
            placeholder="Quais atos sobre contratação de limpeza foram publicados?",
            max_chars=1500,
        ).strip()
        municipio = st.selectbox(
            "Capital", list(CAPITAIS), index=None, format_func=rotulo_municipio
        )
        manual = st.text_input("Outro município (código IBGE)", max_chars=7).strip()
        esquerda, direita = st.columns(2)
        inicio = esquerda.date_input("Data inicial", value=None, format="DD/MM/YYYY")
        fim = direita.date_input("Data final", value=None, format="DD/MM/YYYY")
        enviar = st.form_submit_button("Perguntar sobre o conteúdo", type="primary")
    if not enviar:
        return
    codigo = manual or municipio
    if not pergunta or not codigo or not re.fullmatch(r"[0-9]{7}", codigo):
        st.info("Informe a pergunta e selecione uma capital ou digite um código IBGE válido.")
        return
    if inicio is None or fim is None or inicio > fim:
        st.info("Informe as datas inicial e final em ordem cronológica.")
        return

    recorte = banco.filtros(codigo, inicio, fim)
    modelo = agente_edicoes.nome_modelo_edicoes()
    interacao = historico_agente.InteracaoAgente(
        pergunta, modelo, datetime.now(DATE_ZONE), "conteudo", recorte=recorte
    )
    try:
        with st.spinner("Pesquisando o conteúdo dos diários…"):
            mensagem, citacoes = perguntas_conteudo.responder(pergunta, recorte, modelo)
    except perguntas_conteudo.ErroConteudo as erro:
        mensagem, citacoes = str(erro), []
        interacao.status = "falhou"
    else:
        interacao.status = "respondida"

    turno = (pergunta, recorte, mensagem, citacoes, interacao.status == "falhou")
    conversas.append(turno)
    _exibir_turno_conteudo(turno)
    interacao.trechos_citados = list(dict.fromkeys(c.trecho_id for c in citacoes))
    interacao.resposta = mensagem or "\n\n".join(
        f"{c.afirmacao}\n{c.edicao} · {c.url_original}\n{c.excerto}" for c in citacoes
    )
    _salvar_interacao(interacao)


def interface() -> None:
    """Apresenta o acervo e renderiza a área selecionada no painel."""
    st.set_page_config(page_title="Querido Diário", page_icon="📄", layout="centered")
    st.image(ROOT / "assets" / "banner.png", width="stretch", alt="")
    st.title("Querido Diário")
    st.markdown(
        "Explore as edições de diários oficiais municipais reunidas neste projeto. "
        "Filtre por estado, acesse as publicações originais ou faça perguntas sobre o catálogo."
    )
    with st.expander("Sobre o acervo", icon="ℹ️"):
        st.markdown(
            "O acervo reúne edições da API do Querido Diário. A cobertura varia por "
            "município e período. Use o link **Original** na coluna **Fonte** para acessar "
            "a publicação. As edições com PDF confirmado também podem ser baixadas pelo painel."
        )
    load_dotenv(ROOT / ".env", override=False)
    configurar_operacoes = getattr(
        st.secrets, "QD_HABILITAR_OPERACOES", os.getenv("QD_HABILITAR_OPERACOES", "true")
    )
    habilitar_operacoes = str(configurar_operacoes).strip().lower() == "true"
    rotulos = ["🗞️ Diários Neon", "💬 Pergunte aos diários"]
    if habilitar_operacoes:
        rotulos.append("⚙️ Operações")
    aba_catalogo, aba_conversa, *abas_operacionais = st.tabs(
        rotulos, key="operacao", on_change="rerun"
    )
    if aba_catalogo.open:
        with aba_catalogo:
            catalogo()
    elif aba_conversa.open:
        with aba_conversa:
            modo = st.radio(
                "Tipo de pergunta", ["Catálogo de edições", "Conteúdo dos diários"], horizontal=True
            )
            if modo == "Conteúdo dos diários":
                conversa_conteudo()
            else:
                conversa_edicoes()
    elif abas_operacionais and abas_operacionais[0].open:
        with abas_operacionais[0]:
            operacoes()


def operacoes() -> None:
    """Mostra as rotinas operacionais e acompanha a última tarefa."""
    aba_coleta, aba_envio, aba_historico = st.tabs(
        [
            "📥 Coletar edições",
            "📤 Enviar PDFs pendentes",
            "🕘 Histórico",
        ],
        key="rotina_operacional",
        on_change="rerun",
    )
    aba_operacao = next(aba for aba in (aba_coleta, aba_envio, aba_historico) if aba.open)
    painel = executor()

    @st.fragment(run_every=1 if (estado := painel.estado()) and estado[1] is None else None)
    def controles() -> None:
        """Atualiza formulários, status, cobertura e o log da última tarefa.

        Quando uma tarefa termina, pede atualização completa para deixar de consultar seu
        estado periodicamente.

        Returns:
            None. Renderiza o formulário da aba operacional e o estado atual da tarefa.
        """
        estado_atual = painel.estado()
        executando = bool(estado_atual and estado_atual[1] is None)
        if estado and estado[1] is None and not executando:
            st.rerun()
        if aba_operacao is aba_coleta:
            coleta(painel, executando)
        elif aba_operacao is aba_historico:
            with st.form("historico", enter_to_submit=False):
                alvo = st.text_input(
                    "ID da execução (opcional)",
                    help="Cole o ID para ver os eventos ou deixe em branco para listar as últimas 50.",
                )
                consultar = st.form_submit_button("Consultar histórico", disabled=executando)
            if consultar:
                try:
                    identificador = UUID(alvo.strip()) if alvo.strip() else None
                    painel.iniciar(
                        "Histórico de execuções",
                        lambda _: _com_banco(lambda db: historico.consultar(db, identificador)),
                    )
                except (OSError, ValueError) as exc:
                    st.error(str(exc))
                else:
                    st.rerun()
        else:
            enviar_pdfs(painel, executando)
        if not estado_atual:
            return
        titulo, situacao, cancelada, resumo, log = estado_atual
        st.divider()
        st.subheader(titulo)
        if situacao is None:
            st.info("Em andamento…" if not cancelada else "Interrompendo…")
            if st.button("Interromper execução", disabled=cancelada):
                painel.cancelar()
                st.rerun()
        elif situacao == "interrompida":
            st.warning("Execução interrompida. Os dados já confirmados foram preservados.")
        elif situacao == "concluida":
            st.success("Execução concluída.")
        elif situacao == "com_falhas":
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
        with st.expander("Registro da execução", expanded=situacao != "concluida"):
            if log:
                st.code(log, language=None)
            else:
                st.caption("Nenhuma mensagem registrada.")

    with aba_operacao:
        controles()


if __name__ == "__main__":
    interface()
