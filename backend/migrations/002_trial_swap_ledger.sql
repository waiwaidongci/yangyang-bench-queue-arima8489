-- Two-bench trial replacement ledger: sealed blind forecasts, both-bench
-- scoring, pairing lineage and auditable model swaps.
--
-- A board is one long-running trial over exactly two benches (the two practice
-- benches).  Seals are immutable per (board, round, model); actuals are
-- immutable per (board, round, bench); scores are derived immutable rows once
-- both benches have reported; swap decisions snapshot the full pairing basis.

CREATE TABLE trial_boards (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    benches jsonb NOT NULL CHECK (jsonb_typeof(benches) = 'array' AND jsonb_array_length(benches) = 2),
    incumbent_model_id text NOT NULL,
    min_common_rounds integer NOT NULL DEFAULT 4 CHECK (min_common_rounds BETWEEN 1 AND 1000),
    strict_blind boolean NOT NULL DEFAULT true,
    rule_version text NOT NULL DEFAULT 'two-bench-sealed-mae-v1',
    dataset_id uuid REFERENCES datasets(id) ON DELETE SET NULL,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    swap_seq integer NOT NULL DEFAULT 0
);

CREATE TABLE trial_models (
    board_id uuid NOT NULL REFERENCES trial_boards(id) ON DELETE CASCADE,
    model_id text NOT NULL,
    registered_as text NOT NULL DEFAULT 'candidate' CHECK (registered_as IN ('incumbent', 'candidate', 'model')),
    registered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (board_id, model_id)
);

CREATE TABLE trial_rounds (
    board_id uuid NOT NULL REFERENCES trial_boards(id) ON DELETE CASCADE,
    round_id text NOT NULL,
    window_index integer CHECK (window_index IS NULL OR window_index BETWEEN 0 AND 10000),
    seq integer NOT NULL,
    opened_at timestamptz NOT NULL DEFAULT now(),
    scored_at timestamptz,
    PRIMARY KEY (board_id, round_id),
    UNIQUE (board_id, seq)
);
CREATE INDEX trial_rounds_window ON trial_rounds (board_id, window_index);

CREATE TABLE trial_seals (
    board_id uuid NOT NULL REFERENCES trial_boards(id) ON DELETE CASCADE,
    round_id text NOT NULL,
    model_id text NOT NULL,
    predictions jsonb NOT NULL CHECK (jsonb_typeof(predictions) = 'object'),
    input_digest text,
    seal_digest char(64) NOT NULL,
    request_key text,
    sealed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (board_id, round_id, model_id),
    FOREIGN KEY (board_id, round_id) REFERENCES trial_rounds(board_id, round_id) ON DELETE CASCADE,
    UNIQUE (board_id, request_key)
);
CREATE INDEX trial_seals_model ON trial_seals (board_id, model_id);

CREATE TABLE trial_actuals (
    board_id uuid NOT NULL REFERENCES trial_boards(id) ON DELETE CASCADE,
    round_id text NOT NULL,
    bench text NOT NULL,
    wait_minutes numeric(10,3) NOT NULL CHECK (wait_minutes BETWEEN 0 AND 180),
    request_key text,
    arrived_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (board_id, round_id, bench),
    FOREIGN KEY (board_id, round_id) REFERENCES trial_rounds(board_id, round_id) ON DELETE CASCADE,
    UNIQUE (board_id, request_key)
);
CREATE INDEX trial_actuals_round ON trial_actuals (board_id, round_id);

CREATE TABLE trial_scores (
    board_id uuid NOT NULL REFERENCES trial_boards(id) ON DELETE CASCADE,
    round_id text NOT NULL,
    model_id text NOT NULL,
    bench text NOT NULL,
    actual_minutes numeric(10,3) NOT NULL,
    predicted_minutes numeric(12,6) NOT NULL,
    abs_error_minutes numeric(12,6) NOT NULL,
    seal_digest char(64) NOT NULL,
    scored_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (board_id, round_id, model_id, bench),
    FOREIGN KEY (board_id, round_id, model_id)
        REFERENCES trial_seals(board_id, round_id, model_id) ON DELETE CASCADE
);
CREATE INDEX trial_scores_pair ON trial_scores (board_id, model_id, bench);

CREATE TABLE trial_swap_requests (
    board_id uuid NOT NULL REFERENCES trial_boards(id) ON DELETE CASCADE,
    request_key text NOT NULL,
    swap_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (board_id, request_key)
);

CREATE TABLE trial_swaps (
    id uuid PRIMARY KEY,
    board_id uuid NOT NULL REFERENCES trial_boards(id) ON DELETE CASCADE,
    seq integer NOT NULL,
    candidate_model_id text NOT NULL,
    displaced_model_id text NOT NULL,
    pairing_key text NOT NULL,
    common_round_ids jsonb NOT NULL CHECK (jsonb_typeof(common_round_ids) = 'array'),
    common_round_count integer NOT NULL CHECK (common_round_count >= 0),
    min_common_rounds integer NOT NULL,
    basis jsonb NOT NULL,
    evidence jsonb NOT NULL DEFAULT '[]'::jsonb,
    rule_version text NOT NULL,
    actor_id uuid REFERENCES users(id),
    reason text,
    request_key text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (board_id, seq),
    UNIQUE (board_id, request_key)
);
CREATE INDEX trial_swaps_board_time ON trial_swaps (board_id, created_at DESC, seq DESC);
