"""Deadline Keeper — Telegram-бот. Тут лише логіка Telegram, уся робота з базою — в db.py."""
import asyncio
import os
import re
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove)
from dotenv import load_dotenv

import ai
import db

load_dotenv()
dp = Dispatcher()

# ---------- кнопки ----------
BTN_EMPLOYEES = "👥 Мої працівники"
BTN_ADD = "➕ Додати працівника"
BTN_EDIT = "✏️ Редагувати працівника"
BTN_DELETE = "🗑 Видалити працівника"
BTN_OVERVIEW = "📅 Терміни"
BTN_TYPES = "📋 Види перевірок"
BTN_MY_CHECKS = "📋 Мої терміни"

KYIV = ZoneInfo("Europe/Kyiv")
REMIND_DAYS = (30, 7, 1)      # за скільки днів нагадувати
REMIND_HOUR = 9               # не раніше 9:00 за Києвом
CHECK_EVERY_SEC = 600         # планувальник прокидається раз на 10 хвилин
AI_ENABLED = bool(os.environ.get("ANTHROPIC_API_KEY"))
PHOTO_LIMIT_PER_DAY = 10      # захист бюджету API: не більше N фото на людину за день
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_photo_count: dict[tuple[int, date], int] = {}

share_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📱 Поділитися номером", request_contact=True)]],
    resize_keyboard=True, one_time_keyboard=True,
)
manager_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_EMPLOYEES), KeyboardButton(text=BTN_OVERVIEW)],
              [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_EDIT)],
              [KeyboardButton(text=BTN_DELETE), KeyboardButton(text=BTN_TYPES)]],
    resize_keyboard=True,
)
employee_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_MY_CHECKS)]],
    resize_keyboard=True,
)


# ---------- кроки діалогу «Додати працівника» (FSM) ----------
class AddEmployee(StatesGroup):
    full_name = State()
    phone = State()


# ---------- крок діалогу «Редагувати»: чекаємо нове значення ----------
class EditEmployee(StatesGroup):
    value = State()


# ---------- кроки: новий вид перевірки / дата терміну ----------
class AddType(StatesGroup):
    name = State()


class RenameType(StatesGroup):
    name = State()


class SetDate(StatesGroup):
    due_date = State()


class PhotoConfirm(StatesGroup):
    waiting = State()       # ШІ розпізнав довідку, чекаємо «Зберегти» від працівника


# ---------- перевірки введення ----------
NAME_RE = re.compile(r"^[A-Za-zА-Яа-яІіЇїЄєҐґ'’\- ]+$")
UA_MOBILE_CODES = {"39", "50", "63", "66", "67", "68", "73",
                   "91", "92", "93", "94", "95", "96", "97", "98", "99"}


def valid_name(text: str) -> bool:
    """Лише літери, пробіли, апостроф і дефіс; мінімум два слова, кожне від 2 літер."""
    words = text.split()
    return bool(NAME_RE.match(text)) and len(words) >= 2 and all(len(w) >= 2 for w in words)


def valid_type_name(name: str) -> bool:
    """Назва виду: 2–60 символів і хоча б дві літери (щоб не пройшов номер телефону)."""
    letters = re.findall(r"[A-Za-zА-Яа-яІіЇїЄєҐґ]", name)
    return 2 <= len(name) <= 60 and len(letters) >= 2


def normalize_phone(text: str) -> str | None:
    """Повертає номер у форматі 380XXXXXXXXX або None, якщо це не український мобільний."""
    digits = re.sub(r"\D", "", text)
    if len(digits) == 10 and digits.startswith("0"):    # 0671234567 → 380671234567
        digits = "38" + digits
    if len(digits) == 12 and digits.startswith("380") and digits[3:5] in UA_MOBILE_CODES:
        return digits
    return None


# ---------- дати ----------
def today() -> date:
    """Сьогоднішня дата за Києвом (на VPS годинник буде в UTC, тому явно вказуємо пояс)."""
    return datetime.now(KYIV).date()


def parse_date(text: str) -> date | None:
    """Приймає 15.01.2027 (також 15/01/2027, 15-01-2027). Повертає дату або None."""
    text = re.sub(r"[/\-]", ".", text.strip())
    try:
        return datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        return None


