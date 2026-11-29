-- Run once in the Supabase SQL Editor as the project administrator.
-- Run the whole file together. The transaction rolls back on a conflict.
begin;

create table if not exists public.emg_sessions (
    id uuid primary key,
    owner_id uuid not null references auth.users(id) on delete restrict,
    capture_session uuid not null,
    seq_start bigint not null check (seq_start >= 0),
    seq_end bigint not null check (seq_end >= seq_start - 1),
    source text not null check (source in ('simulated', 'ads1115', 'ads1015')),
    created_at timestamptz not null,
    duration double precision not null check (duration between 0 and 125),
    quality text not null check (quality in ('valid', 'invalid')),
    summary jsonb not null,
    format_version integer not null check (format_version = 1),
    manifest_sha256 text not null check (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    commit_state text not null check (commit_state in ('uploading', 'committed')),
    unique (id, owner_id)
);
create index if not exists emg_sessions_owner_recent
    on public.emg_sessions (owner_id, created_at desc);

create table if not exists public.emg_artifacts (
    session_id uuid not null,
    owner_id uuid not null,
    relative_path text not null check (relative_path in
        ('raw.csv.gz','dsp.csv.gz','metadata.json','summary.json','events.jsonl','manifest.json')),
    size_bytes bigint not null check (size_bytes between 0 and 33554432),
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    content_type text not null check (content_type in ('application/gzip','application/json','text/plain')),
    primary key (session_id, relative_path),
    foreign key (session_id, owner_id) references public.emg_sessions(id, owner_id) on delete restrict
);

alter table public.emg_sessions enable row level security;
alter table public.emg_artifacts enable row level security;
revoke all on public.emg_sessions, public.emg_artifacts from public, anon, authenticated;
grant select, insert on public.emg_sessions to authenticated;
grant update (commit_state) on public.emg_sessions to authenticated;
grant select, insert, update on public.emg_artifacts to authenticated;

drop policy if exists emg_sessions_read on public.emg_sessions;
create policy emg_sessions_read on public.emg_sessions for select to authenticated
    using (owner_id = (select auth.uid()));
drop policy if exists emg_sessions_insert on public.emg_sessions;
create policy emg_sessions_insert on public.emg_sessions for insert to authenticated
    with check (owner_id = (select auth.uid()) and commit_state = 'uploading');
drop policy if exists emg_sessions_commit on public.emg_sessions;
create policy emg_sessions_commit on public.emg_sessions for update to authenticated
    using (owner_id = (select auth.uid()))
    with check (owner_id = (select auth.uid()) and commit_state = 'committed'
        and 6 = (select count(*) from public.emg_artifacts a where a.session_id = id and a.owner_id = (select auth.uid())));

drop policy if exists emg_artifacts_read on public.emg_artifacts;
create policy emg_artifacts_read on public.emg_artifacts for select to authenticated
    using (owner_id = (select auth.uid()));
drop policy if exists emg_artifacts_insert on public.emg_artifacts;
create policy emg_artifacts_insert on public.emg_artifacts for insert to authenticated
    with check (owner_id = (select auth.uid()) and exists
        (select 1 from public.emg_sessions s where s.id = session_id and s.owner_id = (select auth.uid()) and s.commit_state = 'uploading'));
drop policy if exists emg_artifacts_retry on public.emg_artifacts;
create policy emg_artifacts_retry on public.emg_artifacts for update to authenticated
    using (owner_id = (select auth.uid()) and exists
        (select 1 from public.emg_sessions s where s.id = session_id and s.owner_id = (select auth.uid()) and s.commit_state = 'uploading'))
    with check (owner_id = (select auth.uid()) and exists
        (select 1 from public.emg_sessions s where s.id = session_id and s.owner_id = (select auth.uid()) and s.commit_state = 'uploading'));

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('emg-recordings', 'emg-recordings', false, 33554432, array['application/gzip','application/json','text/plain'])
on conflict (id) do update set public = false, file_size_limit = excluded.file_size_limit,
    allowed_mime_types = excluded.allowed_mime_types;

-- Restrictive guards also apply if the project has broader permissive Storage policies.
drop policy if exists emg_objects_guard on storage.objects;
create policy emg_objects_guard on storage.objects as restrictive for all to public
    using (bucket_id <> 'emg-recordings' or (storage.foldername(name))[1] = (select auth.uid())::text)
    with check (bucket_id <> 'emg-recordings' or (storage.foldername(name))[1] = (select auth.uid())::text);
drop policy if exists emg_objects_no_update on storage.objects;
create policy emg_objects_no_update on storage.objects as restrictive for update to public
    using (bucket_id <> 'emg-recordings') with check (bucket_id <> 'emg-recordings');
drop policy if exists emg_objects_no_delete on storage.objects;
create policy emg_objects_no_delete on storage.objects as restrictive for delete to public using (bucket_id <> 'emg-recordings');
drop policy if exists emg_objects_read on storage.objects;
create policy emg_objects_read on storage.objects for select to authenticated
    using (bucket_id = 'emg-recordings' and (storage.foldername(name))[1] = (select auth.uid())::text);
drop policy if exists emg_objects_insert on storage.objects;
create policy emg_objects_insert on storage.objects for insert to authenticated
    with check (bucket_id = 'emg-recordings' and (storage.foldername(name))[1] = (select auth.uid())::text
        and array_length(storage.foldername(name), 1) = 2
        and (storage.foldername(name))[2] ~ '^[a-f0-9]{32}$'
        and storage.filename(name) in ('raw.csv.gz','dsp.csv.gz','metadata.json','summary.json','events.jsonl','manifest.json')
        and exists (select 1 from public.emg_sessions s
            where replace(s.id::text, '-', '') = (storage.foldername(name))[2]
                and s.owner_id = (select auth.uid()) and s.commit_state = 'uploading'));

commit;
