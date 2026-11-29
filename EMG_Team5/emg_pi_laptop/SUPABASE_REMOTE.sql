-- Requires SUPABASE_SETUP.sql. Run as postgres in the Supabase SQL Editor.
begin;

create table if not exists public.emg_remote_stations (
    id text primary key check (id ~ '^[a-z0-9-]{1,32}$'),
    station_user uuid not null unique references auth.users(id),
    instance uuid,
    heartbeat timestamptz,
    active_lease uuid
);
create table if not exists public.emg_remote_leases (
    id uuid primary key default gen_random_uuid(),
    station_id text not null references public.emg_remote_stations(id),
    owner_id uuid not null references auth.users(id),
    created_at timestamptz not null default now(),
    lease_until timestamptz not null,
    phase text not null default 'open' check (phase in ('open','saving','closed','complete')),
    command_id integer not null default 0,
    acknowledged integer not null default 0,
    command text,
    payload jsonb not null default '{}',
    error text,
    recording_id uuid unique
);
create index if not exists emg_remote_leases_owner on public.emg_remote_leases
    (station_id, owner_id, created_at desc);
alter table public.emg_remote_stations enable row level security;
alter table public.emg_remote_leases enable row level security;
revoke all on public.emg_remote_stations, public.emg_remote_leases from public, anon, authenticated;

create or replace function public.emg_remote_status(station text)
returns jsonb language sql stable security definer set search_path = ''
as $$
select jsonb_build_object(
    'online', coalesce(s.heartbeat > now() - interval '10 seconds',false),
    'busy', s.active_lease is not null and s.heartbeat > now() - interval '10 seconds',
    'lease', (select (to_jsonb(l) - 'owner_id' - 'payload') || jsonb_build_object(
          'active', l.id=s.active_lease and l.phase='open' and l.lease_until>now())
        from public.emg_remote_leases l where l.station_id = s.id and l.owner_id = auth.uid()
        order by l.created_at desc limit 1))
from public.emg_remote_stations s where s.id = station and auth.uid() is not null
$$;

create or replace function public.emg_remote_claim(station text)
returns uuid language plpgsql security definer set search_path = ''
as $$
declare s public.emg_remote_stations; lid uuid;
begin
    if auth.uid() is null then raise exception 'Cần đăng nhập.'; end if;
    select * into s from public.emg_remote_stations where id=station for update;
    if not found or s.heartbeat is null or s.heartbeat <= clock_timestamp()-interval '10 seconds' then
        raise exception 'Máy đo ngoại tuyến.';
    end if;
    if s.active_lease is not null then
        if exists (select 1 from public.emg_remote_leases l where l.id=s.active_lease
            and l.owner_id=auth.uid() and l.phase='open' and l.lease_until>clock_timestamp()) then
            return s.active_lease;
        end if;
        raise exception 'Máy đang có người dùng.';
    end if;
    insert into public.emg_remote_leases(station_id,owner_id,lease_until)
        values (s.id,auth.uid(),clock_timestamp()+interval '30 seconds') returning id into lid;
    update public.emg_remote_stations set active_lease=lid where id=s.id;
    return lid;
end $$;

create or replace function public.emg_remote_keep(lease uuid)
returns boolean language sql security definer set search_path = ''
as $$
with renewed as (
    update public.emg_remote_leases l set lease_until=least(clock_timestamp()+interval '30 seconds',
                                                          l.created_at+interval '5 minutes')
    where l.id=lease and l.owner_id=auth.uid() and l.phase='open' and l.lease_until>clock_timestamp()
    returning l.id
) select exists(select 1 from renewed)
$$;

create or replace function public.emg_remote_release(lease uuid)
returns void language sql security definer set search_path = ''
as $$
update public.emg_remote_leases set lease_until=clock_timestamp()
where id=lease and owner_id=auth.uid() and phase='open'
$$;

create or replace function public.emg_remote_command(lease uuid, action text, options jsonb)
returns integer language plpgsql security definer set search_path = ''
as $$
declare v integer;
begin
    if action is null or action not in ('connect','start','pause','stop')
       or options is null or jsonb_typeof(options)<>'object' or octet_length(options::text)>4096 then
        raise exception 'Lệnh không hợp lệ.';
    end if;
    update public.emg_remote_leases l set command_id=l.command_id+1,
        command=action,payload=options,error=null
    where l.id=lease and l.owner_id=auth.uid() and l.phase='open'
      and l.lease_until>clock_timestamp() and l.command_id=l.acknowledged
    returning command_id into v;
    if v is null then raise exception 'Lượt đo đã hết hoặc còn lệnh đang xử lý.'; end if;
    return v;
end $$;