def status_line(due: date | None) -> str:
    """Іконка й підпис для терміну: скільки днів лишилось або на скільки прострочено."""
    if due is None:
        return "⚪ дату не вказано"
    days = (due - today()).days
    d = due.strftime("%d.%m.%Y")
    if days < 0:
        return f"🔴 {d} — прострочено на {-days} дн."
    if days == 0:
        return f"🔴 {d} — сьогодні!"
    if days <= 7:
        return f"🟠 {d} — через {days} дн."
    if days <= 30:
        return f"🟡 {d} — через {days} дн."
    return f"🟢 {d} — через {days} дн."


# ---------- права доступу ----------
async def get_manager(telegram_id: int):
    """Повертає керівника за Telegram ID або None, якщо людина не керівник.
    Перевіряємо роль у базі, а не те, яку кнопку людина бачить."""
    user = await db.get_user_by_telegram(telegram_id)
    if user and user["role"] == "manager":
        return user
    return None


async def get_employee_user(telegram_id: int):
    """Повертає працівника за Telegram ID або None."""
    user = await db.get_user_by_telegram(telegram_id)
    if user and user["role"] == "employee":
        return user
    return None


async def greet(message: Message, user):
    if user["role"] == "manager":
        await message.answer(f"Вітаю, {user['full_name']}! Ви увійшли як керівник.",
                             reply_markup=manager_kb)
    else:
        manager = await db.get_manager_name(user["manager_id"])
        await message.answer(f"Вітаю, {user['full_name']}! Ваш керівник: {manager}.",
                             reply_markup=employee_kb)


# ==================== реєстрація ====================
@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    user = await db.get_user_by_telegram(message.from_user.id)
    if user:
        await greet(message, user)
    else:
        await message.answer("Щоб увійти, поділіться номером телефону 👇", reply_markup=share_kb)


@dp.message(F.contact)
async def got_contact(message: Message):
    # приймаємо лише власний номер, а не чужий контакт із телефонної книги
    if message.contact.user_id != message.from_user.id:
        await message.answer("Надішліть, будь ласка, свій номер кнопкою нижче.", reply_markup=share_kb)
        return
    phone = re.sub(r"\D", "", message.contact.phone_number)
    user = await db.get_user_by_phone(phone)
    if not user:
        await message.answer("Вашого номера немає в системі. Зверніться до свого керівника.",
                             reply_markup=ReplyKeyboardRemove())
        return
    await db.link_telegram(user["id"], message.from_user.id)
    await greet(message, user)


