-- 008: wrong logins, counted for all copies of the web API together (server/signin.py).
-- Paste into Supabase: SQL Editor -> New query -> Run. Safe to run twice.
--
-- The Streamlit app counts wrong logins in the memory of its one server. On Vercel many copies
-- of the API can run at once, each with its own memory, so somebody guessing passwords would
-- get five new tries from every copy. Here the count is shared.
--
-- email_key is not the email but its fingerprint (offpeak/auth.py: attempt_key): people
-- sometimes type a password into the email field by mistake, and that must not end up here.
-- Rows are deleted after a few minutes, with the next sign-in.

create table if not exists login_attempts (
  id         bigint      generated always as identity primary key,
  email_key  text        not null,
  at         timestamptz not null default now()
);

create index if not exists login_attempts_email_key_at on login_attempts (email_key, at);
-- for deleting old rows, whatever their email
create index if not exists login_attempts_at on login_attempts (at);

alter table login_attempts enable row level security;