create or replace function public.emg_remote_attach(station text, worker uuid)
returns void language plpgsql security definer set search_path = ''
as $$
declare s public.emg_remote_stations;
begin
    select * into s from public.emg_remote_stations
        where id=station and station_user=auth.uid() for update;
    if not found or worker is null then raise exception 'Tài khoản chưa được gắn với trạm.'; end if;
    if s.instance is distinct from worker and s.heartbeat > clock_timestamp()-interval '10 seconds' then
        raise exception 'Trạm đang có chương trình chạy.';
    end if;
    if s.active_lease is not null then
        update public.emg_remote_leases set phase='closed',error='Trạm đã khởi động lại.'
          where id=s.active_lease and phase='open';
    end if;
    update public.emg_remote_stations set instance=worker, heartbeat=clock_timestamp(), active_lease=null
      where id=s.id;
end $$;

create or replace function public.emg_remote_tick(station text, worker uuid)
returns jsonb language plpgsql security definer set search_path = ''
as $$
declare lid uuid;
begin
    update public.emg_remote_stations set heartbeat=clock_timestamp()
    where id=station and station_user=auth.uid() and instance=worker returning active_lease into lid;
    if not found then raise exception 'Phiên trạm đã hết hiệu lực.'; end if;
    return (select to_jsonb(l) || jsonb_build_object('expired', l.lease_until <= clock_timestamp())
            from public.emg_remote_leases l where l.id=lid);
end $$;

create or replace function public.emg_remote_ack(lease uuid, worker uuid, serial integer, detail text)
returns void language sql security definer set search_path = ''
as $$
update public.emg_remote_leases l set acknowledged=serial,error=left(detail,500)
where l.id=lease and l.command_id=serial and l.acknowledged<serial
and exists (select 1 from public.emg_remote_stations s where s.id=l.station_id
    and s.instance=worker and s.station_user=auth.uid() and s.active_lease=l.id)
$$;

create or replace function public.emg_remote_bind(lease uuid, worker uuid, recording uuid)
returns boolean language sql security definer set search_path = ''
as $$
with bound as (
    update public.emg_remote_leases l set recording_id=recording
    where l.id=lease and l.phase='open' and l.lease_until>clock_timestamp()
      and (l.recording_id is null or l.recording_id=recording)
      and (l.recording_id=recording or not exists (select 1 from public.emg_sessions r where r.id=recording))
      and exists (select 1 from public.emg_remote_stations s where s.id=l.station_id
          and s.instance=worker and s.station_user=auth.uid() and s.active_lease=l.id)
    returning l.id
) select exists(select 1 from bound)
$$;

create or replace function public.emg_remote_close(lease uuid, worker uuid, saved boolean, detail text)
returns void language plpgsql security definer set search_path = ''
as $$
declare station_key text;
begin
    select s.id into station_key from public.emg_remote_stations s
    where s.active_lease=lease and s.station_user=auth.uid() and s.instance=worker for update;
    if not found then return; end if;
    update public.emg_remote_leases l
    set phase=case when saved and l.recording_id is not null then 'saving' else 'closed' end,
        error=left(detail,500) where l.id=lease and l.phase='open';
    update public.emg_remote_stations set active_lease=null where id=station_key;
end $$;

create or replace function public.emg_remote_complete(lease uuid, recording uuid)
returns boolean language sql security definer set search_path = ''
as $$
with finished as (
    update public.emg_remote_leases l set phase='complete',error=null
    where l.id=lease and l.recording_id=recording and l.phase in ('saving','closed','complete')
      and exists (select 1 from public.emg_remote_stations s where s.id=l.station_id and s.station_user=auth.uid())
      and exists (select 1 from public.emg_sessions r where r.id=recording and r.owner_id=l.owner_id
                  and r.commit_state='committed')
    returning l.id
) select exists(select 1 from finished)
$$;

create or replace function public.emg_remote_frame(lease uuid, worker uuid, frame jsonb)
returns void language plpgsql security definer set search_path = ''
as $$
begin
    if frame is null or octet_length(frame::text)>32000 then return; end if;
    if exists (select 1 from public.emg_remote_leases l join public.emg_remote_stations s on s.id=l.station_id
        where l.id=lease and l.phase='open' and l.lease_until>clock_timestamp()
        and s.active_lease=l.id and s.instance=worker and s.station_user=auth.uid()) then
        perform realtime.send(frame,'frame','emg-remote:'||lease::text,true);
    end if;
end $$;

create or replace function public.emg_can_receive_frame(topic text)
returns boolean language sql stable security definer set search_path = ''
as $$
select exists(select 1 from public.emg_remote_leases l where l.owner_id=auth.uid()
    and l.phase='open' and l.lease_until>now() and topic='emg-remote:'||l.id::text)
$$;

-- Leave the existing owner policies in place. The station can upload only an
-- exact file set previously bound to one of its own leases.
create or replace function public.emg_station_upload_for(owner text, recording text)
returns boolean language sql stable security definer set search_path = ''
as $$
select exists(select 1 from public.emg_remote_leases l join public.emg_remote_stations s on s.id=l.station_id
    where s.station_user=auth.uid() and l.owner_id::text=owner
    and replace(l.recording_id::text,'-','')=replace(recording,'-','')
    and l.phase in ('saving','closed'))
$$;

