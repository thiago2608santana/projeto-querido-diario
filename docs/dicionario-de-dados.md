# Dicionário de dados

Este documento descreve o esquema `querido_diario` no Neon Postgres. A
definição das tabelas e a migração do Object Storage estão em
[querido_diario/schema.sql](../querido_diario/schema.sql). Os tipos abaixo
são os do PostgreSQL. `timestamptz` representa um instante e é exibido
no fuso horário da sessão do banco.

## `querido_diario.edicoes`

Uma linha por registro de edição coletado. Uma mesma data ou um mesmo número
de edição pode aparecer em mais de uma linha, por exemplo, quando os registros
apontam para arquivos com checksums diferentes.

| Coluna | Tipo | Aceita NULL? | Descrição |
| --- | --- | --- | --- |
| `id` | `text` | Não | Chave primária. SHA-256 calculado com código do município, data, número, indicador de edição extra e checksum da fonte, ou URL original quando o checksum da fonte está ausente. |
| `municipio_id` | `text` | Não | Código IBGE do município, armazenado como texto. |
| `municipio` | `text` | Não | Nome informado pela fonte. O código IBGE é usado como alternativa se faltar o nome. |
| `uf` | `text` | Sim | Sigla da unidade federativa informada pela fonte. |
| `publicada_em` | `date` | Não | Data de publicação da edição. |
| `coletada_na_fonte_em` | `timestamptz` | Sim | Instante em que o Querido Diário coletou a edição, conforme o campo `scraped_at`. |
| `numero` | `text` | Sim | Número ou identificador de edição informado pela fonte. É texto para preservar o formato original. |
| `extra` | `boolean` | Sim | Indicador de edição extra. `NULL` significa que a fonte não informou o indicador. |
| `checksum_fonte` | `text` | Sim | Checksum fornecido pelo Querido Diário, mantido como recebido. |
| `url_original` | `text` | Não | Link fornecido pelo Querido Diário para baixar o arquivo original da edição, que pode ser PDF ou outro formato. |
| `url_texto` | `text` | Sim | Link fornecido pelo Querido Diário para baixar o TXT da edição. |
| `metadados` | `jsonb` | Não | Registro da edição recebido na lista `gazettes`, incluindo os campos que também aparecem em colunas próprias. |
| `original_sha256` | `text` | Sim | SHA-256 calculado pelo pipeline a partir dos bytes do arquivo original baixado. |
| `original_caminho` | `text` | Sim | Caminho do arquivo original relativo à pasta `QD_ACERVO`. |
| `original_tipo` | `text` | Sim | Tipo atribuído ao original pelo pipeline. `application/pdf` identifica PDFs e `application/octet-stream` identifica os demais arquivos aceitos. |
| `original_bytes` | `bigint` | Sim | Tamanho do arquivo original baixado, em bytes. |
| `texto_sha256` | `text` | Sim | SHA-256 dos bytes do texto arquivado. |
| `texto_caminho` | `text` | Sim | Caminho do arquivo de texto relativo à pasta `QD_ACERVO`. |
| `texto_origem` | `text` | Sim | `querido_diario` para o TXT baixado da fonte ou `docling` para texto extraído localmente do PDF. |
| `pdf_disponivel` | `boolean` | Não na prática¹ | Coluna gerada e armazenada. É verdadeira quando `original_tipo` é `application/pdf`. Indica o formato do original registrado. |
| `atualizada_em` | `timestamptz` | Não | Instante de inserção ou da última atualização dos dados da edição pela coleta. O envio ao bucket tem seu próprio horário. Padrão `now()`. |
| `pdf_storage_endpoint` | `text` | Sim | Endpoint HTTPS do Object Storage que recebeu a cópia confirmada. |
| `pdf_storage_bucket` | `text` | Sim | Nome do bucket que recebeu a cópia confirmada. |
| `pdf_storage_key` | `text` | Sim | Chave do objeto no bucket, sob o prefixo `querido-diario/pdf/`. |
| `pdf_storage_sha256` | `text` | Sim | SHA-256 do PDF cuja cópia remota foi confirmada. |
| `pdf_storage_enviado_em` | `timestamptz` | Sim | Instante em que o pipeline registrou a confirmação da cópia remota. |

