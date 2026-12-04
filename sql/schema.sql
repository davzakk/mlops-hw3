-- Одна база Postgres, три схемы с разным назначением:
--   nimbus - данные внешнего сервиса NimbusDesk (его владелец - domain_service)
--   app    - диалоги, запросы, журнал инструментов, предложения, память (источник истины)
--   vec    - векторные индексы (pgvector): фрагменты документов и копия памяти для поиска по смыслу.
-- vec можно пересобрать из app.documents и app.memory_facts, обратное неверно.

create extension if not exists vector;
create schema if not exists nimbus;
create schema if not exists app;
create schema if not exists vec;

-- nimbus
create table if not exists nimbus.identities (
    user_id text primary key,
    tenant_id text not null,
    role text not null check (role in ('user', 'operator'))
);
create table if not exists nimbus.accounts (
    tenant_id text primary key,
    name text not null,
    plan text not null,
    region text not null,
    storage_used_gib numeric not null,
    storage_limit_gib numeric not null
);
create table if not exists nimbus.service_statuses (
    service_id text not null,
    region text not null,
    status text not null,
    incident_id text,
    description text not null,
    primary key (service_id, region)
);
-- space = изолированное пространство теста; 'main' - обычная работа.
-- Выданные обращения лежат в seed_tickets и видны во всех пространствах,
-- новые обращения пишутся в tickets своего пространства.
create table if not exists nimbus.seed_tickets (
    ticket_id text primary key,
    user_id text not null,
    tenant_id text not null,
    service_id text not null,
    subject text not null,
    description text not null,
    priority text not null,
    status text not null
);
create sequence if not exists nimbus.ticket_seq start 5000;
create table if not exists nimbus.tickets (
    ticket_id text primary key,
    space text not null,
    user_id text not null,
    tenant_id text not null,
    service_id text not null,
    subject text not null,
    description text not null,
    priority text not null,
    status text not null default 'open',
    idempotency_key text not null,
    request_hash text not null,
    created_at timestamptz not null default now(),
    unique (space, user_id, idempotency_key)
);
create table if not exists nimbus.faults (
    space text not null,
    kind text not null,
    remaining int not null,
    primary key (space, kind)
);

-- app
create table if not exists app.documents (
    document_id text not null,
    version int not null,
    title text not null,
    text text not null,
    scope text not null,
    tenant_id text,
    status text not null,
    source_kind text not null,
    content_hash text not null,
    loaded_at timestamptz not null default now(),
    primary key (document_id, version)
);
create table if not exists app.conversations (
    id uuid primary key,
    space text not null,
    user_id text not null,
    tenant_id text not null,
    created_at timestamptz not null default now()
);
create table if not exists app.requests (
    id uuid primary key,
    space text not null,
    conversation_id uuid not null references app.conversations(id),
    user_id text not null,
    user_text text not null,
    idempotency_key text,
    input_hash text not null,
    config_version text not null,
    config_hash text not null,
    status text not null,            -- running / completed / failed / cancelled / limit
    reason text,
    started_at timestamptz not null default now(),
    finished_at timestamptz,
    ttft_ms int,
    total_ms int,
    llm_calls int not null default 0,
    llm_retries int not null default 0,
    tokens_in int not null default 0,
    tokens_out int not null default 0,
    cost_usd numeric(12, 8) not null default 0,
    tool_calls int not null default 0,
    answer text,
    partial_text text,
    trace_id text,
    meta jsonb not null default '{}'
);
create unique index if not exists requests_idem on app.requests (conversation_id, idempotency_key)
    where idempotency_key is not null;
-- один выполняющийся запрос на диалог: второй получает 409
create unique index if not exists requests_one_running on app.requests (conversation_id)
    where status = 'running';
create table if not exists app.messages (
    id bigserial primary key,
    conversation_id uuid not null references app.conversations(id),
    request_id uuid not null references app.requests(id),
    role text not null,
    content text not null,
    created_at timestamptz not null default now()
);
create table if not exists app.tool_calls (
    id bigserial primary key,
    request_id uuid not null references app.requests(id),
    step int not null,
    name text not null,
    args jsonb,
    status text not null,            -- ok / error / denied / invalid / duplicate
    result jsonb,
    duration_ms int,
    created_at timestamptz not null default now()
);
create table if not exists app.proposals (
    id uuid primary key,
    space text not null,
    conversation_id uuid not null references app.conversations(id),
    request_id uuid not null,
    user_id text not null,
    tenant_id text not null,
    content jsonb not null,
    content_hash text not null,
    status text not null,            -- pending / superseded / confirmed
    ticket_id text,
    created_at timestamptz not null default now()
);
create table if not exists app.confirmations (
    space text not null,
    user_id text not null,
    idempotency_key text not null,
    proposal_id uuid not null,
    status text not null,            -- in_progress / done / unknown
    ticket_id text,
    attempts int not null default 0,
    updated_at timestamptz not null default now(),
    primary key (space, user_id, idempotency_key)
);
create table if not exists app.memory_facts (
    id uuid primary key,
    space text not null,
    user_id text not null,
    key text not null,
    value text not null,
    version int not null,
    deleted boolean not null default false,
    updated_at timestamptz not null default now(),
    unique (space, user_id, key)
);
create table if not exists app.faults (
    space text not null,
    kind text not null,
    remaining int not null,
    primary key (space, kind)
);

-- vec
create table if not exists vec.chunks (
    chunk_id text primary key,       -- document_id:vN:i
    document_id text not null,
    version int not null,
    chunk_index int not null,
    scope text not null,
    tenant_id text,
    status text not null,
    source_kind text not null,
    title text not null,
    text text not null,
    content_hash text not null,
    index_version text not null,
    active boolean not null,
    embedding vector(384) not null
);
create index if not exists chunks_active on vec.chunks (active, scope, tenant_id);
create table if not exists vec.memory (
    fact_id uuid primary key,
    version int not null,
    space text not null,
    user_id text not null,
    embedding vector(384) not null
);