# ==================== скасування (працює на будь-якому кроці) ====================
@dp.message(Command("cancel"), StateFilter("*"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    user = await db.get_user_by_telegram(message.from_user.id)
    kb = manager_kb if user and user["role"] == "manager" else employee_kb
    await message.answer("Скасовано.", reply_markup=kb)


# ==================== список працівників ====================
@dp.message(F.text == BTN_EMPLOYEES)
async def list_employees(message: Message):
    manager = await get_manager(message.from_user.id)
    if not manager:
        return
    employees = await db.get_employees(manager["id"])
    if not employees:
        await message.answer("У вас поки немає працівників. Додайте першого кнопкою ➕")
        return
    lines = [f"{i}. {e['full_name']} — {e['phone']}" for i, e in enumerate(employees, 1)]
    await message.answer("Ваші працівники:\n\n" + "\n".join(lines))


# ==================== додавання працівника ====================
@dp.message(F.text == BTN_ADD)
async def add_start(message: Message, state: FSMContext):
    if not await get_manager(message.from_user.id):
        return
    await state.set_state(AddEmployee.full_name)
    await message.answer("Введіть ПІБ працівника (або /cancel, щоб скасувати):",
                         reply_markup=ReplyKeyboardRemove())


@dp.message(AddEmployee.full_name, F.text)
async def add_name(message: Message, state: FSMContext):
    name = " ".join(message.text.split())          # прибираємо зайві пробіли
    if not valid_name(name):
        await message.answer("Введіть ПІБ літерами, мінімум ім'я та прізвище:")
        return
    await state.update_data(full_name=name)        # запам'ятовуємо до наступного кроку
    await state.set_state(AddEmployee.phone)
    await message.answer("Тепер номер телефону, наприклад 0671234567:")


@dp.message(AddEmployee.phone, F.text)
async def add_phone(message: Message, state: FSMContext):
    phone = normalize_phone(message.text)
    if not phone:
        await message.answer("Не схоже на український мобільний номер. Спробуйте ще раз, "
                             "наприклад 0671234567:")
        return
    manager = await get_manager(message.from_user.id)
    if not manager:
        await state.clear()
        return
    data = await state.get_data()
    try:
        await db.add_employee(data["full_name"], phone, manager["id"])
    except asyncpg.UniqueViolationError:
        await message.answer("Цей номер уже є в системі. Введіть інший або /cancel:")
        return
    await state.clear()
    await message.answer(f"✅ {data['full_name']} додано.\nТепер працівник може запустити бота "
                         f"й натиснути «Поділитися номером».", reply_markup=manager_kb)


# ==================== вибір працівника кнопками (для редагування й видалення) ====================
def employees_kb(employees, prefix: str) -> InlineKeyboardMarkup:
    """Кнопка під повідомленням для кожного працівника; у callback_data ховаємо дію та id."""
    rows = [[InlineKeyboardButton(text=e["full_name"], callback_data=f"{prefix}:{e['id']}")]
            for e in employees]
    rows.append([InlineKeyboardButton(text="↩️ Скасувати", callback_data="pick_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "pick_cancel")
async def pick_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Скасовано.")
    await callback.answer()


# ==================== редагування працівника ====================
@dp.message(F.text == BTN_EDIT)
async def edit_start(message: Message):
    manager = await get_manager(message.from_user.id)
    if not manager:
        return
    employees = await db.get_employees(manager["id"])
    if not employees:
        await message.answer("У вас немає працівників.")
        return
    await message.answer("Кого редагувати?", reply_markup=employees_kb(employees, "edit"))


@dp.callback_query(F.data.startswith("edit:"))
async def edit_choose_field(callback: CallbackQuery):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    employee_id = int(callback.data.split(":")[1])
    employee = await db.get_employee(employee_id, manager["id"])
    if not employee:
        await callback.message.edit_text("Цього працівника вже немає у вашому списку.")
        await callback.answer()
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 ПІБ", callback_data=f"editf:name:{employee_id}"),
         InlineKeyboardButton(text="📱 Телефон", callback_data=f"editf:phone:{employee_id}")],
        [InlineKeyboardButton(text="↩️ Скасувати", callback_data="pick_cancel")],
    ])
    await callback.message.edit_text(
        f"{employee['full_name']} — {employee['phone']}\nЩо змінити?", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("editf:"))
async def edit_ask_value(callback: CallbackQuery, state: FSMContext):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    _, field, employee_id = callback.data.split(":")
    employee = await db.get_employee(int(employee_id), manager["id"])
    if not employee:
        await callback.message.edit_text("Цього працівника вже немає у вашому списку.")
        await callback.answer()
        return
    # запам'ятовуємо, кого і що міняємо, і чекаємо нове значення
    await state.set_state(EditEmployee.value)
    await state.update_data(employee_id=int(employee_id), field=field)
    prompt = ("Введіть новий ПІБ:" if field == "name"
              else "Введіть новий номер, наприклад 0671234567:")
    await callback.message.edit_text(f"{employee['full_name']}\n{prompt}\n(або /cancel)")
    await callback.answer()


@dp.message(EditEmployee.value, F.text)
async def edit_save(message: Message, state: FSMContext):
    manager = await get_manager(message.from_user.id)
    if not manager:
        await state.clear()
        return
    data = await state.get_data()
    if data["field"] == "name":
        value = " ".join(message.text.split())
        if not valid_name(value):
            await message.answer("Введіть ПІБ літерами, мінімум ім'я та прізвище:")
            return
        ok = await db.update_employee_name(data["employee_id"], manager["id"], value)
    else:
        value = normalize_phone(message.text)
        if not value:
            await message.answer("Не схоже на український мобільний номер. Спробуйте ще раз:")
            return
        try:
            ok = await db.update_employee_phone(data["employee_id"], manager["id"], value)
        except asyncpg.UniqueViolationError:
            await message.answer("Цей номер уже є в системі. Введіть інший або /cancel:")
            return
    await state.clear()
    if ok:
        await message.answer(f"✅ Збережено: {value}", reply_markup=manager_kb)
    else:
        await message.answer("Цього працівника вже немає у вашому списку.", reply_markup=manager_kb)


# ==================== видалення працівника ====================
@dp.message(F.text == BTN_DELETE)
async def delete_start(message: Message):
    manager = await get_manager(message.from_user.id)
    if not manager:
        return
    employees = await db.get_employees(manager["id"])
    if not employees:
        await message.answer("У вас немає працівників.")
        return
    await message.answer("Кого видалити?", reply_markup=employees_kb(employees, "del"))


@dp.callback_query(F.data.startswith("del:"))
async def delete_ask(callback: CallbackQuery):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    employee_id = int(callback.data.split(":")[1])
    employee = await db.get_employee(employee_id, manager["id"])
    if not employee:
        await callback.message.edit_text("Цього працівника вже немає у вашому списку.")
        await callback.answer()
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Так, видалити", callback_data=f"delok:{employee_id}"),
        InlineKeyboardButton(text="↩️ Ні", callback_data="pick_cancel"),
    ]])
    await callback.message.edit_text(
        f"Видалити {employee['full_name']} ({employee['phone']})?\n"
        f"Разом з ним зникнуть усі його терміни й нагадування.", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("delok:"))
