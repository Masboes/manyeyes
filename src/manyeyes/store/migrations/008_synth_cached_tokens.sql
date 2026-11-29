-- Cached input tokens of the synthesis: OpenAI bills them at a lower price.
ALTER TABLE synth_runs ADD COLUMN cached_input_tokens INTEGER;
CREATE INDEX idx_synth_created ON synth_runs(created_at);
