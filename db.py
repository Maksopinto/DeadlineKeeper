"""Усе, що стосується бази даних. Бот викликає ці функції, а SQL живе тільки тут."""
import asyncpg

pool: asyncpg.Pool | None = None


async def connect(url: str):
    """Створює пул з'єднань з базою (один раз при старті бота)."""
    global pool
    pool = await asyncpg.create_pool(url, min_size=1, max_size=5)


# ---------- користувачі ----------
async def get_user_by_telegram(telegram_id: int):
    """Шукає людину за Telegram ID (для тих, хто вже входив)."""
    return await pool.fetchrow(
        "SELECT * FROM users WHERE telegram_id = $1", telegram_id
    )


async def get_user_by_phone(phone: str):
    """Шукає людину за номером (при «Поділитися номером»)."""
    return await pool.fetchrow(
        "SELECT * FROM users WHERE phone = $1", phone
    )


async def link_telegram(user_id: int, telegram_id: int):
    """Записує Telegram ID у рядок людини, щоб наступного разу впізнати її без номера."""
    await pool.execute(
        "UPDATE users SET telegram_id = $1 WHERE id = $2", telegram_id, user_id
    )


async def get_manager_name(manager_id: int):
    """ПІБ керівника за його id."""
    return await pool.fetchval(
        "SELECT full_name FROM users WHERE id = $1", manager_id
    )


# ---------- працівники керівника ----------
async def get_employees(manager_id: int):
    """Усі підлеглі керівника, за алфавітом."""
    return await pool.fetch(
        "SELECT id, full_name, phone FROM users WHERE manager_id = $1 ORDER BY full_name",
        manager_id,
    )


async def get_employee(employee_id: int, manager_id: int):
    """Один працівник, але лише якщо він підлеглий саме цього керівника."""
    return await pool.fetchrow(
        "SELECT id, full_name, phone FROM users WHERE id = $1 AND manager_id = $2",
        employee_id, manager_id,
    )


async def add_employee(full_name: str, phone: str, manager_id: int):
    """Додає працівника, повертає його новий id."""
    return await pool.fetchval(
        """INSERT INTO users (full_name, phone, role, manager_id)
           VALUES ($1, $2, 'employee', $3)
           RETURNING id""",
        full_name, phone, manager_id,
    )


async def update_employee_name(employee_id: int, manager_id: int, full_name: str) -> bool:
    """Змінює ПІБ свого працівника. True, якщо рядок знайдено й оновлено."""
    result = await pool.execute(
        "UPDATE users SET full_name = $1 WHERE id = $2 AND manager_id = $3",
        full_name, employee_id, manager_id,
    )
    return result == "UPDATE 1"


async def update_employee_phone(employee_id: int, manager_id: int, phone: str) -> bool:
    """Змінює номер свого працівника. Якщо номер уже зайнятий — asyncpg.UniqueViolationError."""
    result = await pool.execute(
        "UPDATE users SET phone = $1 WHERE id = $2 AND manager_id = $3",
        phone, employee_id, manager_id,
    )
    return result == "UPDATE 1"


async def delete_employee(employee_id: int, manager_id: int):
    """Видаляє працівника (разом з його термінами й нагадуваннями — ON DELETE CASCADE).
    Умова manager_id не дасть видалити чужого працівника. Повертає ПІБ або None."""
    return await pool.fetchval(
        "DELETE FROM users WHERE id = $1 AND manager_id = $2 RETURNING full_name",
        employee_id, manager_id,
    )


# ---------- види перевірок ----------
async def get_types(manager_id: int):
    """Види перевірок керівника («Медогляд», «Охорона праці»…), за алфавітом."""
    return await pool.fetch(
        "SELECT id, name FROM check_types WHERE manager_id = $1 ORDER BY name", manager_id
    )


async def type_exists(manager_id: int, name: str, exclude_id: int = 0) -> bool:
    """Чи є вже в керівника вид з такою назвою (без різниці великі/малі літери).
    exclude_id — щоб при перейменуванні не враховувати сам вид, який перейменовуємо."""
    return await pool.fetchval(
        """SELECT EXISTS (SELECT 1 FROM check_types
                          WHERE manager_id = $1 AND lower(name) = lower($2) AND id <> $3)""",
        manager_id, name, exclude_id,
    )


async def get_type(type_id: int, manager_id: int):
    """Один вид, але лише якщо він належить цьому керівнику."""
    return await pool.fetchrow(
        "SELECT id, name FROM check_types WHERE id = $1 AND manager_id = $2", type_id, manager_id
    )


async def count_type_dates(type_id: int) -> int:
    """Скільки дат працівників прив'язано до виду (показуємо перед видаленням)."""
    return await pool.fetchval("SELECT COUNT(*) FROM checks WHERE type_id = $1", type_id)


async def rename_type(type_id: int, manager_id: int, name: str) -> bool:
    result = await pool.execute(
        "UPDATE check_types SET name = $1 WHERE id = $2 AND manager_id = $3", name, type_id, manager_id
    )
    return result == "UPDATE 1"