async def delete_confirm(callback: CallbackQuery):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    employee_id = int(callback.data.split(":")[1])
    name = await db.delete_employee(employee_id, manager["id"])
    text = f"✅ {name} видалено." if name else "Цього працівника вже немає у вашому списку."
    await callback.message.edit_text(text)
    await callback.answer()


# ==================== види перевірок (керівник) ====================
@dp.message(F.text == BTN_TYPES)
async def types_list(message: Message):
    manager = await get_manager(message.from_user.id)
    if not manager:
        return
    types = await db.get_types(manager["id"])
    text = ("Види перевірок:\n\n" + "\n".join(f"• {t['name']}" for t in types)
            if types else "Видів перевірок ще немає.")
    rows = [[InlineKeyboardButton(text="➕ Додати вид", callback_data="type_add")]]
    if types:
        rows.append([InlineKeyboardButton(text="✏️ Перейменувати", callback_data="type_ren_pick"),
                     InlineKeyboardButton(text="🗑 Видалити", callback_data="type_del_pick")])
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def types_kb(types, prefix: str) -> InlineKeyboardMarkup:
    """Кнопка для кожного виду; у callback_data — дія та id виду."""
    rows = [[InlineKeyboardButton(text=t["name"], callback_data=f"{prefix}:{t['id']}")] for t in types]
    rows.append([InlineKeyboardButton(text="↩️ Скасувати", callback_data="pick_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data.in_({"type_ren_pick", "type_del_pick"}))
async def type_pick(callback: CallbackQuery):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    types = await db.get_types(manager["id"])
    if callback.data == "type_ren_pick":
        await callback.message.edit_text("Який вид перейменувати?", reply_markup=types_kb(types, "tren"))
    else:
        await callback.message.edit_text("Який вид видалити?", reply_markup=types_kb(types, "tdel"))
    await callback.answer()


@dp.callback_query(F.data.startswith("tren:"))
async def type_rename_start(callback: CallbackQuery, state: FSMContext):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    t = await db.get_type(int(callback.data.split(":")[1]), manager["id"])
    if not t:
        await callback.message.edit_text("Цього виду вже немає.")
        await callback.answer()
        return
    await state.set_state(RenameType.name)
    await state.update_data(type_id=t["id"])
    await callback.message.edit_text(f"Нова назва для «{t['name']}» (або /cancel):")
    await callback.answer()


@dp.message(RenameType.name, F.text)
async def type_rename_save(message: Message, state: FSMContext):
    manager = await get_manager(message.from_user.id)
    if not manager:
        await state.clear()
        return
    name = " ".join(message.text.split())
    data = await state.get_data()
    if not valid_type_name(name):
        await message.answer("Назва має бути від 2 до 60 символів і містити літери:")
        return
    if await db.type_exists(manager["id"], name, exclude_id=data["type_id"]):
        await message.answer("Такий вид уже є. Введіть іншу назву або /cancel:")
        return
    ok = await db.rename_type(data["type_id"], manager["id"], name)
    await state.clear()
    await message.answer(f"✅ Перейменовано: «{name}»" if ok else "Цього виду вже немає.",
                         reply_markup=manager_kb)


@dp.callback_query(F.data.startswith("tdel:"))
async def type_delete_ask(callback: CallbackQuery):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    t = await db.get_type(int(callback.data.split(":")[1]), manager["id"])
    if not t:
        await callback.message.edit_text("Цього виду вже немає.")
        await callback.answer()
        return
    n = await db.count_type_dates(t["id"])
    warn = f"\nРазом з ним зникнуть дати працівників: {n} шт." if n else ""
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Так, видалити", callback_data=f"tdelok:{t['id']}"),
        InlineKeyboardButton(text="↩️ Ні", callback_data="pick_cancel"),
    ]])
    await callback.message.edit_text(f"Видалити вид «{t['name']}»?{warn}", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("tdelok:"))
