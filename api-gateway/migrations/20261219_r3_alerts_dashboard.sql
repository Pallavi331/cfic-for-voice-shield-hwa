-- R3 Alerts & Dashboard: safe to run more than once.
CREATE TABLE IF NOT EXISTS r3_device_tokens (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  fcm_token TEXT NOT NULL UNIQUE,
  device_name VARCHAR(100) NOT NULL DEFAULT 'Android device',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_r3_device_tokens_user_id ON r3_device_tokens(user_id);
CREATE TABLE IF NOT EXISTS r3_family_contacts (
  id UUID PRIMARY KEY,
  owner_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  family_email VARCHAR(320) NOT NULL,
  relationship VARCHAR(40) NOT NULL DEFAULT 'Family',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE(owner_user_id, family_email)
);
CREATE INDEX IF NOT EXISTS ix_r3_family_contacts_owner ON r3_family_contacts(owner_user_id);