async def delete_type(type_id: int, manager_id: int):
    """Видаляє вид разом з усіма датами по ньому. Повертає назву або None.
    Транзакція: або виконаються обидва DELETE, або жоден (якщо щось піде не так посередині)."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            name = await conn.fetchval(
                "SELECT name FROM check_types WHERE id = $1 AND manager_id = $2", type_id, manager_id
            )
            if name is None:
                return None
            await conn.execute("DELETE FROM checks WHERE type_id = $1", type_id)
            await conn.execute("DELETE FROM check_types WHERE id = $1", type_id)
            return name


async def add_type(manager_id: int, name: str):
    return await pool.fetchval(
        "INSERT INTO check_types (manager_id, name) VALUES ($1, $2) RETURNING id", manager_id, name
    )


# ---------- терміни ----------
async def get_my_checks(user_id: int, manager_id: int):
    """Усі види перевірок керівника + дата працівника, якщо він її вже вніс.
    LEFT JOIN: вид показуємо навіть тоді, коли рядка в checks ще немає (дата буде NULL)."""
    return await pool.fetch(
        """SELECT t.id AS type_id, t.name, c.due_date
           FROM check_types t
           LEFT JOIN checks c ON c.type_id = t.id AND c.user_id = $1
           WHERE t.manager_id = $2
           ORDER BY t.name""",
        user_id, manager_id,
    )


async def set_due_date(user_id: int, type_id: int, due_date, last_date=None):
    """Записує дату терміну (і, якщо відома, дату останнього проходження).
    Якщо запис уже є — оновлює (ON CONFLICT ... DO UPDATE)."""
    await pool.execute(
        """INSERT INTO checks (user_id, type_id, due_date, last_date)
           VALUES ($1, $2, $3, $4)
           ON CONFLICT (user_id, type_id)
           DO UPDATE SET due_date = EXCLUDED.due_date,
                         last_date = COALESCE(EXCLUDED.last_date, checks.last_date),
                         status = 'active'""",
        user_id, type_id, due_date, last_date,
    )


async def get_overview(manager_id: int):
    """Кожен працівник × кожен вид перевірки керівника + дата (або NULL).
    CROSS JOIN дає всі пари «людина — вид», LEFT JOIN додає дату, якщо вона є."""
    return await pool.fetch(
        """SELECT u.full_name, t.name, c.due_date,
                  -- останнє нагадування по цьому терміну: чи натиснув працівник «Ознайомлений»
                  (SELECT r.acknowledged_at IS NOT NULL
                   FROM reminders r
                   WHERE r.check_id = c.id AND r.due_date = c.due_date
                   ORDER BY r.sent_at DESC LIMIT 1) AS ack
           FROM users u
           CROSS JOIN check_types t
           LEFT JOIN checks c ON c.user_id = u.id AND c.type_id = t.id
           WHERE u.manager_id = $1 AND t.manager_id = $1
           ORDER BY u.full_name, t.name""",
        manager_id,
    )


# ---------- нагадування ----------
async def get_upcoming_checks(until_date, manager_id: int | None = None):
    """Усі терміни, що настають до until_date (і прострочені), разом з людьми й Telegram ID.
    manager_id — щоб ручна перевірка /remind чіпала лише команду цього керівника."""
    return await pool.fetch(
        """SELECT c.id AS check_id, c.due_date, c.type_id, t.name AS type_name,
                  u.full_name, u.telegram_id AS emp_tg, m.telegram_id AS mgr_tg
           FROM checks c
           JOIN users u       ON u.id = c.user_id
           JOIN users m       ON m.id = u.manager_id
           JOIN check_types t ON t.id = c.type_id
           WHERE c.due_date <= $1 AND ($2::int IS NULL OR m.id = $2)""",
        until_date, manager_id,
    )


async def reminder_exists(check_id: int, days_before: int, due_date) -> bool:
    """Чи вже надсилали нагадування цього рівня (30/7/1) саме для цієї дати."""
    return await pool.fetchval(
        """SELECT EXISTS (SELECT 1 FROM reminders
                          WHERE check_id = $1 AND days_before = $2 AND due_date = $3)""",
        check_id, days_before, due_date,
    )


async def overdue_sent_recently(check_id: int, due_date, days: int = 7) -> bool:
    """Чи було нагадування про прострочення за останні N днів (повторюємо раз на тиждень)."""
    return await pool.fetchval(
        """SELECT EXISTS (SELECT 1 FROM reminders
                          WHERE check_id = $1 AND days_before = -1 AND due_date = $2
                            AND sent_at > now() - make_interval(days => $3))""",
        check_id, due_date, days,
    )


async def add_reminder(check_id: int, days_before: int, due_date) -> int:
    """Записує факт нагадування (days_before = -1 — прострочення). Повертає id для кнопки."""
    return await pool.fetchval(
        "INSERT INTO reminders (check_id, days_before, due_date) VALUES ($1, $2, $3) RETURNING id",
        check_id, days_before, due_date,
    )


async def mark_overdue(check_id: int):
    await pool.execute("UPDATE checks SET status = 'overdue' WHERE id = $1 AND status <> 'overdue'", check_id)


async def acknowledge(reminder_id: int, user_id: int):
    """Працівник натиснув «Ознайомлений». Спрацює лише для його власного нагадування.
    Повертає дані для повідомлення керівнику або None."""
    return await pool.fetchrow(
        """UPDATE reminders r SET acknowledged_at = COALESCE(r.acknowledged_at, now())
           FROM checks c
           JOIN users u       ON u.id = c.user_id
           JOIN users m       ON m.id = u.manager_id
           JOIN check_types t ON t.id = c.type_id
           WHERE r.id = $1 AND r.check_id = c.id AND c.user_id = $2
           RETURNING u.full_name, t.name AS type_name, c.type_id, m.telegram_id AS mgr_tg, c.due_date""",
        reminder_id, user_id,
    )
