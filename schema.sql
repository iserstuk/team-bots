-- ============================================================
-- Team Bots — Полная схема под ТЗ (PostgreSQL 16)
-- ============================================================

-- Пользователи
CREATE TABLE users (
    id              bigint PRIMARY KEY,
    username        text,
    tag             text NOT NULL,                          -- фейк-тег #TZYxxxx (можно менять)
    lvl             smallint NOT NULL DEFAULT 0 CHECK (lvl BETWEEN 0 AND 2),
    active          boolean NOT NULL DEFAULT true,
    role            text NOT NULL DEFAULT 'worker'          -- worker, admin, fin, academy_dir, academy_helper, tp, moderator
                    CHECK (role IN ('worker', 'admin', 'fin', 'academy_dir', 'academy_helper', 'tp', 'moderator')),
    description     text,
    mirror_id       bigint UNIQUE,
    mirror_name     text,
    mirror_token    bytea,
    payout_method   text DEFAULT 'address',                 -- address / rocket
    payout_address  text,
    community_id    bigint,
    curator_id      bigint REFERENCES users(id),
    academy_joined  boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- Заявки
CREATE TABLE applications (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    uid        bigint NOT NULL REFERENCES users(id),
    body       text NOT NULL,
    status     text NOT NULL DEFAULT 'new'
               CHECK (status IN ('new', 'prob', 'main', 'reject')),
    decided_by bigint,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX applications_one_open ON applications(uid) WHERE status = 'new';

-- Направления
CREATE TABLE directions (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title      text NOT NULL,
    button_title text,
    image_url  text,
    pct_prob   integer NOT NULL CHECK (pct_prob BETWEEN 0 AND 100),
    pct_main   integer NOT NULL CHECK (pct_main BETWEEN 0 AND 100)
);
INSERT INTO directions(title, button_title, pct_prob, pct_main)
VALUES ('Основное направление', 'Основное', 70, 75);

-- Доп. услуги
CREATE TABLE extras (
    id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title text NOT NULL,
    pct   integer NOT NULL CHECK (pct BETWEEN 0 AND 100)
);

-- Выплаты / начисления
CREATE TABLE payouts (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    uid        bigint NOT NULL REFERENCES users(id),
    dir_id     bigint NOT NULL REFERENCES directions(id),
    extra_id   bigint REFERENCES extras(id),
    gross      bigint NOT NULL CHECK (gross > 0),
    base_pct   integer NOT NULL,
    extra_pct  integer NOT NULL DEFAULT 0,
    share      bigint NOT NULL,
    src_chat   bigint NOT NULL,
    src_msg    bigint NOT NULL,
    issued_by  bigint NOT NULL,
    paid_by    bigint,
    paid_at    timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (src_chat, src_msg)
);

-- Тикеты ТП
CREATE TABLE tickets (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    uid         bigint NOT NULL REFERENCES users(id),
    origin_bot  bigint NOT NULL,
    staff_chat  bigint NOT NULL,
    question    text NOT NULL,
    answer      text,
    answered_by bigint,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Комьюнити
CREATE TABLE communities (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id        bigint NOT NULL REFERENCES users(id),
    title           text NOT NULL,
    description     text,
    pct             integer NOT NULL DEFAULT 0 CHECK (pct BETWEEN 0 AND 100),
    level           smallint NOT NULL DEFAULT 0 CHECK (level BETWEEN 0 AND 3),
    monthly_turnover bigint NOT NULL DEFAULT 0,
    max_members     integer NOT NULL DEFAULT 5,
    active          boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- Участники комьюнити
CREATE TABLE community_members (
    community_id bigint NOT NULL REFERENCES communities(id) ON DELETE CASCADE,
    uid          bigint NOT NULL REFERENCES users(id),
    joined_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (community_id, uid)
);

-- Настройки комьюнити (пороги)
CREATE TABLE community_settings (
    id              integer PRIMARY KEY DEFAULT 1,
    min_to_create   bigint NOT NULL DEFAULT 0,
    turnover_l1     bigint NOT NULL DEFAULT 0,
    turnover_l2     bigint NOT NULL DEFAULT 0,
    turnover_l3     bigint NOT NULL DEFAULT 0,
    members_l0      integer NOT NULL DEFAULT 5,
    members_l1      integer NOT NULL DEFAULT 10,
    members_l2      integer NOT NULL DEFAULT 20,
    members_l3      integer NOT NULL DEFAULT 50
);
INSERT INTO community_settings DEFAULT VALUES;

-- Академия
CREATE TABLE academy_settings (
    id              integer PRIMARY KEY DEFAULT 1,
    pct             integer NOT NULL DEFAULT 0,
    payouts_count   integer NOT NULL DEFAULT 0,
    description     text
);
INSERT INTO academy_settings DEFAULT VALUES;

-- Предупреждения / модерация
CREATE TABLE warns (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    uid        bigint NOT NULL REFERENCES users(id),
    chat_id    bigint NOT NULL,
    issued_by  bigint NOT NULL,
    reason     text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Настройки текстов и картинок (ключ-значение)
CREATE TABLE bot_config (
    key   text PRIMARY KEY,
    value text
);

-- Кнопки для рассылки
CREATE TABLE broadcast_buttons (
    id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    text   text NOT NULL,
    url    text NOT NULL,
    active boolean NOT NULL DEFAULT true
);

-- Outbox
CREATE TABLE outbox (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sender     bigint NOT NULL,
    dst        bigint NOT NULL,
    body       text NOT NULL,
    keyboard   text,
    invite_for bigint,
    tries      integer NOT NULL DEFAULT 0,
    next_try   timestamptz NOT NULL DEFAULT now(),
    failed     boolean NOT NULL DEFAULT false,
    error_type text
);
CREATE INDEX outbox_ready ON outbox(next_try, id) WHERE NOT failed;

-- Индексы для статистики
CREATE INDEX payouts_uid_created ON payouts(uid, created_at);
CREATE INDEX payouts_created ON payouts(created_at);
