"""Deadline Keeper — Telegram-бот. Тут лише логіка Telegram, уся робота з базою — в db.py."""
import asyncio
import os
import re

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove)
from dotenv import load_dotenv

import db

load_dotenv()
dp = Dispatcher()

# ---------- кнопки ----------
BTN_EMPLOYEES = "👥 Мої працівники"
BTN_ADD = "➕ Додати працівника"
BTN_EDIT = "✏️ Редагувати працівника"
BTN_DELETE = "🗑 Видалити працівника"

share_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📱 Поділитися номером", request_contact=True)]],
    resize_keyboard=True, one_time_keyboard=True,
)
manager_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_EMPLOYEES)],
              [KeyboardButton(text=BTN_ADD), KeyboardButton(text=BTN_EDIT)],
              [KeyboardButton(text=BTN_DELETE)]],
    resize_keyboard=True,
)


# ---------- кроки діалогу «Додати працівника» (FSM) ----------
class AddEmployee(StatesGroup):
    full_name = State()
    phone = State()


# ---------- крок діалогу «Редагувати»: чекаємо нове значення ----------
class EditEmployee(StatesGroup):
    value = State()


# ---------- перевірки введення ----------
NAME_RE = re.compile(r"^[A-Za-zА-Яа-яІіЇїЄєҐґ'’\- ]+$")
UA_MOBILE_CODES = {"39", "50", "63", "66", "67", "68", "73",
                   "91", "92", "93", "94", "95", "96", "97", "98", "99"}


def valid_name(text: str) -> bool:
    """Лише літери, пробіли, апостроф і дефіс; мінімум два слова, кожне від 2 літер."""
    words = text.split()
    return bool(NAME_RE.match(text)) and len(words) >= 2 and all(len(w) >= 2 for w in words)


def normalize_phone(text: str) -> str | None:
    """Повертає номер у форматі 380XXXXXXXXX або None, якщо це не український мобільний."""
    digits = re.sub(r"\D", "", text)
    if len(digits) == 10 and digits.startswith("0"):    # 0671234567 → 380671234567
        digits = "38" + digits
    if len(digits) == 12 and digits.startswith("380") and digits[3:5] in UA_MOBILE_CODES:
        return digits
    return None


# ---------- права доступу ----------
async def get_manager(telegram_id: int):
    """Повертає керівника за Telegram ID або None, якщо людина не керівник.
    Перевіряємо роль у базі, а не те, яку кнопку людина бачить."""
    user = await db.get_user_by_telegram(telegram_id)
    if user and user["role"] == "manager":
        return user
    return None


async def greet(message: Message, user):
    if user["role"] == "manager":
        await message.answer(f"Вітаю, {user['full_name']}! Ви увійшли як керівник.",
                             reply_markup=manager_kb)
    else:
        manager = await db.get_manager_name(user["manager_id"])
        await message.answer(f"Вітаю, {user['full_name']}! Ваш керівник: {manager}.",
                             reply_markup=ReplyKeyboardRemove())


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
    await message.answer("Скасовано.", reply_markup=manager_kb)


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


# ==================== запуск ====================
async def main():
    await db.connect(os.environ["DATABASE_URL"])
    bot = Bot(os.environ["BOT_TOKEN"])
    print("Бот запущено")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