async def type_delete_confirm(callback: CallbackQuery):
    manager = await get_manager(callback.from_user.id)
    if not manager:
        await callback.answer()
        return
    name = await db.delete_type(int(callback.data.split(":")[1]), manager["id"])
    await callback.message.edit_text(f"✅ Вид «{name}» видалено." if name else "Цього виду вже немає.")
    await callback.answer()


@dp.callback_query(F.data == "type_add")
async def type_add_start(callback: CallbackQuery, state: FSMContext):
    if not await get_manager(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(AddType.name)
    await callback.message.answer("Назва нового виду, наприклад «Пожежна безпека» (або /cancel):")
    await callback.answer()


@dp.message(AddType.name, F.text)
async def type_add_save(message: Message, state: FSMContext):
    manager = await get_manager(message.from_user.id)
    if not manager:
        await state.clear()
        return
    name = " ".join(message.text.split())
    if not valid_type_name(name):
        await message.answer("Назва має бути від 2 до 60 символів і містити літери:")
        return
    if await db.type_exists(manager["id"], name):
        await message.answer("Такий вид уже є. Введіть іншу назву або /cancel:")
        return
    await db.add_type(manager["id"], name)
    await state.clear()
    await message.answer(f"✅ Вид «{name}» додано. Працівники побачать його в «Мої терміни».",
                         reply_markup=manager_kb)


# ==================== загальна картина термінів (керівник) ====================
@dp.message(F.text == BTN_OVERVIEW)
async def overview(message: Message):
    manager = await get_manager(message.from_user.id)
    if not manager:
        return
    rows = await db.get_overview(manager["id"])
    if not rows:
        await message.answer("Немає даних: додайте працівників і види перевірок.")
        return
    # групуємо рядки по людях: {ПІБ: [рядки]}
    by_person: dict[str, list[str]] = {}
    for r in rows:
        ack = {True: " · ✅ ознайомлений", False: " · ⏳ не підтвердив"}.get(r["ack"], "")
        by_person.setdefault(r["full_name"], []).append(
            f"   {r['name']}: {status_line(r['due_date'])}{ack}")
    parts = [f"👤 {name}\n" + "\n".join(lines) for name, lines in by_person.items()]
    await message.answer("Терміни ваших працівників:\n\n" + "\n\n".join(parts))


# ==================== мої терміни (працівник) ====================
async def show_my_checks(message: Message, user):
    checks = await db.get_my_checks(user["id"], user["manager_id"])
    if not checks:
        await message.answer("Ваш керівник ще не додав видів перевірок.")
        return
    lines = [f"{c['name']}: {status_line(c['due_date'])}" for c in checks]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📅 Вказати дату: {c['name']}", callback_data=f"setdate:{c['type_id']}")]
        for c in checks
    ])
    hint = "\n\n📸 Або просто надішліть фото довідки — я сам знайду дати." if AI_ENABLED else ""
    await message.answer("Ваші терміни:\n\n" + "\n".join(lines) + hint, reply_markup=kb)


@dp.message(F.text == BTN_MY_CHECKS)
async def my_checks(message: Message):
    user = await get_employee_user(message.from_user.id)
    if user:
        await show_my_checks(message, user)


