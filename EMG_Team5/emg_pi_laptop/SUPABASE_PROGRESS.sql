-- Run in the Supabase SQL Editor after SUPABASE_SETUP.sql and SUPABASE_REMOTE.sql.
-- The existing session commit transaction freezes the report; raw object hashes stay intact.
begin;

create table if not exists public.emg_progress_baselines (
    owner_id uuid not null references auth.users(id) on delete restrict,
    profile_key text not null check (profile_key ~ '^[a-f0-9]{64}$'),
    group_key text not null check (group_key ~ '^[a-f0-9]{64}$'),
    session_id uuid not null,
    measured_at timestamptz not null,
    conditions jsonb not null,
    values_by_metric jsonb not null,
    primary key (owner_id, profile_key),
    foreign key (session_id, owner_id) references public.emg_sessions(id, owner_id) on delete restrict
);
alter table public.emg_progress_baselines enable row level security;
revoke all on public.emg_progress_baselines from public, anon, authenticated;
create index if not exists emg_progress_baselines_group
    on public.emg_progress_baselines (owner_id, group_key, measured_at desc);

create or replace function public.emg_freeze_progress_report()
returns trigger language plpgsql security definer set search_path = ''
as $$
declare
    profile jsonb := new.summary->'report'->'profile';
    profile_id text := profile->>'key';
    group_id text := profile->>'group';
    current_values jsonb;
    current_conditions jsonb;
    first_session public.emg_progress_baselines;
    previous_conditions jsonb;
    differences jsonb;
    snapshot jsonb;
begin
    if old.commit_state <> 'uploading' or new.commit_state <> 'committed' then
        return new;
    end if;
    new.summary := new.summary - 'progress_report';
    if new.quality <> 'valid' or new.source not in ('ads1015','ads1115')
       or new.summary->>'status' is distinct from 'completed'
       or new.summary->'report'->>'version' is distinct from '1'
       or profile_id is null or profile_id !~ '^[a-f0-9]{64}$'
       or jsonb_typeof(profile->'values') is distinct from 'object' then
        return new;
    end if;

    select coalesce(jsonb_object_agg(metric.key, metric.value), '{}'::jsonb) into current_values
    from jsonb_each(profile->'values') metric
    where metric.key in ('activation_ratio','hold_s','grip_kgf','spectral_change_pct')
      and jsonb_typeof(metric.value) = 'number';
    if current_values = '{}'::jsonb then return new; end if;
    if group_id is null or group_id !~ '^[a-f0-9]{64}$' then group_id := profile_id; end if;
    current_conditions := case when jsonb_typeof(profile->'conditions') = 'object'
                               then profile->'conditions' else '{}'::jsonb end;

    insert into public.emg_progress_baselines as prev
        (owner_id, profile_key, group_key, session_id, measured_at, conditions, values_by_metric)
    values (new.owner_id, profile_id, group_id, new.id, new.created_at, current_conditions, current_values)
    on conflict (owner_id, profile_key) do update
        set session_id=excluded.session_id, measured_at=excluded.measured_at,
            conditions=excluded.conditions, values_by_metric=excluded.values_by_metric
        where (excluded.measured_at, excluded.session_id) < (prev.measured_at, prev.session_id);

    select * into strict first_session from public.emg_progress_baselines b
    where b.owner_id=new.owner_id and b.profile_key=profile_id;

    snapshot := jsonb_build_object('version', '1',
        'status', case when first_session.session_id=new.id then 'baseline' else 'compared' end,
        'baseline_id', replace(first_session.session_id::text, '-', ''),
        'baseline_at', first_session.measured_at,
        'baseline_values', first_session.values_by_metric, 'current_values', current_values);
    if first_session.session_id=new.id then
        select b.conditions into previous_conditions from public.emg_progress_baselines b
        where b.owner_id=new.owner_id and b.group_key=group_id and b.profile_key<>profile_id
          and b.measured_at<=new.created_at
        order by b.measured_at desc limit 1;
        if previous_conditions is not null then
            select jsonb_agg(field.key order by field.key) into differences
            from jsonb_each(current_conditions) field
            where previous_conditions->field.key is distinct from field.value;
            if differences is not null then
                snapshot := jsonb_set(snapshot, '{different_conditions}', differences);
            end if;
        end if;
    end if;
    new.summary := jsonb_set(new.summary, '{progress_report}', snapshot);
    return new;
end;
$$;
revoke execute on function public.emg_freeze_progress_report() from public, anon, authenticated;

drop trigger if exists emg_freeze_progress on public.emg_sessions;
create trigger emg_freeze_progress before update of commit_state on public.emg_sessions
for each row execute function public.emg_freeze_progress_report();

commit;
