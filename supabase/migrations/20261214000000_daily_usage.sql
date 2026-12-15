-- One row per account per UTC day. The vision function calls
-- consume_daily_request with the service role. Signed-in users cannot
-- read or change their own count.

create table if not exists public.daily_usage (
  user_id uuid not null references auth.users (id) on delete cascade,
  day date not null,
  request_count integer not null default 0 check (request_count >= 0),
  primary key (user_id, day)
);

alter table public.daily_usage enable row level security;

create or replace function public.consume_daily_request(p_user_id uuid)
returns integer
language plpgsql
security definer
set search_path = public
as $$
declare
  new_count integer;
begin
  insert into public.daily_usage (user_id, day, request_count)
  values (p_user_id, (now() at time zone 'utc')::date, 1)
  on conflict (user_id, day)
  do update set request_count = public.daily_usage.request_count + 1
  returning request_count into new_count;
  return new_count;
end;
$$;

revoke all on function public.consume_daily_request(uuid) from public;
revoke all on function public.consume_daily_request(uuid) from anon;
revoke all on function public.consume_daily_request(uuid) from authenticated;
grant execute on function public.consume_daily_request(uuid) to service_role;
