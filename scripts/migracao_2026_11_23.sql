-- Migração do banco de produção (PostgreSQL/Supabase) para as colunas
-- introduzidas nos PRs #49, #50 e #51 (23/11/2026).
--
-- O SQLModel só cria tabelas que não existem; ele NÃO acrescenta colunas a
-- tabelas já criadas. Sem esta migração, as gravações de suggestion e de
-- bugdetectioncase falham (e a falha é engolida pelo try/except da gravação).
--
-- Idempotente: pode ser rodado mais de uma vez sem efeito colateral.
-- Onde rodar: Supabase > SQL Editor > colar tudo > Run.

BEGIN;

-- #49: consumo de tokens e modo de contexto
ALTER TABLE suggestion       ADD COLUMN IF NOT EXISTS tokens_entrada INTEGER;
ALTER TABLE suggestion       ADD COLUMN IF NOT EXISTS tokens_saida   INTEGER;
ALTER TABLE suggestion       ADD COLUMN IF NOT EXISTS tokens_total   INTEGER;
ALTER TABLE suggestion       ADD COLUMN IF NOT EXISTS context_mode   VARCHAR;

ALTER TABLE bugdetectioncase ADD COLUMN IF NOT EXISTS tokens_entrada INTEGER;
ALTER TABLE bugdetectioncase ADD COLUMN IF NOT EXISTS tokens_saida   INTEGER;
ALTER TABLE bugdetectioncase ADD COLUMN IF NOT EXISTS tokens_total   INTEGER;
ALTER TABLE bugdetectioncase ADD COLUMN IF NOT EXISTS context_mode   VARCHAR;

-- #50: linha indicada pelo modelo (prompt v3)
ALTER TABLE suggestion       ADD COLUMN IF NOT EXISTS linha_apontada INTEGER;
ALTER TABLE bugdetectioncase ADD COLUMN IF NOT EXISTS linha_apontada INTEGER;

-- #51: número da repetição (registros antigos contam como 1ª execução)
ALTER TABLE bugdetectioncase ADD COLUMN IF NOT EXISTS repeticao INTEGER NOT NULL DEFAULT 1;

COMMIT;

-- Conferência: deve listar as 11 colunas acima.
SELECT table_name, column_name, data_type
FROM information_schema.columns
WHERE table_name IN ('suggestion', 'bugdetectioncase')
  AND column_name IN ('tokens_entrada', 'tokens_saida', 'tokens_total',
                      'context_mode', 'linha_apontada', 'repeticao')
ORDER BY table_name, column_name;