@dp.callback_query(F.data.startswith("setdate:"))
async def set_date_start(callback: CallbackQuery, state: FSMContext):
    user = await get_employee_user(callback.from_user.id)
    if not user:
        await callback.answer()
        return
    type_id = int(callback.data.split(":")[1])
    # перевіряємо, що цей вид справді належить керівнику працівника
    checks = await db.get_my_checks(user["id"], user["manager_id"])
    check = next((c for c in checks if c["type_id"] == type_id), None)
    if not check:
        await callback.answer("Цього виду вже немає", show_alert=True)
        return
    await state.set_state(SetDate.due_date)
    await state.set_data({"type_id": type_id, "type_name": check["name"]})   # чистимо старі дані
    await callback.message.answer(f"До якої дати треба пройти «{check['name']}»?\n"
                                  f"Формат: ДД.ММ.РРРР, наприклад 15.01.2027 (або /cancel)")
    await callback.answer()


@dp.message(SetDate.due_date, F.text)
async def set_date_save(message: Message, state: FSMContext):
    user = await get_employee_user(message.from_user.id)
    if not user:
        await state.clear()
        return
    due = parse_date(message.text)
    if not due:
        await message.answer("Не розпізнав дату. Формат ДД.ММ.РРРР, наприклад 15.01.2027:")
        return
    if due.year > today().year + 10:
        await message.answer("Занадто далека дата, перевірте рік:")
        return
    data = await state.get_data()
    last = date.fromisoformat(data["last_date"]) if data.get("last_date") else None
    await db.set_due_date(user["id"], data["type_id"], due, last)
    await state.clear()
    await message.answer(f"✅ «{data['type_name']}»: {status_line(due)}", reply_markup=employee_kb)
    await show_my_checks(message, user)


# ==================== фото довідки → ШІ (працівник) ====================
def photo_allowed(user_id: int) -> bool:
    """Простий ліміт у пам'яті: не більше PHOTO_LIMIT_PER_DAY фото на людину за день."""
    key = (user_id, today())
    _photo_count[key] = _photo_count.get(key, 0) + 1
    return _photo_count[key] <= PHOTO_LIMIT_PER_DAY


@dp.message(F.photo | (F.document & F.document.mime_type.startswith("image/")))
async def got_photo(message: Message, state: FSMContext):
    user = await get_employee_user(message.from_user.id)
    if not user:
        return
    if not AI_ENABLED:
        await message.answer("Розпізнавання фото вимкнене. Вкажіть дату кнопкою в «📋 Мої терміни».")
        return
    if not photo_allowed(user["id"]):
        await message.answer("Ліміт фото на сьогодні вичерпано. Вкажіть дату вручну в «📋 Мої терміни».")
        return
    checks = await db.get_my_checks(user["id"], user["manager_id"])
    if not checks:
        await message.answer("Ваш керівник ще не додав видів перевірок.")
        return

    # беремо найбільшу версію фото (або файл-зображення)
    if message.photo:
        file_id, media_type, size = message.photo[-1].file_id, "image/jpeg", message.photo[-1].file_size
    else:
        file_id, media_type, size = message.document.file_id, message.document.mime_type, message.document.file_size
    if media_type not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
        await message.answer("Цей формат не підтримується. Надішліть фото (JPG або PNG).")
        return
    if size and size > MAX_IMAGE_BYTES:
        await message.answer("Файл завеликий (до 5 МБ). Надішліть фото меншого розміру.")
        return

    wait = await message.answer("🔍 Читаю документ…")
    try:
        buf = await message.bot.download(file_id)
        types = [{"type_id": c["type_id"], "name": c["name"]} for c in checks]
        res = await ai.read_certificate(buf.read(), media_type, types, today())
    except Exception:
        logging.exception("Помилка розпізнавання")
        await wait.edit_text("Не вдалося прочитати документ. Спробуйте ще раз або вкажіть дату вручну.")
        return

    if not res["is_document"]:
        await wait.edit_text("Не схоже на довідку чи посвідчення. Надішліть чіткіше фото документа.")
        return
    names = {c["type_id"]: c["name"] for c in checks}
    passed = res["passed_date"].strftime("%d.%m.%Y") if res["passed_date"] else "не знайдено"
    info = f"📄 {res['note']}\nПройдено: {passed}" if res["note"] else f"Пройдено: {passed}"

    # вид не визначено → просимо вибрати кнопкою
    if res["type_id"] is None:
        await state.set_state(PhotoConfirm.waiting)
        await state.update_data(passed=res["passed_date"] and res["passed_date"].isoformat(),
                                next=res["next_date"] and res["next_date"].isoformat())
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=c["name"], callback_data=f"phtype:{c['type_id']}")] for c in checks
        ] + [[InlineKeyboardButton(text="❌ Скасувати", callback_data="ph_cancel")]])
        await wait.edit_text(f"{info}\n\nДо якого виду перевірки це стосується?", reply_markup=kb)
        return

    await ask_photo_confirm(wait, state, res["type_id"], names[res["type_id"]],
                            res["passed_date"], res["next_date"], info)


