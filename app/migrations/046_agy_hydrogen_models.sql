-- agy dropped the Gemini 3.8 Flash ids on 2026-12-01 and every job on them has failed since with
-- "invalid model selection". Each registry row still on one moves to a Gemini 4 Hydrogen id, as a
-- new version with its history row, the way a save does it (app/board/profiles.py write). Deep
-- research and the second opinion take xhigh, the strongest id agy serves (Pryce, 2026-12-04);
-- every other row keeps its effort, which flash needs because its effort column must agree with
-- its model. A second run finds no row to move.
WITH moved AS (
    UPDATE agent_profiles
    SET model = CASE
            WHEN name IN ('research_deep', 'second_opinion') AND model = 'gemini-3.8-flash-high'
                THEN 'gemini-4-hydrogen-xhigh'
            ELSE replace(model, 'gemini-3.8-flash-', 'gemini-4-hydrogen-')
        END,
        version = version + 1,
        updated_by = 'pryce',
        updated_at = NOW()
    WHERE engine = 'agy'
      AND model IN ('gemini-3.8-flash-high', 'gemini-3.8-flash-medium', 'gemini-3.8-flash-low')
    RETURNING *
)
INSERT INTO agent_profile_versions (name, version, author, reason, profile)
SELECT name, version, 'pryce', 'migration 046: agy retired the Gemini 3.8 Flash ids',
       jsonb_build_object(
           'engine', engine, 'capability', capability, 'model', model, 'effort', effort,
           'budget_usd', budget_usd, 'timeout_s', timeout_s, 'max_tool_calls', max_tool_calls,
           'evidence_required', evidence_required, 'description', description, 'mcp', mcp,
           'read_only', read_only)
FROM moved;
