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