¹ A expressão usa `coalesce` e sempre produz `true` ou `false`, embora o
DDL não declare `NOT NULL` nessa coluna.

Para associar a cópia remota ao original atual, confirme que o bucket e a
chave estão preenchidos e que `pdf_storage_sha256 = original_sha256`.
O campo `pdf_disponivel` por si só não confirma a presença do arquivo no
bucket nem verifica se a cópia local ainda está no disco.

## `querido_diario.trechos`

Uma linha por trecho pesquisável de uma edição. Edições sem texto indexável
podem existir sem linhas nesta tabela.

| Coluna | Tipo | Aceita NULL? | Descrição |
| --- | --- | --- | --- |
| `id` | `text` | Não | Chave primária. SHA-256 calculado a partir do ID da edição, checksum do texto, versão do recorte e posição do trecho. Também é usado como ID do vetor no Pinecone. |
| `edicao_id` | `text` | Não | Chave estrangeira para `edicoes.id`. A exclusão da edição remove seus trechos em cascata. |
| `ordem` | `integer` | Não | Posição a partir de 1 no texto extraído da edição. Os trechos podem se sobrepor. A posição não é o número da página do PDF nem a numeração dos atos oficiais. |
| `texto` | `text` | Não | Conteúdo do trecho com espaços normalizados, usado como evidência e entrada para embeddings. |
| `busca` | `tsvector` | Não na prática² | Coluna gerada e armazenada a partir de `texto` com a configuração `pg_catalog.portuguese`. Sustenta a busca lexical pelo índice GIN. |

² O texto de origem é obrigatório e a expressão gera um `tsvector`, que
pode ser vazio. O DDL não declara `NOT NULL` nessa coluna.

A restrição `UNIQUE (edicao_id, ordem)` garante uma posição por edição.

## `querido_diario.vetores`

Uma linha por trecho com envio confirmado para um perfil de indexação.
Os valores numéricos dos embeddings ficam no Pinecone.

| Coluna | Tipo | Aceita NULL? | Descrição |
| --- | --- | --- | --- |
| `perfil` | `text` | Não | SHA-256 que identifica a combinação de host do índice Pinecone, namespace, provedor, modelo e dimensão dos embeddings. |
| `trecho_id` | `text` | Não | Chave estrangeira para `trechos.id`. A exclusão do trecho remove a confirmação no Postgres em cascata. |
| `indexado_em` | `timestamptz` | Não | Instante em que a confirmação do envio foi gravada no Postgres. Padrão `now()`. |

A chave primária é `(perfil, trecho_id)`, permitindo uma confirmação por
trecho em cada perfil. A exclusão de uma confirmação no Postgres não exclui
o vetor remoto.

## Relacionamentos

```mermaid
erDiagram
    EDICOES ||..o{ TRECHOS : "contém"
    TRECHOS ||--o{ VETORES : "tem confirmações"
    EDICOES ||..o{ REFERENCIAS_EDICAO : "tem referências"
    EXECUCOES ||..o{ EVENTOS_EXECUCAO : registra
```

`eventos_execucao.edicao_id` é uma referência lógica. O banco pode registrar
um evento de falha antes de existir uma linha correspondente em `edicoes`.

## `querido_diario.execucoes`

Uma linha por operação `sync` ou `enviar-pdfs` iniciada após a instalação do histórico.

| Coluna | Tipo | Aceita NULL? | Descrição |
| --- | --- | --- | --- |
| `id` | uuid | Não | Identificador gerado pelo pipeline antes do processamento. |
| `operacao` | text | Não | Comando executado. |
| `origem` | text | Não | Ponto de entrada informado pelo chamador. Usa `python` por padrão e `streamlit` no painel. Registros históricos podem ter origem `cli`. |
| `parametros` | jsonb | Não | Recorte solicitado e opções, incluindo quantidade de entradas quando há manifesto. |
| `iniciada_em` | timestamptz | Não | Horário de abertura no banco. |
| `encerrada_em` | timestamptz | Sim | Horário em que o processo confirmou o encerramento. |
| `estado` | text | Não | `aberta`, `concluida`, `com_falhas`, `falhou` ou `interrompida`. |
| `resumo` | jsonb | Sim | Contadores disponíveis ao encerrar, inclusive em encerramentos parciais. |

