-- Phase 3B support: each base model needs its own bundled config.json
-- (exact architecture dimensions, not guessable from the family name
-- alone) for the LoRA conversion step to work without depending on
-- reaching Hugging Face just for metadata.

ALTER TABLE base_models ADD COLUMN IF NOT EXISTS config_subpath VARCHAR(255) NULL;

UPDATE base_models
SET config_subpath = 'prepare/base_configs/qwen2.5-7b-instruct'
WHERE name = 'Qwen/Qwen2.5-7B-Instruct';