async def ask_photo_confirm(msg: Message, state: FSMContext, type_id: int, type_name: str,
                            passed: date | None, nxt: date | None, info: str):
    """Показує, що розпізнано, і просить підтвердити. Без підтвердження нічого не зберігаємо."""
    await state.set_state(PhotoConfirm.waiting)
    await state.update_data(type_id=type_id, type_name=type_name,
                            passed=passed and passed.isoformat(), next=nxt and nxt.isoformat())
    if nxt:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Зберегти", callback_data="ph_save")],
            [InlineKeyboardButton(text="📅 Вказати іншу дату", callback_data="ph_manual"),
             InlineKeyboardButton(text="❌ Скасувати", callback_data="ph_cancel")],
        ])
        await msg.edit_text(f"{info}\n\n{type_name}: наступний термін {status_line(nxt)}\n\nЗберегти?",
                            reply_markup=kb)
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📅 Ввести дату", callback_data="ph_manual"),
             InlineKeyboardButton(text="❌ Скасувати", callback_data="ph_cancel")],
        ])
        await msg.edit_text(f"{info}\n\n{type_name}: дату наступної перевірки на документі не знайшов.",
                            reply_markup=kb)


@dp.callback_query(PhotoConfirm.waiting, F.data.startswith("phtype:"))
async def photo_pick_type(callback: CallbackQuery, state: FSMContext):
    user = await get_employee_user(callback.from_user.id)
    if not user:
        await callback.answer()
        return
    type_id = int(callback.data.split(":")[1])
    names = {c["type_id"]: c["name"] for c in await db.get_my_checks(user["id"], user["manager_id"])}
    if type_id not in names:
        await callback.answer("Цього виду вже немає", show_alert=True)
        return
    data = await state.get_data()
    passed = date.fromisoformat(data["passed"]) if data.get("passed") else None
    nxt = date.fromisoformat(data["next"]) if data.get("next") else None
    info = f"Пройдено: {passed.strftime('%d.%m.%Y') if passed else 'не знайдено'}"
    await ask_photo_confirm(callback.message, state, type_id, names[type_id], passed, nxt, info)
    await callback.answer()


@dp.callback_query(PhotoConfirm.waiting, F.data == "ph_save")
async def photo_save(callback: CallbackQuery, state: FSMContext):
    user = await get_employee_user(callback.from_user.id)
    data = await state.get_data()
    if not user or not data.get("next"):
        await callback.answer()
        return
    nxt = date.fromisoformat(data["next"])
    passed = date.fromisoformat(data["passed"]) if data.get("passed") else None
    await db.set_due_date(user["id"], data["type_id"], nxt, passed)
    await state.clear()
    await callback.message.edit_text(f"✅ Збережено. «{data['type_name']}»: {status_line(nxt)}")
    await callback.answer()


@dp.callback_query(PhotoConfirm.waiting, F.data == "ph_manual")
async def photo_manual(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.set_state(SetDate.due_date)
    await state.update_data(type_id=data["type_id"], type_name=data["type_name"], last_date=data.get("passed"))
    await callback.message.edit_text(f"До якої дати треба пройти «{data['type_name']}» наступного разу?\n"
                                     f"Формат: ДД.ММ.РРРР (або /cancel)")
    await callback.answer()


@dp.callback_query(F.data == "ph_cancel")
async def photo_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Скасовано, нічого не збережено.")
    await callback.answer()


# ==================== нагадування ====================
def pick_level(days_left: int) -> int | None:
    """Який рівень нагадування зараз актуальний: найменший з 30/7/1, до якого вже «дійшли».
    Приклад: лишилось 5 днів → 7 (30-денне вже неактуальне). Лишилось 20 → 30. Лишилось 40 → None."""
    levels = [d for d in REMIND_DAYS if days_left <= d]
    return min(levels) if levels else None


def reminder_kb(reminder_id: int, type_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Ознайомлений", callback_data=f"ack:{reminder_id}"),
        InlineKeyboardButton(text="📅 Пройшов — нова дата", callback_data=f"setdate:{type_id}"),
    ]])