## `querido_diario.eventos_execucao`

Uma execução pode gerar vários eventos para a mesma edição. Use `etapa = 'edicao'` e
`resultado IN ('inserida', 'atualizada')` para localizar as gravações na tabela de edições.

| Coluna | Tipo | Aceita NULL? | Descrição |
| --- | --- | --- | --- |
| `id` | bigint | Não | Identidade do evento usada para ordenar o histórico. |
| `execucao_id` | uuid | Não | Chave estrangeira para `execucoes.id`. |
| `registrado_em` | timestamptz | Não | Horário de registro no banco. |
| `etapa` | text | Não | Etapa como listagem, validacao, original, TXT, Docling, coleta, postgres, edicao, configuracao ou storage. |
| `resultado` | text | Não | inserida, atualizada, reutilizada, confirmado, retentativa ou falha. |
| `edicao_id` | text | Sim | Chave calculada quando a edição já foi identificada. Permite registrar falhas anteriores à inserção, portanto não exige a existência da edição. |
| `municipio_id` | text | Sim | Código IBGE quando conhecido no evento. Para envios avulsos, consulte a edição vinculada. |
| `detalhe` | text | Sim | Motivo sanitizado quando disponível, como o código HTTP e a página de listagem. |
| `edicao_origem_id` | text | Sim | ID alternativo que deu origem ao evento ou que estava associado a ele antes da consolidação. O campo `edicao_id` identifica a edição principal. |

## `querido_diario.referencias_edicao`

| Coluna | Tipo | Aceita NULL? | Descrição |
| --- | --- | --- | --- |
| `origem_id` | text | Não | Chave primária, calculada com os campos originais da fonte. |
| `edicao_id` | text | Não | Chave estrangeira para a edição principal em `edicoes`. |
| `metadados` | jsonb | Não | Registro bruto da referência alternativa que estabeleceu a associação, inclusive os links originais. |

Na coleta, o caminho S3 de migração reconhecido é convertido para a URL HTTPS pública antes de calcular o ID principal e bloquear a edição. As chaves dos trechos da edição principal são preservadas.

## `observabilidade.interacoes_agente`

Uma linha por pergunta enviada na conversa do Streamlit. O painel atualiza
a linha de uma proposta pendente após aprovação, recusa ou falha.

| Coluna | Tipo | Aceita NULL? | Descrição |
| --- | --- | --- | --- |
| `id` | `uuid` | Não | Identificador da interação, gerado pelo painel. |
| `criada_em` | `timestamptz` | Não | Instante de envio da pergunta. |
| `modo` | `text` | Não | `predefinido`, `text_to_sql` ou `conteudo`. |
| `pergunta` | `text` | Não | Texto enviado pelo usuário naquele turno. |
| `modelo` | `text` | Não | Identificador do modelo usado na interação. |
| `sql_proposto` | `text` | Sim | SQL produzido pelo modelo no modo exploratório, antes da validação. |
| `sql_executados` | `jsonb` | Não | Lista ordenada dos SELECTs encaminhados ao MCP. |
| `resposta` | `text` | Sim | Resposta ou diagnóstico exibido no painel, quando disponível. |
| `recorte` | `jsonb` | Sim | Objeto com código IBGE em `municipio` e datas ISO inclusivas em `inicio` e `fim` para buscas de conteúdo. |
| `trechos_citados` | `jsonb` | Não | Lista ordenada de IDs dos trechos citados na resposta. Preserva a referência histórica caso o texto seja reindexado. |
| `status` | `text` | Não | `pendente`, `respondida`, `recusada` ou `falhou`. |
