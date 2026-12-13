CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS querido_diario.trechos_embeddings (
    trecho_id text NOT NULL REFERENCES querido_diario.trechos(id) ON DELETE CASCADE,
    modelo text NOT NULL,
    embedding vector(1536) NOT NULL,
    indexado_em timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trecho_id, modelo)
);