async def safe_send(bot: Bot, chat_id: int | None, text: str, **kw) -> bool:
    """Надсилає повідомлення; якщо людина ще не зареєструвалась або заблокувала бота — не падаємо."""
    if not chat_id:
        return False
    try:
        await bot.send_message(chat_id, text, **kw)
        return True
    except TelegramAPIError as ex:
        logging.warning("Не вдалося надіслати %s: %s", chat_id, ex)
        return False


async def run_reminders(bot: Bot, manager_id: int | None = None) -> int:
    """Один прохід: перевіряє всі терміни й надсилає те, що треба. Повертає кількість нагадувань.
    Повторно не надішле: кожне нагадування записується в reminders, і ми перевіряємо, чи воно вже було."""
    t = today()
    sent = 0
    for c in await db.get_upcoming_checks(t + timedelta(days=max(REMIND_DAYS)), manager_id):
        days_left = (c["due_date"] - t).days
        if days_left < 0:
            await db.mark_overdue(c["check_id"])
            if await db.overdue_sent_recently(c["check_id"], c["due_date"]):
                continue
            level, title = -1, "🔴 Термін минув!"
        else:
            level = pick_level(days_left)
            if level is None or await db.reminder_exists(c["check_id"], level, c["due_date"]):
                continue
            title = "⏰ Нагадування"
        # спершу записуємо в базу (отримуємо id для кнопки), потім надсилаємо
        rid = await db.add_reminder(c["check_id"], level, c["due_date"])
        line = f"{c['type_name']}: {status_line(c['due_date'])}"
        await safe_send(bot, c["emp_tg"], f"{title}\n\n{line}",
                        reply_markup=reminder_kb(rid, c["type_id"]))
        note = "" if c["emp_tg"] else "\n⚠️ Працівник ще не зареєстрований у боті — нагадування не отримав."
        await safe_send(bot, c["mgr_tg"], f"{title}\n\n👤 {c['full_name']}\n{line}{note}")
        sent += 1
    return sent


async def reminder_loop(bot: Bot):
    """Фоновий планувальник: раз на 10 хвилин; після 9:00 за Києвом робить прохід.
    Якщо бот був вимкнений о 9:00 — надішле, щойно запуститься (нічого не губиться)."""
    while True:
        try:
            if datetime.now(KYIV).hour >= REMIND_HOUR:
                n = await run_reminders(bot)
                if n:
                    logging.info("Надіслано нагадувань: %s", n)
        except Exception:
            logging.exception("Помилка в планувальнику нагадувань")
        await asyncio.sleep(CHECK_EVERY_SEC)


@dp.callback_query(F.data.startswith("ack:"))
async def acknowledge(callback: CallbackQuery):
    user = await get_employee_user(callback.from_user.id)
    if not user:
        await callback.answer()
        return
    row = await db.acknowledge(int(callback.data.split(":")[1]), user["id"])
    if not row:
        await callback.answer("Нагадування не знайдено", show_alert=True)
        return
    # прибираємо кнопку «Ознайомлений», лишаємо «Пройшов — нова дата»
    await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📅 Пройшов — нова дата", callback_data=f"setdate:{row['type_id']}")
    ]]))
    await callback.message.answer("✅ Дякую, позначено, що ви ознайомились.")
    await safe_send(callback.bot, row["mgr_tg"],
                    f"✅ {row['full_name']} ознайомився з нагадуванням: {row['type_name']} "
                    f"(до {row['due_date'].strftime('%d.%m.%Y')})")
    await callback.answer()


@dp.message(Command("remind"))
async def remind_now(message: Message):
    """Ручний запуск перевірки для своєї команди — для тестів і демо, не чекаючи 9:00."""
    manager = await get_manager(message.from_user.id)
    if not manager:
        return
    n = await run_reminders(message.bot, manager["id"])
    await message.answer(f"Перевірку виконано. Нових нагадувань: {n}")


# ==================== запуск ====================
async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    await db.connect(os.environ["DATABASE_URL"])
    bot = Bot(os.environ["BOT_TOKEN"])
    asyncio.create_task(reminder_loop(bot))      # планувальник працює паралельно з ботом
    print("Бот запущено")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
