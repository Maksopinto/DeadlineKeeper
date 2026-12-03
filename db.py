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


async def set_due_date(user_id: int, type_id: int, due_date):
    """Записує дату терміну. Якщо запис уже є — оновлює (ON CONFLICT ... DO UPDATE)."""
    await pool.execute(
        """INSERT INTO checks (user_id, type_id, due_date)
           VALUES ($1, $2, $3)
           ON CONFLICT (user_id, type_id)
           DO UPDATE SET due_date = EXCLUDED.due_date, status = 'active'""",
        user_id, type_id, due_date,
    )


async def get_overview(manager_id: int):
    """Кожен працівник × кожен вид перевірки керівника + дата (або NULL).
    CROSS JOIN дає всі пари «людина — вид», LEFT JOIN додає дату, якщо вона є."""
    return await pool.fetch(
        """SELECT u.full_name, t.name, c.due_date
           FROM users u
           CROSS JOIN check_types t
           LEFT JOIN checks c ON c.user_id = u.id AND c.type_id = t.id
           WHERE u.manager_id = $1 AND t.manager_id = $1
           ORDER BY u.full_name, t.name""",
        manager_id,
    )
