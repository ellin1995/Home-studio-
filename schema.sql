-- ============================================================================
-- تهيئة الجداول وسياسات الأمان (RLS) لمشروع Home Studio
-- نفّذ هذا السكربت كاملاً في SQL Editor
-- ============================================================================

-- تفعيل إضافة توليد المعرفات الفريدة UUID إذا لم تكن مفعلة
create extension if not exists pgcrypto;

-- 1) جدول سجل طلبات التحميل
create table if not exists public.download_jobs (
  id uuid primary key default gen_random_uuid(),
  media_url text not null,
  platform text not null default 'other',
  media_format text not null check (media_format in ('mp4', 'mp3')),
  quality text not null default 'best',
  status text not null default 'pending' check (status in ('pending', 'processing', 'completed', 'failed')),
  error_message text,
  created_at timestamptz not null default now()
);

-- فهرس لتسريع الاستعلام حسب وقت الإنشاء والحالة
create index if not exists idx_download_jobs_created_at
  on public.download_jobs (created_at desc);

-- 2) جدول إعدادات التطبيق الديناميكية
create table if not exists public.app_settings (
  id integer primary key default 1,
  app_title text not null default 'Home Studio',
  download_endpoint text not null default 'https://home-studio.onrender.com/download',
  is_active boolean not null default true,
  updated_at timestamptz not null default now()
);

-- إدراج السجل الافتراضي لإعدادات التطبيق دون تكرار
insert into public.app_settings (id, app_title, download_endpoint, is_active)
values (
  1,
  'Home Studio',
  'https://home-studio.onrender.com/download',
  true
)
on conflict (id) do update
set
  app_title = excluded.app_title,
  download_endpoint = excluded.download_endpoint,
  is_active = excluded.is_active,
  updated_at = now();

-- 3) تفعيل Row Level Security (RLS) على الجدولين
alter table public.download_jobs enable row level security;
alter table public.app_settings enable row level security;

-- إزالة أي سياسات قديمة بنفس الاسم قبل إعادة الإنشاء
drop policy if exists "Allow public read active settings" on public.app_settings;
drop policy if exists "Allow public insert download jobs" on public.download_jobs;

-- سياسة قراءة الإعدادات العامة الفعالة فقط للزوار والتطبيق
create policy "Allow public read active settings"
  on public.app_settings
  for select
  to anon, authenticated
  using (is_active = true);

-- سياسة السماح بإدراج سجلات طلبات التحميل الجديدة فقط مع التحقق من صحة الحقول
create policy "Allow public insert download jobs"
  on public.download_jobs
  for insert
  to anon, authenticated
  with check (
    char_length(trim(media_url)) > 8
    and media_format in ('mp4', 'mp3')
    and status in ('pending', 'processing', 'completed', 'failed')
  );

-- منح الصلاحيات الأساسية اللازمة لـ API على الجداول
grant usage on schema public to anon, authenticated;
grant select on table public.app_settings to anon, authenticated;
grant insert on table public.download_jobs to anon, authenticated;
