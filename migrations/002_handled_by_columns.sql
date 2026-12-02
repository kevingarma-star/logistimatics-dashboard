-- ============================================================
-- 002_handled_by_columns.sql
-- Add handled_by_name / handled_by_email to
-- cancellation_conversation_insights.
--
-- Populated by enrich_churn_insights.py:
--   Priority 1 — Intercom conversation assignee (individual admin)
--   Priority 2 — initiated_by_name / initiated_by_email from
--                subscription_cancellations (sheet fallback)
--
-- Safe to re-run (uses ADD COLUMN IF NOT EXISTS).
-- ============================================================

ALTER TABLE cancellation_conversation_insights
  ADD COLUMN IF NOT EXISTS handled_by_name  text,
  ADD COLUMN IF NOT EXISTS handled_by_email text;
