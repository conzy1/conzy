-- Likes for day entries.
-- Paste this whole file into Supabase: SQL Editor -> New query -> Run.
-- Anyone can read counts and add a like; nobody can edit or delete except you (dashboard).

-- Each day entry has an id like "india-december-2026/day-1".

create table public.likes (
  id         bigint generated always as identity primary key,
  day_id     text not null check (day_id ~ '^[a-z0-9-]+/[a-z0-9-]+$'),
  created_at timestamptz not null default now()
);
create index likes_day_idx on public.likes (day_id);

create view public.like_counts with (security_invoker = on) as
  select day_id, count(*)::int as likes from public.likes group by day_id;

-- Row level security: read + add only.
alter table public.likes enable row level security;
create policy "anyone can read likes" on public.likes for select to anon using (true);
create policy "anyone can add likes"  on public.likes for insert to anon with check (true);

grant select, insert on public.likes to anon;
grant select on public.like_counts to anon;
