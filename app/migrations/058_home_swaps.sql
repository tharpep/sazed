-- The day's swaps of Home's three priorities (app/home/); the console works out the three itself.
CREATE TABLE IF NOT EXISTS home_swaps (
    id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    day      DATE NOT NULL,
    out_key  TEXT NOT NULL,
    in_key   TEXT NOT NULL,
    at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (day, out_key),
    UNIQUE (day, in_key)
);
