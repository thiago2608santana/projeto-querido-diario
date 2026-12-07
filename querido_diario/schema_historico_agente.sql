CREATE SCHEMA IF NOT EXISTS observabilidade;

CREATE TABLE IF NOT EXISTS observabilidade.interacoes_agente (
    id uuid PRIMARY KEY,
    criada_em timestamptz NOT NULL,
    modo text NOT NULL,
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

-- Atualiza também instalações com a restrição original de dois modos.
ALTER TABLE observabilidade.interacoes_agente
    ADD COLUMN IF NOT EXISTS recorte jsonb CHECK (jsonb_typeof(recorte) = 'object'),
    ADD COLUMN IF NOT EXISTS trechos_citados jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(trechos_citados) = 'array');

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conrelid = 'observabilidade.interacoes_agente'::regclass
        AND conname = 'interacoes_agente_modos_check'
    ) THEN
        ALTER TABLE observabilidade.interacoes_agente
            ADD CONSTRAINT interacoes_agente_modos_check
            CHECK (modo IN ('predefinido', 'text_to_sql', 'conteudo')),
            DROP CONSTRAINT IF EXISTS interacoes_agente_modo_check;
    END IF;
END;
$$;