do $$
declare fn regprocedure;
begin
    for fn in select oid::regprocedure from pg_proc
        where pronamespace = 'public'::regnamespace and (proname like 'emg_remote_%'
          or proname in ('emg_can_receive_frame','emg_station_upload_for'))
    loop
        execute format('revoke execute on function %s from public, anon, authenticated',fn);
        execute format('grant execute on function %s to authenticated',fn);
    end loop;
end $$;
-- Restrictive Storage policy runs for anon too; the helper returns false for it.
grant execute on function public.emg_station_upload_for(text,text) to anon;
grant execute on function public.emg_can_receive_frame(text) to anon;

drop policy if exists emg_remote_frame_read on realtime.messages;
create policy emg_remote_frame_read on realtime.messages for select to authenticated
    using (extension='broadcast' and public.emg_can_receive_frame(realtime.topic()));
drop policy if exists emg_remote_frame_guard on realtime.messages;
create policy emg_remote_frame_guard on realtime.messages as restrictive for select to public
    using (coalesce(realtime.topic(),'') not like 'emg-remote:%' or public.emg_can_receive_frame(realtime.topic()));
drop policy if exists emg_remote_frame_no_write on realtime.messages;
create policy emg_remote_frame_no_write on realtime.messages as restrictive for insert to public
    with check (coalesce(realtime.topic(),'') not like 'emg-remote:%');

drop policy if exists emg_remote_session_read on public.emg_sessions;
create policy emg_remote_session_read on public.emg_sessions for select to authenticated
    using (public.emg_station_upload_for(owner_id::text,id::text));
drop policy if exists emg_remote_session_insert on public.emg_sessions;
create policy emg_remote_session_insert on public.emg_sessions for insert to authenticated
    with check (commit_state='uploading' and public.emg_station_upload_for(owner_id::text,id::text));
drop policy if exists emg_remote_session_commit on public.emg_sessions;
create policy emg_remote_session_commit on public.emg_sessions for update to authenticated
    using (public.emg_station_upload_for(owner_id::text,id::text))
    with check (commit_state='committed' and public.emg_station_upload_for(owner_id::text,id::text)
      and 6=(select count(*) from public.emg_artifacts a where a.session_id=emg_sessions.id and a.owner_id=emg_sessions.owner_id));

drop policy if exists emg_remote_artifact_read on public.emg_artifacts;
create policy emg_remote_artifact_read on public.emg_artifacts for select to authenticated
    using (public.emg_station_upload_for(owner_id::text,session_id::text));
drop policy if exists emg_remote_artifact_insert on public.emg_artifacts;
create policy emg_remote_artifact_insert on public.emg_artifacts for insert to authenticated
    with check (public.emg_station_upload_for(owner_id::text,session_id::text)
      and exists(select 1 from public.emg_sessions s where s.id=session_id and s.owner_id=emg_artifacts.owner_id and s.commit_state='uploading'));
drop policy if exists emg_remote_artifact_retry on public.emg_artifacts;
create policy emg_remote_artifact_retry on public.emg_artifacts for update to authenticated
    using (public.emg_station_upload_for(owner_id::text,session_id::text)
      and exists(select 1 from public.emg_sessions s where s.id=session_id and s.owner_id=emg_artifacts.owner_id and s.commit_state='uploading'))
    with check (public.emg_station_upload_for(owner_id::text,session_id::text)
      and exists(select 1 from public.emg_sessions s where s.id=session_id and s.owner_id=emg_artifacts.owner_id and s.commit_state='uploading'));

drop policy if exists emg_objects_guard on storage.objects;
create policy emg_objects_guard on storage.objects as restrictive for all to public
    using (bucket_id<>'emg-recordings' or (storage.foldername(name))[1]=auth.uid()::text
      or public.emg_station_upload_for((storage.foldername(name))[1],(storage.foldername(name))[2]))
    with check (bucket_id<>'emg-recordings' or (storage.foldername(name))[1]=auth.uid()::text
      or public.emg_station_upload_for((storage.foldername(name))[1],(storage.foldername(name))[2]));
drop policy if exists emg_remote_object_read on storage.objects;
create policy emg_remote_object_read on storage.objects for select to authenticated
    using (bucket_id='emg-recordings' and array_length(storage.foldername(name),1)=2
      and public.emg_station_upload_for((storage.foldername(name))[1],(storage.foldername(name))[2]));
drop policy if exists emg_remote_object_insert on storage.objects;
create policy emg_remote_object_insert on storage.objects for insert to authenticated
    with check (bucket_id='emg-recordings' and array_length(storage.foldername(name),1)=2
      and public.emg_station_upload_for((storage.foldername(name))[1],(storage.foldername(name))[2])
      and storage.filename(name) in ('raw.csv.gz','dsp.csv.gz','metadata.json','summary.json','events.jsonl','manifest.json')
      and exists(select 1 from public.emg_sessions s where s.owner_id::text=(storage.foldername(name))[1]
        and replace(s.id::text,'-','')=(storage.foldername(name))[2] and s.commit_state='uploading'));

commit;
