CREATE SCHEMA IF NOT EXISTS observabilidade;

CREATE TABLE IF NOT EXISTS observabilidade.interacoes_agente (
    id uuid PRIMARY KEY,
    criada_em timestamptz NOT NULL,
    modo text NOT NULL CHECK (modo IN ('predefinido', 'text_to_sql')),
    pergunta text NOT NULL,
    modelo text NOT NULL,
    sql_proposto text,
    sql_executados jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(sql_executados) = 'array'),
    resposta text,
    status text NOT NULL CHECK (status IN ('pendente', 'respondida', 'recusada', 'falhou'))
);

CREATE INDEX IF NOT EXISTS interacoes_agente_criada_em_idx
    ON observabilidade.interacoes_agente (criada_em DESC);
