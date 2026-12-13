# Querido Diário · coleta, busca e perguntas

Pipeline em Python 3.13 para guardar edições dos diários oficiais municipais,
baixar o arquivo original e o TXT quando disponíveis e pesquisar o acervo com
citações. O **Neon** guarda metadados e trechos pesquisáveis. Os arquivos ficam
no **acervo local**. Quando configurado, o **Neon Object Storage** também
recebe uma cópia dos PDFs. O **pgvector** armazena os embeddings dos trechos no Neon.
No painel Streamlit, a aba **Pergunte aos diários** responde perguntas sobre
o catálogo de edições no Neon e sobre o texto publicado, com citações
às edições de origem.

## Arquitetura

`app.py` chama funções Python para verificar cobertura, coletar edições, enviar PDFs
pendentes e consultar o histórico. **Diários Neon** lê o catálogo diretamente
do Postgres e baixa PDFs confirmados no Object Storage. **Pergunte aos diários**
usa o [fluxo do agente](#pergunte-aos-diários).

### Coleta, armazenamento e indexação

```mermaid
flowchart TD
    QD["API do Querido Diário"] -->|"Listagem de edições"| Sync["Coleta"]
    Manifesto["Manifesto JSON"] -->|"Listagem alternativa"| Sync
    QD -->|"Disponibilidade na fonte"| Cobertura["Cobertura"]
    Originais["Links dos arquivos"] -->|"Downloads"| Sync
    Sync --> Arquivos["Acervo local"]
    Sync -->|"Edições, trechos e eventos"| Neon["Neon Postgres"]
    Sync -->|"Quando configurado"| Upload["Envio de PDFs"]
    Envio["Reenvio de PDFs"] --> Upload
    Arquivos -->|"PDFs locais"| Upload
    Upload --> Bucket["Neon Object Storage"]
    Upload -->|"Confirmação e eventos"| Neon
    Neon -->|"Trechos pendentes"| Indexar["Indexação"]
    Indexar -->|"Geração de embeddings"| Embed["OpenAI"]
    Indexar -->|"Embeddings por trecho e modelo"| Neon
```

### Busca de trechos

```mermaid
flowchart TD
    Busca["Busca"] -->|"Lexical ou híbrida"| Lexical["Busca textual no Neon"]
    Busca -->|"Semântica ou híbrida"| Embedding["Embedding da consulta"]
    Embedding --> Recuperar["Distância cosseno e referências no Neon"]
    Lexical -->|"Lexical"| Resultado["Registros Python"]
    Recuperar -->|"Semântica"| Resultado
    Lexical -->|"Híbrida"| Fusao["Fusão de rankings RRF"]
    Recuperar -->|"Híbrida"| Fusao
    Fusao --> Resultado
```

## Configuração

Execute os comandos abaixo a partir da raiz do projeto.

1. Rode `uv sync --locked` para instalar as versões de `uv.lock`.
2. Configure `DATABASE_URL` no `.env` na raiz do projeto. Para a busca lexical
   e a coleta, basta essa variável com uma conta do
   Neon autorizada a criar o esquema. Prefira a URL fornecida pelo Neon com TLS.
   Variáveis exportadas no terminal têm precedência sobre o `.env`.
3. A primeira coleta ou envio de PDFs prepara o esquema `querido_diario`.
   Para preparar o esquema separadamente, abra uma sessão Python 3.13 no
   ambiente do projeto e execute:

   ```python
   import os

   from dotenv import load_dotenv

   from querido_diario import banco

   load_dotenv()
   with banco.conectar(os.environ["DATABASE_URL"]) as db:
       banco.iniciar(db)
   ```

   A inicialização pode ser repetida.
4. Para a busca semântica, configure `OPENAI_API_KEY` e siga
   [a migração e a carga de embeddings](#indexar-e-buscar).

## Painel local em Streamlit

Na raiz do projeto, instale as dependências e abra o painel:

```bash
uv sync --locked
uv run --locked python -m streamlit run app.py --server.address 127.0.0.1
```

Abra o endereço local indicado no terminal (normalmente
`http://127.0.0.1:8501`). O painel lê o `.env` da raiz do projeto.

O painel abre em **Diários Neon**, com uma apresentação do projeto e a seção
**Sobre o acervo** acima das abas. Use **Pergunte aos diários** para conversar
sobre o catálogo ou o conteúdo publicado. A aba **Operações** reúne **Coletar edições**, **Enviar PDFs
pendentes** e **Histórico**. Os ícones de ajuda ao lado dos campos explicam
como preenchê-los.

No **Streamlit Community Cloud**, adicione esta configuração no nível raiz de
**Settings → Secrets** para disponibilizar apenas as abas de consulta:

```toml
QD_HABILITAR_OPERACOES = "false"
```

O painel local habilita **Operações** por padrão. Você também pode desabilitar
a aba localmente com `QD_HABILITAR_OPERACOES=false` no `.env`.

- **Coletar edições** aceita seleção múltipla das 27 capitais por nome ou
  código IBGE, códigos manuais para outros municípios e um período. Também aceita um manifesto JSON
  de até 5 MB. Você pode habilitar Docling e o envio de PDFs ao bucket.
- **Verificar cobertura** mostra o nome da capital quando conhecido, o código IBGE e a data da última publicação
  disponível no Querido Diário e quantos registros a fonte lista no período.
  Uma consulta válida com zero registros é exibida separadamente de erros HTTP
  ou de conexão. A consulta usa apenas a API pública e não grava no Neon.
  A data reflete o acervo da fonte, que pode estar defasado em relação à prefeitura.
  O timeout de leitura da cobertura é de **45 segundos** por padrão. Para ajustar,
  defina `QD_TIMEOUT_COBERTURA=45` no `.env`, com um número positivo de segundos.
  Cada consulta pode fazer até
  quatro tentativas, portanto o tempo total pode exceder esse valor. Timeouts
  continuam sendo apresentados como falhas de consulta.
- **Diários Neon** lista todas as edições registradas, inclusive as que possuem
  apenas metadados. Selecione **Todos os estados**, uma UF ou **Sem UF** (quando
  houver registros sem sigla). Use **Página** para percorrer os resultados, em
  grupos de 25 e em ordem de publicação. A coluna **Fonte** abre o original.
  Para baixar uma cópia confirmada, escolha a edição, clique em **Preparar PDF**
  e depois em **Baixar PDF**. O servidor lê o objeto do bucket configurado no
  `.env`, verifica o SHA-256 e entrega o arquivo ao navegador. A listagem exige
  acesso de leitura ao Postgres, e o download exige leitura no Object Storage.
- **Pergunte aos diários** conta, lista e localiza edições. Use **Explorar com SQL**
  para combinar filtros e agregações em uma consulta revisada antes da execução.
  Use **Conteúdo dos diários** para pesquisar o que foi publicado e conferir
  as fontes. Veja a [configuração e o fluxo da conversa](#pergunte-aos-diários).
- **Enviar PDFs pendentes** copia os PDFs já coletados ao bucket, com filtros
  opcionais de município e datas.
- O painel mostra o registro durante a execução e o resumo ao final. Use
  **Interromper execução** para parar a tarefa. Os dados confirmados continuam
  disponíveis, e você pode repetir a operação para retomar o trabalho.

Pressione **Iniciar coleta** para gravar edições. Enter nos campos do formulário
mantém os valores em edição. Em **Histórico**, clique em **Consultar histórico**
para listar as últimas 50 execuções ou informe o ID para ver os diários, links e
falhas daquela execução. Em Python, importe `historico` de `querido_diario` e
use `historico.consultar(db, None)` com a conexão aberta. Para consultar os
eventos de uma execução, passe seu ID como `UUID`.

O histórico no Neon cobre coletas por período e manifesto, além do envio de PDFs
pendentes, tanto no painel quanto em chamadas Python. A cobertura consulta a API
pública. O registro começa depois da validação dos filtros e do manifesto e da
preparação do esquema.
Edições antigas passam a aparecer no histórico quando forem processadas novamente.

Cada evento de edição distingue **inserida**, **atualizada** e **reutilizada**.
O upload tem evento próprio: se ele falhar, a edição já confirmada continua
associada à coleta. Uma **retentativa** identifica a etapa e o erro transitório
mesmo quando a operação termina com sucesso. Uma **falha** identifica uma etapa
que não concluiu. Use os eventos para acompanhar uma execução aberta. O resumo
com os contadores é gravado ao encerrar. Use **Interromper execução** no painel
para registrar a interrupção quando o banco está acessível. Uma queda abrupta do processo
ou do banco pode deixar a execução **aberta**, com os eventos já confirmados.
Se o Postgres falhar ao registrar uma retentativa, a coleta informa no log a
etapa e o motivo HTTP e a operação é interrompida.

O painel é local, sem autenticação, e executa uma tarefa de cada vez em
segundo plano. Ele mantém em memória as mensagens recentes e o resultado da
última tarefa. O cancelamento é cooperativo. Uma requisição ou um envio em
andamento pode precisar concluir ou atingir o timeout antes da interrupção.

## Pergunte aos diários

Use a aba para consultar o catálogo de edições ou perguntar sobre o texto publicado.

| Botão | Quando usar | Exemplo |
| --- | --- | --- |
| **Perguntar** | Contar, listar ou localizar edições e municípios com operações predefinidas | “Quantos municípios diferentes existem no acervo?” |
| **Explorar com SQL** | Combinar filtros, agrupamentos e agregações em uma consulta nova | “Em quais meses de 2026 Goiânia teve mais edições?” |
| **Perguntar sobre o conteúdo** | Buscar e citar atos publicados em um município e período | “Quais atos sobre contratação de limpeza foram publicados?” |

As datas são inclusivas nas ferramentas predefinidas. Uma contagem sem período
cobre todo o histórico do recorte solicitado. A contagem de municípios usa
códigos IBGE distintos. A listagem de municípios mostra nome e UF em ordem
alfabética, com até 50 por página. Ao citar uma edição, o agente é instruído
a incluir o link original.

Em **Conteúdo dos diários**, selecione uma capital ou informe o código IBGE e
preencha as duas datas, que são inclusivas. O modelo propõe uma consulta textual
e até duas alternativas, consultadas enquanto houver menos de oito evidências
disponíveis após deduplicar o texto integral normalizado dentro de cada edição.
O painel pesquisa `querido_diario.trechos` no PostgreSQL, usando o índice GIN
em português. Envia até oito trechos integrais à OpenAI para a síntese e
confere se cada excerto devolvido está no trecho indicado. A resposta mostra
município, data, número da edição quando disponível e link original. As
perguntas usam o recorte exibido em cada turno.

Por padrão, esse modo usa a busca lexical. Com `QD_BUSCA_HIBRIDA=true`,
combina os candidatos lexicais com os resultados da busca vetorial via RRF e percorre a
ordem combinada até selecionar oito evidências únicas ou esgotar os candidatos. Edições sem
texto indexável ficam fora da busca. O painel distingue busca vazia, evidência
insuficiente e falha de serviço. Para comparar estratégias de recuperação, use
o [notebook de RAG](#estudar-rag-adaptativo-no-notebook).

### Configuração do agente

| Variável | Uso |
| --- | --- |
| `NEON_API_KEY`, `NEON_PROJECT_ID`, `NEON_DATABASE_NAME` | Credencial e destino da leitura via MCP nos modos de catálogo. |
| `NEON_BRANCH_ID` | Opcional. ID `br-…` para selecionar uma branch específica. |
| `NEON_ROLE_NAME` | Papel PostgreSQL usado na sessão MCP. Obrigatório em **Explorar com SQL**. |
| `OPENAI_API_KEY` | Credencial da OpenAI para interpretar perguntas, propor SQL e formular respostas. |
| `OPENAI_MODEL_NAME` | Modelo dos três modos de perguntas no Streamlit. O padrão é `gpt-6-luna`. |
| `DATABASE_URL` | Conexão direta de leitura para a busca de conteúdo. O papel precisa de `USAGE` em `querido_diario` e `SELECT` em `edicoes` e `trechos`. |
| `QD_BUSCA_HIBRIDA` | Opcional. Use `true` para incluir a busca vetorial no modo de conteúdo após migrar e indexar. |
| `NEON_HISTORICO_DATABASE_URL` | Conexão PostgreSQL direta para gravar o histórico. Se estiver ausente, o painel usa `DATABASE_URL`. |

Para **Explorar com SQL**, configure um papel dedicado com `USAGE` no esquema,
`SELECT` em `querido_diario.edicoes` e um `statement_timeout`. O aplicativo
fixa o destino pela configuração do ambiente e solicita modo somente leitura
em toda sessão MCP. [Documentação do Neon MCP](https://neon.com/docs/ai/neon-mcp-server)

### Revisão do SQL e histórico

Ao escolher **Explorar com SQL**, o modelo propõe a consulta sem acesso ao MCP.
[O validador compartilhado](tools/text_to_sql_neon.py) aceita um único
`SELECT` com colunas explícitas de `querido_diario.edicoes`. O painel exibe
o SQL validado e aguarda sua decisão. **Executar consulta** envia aquele SQL
uma única vez. O painel mostra até 50 linhas e a resposta em português.
**Cancelar consulta** registra a recusa.

O painel grava uma linha por pergunta em `observabilidade.interacoes_agente`.
Registra pergunta, modo, modelo, data, SQL proposto, SQLs enviados ao MCP,
resposta e estado. No modo de conteúdo, registra também o recorte e os IDs
dos trechos citados. No modo exploratório, a linha fica pendente até aprovação,
cancelamento ou falha. **Nova conversa** limpa a sessão, registra a recusa
da proposta em aberto e preserva as interações já gravadas.
[Dicionário de dados](docs/dicionario-de-dados.md#observabilidadeinteracoes_agente)

Para criar ou atualizar a tabela no banco configurado para o histórico, execute
[schema_historico_agente.sql](querido_diario/schema_historico_agente.sql) com
um papel de administração. Para o escritor dedicado, conceda `USAGE` no
esquema `observabilidade` e `SELECT`, `INSERT` e `UPDATE` na tabela de
histórico. A escrita usa uma conexão do painel separada do MCP. Em caso de
falha de gravação no desfecho, o painel mantém a resposta visível e exibe
um aviso com o diagnóstico disponível. Os logs registram o ID e o estado
da interação e o código do PostgreSQL, quando disponível.

No Streamlit Community Cloud, adicione `NEON_HISTORICO_DATABASE_URL` em
**Settings → Secrets**, no nível principal do TOML, antes de seções como
`[connections]`. Use a URL PostgreSQL do papel de gravação na branch e no
banco onde a migração do histórico foi aplicada. Se usar `DATABASE_URL`
como alternativa, confira o destino e as permissões dessa conexão.
[Configuração de segredos no Streamlit Community Cloud](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management)

```mermaid
sequenceDiagram
    participant P as Streamlit
    participant A as Agente local
    participant O as OpenAI Responses
    participant M as Neon MCP
    participant N as Neon Postgres
    participant H as Histórico do agente
    alt Perguntar sobre o conteúdo
        P->>A: Pergunta, município e período
        A->>O: Gerar termos e até duas alternativas
        A->>N: Buscar candidatos lexicais no recorte
        opt Busca híbrida habilitada
            A->>O: Gerar embedding da pergunta
            O-->>A: Embedding da pergunta
            A->>N: Buscar candidatos por distância cosseno
            A->>A: Combinar rankings por RRF
        end
        A->>N: Recuperar trechos integrais
        N-->>A: Trechos integrais e metadados de origem
        opt Há trechos
            A->>O: Sintetizar com excertos e IDs das fontes
            O-->>A: Afirmações e excertos para conferência
        end
    else Explorar com SQL
        P->>A: Pergunta, contexto recente e data de referência
        A->>O: Pedir proposta SQL para o catálogo
        O-->>A: SQL proposto
        A-->>P: Mostrar SQL validado
        P->>H: Registrar proposta pendente por PostgreSQL
        alt Usuário aprova
            P->>A: Aprovar o SQL exibido
            A->>M: Abrir sessão e enviar o SELECT aprovado
            M->>N: Ler querido_diario.edicoes
            N-->>M: Linhas do catálogo
            M-->>A: Resultado da consulta
            A->>O: Interpretar as linhas obtidas
            O-->>A: Resposta em português
        else Usuário cancela
            P->>P: Registrar recusa na conversa
        end
    else Perguntar
        P->>A: Pergunta, contexto recente e data de referência
        A->>M: Abrir sessão e descobrir run_sql
        A->>O: Mensagens e ferramentas tipadas
        loop Chamadas de ferramenta quando necessárias
            O-->>A: Operação e argumentos
            A->>M: run_sql com SELECT preparado
            M->>N: Ler querido_diario.edicoes
            N-->>M: Linhas do catálogo
            M-->>A: Resultado da consulta
            A->>O: Contagem ou metadados
        end
        O-->>A: Resposta em português
    end
    A-->>P: Resultado da interação
    P->>H: Registrar o desfecho por PostgreSQL
```

O painel envia a pergunta e os pares bem-sucedidos entre as últimas seis
interações da sessão. A OpenAI recebe esse contexto e os resultados das
ferramentas. O aplicativo desativa o rastreamento do Agents SDK e solicita
`store=False` na API Responses.
Cada pergunta no modo predefinido e cada proposta aprovada abrem e fecham
a própria sessão MCP. O modo predefinido tem limite de seis turnos por
pergunta. A proposta e a síntese exploratórias têm limite de dois turnos em
cada etapa. Falhas de configuração, consulta ou modelo aparecem como erros
na conversa. Uma consulta bem-sucedida pode retornar um recorte vazio.

## Coletar edições

Exemplo com Campinas (código IBGE 3509502). As datas são inclusivas e podem ser
ajustadas conforme a cobertura do município.

Nos exemplos a seguir, reutilize os imports e a configuração do ambiente
da seção **Configuração**.

```python
from datetime import date
from pathlib import Path

from querido_diario import operacoes

with banco.conectar(os.environ["DATABASE_URL"]) as db:
    resultado = operacoes.coletar(
        db, municipios=["3509502"], inicio=date(2026, 8, 24), fim=date(2026, 8, 28)
    )
```

Inclua outros códigos na lista `municipios`. Se omitir as datas, a coleta revisita
os últimos sete dias, incluindo o dia atual em São Paulo. Ajuste essa janela
com `dias`. Para detectar edições históricas adicionadas mais tarde, revisite os
períodos anteriores. Para verificar a cobertura sem abrir o Neon, use
`operacoes.cobertura(["3509502"], date(2026, 8, 24), date(2026, 8, 28))`.

A API é paginada por município e dia. A coleta faz novas tentativas em falhas
transitórias, respeita um limite configurável de até 60 requisições por minuto e
grava cada edição em uma transação. Se houver falhas, consulte o campo `falhas` do resultado, o histórico e os logs.
Respostas 404/410 de arquivos preservam os links no registro para nova tentativa.
A ausência de resultados para uma data pode refletir a cobertura da fonte.
Se a API de listagem estiver fora do ar, você pode importar um resultado de
`/gazettes` salvo anteriormente. Dentro do bloco `with` do exemplo, use
`operacoes.coletar(db, manifesto=Path("edicoes.json"))`.
O arquivo deve conter a lista `gazettes` do JSON da API, e o download ainda
depende de os links de arquivo estarem acessíveis.
O limite do manifesto é 5 MiB, tanto na função quanto no painel. A estrutura é
validada antes de preparar o esquema e o storage; registros inválidos são
contabilizados como falhas sem impedir o processamento dos demais.

Cada arquivo é identificado pelo SHA-256 dos bytes e gravado atomicamente em
`QD_ACERVO/objetos/`. Um original identificado pelo cabeçalho PDF recebe extensão
`.pdf`. Outros originais binários ficam em `.bin`. O Postgres guarda o caminho
relativo ao acervo, além da URL remota. Faça backup da pasta `QD_ACERVO` se
precisar preservar cópias locais. Se o arquivo mudar na fonte sem alteração
no checksum ou na URL de identidade, remova a cópia local e sincronize de novo.
Ao reutilizar arquivos, o pipeline confere o SHA-256 de PDFs e TXTs e rejeita
caminhos fora do acervo. Arquivos corrompidos são baixados novamente. Essa
verificação lê os arquivos locais e pode aumentar o tempo da sincronização.

O texto do Querido Diário tem preferência. Com `docling=True`, a coleta tenta
extrair texto do PDF quando o TXT não está disponível. A primeira execução do
Docling pode baixar modelos. Uma edição sem texto ainda fica registrada com
seus metadados e links. Os resultados de busca apontam para a edição e a posição
do trecho no texto processado. Consulte o PDF para confirmar a página original.

```mermaid
sequenceDiagram
    participant C as Coletor
    participant Q as Querido Diário
    participant A as Acervo local
    participant N as Neon Postgres
    participant S as Neon Object Storage
    alt Coleta por município e data
        C->>Q: Listar edições no período
        Q-->>C: Registros da API
    else Coleta por manifesto
        C->>C: Ler registros do manifesto
    end
    loop Para cada edição
        C->>N: Bloquear edição e consultar registro
        C->>A: Verificar arquivos já registrados
        opt Arquivo disponível na fonte para baixar
            C->>Q: Baixar original ou TXT
            C->>A: Gravar arquivos por SHA-256
        end
        C->>N: Confirmar edição, trechos e evento em transação
        opt PDF local e envio configurado
            C->>S: Confirmar ou enviar objeto
            C->>N: Registrar referência remota e evento de storage
        end
    end
```

## Enviar PDFs ao Neon Object Storage

Acrescente ao `.env` as credenciais do bucket do Neon: `AWS_ENDPOINT_URL_S3`,
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` e `AWS_REGION`. Defina
`QD_STORAGE_BUCKET` com o nome do bucket já criado. Se a credencial permitir
listar buckets e houver exatamente um, o pipeline também consegue identificá-lo
sem essa variável. A credencial precisa permitir consultar metadados e gravar
objetos no destino. O pipeline usa HTTPS e endereçamento S3 por caminho.

Exemplo para enviar PDFs de Goiânia já coletados:

```python
with banco.conectar(os.environ["DATABASE_URL"]) as db:
    resultado = operacoes.enviar_pdfs(
        db, municipio="5208707", inicio=date(2026, 11, 1), fim=date(2026, 11, 11)
    )
```

A função usa os caminhos existentes no Postgres e aplica a migração de
armazenamento automaticamente. Sem filtros, considera até 500 edições
pendentes por execução. Ajuste esse limite com `maximo`. Após atualizar um
banco existente, use `banco.iniciar(db)` para preparar o esquema antes da busca.

Com as credenciais configuradas, `coletar` também envia os PDFs automaticamente.
Passe `sem_storage=True` para manter os PDFs apenas no acervo local. No resumo da
coleta, `pdfs` conta os PDFs locais e `pdfs_no_storage` conta as cópias remotas
confirmadas, inclusive as já registradas. `falhas_storage` conta problemas de
envio e a edição permanece disponível para nova tentativa.

Os PDFs ficam no prefixo `querido-diario/pdf/`, com chave derivada do SHA-256.
O Postgres guarda endpoint, bucket, chave, checksum e horário de confirmação.
Se o upload concluir e a gravação no banco falhar, a próxima tentativa
reconhece o objeto pelo tamanho e SHA-256. O TXT e a cópia local do PDF continuam
no acervo. O pipeline mantém as permissões do bucket e devolve a referência
em vez de publicar o PDF ou gerar uma URL assinada.

## Indexar e buscar

Com o esquema base criado e `DATABASE_URL` apontando para o banco do acervo,
aplique a migração com um papel autorizado a criar a extensão e a tabela.

```bash
uv run --locked python -m querido_diario.indexar_embeddings migrar
uv run --locked python -m querido_diario.indexar_embeddings indexar --lote 32 --maximo 500
```

Ao validar o piloto, execute `indexar` sem `--maximo` para processar todos
os pendentes. O papel da carga precisa de leitura e permissão para
`FOR KEY SHARE` em `trechos` (o PostgreSQL exige `UPDATE` em pelo menos
uma coluna da tabela) e de `SELECT` e `INSERT` em `trechos_embeddings`.
Os embeddings são gerados pela OpenAI com `text-embedding-3-small`
(1536 dimensões) e gravados no Neon por trecho e modelo. Cada lote
confirmado pode ser ignorado na retomada. O comando pode ser repetido
após novas coletas. Os textos dos trechos são enviados à API de embeddings.

Se o banco já tiver `querido_diario.vetores`, a tabela legada contém apenas
confirmações da integração anterior. Depois de atualizar os consumidores
para esta versão, o administrador pode executar
`DROP TABLE IF EXISTS querido_diario.vetores;`. Essa remoção é separada da migração.

No Streamlit, defina `QD_BUSCA_HIBRIDA=true` para que **Perguntar sobre o
conteúdo** use também o embedding da pergunta. O papel de leitura do painel
precisa de `SELECT` em `querido_diario.trechos_embeddings`. Sem essa variável,
a busca de conteúdo usa o fluxo lexical. A carga roda pelo comando Python.


```python
with banco.conectar(os.environ["DATABASE_URL"]) as db:
    resultados = operacoes.buscar(
        db, '"merenda escolar" OR alimentação', municipio="3509502",
        inicio=date(2026, 8, 1), limite=10,
    )
    if resultados:
        edicao = banco.consultar_edicao(db, resultados[0]["edicao_id"])

    # Depois de aplicar a migração e gerar embeddings:
    hibridos = operacoes.buscar(
        db, "compra de alimentos para escolas", modo="hibrida", municipio="3509502"
    )
```

Para exportar resultados como JSON com datas e IDs em texto, use
`json.dumps(resultados, default=str, ensure_ascii=False)`.

- **Lexical** usa busca textual do Postgres em português com índice GIN.
  Aspas pesquisam uma sequência de palavras e `OR` combina alternativas.
- **Semântica** gera um embedding da consulta e recupera trechos similares no
  Neon com distância cosseno. A consulta e os trechos usam o mesmo modelo.
- **Híbrida** combina as posições das duas buscas com Reciprocal Rank Fusion.
  É útil quando a consulta mistura expressões exatas e conceitos relacionados.

Cada resultado contém evidência, ID do trecho, município, data, edição, URLs
originais e caminhos no acervo. Um agente pode consumir os registros retornados por `buscar`,
usar a evidência para elaborar respostas e citar `url_original`. O comando
`banco.consultar_edicao` retorna também o JSON integral da API, incluindo campos que não foram
mapeados em colunas.

A busca vetorial inicial calcula as distâncias exatas dentro do recorte.
Quando a coleta substitui trechos, a chave estrangeira remove seus embeddings
em cascata.

## Comparar agentes do Neon

Os notebooks comparam dois protótipos de consulta ao catálogo, um com SQL
direto e outro com MCP. Para a implementação do painel, veja
[`tools/agente_edicoes.py`](tools/agente_edicoes.py).

Abra [o notebook SQL](notebooks/exploracao_agente_neon.ipynb) e
[o notebook MCP](notebooks/exploracao_agente_neon_mcp.ipynb) com o kernel
Python 3.13 do projeto. Use o mesmo banco e branch do Neon, o mesmo modelo,
timeout e limite de turnos. Ative `USAR_AGENTE_OPENAI` e
`EXECUTAR_COMPARACAO` nos dois notebooks para rodar as perguntas definidas em
[comparacao_agentes_neon.py](notebooks/comparacao_agentes_neon.py).
Depois das duas rodadas, a última célula compara respostas, chamadas de
ferramentas e tempo por pergunta. Os resultados das últimas rodadas ficam em
`notebooks/resultados/comparacao_agentes_neon/`.

## Experimentar text-to-SQL no notebook MCP

No [notebook MCP](notebooks/exploracao_agente_neon_mcp.ipynb), defina
`EXPERIMENTAR_TEXT_TO_SQL = True` e execute de cima para baixo. Rode
`uv sync --locked` para instalar o parser PostgreSQL e configure
`NEON_ROLE_NAME` com um papel dedicado de leitura. Confira que o papel só tem
leitura de `querido_diario.edicoes` no acervo e configure seu
`statement_timeout` no Postgres. A sessão MCP mantém o destino fixo e usa
modo somente leitura.

O agente usa uma única ferramenta para propor um `SELECT`. A última seção
valida e exibe o SQL. Digite **APROVAR** no campo de entrada para executar
essa consulta e ver suas linhas e a resposta. Uma recusa ou consulta inválida
encerra a tentativa antes da conexão ao Neon.

## Estudar RAG adaptativo no notebook

Abra [RAG agêntico para diários oficiais](notebooks/rag_agentico_diarios.ipynb)
com o kernel Python 3.13 de `.venv/bin/python` após rodar `uv sync --locked`.
Execute célula por célula. O exemplo inicial usa um pregão fictício e funciona
sem credenciais ou acesso à rede.

O notebook compara a busca de uma passagem com uma segunda rodada de buscas
por identificador de processo. Ele mostra os rankings lexical e vetorial,
a fusão por posição (RRF), o plano, as consultas revisadas, os trechos
integrais e a linha do tempo citada. A aprovação das subconsultas e a revisão
das afirmações são manuais. Cada estratégia tem o mesmo teto de trechos na
resposta. A última seção compara cobertura de edições, citações, tempo e uso
do modelo.

Para usar o acervo, defina `SIMULAR = False` e configure `DATABASE_URL` no
`.env` para consultar os dados já coletados. Preencha a pergunta e delimite
o acervo por município e data. Ative `USAR_VETORES` para consultar os embeddings já gravados no Neon. Ative `USAR_LLM` e configure
`OPENAI_API_KEY` para obter sugestões de busca e respostas estruturadas.
Essas opções podem gerar cobranças. Com o LLM desligado, preencha suas
próprias consultas e afirmações nas células indicadas.

As pistas de resumos podem ser anotadas diretamente. A leitura de
`data/atos_extraidos.xlsx` é opcional e requer `openpyxl`. Confira a edição
de origem das linhas escolhidas. As respostas apontam para a edição e o
trecho no Neon. Use o PDF para conferir a página antes de informá-la.
O notebook consulta o acervo existente em modo de leitura e mantém os
resultados na sessão do kernel.

## Resumir uma edição com GPT

Use o TXT integral que o pipeline guardou no caminho `texto_caminho` dentro
de `QD_ACERVO`. Isso preserva mais estrutura do que concatenar os trechos
de busca, que têm espaços normalizados e sobreposição. Configure
`OPENAI_API_KEY` no ambiente ou carregue o `.env` com `load_dotenv()`.

```python
from pathlib import Path

from querido_diario.fonte import carregar_texto
from tools.resumir_diario import resumir_diario

resumo = resumir_diario(carregar_texto(Path("caminho/da/edicao.txt")))
Path("resumo.json").write_text(resumo.model_dump_json(indent=2), encoding="utf-8")
```

A função aceita o conteúdo como `str` e pode receber um cliente OpenAI
configurado. O modelo padrão é `gpt-4.1-mini`. Use `modelo` ou
`OPENAI_RESUMO_MODEL` para escolher outro GPT com suporte à API Responses e a
Structured Outputs. Use `limpar_rodapes=False` para preservar as repetições de
rodapé no texto enviado. O texto original é preservado no acervo.

O fluxo divide o texto em blocos de até 16.000 bytes UTF-8 por padrão.
O teto em bytes controla o volume enviado e funciona como margem conservadora,
sem calcular a quantidade exata de tokens. Textos curtos exigem uma chamada.
Para edições maiores, o GPT extrai candidatos por bloco e consolida os
resultados em pares, selecionando os atos mais relevantes sem reescrever as
evidências. `max_blocos` limita o trabalho por edição. Se o texto exceder
o limite, a função informa o erro antes de chamar a API.

O JSON retorna até oito pontos com tema, descrição, citação e número do
bloco processado. A citação é conferida no texto com espaços normalizados.
Isso ajuda a localizar a evidência, mas a relação entre a descrição e a
passagem ainda precisa de revisão humana quando a precisão é crítica.
Atos partidos na fronteira entre blocos podem perder contexto.

## Extração de atos de licitação no notebook

`tools/extrair_atos.py` extrai campos estruturados do TXT integral de uma edição
com GPT, sem gravar no Neon. Execute o notebook com a raiz do projeto no
`sys.path` e carregue o `.env` antes da chamada:

```python
from dotenv import load_dotenv
from tools.extrair_atos import ErroExtracao, extrair_atos

load_dotenv(raiz / ".env")
try:
    resultado = extrair_atos(conteudo, modelo="gpt-4.1-mini")
except ErroExtracao as erro:
    # Uma falha da API interrompe novas chamadas e preserva o progresso.
    resultado = erro.resultado_parcial
    print(erro)

print(resultado.status, resultado.blocos_processados, "/", resultado.blocos)
dados = resultado.model_dump(mode="json")
atos = dados["atos"]
pendencias = dados["falhas"]
```

O módulo divide o texto em blocos de até 12.000 caracteres, com sobreposição
de 1.000 por padrão, e valida as citações no texto original. Cada ato validado
inclui os offsets `inicio` e `fim` (fim exclusivo) e o número do bloco, contado
a partir de 1. Duplicatas exatas da mesma passagem são removidas.

Uma rejeição de evidência não interrompe os próximos atos ou blocos. O resultado
fica com `status="incompleta"` e mantém somente os atos validados em `atos`.
`falhas` distingue `evidencia_vazia`, `evidencia_ausente`, `evidencia_ambigua` e
`campo_sem_correspondencia`; cada registro preserva o `candidato` rejeitado,
sua evidência, os limites do bloco e, quando aplicável, o nome do campo inválido.
Esses candidatos precisam de revisão e não devem ser tratados como atos validados.

Respostas truncadas/recusadas (`resposta_incompleta`) ou fora do esquema
(`resposta_invalida`) são registradas e o processamento segue para o próximo
bloco. Não há aproveitamento de JSON truncado. Falhas da API/SDK após suas
retentativas interrompem novas chamadas com `ErroExtracao`; seu atributo
`resultado_parcial` contém os atos e diagnósticos, incluindo `erro_api`.
`blocos_processados` conta respostas recebidas e inspecionadas, mesmo inválidas;
`blocos` é o total planejado. Reexecutar a função reprocessa toda a edição e pode
gerar novas cobranças; não há retomada automática nem persistência de resultados.

Sempre confira `status` e `falhas` antes de interpretar uma lista vazia como
ausência de licitações. `completa` indica ausência de falhas técnicas detectadas,
não garante que o modelo encontrou todos os atos nem que os classificou
corretamente. A conferência aceita diferenças de espaços/quebras de linha,
mas não paráfrases. Atos cortados nas fronteiras ainda podem perder contexto.

## Tabelas e código

Consulte o [dicionário de dados](docs/dicionario-de-dados.md) para ver todas as colunas do Neon, seus tipos, chaves e relacionamentos.

| Item | Responsabilidade |
| --- | --- |
| `querido_diario.edicoes` | Código IBGE, município, UF, datas, edição, indicador de edição extra, checksums, links, caminhos, formato e metadados da API em JSONB. |
| `querido_diario.trechos` | Texto em segmentos com sobreposição, posição na edição e índice textual. |
| `querido_diario.trechos_embeddings` | Embeddings por trecho e modelo. |
| `querido_diario.execucoes` e `querido_diario.eventos_execucao` | Histórico de coletas e envios de PDFs. |
| `querido_diario.referencias_edicao` | IDs alternativos e metadados da origem. |
| `querido_diario/operacoes.py` | Funções para cobertura, coleta, envio de PDFs e busca de trechos. |
| `querido_diario/fonte.py` | HTTP, paginação, retentativas e arquivamento atômico. |
| `querido_diario/coleta.py` | Identificação da edição, resolução dos arquivos, Docling e divisão do texto. |
| `querido_diario/banco.py` e `schema.sql` | Esquema, transações, persistência e busca lexical. |
| `querido_diario/storage.py` | Upload idempotente de PDFs e confirmação da referência remota. |
| `querido_diario/historico.py` | Registro e consulta de execuções e eventos operacionais. |
| `querido_diario/vetores.py` | Embeddings, indexação, recuperação e fusão de resultados. |
| `querido_diario/indexar_embeddings.py` e `schema_embeddings.sql` | Comando de carga e migração pgvector. |
| `querido_diario/tipos.py` | Contratos de edições, filtros, resultados e conexão com o banco. |
| `querido_diario/capitais.py` | Catálogo local das capitais e rótulos para seleção no painel. |
| `app.py` | Abas Streamlit, execução das tarefas em segundo plano, catálogo e sessão da conversa. |
| `tools/agente_edicoes.py` | Agente de catálogo, ferramentas tipadas e consultas somente leitura pelo Neon MCP. |

Para executar os testes sem serviços externos, rode
`uv run --locked python -m unittest discover -s tests -v`.

## Padrões e verificações de qualidade

Todas as funções, inclusive auxiliares privadas e testes, têm type hints e
docstrings em português. Funções simples usam uma descrição curta; funções
com contratos mais complexos documentam entradas, retornos, efeitos e erros.
Os contratos compartilhados ficam em `tipos.py`. Dados externos ainda precisam
ser validados em tempo de execução: type hints não validam o JSON recebido.

O `pyproject.toml` configura Ruff e mypy. Para executar as mesmas versões usadas
na revisão, com ferramentas isoladas do ambiente do pipeline:

```bash
uvx --from ruff==0.12.0 ruff check app.py querido_diario tests tools
uvx --from ruff==0.12.0 ruff format --check app.py querido_diario tests tools
uvx --from mypy==1.17.1 mypy --python-executable .venv/bin/python
uv run --locked python -m unittest discover -s tests -v
```

A primeira execução de `uvx` pode baixar as ferramentas. O mypy utiliza o Python
do projeto para localizar dependências e verifica os módulos de produção; Ruff
e os testes de padronização também cobrem os testes. Não é necessário alterar
as dependências do pipeline para executar essas ferramentas.

Os testes não acessam banco, bucket ou provedores de IA. Consulte a
[revisão técnica](docs/revisao-tecnica.md) para conhecer as falhas corrigidas,
o alcance da validação e as limitações operacionais.

Fonte dos dados: [Querido Diário, da Open Knowledge Brasil](https://queridodiario.org.br/sobre).
Consulte a [documentação da API pública](https://docs.queridodiario.ok.org.br/pt-br/latest/utilizando/api-publica.html)
e atribua a fonte ao reutilizar os dados, conforme as
[licenças do projeto](https://docs.queridodiario.ok.org.br/pt-br/latest/#licencas-termos-de-uso-e-politica-de-privacidade).

### Referências S3 de migração e edições duplicadas

A coleta por API e por manifesto reconhece o caminho do bucket
`okbr-qd-migration` formado por código IBGE, data e nome hexadecimal de 40
caracteres seguido de `.pdf`. As referências S3 e HTTPS equivalentes usam a mesma
edição e o mesmo bloqueio. Município, data, número, indicador de edição extra e
checksum continuam participando da identidade. Quando os IDs diferem, a tabela
`referencias_edicao` guarda os metadados da origem e `banco.consultar_edicao` aceita
também o ID antigo. O contador `edicoes` em `coletar` conta entradas processadas:
duas referências podem corresponder a uma única edição no catálogo.

Para instalações com o par histórico de Vitória de 02/01/2026, chame
`tools.consolidar_vitoria.consolidar(db)` depois de `banco.iniciar(db)`. A migração é específica
dessa edição e pode ser repetida. Ela verifica arquivos, destino do PDF, trechos
e confirmações vetoriais, transfere os eventos preservando o ID anterior e
mantém os trechos da edição HTTPS. Use `banco.iniciar(db)` para preparar o novo esquema em
outras instalações. Coletas novas também o preparam automaticamente.
