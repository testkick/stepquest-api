-- StepQuest schema for Railway Postgres.
-- Ported from the Supabase project. Row-level security is replaced by the
-- ownership rules in app/policies.py. Login is Clerk, so user ids are Clerk
-- user ids (TEXT, e.g. "user_2abc...").
-- Idempotent: safe to run on every boot.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------------------
-- profiles (lifetime stats + device / scan attribution)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS profiles (
  id TEXT PRIMARY KEY,
  total_steps INTEGER NOT NULL DEFAULT 0,
  total_missions INTEGER NOT NULL DEFAULT 0,
  total_distance_km DECIMAL(10, 2) NOT NULL DEFAULT 0,
  device_id TEXT,
  anonymous_device_id TEXT,
  last_scan_coords JSONB,
  last_scan_context TEXT,
  last_scan_at TIMESTAMPTZ,
  tracking_status TEXT,
  idfa TEXT,
  tracking_updated_at TIMESTAMPTZ,
  last_ip_address TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_profiles_device_id ON profiles(device_id);

-- ---------------------------------------------------------------------------
-- player_profiles (RPG progression, onboarding, permissions, heartbeat)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS player_profiles (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL,
  level INTEGER NOT NULL DEFAULT 1 CHECK (level >= 1 AND level <= 100),
  current_xp INTEGER NOT NULL DEFAULT 0,
  total_xp INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  avatar_url TEXT,
  title TEXT,
  total_distance DOUBLE PRECISION NOT NULL DEFAULT 0,
  total_steps BIGINT NOT NULL DEFAULT 0,
  quests_completed INTEGER NOT NULL DEFAULT 0,
  current_streak INTEGER NOT NULL DEFAULT 0,
  longest_streak INTEGER NOT NULL DEFAULT 0,
  total_play_time INTEGER NOT NULL DEFAULT 0,
  places_discovered INTEGER NOT NULL DEFAULT 0,
  chill_quests_completed INTEGER NOT NULL DEFAULT 0,
  discovery_quests_completed INTEGER NOT NULL DEFAULT 0,
  workout_quests_completed INTEGER NOT NULL DEFAULT 0,
  -- onboarding
  operative_name TEXT,
  fitness_goals JSONB,
  onboarding_completed BOOLEAN NOT NULL DEFAULT false,
  -- permission mirror
  location_permission_granted BOOLEAN,
  motion_permission_granted BOOLEAN,
  notification_permission_granted BOOLEAN,
  health_permission_granted BOOLEAN,
  background_location_granted BOOLEAN,
  permissions_synced_at TIMESTAMPTZ,
  -- background heartbeat
  last_heartbeat_at TIMESTAMPTZ,
  last_heartbeat_steps INTEGER,
  last_heartbeat_distance DOUBLE PRECISION
);

-- ---------------------------------------------------------------------------
-- missions (completed missions; user_id NULL = anonymous device backup)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS missions (
  id TEXT PRIMARY KEY,
  user_id TEXT,
  title TEXT NOT NULL,
  description TEXT,
  vibe TEXT,
  step_target INTEGER,
  steps_completed INTEGER,
  reward_text TEXT,
  started_at TIMESTAMPTZ,
  completed_at TIMESTAMPTZ,
  duration_minutes INTEGER,
  route_coordinates JSONB DEFAULT '[]'::jsonb,
  device_id TEXT,
  idfa TEXT,
  poi_name TEXT,
  poi_address TEXT,
  poi_rating DECIMAL(2,1),
  poi_review_count INTEGER,
  poi_is_open_now BOOLEAN,
  poi_place_id TEXT,
  poi_latitude DOUBLE PRECISION,
  poi_longitude DOUBLE PRECISION,
  destination_type TEXT,
  destination_archetype TEXT,
  destination_narrative TEXT,
  completion_type TEXT,
  environment_type TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_missions_user_id ON missions(user_id, completed_at DESC);
CREATE INDEX IF NOT EXISTS idx_missions_device_id ON missions(device_id);

-- ---------------------------------------------------------------------------
-- quest_logs (segment-level live quest tracking)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS quest_logs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT NOT NULL,
  quest_id TEXT NOT NULL,
  segment_number INTEGER,
  steps_in_segment INTEGER,
  distance_in_segment DOUBLE PRECISION,
  xp_earned_in_segment INTEGER,
  latitude DOUBLE PRECISION,
  longitude DOUBLE PRECISION,
  status TEXT NOT NULL DEFAULT 'active',
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  logged_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_quest_logs_user_quest ON quest_logs(user_id, quest_id, status);
CREATE INDEX IF NOT EXISTS idx_quest_logs_user_status ON quest_logs(user_id, status, logged_at DESC);

-- ---------------------------------------------------------------------------
-- quest_history + daily_activity (progression)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS quest_history (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT NOT NULL REFERENCES player_profiles(id) ON DELETE CASCADE,
  quest_id TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT,
  vibe TEXT,
  completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  duration_minutes INTEGER NOT NULL DEFAULT 0,
  distance DOUBLE PRECISION NOT NULL DEFAULT 0,
  steps INTEGER NOT NULL DEFAULT 0,
  xp_earned INTEGER NOT NULL DEFAULT 0,
  level_before INTEGER NOT NULL DEFAULT 1,
  level_after INTEGER NOT NULL DEFAULT 1,
  route_geojson JSONB,
  start_location JSONB,
  end_location JSONB,
  place_discovered TEXT,
  place_rating DOUBLE PRECISION,
  is_new_discovery BOOLEAN NOT NULL DEFAULT false,
  mission_briefing TEXT,
  completion_story TEXT
);
CREATE INDEX IF NOT EXISTS idx_quest_history_user_completed ON quest_history(user_id, completed_at DESC);

CREATE TABLE IF NOT EXISTS daily_activity (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT NOT NULL REFERENCES player_profiles(id) ON DELETE CASCADE,
  activity_date DATE NOT NULL,
  quests_completed INTEGER NOT NULL DEFAULT 0,
  steps INTEGER NOT NULL DEFAULT 0,
  distance DOUBLE PRECISION NOT NULL DEFAULT 0,
  xp_earned INTEGER NOT NULL DEFAULT 0,
  UNIQUE (user_id, activity_date)
);

CREATE OR REPLACE FUNCTION update_player_stats_after_quest()
RETURNS TRIGGER AS $$
BEGIN
  UPDATE player_profiles SET
    total_xp = total_xp + NEW.xp_earned,
    level = GREATEST(1, LEAST(100, NEW.level_after)),
    quests_completed = quests_completed + 1,
    total_distance = total_distance + NEW.distance,
    total_steps = total_steps + NEW.steps,
    total_play_time = total_play_time + NEW.duration_minutes,
    places_discovered = places_discovered + CASE WHEN NEW.is_new_discovery THEN 1 ELSE 0 END,
    chill_quests_completed = chill_quests_completed + CASE WHEN NEW.vibe = 'chill' THEN 1 ELSE 0 END,
    discovery_quests_completed = discovery_quests_completed + CASE WHEN NEW.vibe = 'discovery' THEN 1 ELSE 0 END,
    workout_quests_completed = workout_quests_completed + CASE WHEN NEW.vibe = 'workout' THEN 1 ELSE 0 END,
    last_active_at = NOW()
  WHERE id = NEW.user_id;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_update_player_stats ON quest_history;
CREATE TRIGGER trg_update_player_stats AFTER INSERT ON quest_history
  FOR EACH ROW EXECUTE FUNCTION update_player_stats_after_quest();

CREATE OR REPLACE FUNCTION upsert_daily_activity(
  p_user_id TEXT, p_date DATE, p_quests INTEGER, p_steps INTEGER,
  p_distance DOUBLE PRECISION, p_xp INTEGER
) RETURNS void AS $$
BEGIN
  INSERT INTO daily_activity (user_id, activity_date, quests_completed, steps, distance, xp_earned)
  VALUES (p_user_id, p_date, p_quests, p_steps, p_distance, p_xp)
  ON CONFLICT (user_id, activity_date) DO UPDATE SET
    quests_completed = daily_activity.quests_completed + p_quests,
    steps = daily_activity.steps + p_steps,
    distance = daily_activity.distance + p_distance,
    xp_earned = daily_activity.xp_earned + p_xp;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION calculate_streak(p_user_id TEXT)
RETURNS INTEGER AS $$
DECLARE
  current_streak INTEGER := 0;
  check_date DATE := CURRENT_DATE;
BEGIN
  LOOP
    IF EXISTS (SELECT 1 FROM daily_activity WHERE user_id = p_user_id AND activity_date = check_date) THEN
      current_streak := current_streak + 1;
      check_date := check_date - INTERVAL '1 day';
    ELSE
      EXIT;
    END IF;
  END LOOP;
  RETURN current_streak;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------------
-- Explorer journal + encouragement seals
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS explorer_journal_entries (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT NOT NULL,
  title TEXT NOT NULL,
  body_text TEXT NOT NULL,
  location_name TEXT,
  step_count INTEGER NOT NULL DEFAULT 0,
  weather_condition TEXT,
  time_of_day TEXT,
  is_published BOOLEAN NOT NULL DEFAULT false,
  ai_generated BOOLEAN NOT NULL DEFAULT false,
  milestone_type TEXT,
  encouragement_count INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_journal_user ON explorer_journal_entries(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_journal_published ON explorer_journal_entries(created_at DESC) WHERE is_published;

CREATE TABLE IF NOT EXISTS journal_encouragements (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  journal_entry_id UUID NOT NULL REFERENCES explorer_journal_entries(id) ON DELETE CASCADE,
  from_user_id TEXT NOT NULL,
  seal_type TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (journal_entry_id, from_user_id)
);

CREATE OR REPLACE FUNCTION sync_encouragement_count()
RETURNS TRIGGER AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    UPDATE explorer_journal_entries SET encouragement_count = encouragement_count + 1 WHERE id = NEW.journal_entry_id;
    RETURN NEW;
  ELSE
    UPDATE explorer_journal_entries SET encouragement_count = GREATEST(0, encouragement_count - 1) WHERE id = OLD.journal_entry_id;
    RETURN OLD;
  END IF;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_encouragement_count ON journal_encouragements;
CREATE TRIGGER trg_encouragement_count AFTER INSERT OR DELETE ON journal_encouragements
  FOR EACH ROW EXECUTE FUNCTION sync_encouragement_count();

-- ---------------------------------------------------------------------------
-- Telemetry (anonymous-capable: device_id required, user_id optional)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS scan_history (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT,
  device_id TEXT NOT NULL,
  idfa TEXT,
  latitude DOUBLE PRECISION,
  longitude DOUBLE PRECISION,
  location_context TEXT,
  accuracy DOUBLE PRECISION,
  scanned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_scan_history_device ON scan_history(device_id) WHERE user_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_scan_history_user ON scan_history(user_id, scanned_at DESC);

CREATE TABLE IF NOT EXISTS health_metrics (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT,
  device_id TEXT NOT NULL,
  steps INTEGER,
  distance_km DOUBLE PRECISION,
  calories DOUBLE PRECISION,
  metric_date DATE NOT NULL,
  synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  idfa TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (device_id, metric_date)
);
CREATE INDEX IF NOT EXISTS idx_health_metrics_user ON health_metrics(user_id, metric_date DESC);

CREATE TABLE IF NOT EXISTS quest_searches (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT,
  device_id TEXT,
  search_latitude DOUBLE PRECISION,
  search_longitude DOUBLE PRECISION,
  search_context TEXT,
  vibe TEXT,
  results_count INTEGER,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS quest_generated (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT,
  device_id TEXT,
  quest_title TEXT,
  quest_vibe TEXT,
  destination_type TEXT,
  poi_name TEXT,
  poi_place_id TEXT,
  environment_type TEXT,
  step_target INTEGER,
  latitude DOUBLE PRECISION,
  longitude DOUBLE PRECISION,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- Google API usage ledger (one row per billable call, for cost tracking)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS google_api_calls (
  id BIGSERIAL PRIMARY KEY,
  sku TEXT NOT NULL,
  cache_hit BOOLEAN NOT NULL DEFAULT false,
  caller TEXT,
  status TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_google_api_calls_created ON google_api_calls(created_at DESC);

-- App 1.0.1 removed the public Discovery Stream: make every journal entry private.
UPDATE explorer_journal_entries SET is_published = false WHERE is_published = true;
