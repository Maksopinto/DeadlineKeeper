-- Deadline Keeper — схема бази даних (PostgreSQL 16)
-- Тут уся структура в одному місці. Таблиці вже створені вручну,
-- цей файл — довідка і запасний варіант: на новій порожній базі його можна виконати цілком.

-- 1. Усі люди: і керівники, і працівники
CREATE TABLE users (
    id          SERIAL PRIMARY KEY,                -- номер, база ставить сама
    full_name   TEXT NOT NULL,                     -- ПІБ, обов'язкове
    phone       TEXT NOT NULL UNIQUE,              -- номер не повторюється
    role        TEXT NOT NULL CHECK (role IN ('manager', 'employee')),
    manager_id  INTEGER REFERENCES users(id),      -- хто керівник; у самого керівника порожньо
    telegram_id BIGINT UNIQUE,                     -- з'явиться після «Поділитися номером»
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. Що треба проходити (у кожного керівника свій список)
CREATE TABLE check_types (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,                     -- «Медогляд», «Охорона праці»…
    manager_id  INTEGER NOT NULL REFERENCES users(id)
);

-- 3. У кого який термін
CREATE TABLE checks (
    id         SERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,  -- чий термін
    type_id    INTEGER NOT NULL REFERENCES check_types(id),              -- що саме
    last_date  DATE,                                                     -- коли проходив востаннє
    due_date   DATE NOT NULL,                                            -- до коли треба
    status     TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'overdue', 'done')),
    UNIQUE (user_id, type_id)                      -- один «Медогляд» на людину
);

-- 4. Які нагадування надіслали і чи підтвердили
CREATE TABLE reminders (
    id              SERIAL PRIMARY KEY,
    check_id        INTEGER NOT NULL REFERENCES checks(id) ON DELETE CASCADE,
    days_before     INTEGER NOT NULL,              -- 30, 7 або 1; -1 = прострочено
    due_date        DATE NOT NULL,                 -- для якої дати терміну це нагадування
    sent_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    acknowledged_at TIMESTAMPTZ                    -- порожньо = ще не натиснув «Ознайомлений»
);
