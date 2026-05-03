import asyncio
import os
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "vpn_bot.db"


@dataclass(frozen=True)
class Tariff:
    code: str
    title: str
    description: str
    amount_rub: int
    duration_days: int


DEFAULT_TARIFFS = {
    "month": Tariff(
        code="month",
        title="VPN на 1 месяц",
        description="Доступ к VPN на 30 дней",
        amount_rub=299,
        duration_days=30,
    ),
    "year": Tariff(
        code="year",
        title="VPN на 1 год (скидка)",
        description="Доступ к VPN на 365 дней со скидкой",
        amount_rub=2490,
        duration_days=365,
    ),
}


class AdminStates(StatesGroup):
    waiting_tariff_data = State()


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                vpn_key TEXT,
                subscription_until TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                tariff_code TEXT NOT NULL,
                amount_rub INTEGER NOT NULL,
                currency TEXT NOT NULL,
                telegram_payment_charge_id TEXT,
                provider_payment_charge_id TEXT,
                paid_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tariffs (
                code TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                amount_rub INTEGER NOT NULL,
                duration_days INTEGER NOT NULL
            )
            """
        )
        for tariff in DEFAULT_TARIFFS.values():
            conn.execute(
                """
                INSERT OR IGNORE INTO tariffs (code, title, description, amount_rub, duration_days)
                VALUES (?, ?, ?, ?, ?)
                """,
                (tariff.code, tariff.title, tariff.description, tariff.amount_rub, tariff.duration_days),
            )
        conn.commit()


def upsert_user(telegram_id: int, username: str | None, full_name: str | None) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, username, full_name)
            VALUES (?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name
            """,
            (telegram_id, username, full_name),
        )
        conn.commit()


def get_user(telegram_id: int) -> tuple | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT telegram_id, username, full_name, vpn_key, subscription_until
            FROM users
            WHERE telegram_id = ?
            """,
            (telegram_id,),
        ).fetchone()
    return row


def get_tariffs() -> dict[str, Tariff]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT code, title, description, amount_rub, duration_days
            FROM tariffs
            ORDER BY CASE code
                WHEN 'month' THEN 1
                WHEN 'year' THEN 2
                ELSE 99
            END
            """
        ).fetchall()
    return {
        row[0]: Tariff(
            code=row[0],
            title=row[1],
            description=row[2],
            amount_rub=row[3],
            duration_days=row[4],
        )
        for row in rows
    }


def get_tariff(code: str) -> Tariff | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT code, title, description, amount_rub, duration_days
            FROM tariffs
            WHERE code = ?
            """,
            (code,),
        ).fetchone()
    if not row:
        return None
    return Tariff(code=row[0], title=row[1], description=row[2], amount_rub=row[3], duration_days=row[4])


def update_tariff(code: str, title: str, description: str, amount_rub: int, duration_days: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE tariffs
            SET title = ?, description = ?, amount_rub = ?, duration_days = ?
            WHERE code = ?
            """,
            (title, description, amount_rub, duration_days, code),
        )
        conn.commit()


def generate_vpn_key() -> str:
    return f"vpn-{secrets.token_urlsafe(18)}"


def apply_tariff_and_issue_key(telegram_id: int, tariff: Tariff) -> tuple[str, datetime]:
    now = datetime.now(timezone.utc)
    user = get_user(telegram_id)
    current_until = None
    current_key = None
    if user:
        current_key = user[3]
        subscription_until_raw = user[4]
        if subscription_until_raw:
            try:
                current_until = datetime.fromisoformat(subscription_until_raw)
            except ValueError:
                current_until = None

    if current_until and current_until > now:
        new_until = current_until + timedelta(days=tariff.duration_days)
    else:
        new_until = now + timedelta(days=tariff.duration_days)

    vpn_key = current_key or generate_vpn_key()

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE users
            SET vpn_key = ?, subscription_until = ?
            WHERE telegram_id = ?
            """,
            (vpn_key, new_until.isoformat(), telegram_id),
        )
        conn.commit()

    return vpn_key, new_until


def save_payment(
    telegram_id: int,
    tariff_code: str,
    amount_rub: int,
    currency: str,
    telegram_payment_charge_id: str,
    provider_payment_charge_id: str,
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO payments (
                telegram_id,
                tariff_code,
                amount_rub,
                currency,
                telegram_payment_charge_id,
                provider_payment_charge_id,
                paid_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                telegram_id,
                tariff_code,
                amount_rub,
                currency,
                telegram_payment_charge_id,
                provider_payment_charge_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()


def is_admin(user_id: int, admin_ids: set[int]) -> bool:
    return user_id in admin_ids


def main_menu(user_id: int, admin_ids: set[int]) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text="Аккаунт"), KeyboardButton(text="Выбрать тариф")]]
    if is_admin(user_id, admin_ids):
        rows.append([KeyboardButton(text="Админ панель")])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
    )


def format_status(subscription_until_raw: str | None) -> str:
    if not subscription_until_raw:
        return "Неактивен"

    try:
        subscription_until = datetime.fromisoformat(subscription_until_raw)
    except ValueError:
        return "Неактивен"

    now = datetime.now(timezone.utc)
    if subscription_until <= now:
        return "Неактивен"
    return f"Активен до {subscription_until.astimezone().strftime('%d.%m.%Y %H:%M')}"


def build_tariff_inline_keyboard(tariffs: dict[str, Tariff]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=f"{tariff.title} - {tariff.amount_rub} RUB", callback_data=f"buy:{tariff.code}")]
        for tariff in tariffs.values()
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def show_tariffs(message: Message) -> None:
    tariffs = get_tariffs()
    if not tariffs:
        await message.answer("Тарифы пока не настроены.")
        return

    lines = ["Выберите тариф:"]
    for idx, tariff in enumerate(tariffs.values(), start=1):
        lines.append(f"{idx}) {tariff.title} - {tariff.amount_rub} RUB")
    await message.answer(
        "\n".join(lines),
        reply_markup=build_tariff_inline_keyboard(tariffs),
    )


def payload_for_tariff(tariff_code: str, user_id: int) -> str:
    return f"vpn:{tariff_code}:{user_id}"


def parse_payload(payload: str) -> tuple[str, int] | None:
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "vpn":
        return None
    tariff_code = parts[1]
    try:
        user_id = int(parts[2])
    except ValueError:
        return None
    return tariff_code, user_id


async def send_invoice_for_tariff(message: Message, bot: Bot, provider_token: str, tariff: Tariff) -> None:
    user_id = message.from_user.id
    prices = [LabeledPrice(label=tariff.title, amount=tariff.amount_rub * 100)]
    await bot.send_invoice(
        chat_id=message.chat.id,
        title=tariff.title,
        description=tariff.description,
        payload=payload_for_tariff(tariff.code, user_id),
        provider_token=provider_token,
        currency="RUB",
        prices=prices,
        start_parameter=f"vpn-{tariff.code}",
    )


def admin_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Тарифы"), KeyboardButton(text="Скачать БД")],
            [KeyboardButton(text="Назад в меню")],
        ],
        resize_keyboard=True,
    )


def admin_tariffs_inline_keyboard(tariffs: dict[str, Tariff]) -> InlineKeyboardMarkup:
    buttons = []
    for tariff in tariffs.values():
        buttons.append([InlineKeyboardButton(text=f"Изменить {tariff.code}", callback_data=f"admin_edit:{tariff.code}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def parse_admin_ids(raw_admin_ids: str | None) -> set[int]:
    if not raw_admin_ids:
        return set()
    admin_ids: set[int] = set()
    for part in raw_admin_ids.split(","):
        clean = part.strip()
        if not clean:
            continue
        try:
            admin_ids.add(int(clean))
        except ValueError:
            continue
    return admin_ids


def create_dispatcher(provider_token: str, support_username: str, admin_ids: set[int]) -> Dispatcher:
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        user = message.from_user
        upsert_user(user.id, user.username, user.full_name)
        await message.answer(
            "Добро пожаловать в VPN-бот.\n"
            "Используйте кнопки ниже: аккаунт, выбор тарифа и покупка.",
            reply_markup=main_menu(user.id, admin_ids),
        )

    @dp.message(F.text == "Назад в меню")
    async def back_to_menu(message: Message) -> None:
        await message.answer("Главное меню.", reply_markup=main_menu(message.from_user.id, admin_ids))

    @dp.message(F.text == "Аккаунт")
    async def account_status(message: Message) -> None:
        user = message.from_user
        upsert_user(user.id, user.username, user.full_name)
        db_user = get_user(user.id)
        if not db_user:
            await message.answer(
                "Профиль не найден. Нажмите /start",
                reply_markup=main_menu(message.from_user.id, admin_ids),
            )
            return

        vpn_key = db_user[3] or "Пока не выдан"
        status = format_status(db_user[4])
        await message.answer(
            f"Статус: {status}\n"
            f"VPN-ключ: {vpn_key}\n\n"
            f"Поддержка: @{support_username}",
            reply_markup=main_menu(message.from_user.id, admin_ids),
        )

    @dp.message(F.text == "Выбрать тариф")
    async def choose_tariff(message: Message) -> None:
        await show_tariffs(message)

    @dp.callback_query(F.data.startswith("buy:"))
    async def pay_for_tariff(callback: CallbackQuery, bot: Bot) -> None:
        if not callback.message:
            return
        tariff_code = callback.data.split(":", maxsplit=1)[1]
        tariff = get_tariff(tariff_code)
        if not tariff:
            await callback.answer("Тариф не найден", show_alert=True)
            return
        await send_invoice_for_tariff(callback.message, bot, provider_token, tariff)
        await callback.answer()

    @dp.message(F.text == "Админ панель")
    async def admin_panel(message: Message) -> None:
        if not is_admin(message.from_user.id, admin_ids):
            await message.answer("У вас нет доступа к админ-панели.")
            return
        await message.answer("Админ-панель.", reply_markup=admin_menu())

    @dp.message(F.text == "Тарифы")
    async def admin_tariffs(message: Message) -> None:
        if not is_admin(message.from_user.id, admin_ids):
            return
        tariffs = get_tariffs()
        lines = ["Тарифы:"]
        for tariff in tariffs.values():
            lines.append(
                f"- {tariff.code}: {tariff.title} | {tariff.amount_rub} RUB | {tariff.duration_days} дней"
            )
        await message.answer("\n".join(lines), reply_markup=admin_tariffs_inline_keyboard(tariffs))

    @dp.callback_query(F.data.startswith("admin_edit:"))
    async def admin_edit_tariff(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id, admin_ids):
            await callback.answer("Нет доступа", show_alert=True)
            return
        tariff_code = callback.data.split(":", maxsplit=1)[1]
        tariff = get_tariff(tariff_code)
        if not tariff:
            await callback.answer("Тариф не найден", show_alert=True)
            return

        await state.set_state(AdminStates.waiting_tariff_data)
        await state.update_data(tariff_code=tariff_code)
        await callback.message.answer(
            "Отправьте новые данные тарифа одной строкой:\n"
            "Название | Описание | Цена_в_RUB | Дней\n\n"
            "Пример:\n"
            "VPN на 1 месяц | Доступ на 30 дней | 349 | 30"
        )
        await callback.answer()

    @dp.message(AdminStates.waiting_tariff_data)
    async def admin_save_tariff(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id, admin_ids):
            await state.clear()
            return

        data = await state.get_data()
        tariff_code = data.get("tariff_code")
        if not tariff_code:
            await state.clear()
            await message.answer("Сессия редактирования истекла.")
            return

        parts = [part.strip() for part in message.text.split("|")]
        if len(parts) != 4:
            await message.answer("Неверный формат. Используйте: Название | Описание | Цена_в_RUB | Дней")
            return

        title, description, amount_text, days_text = parts
        try:
            amount_rub = int(amount_text)
            duration_days = int(days_text)
        except ValueError:
            await message.answer("Цена и дни должны быть числами.")
            return
        if amount_rub <= 0 or duration_days <= 0:
            await message.answer("Цена и дни должны быть больше нуля.")
            return

        update_tariff(
            code=tariff_code,
            title=title,
            description=description,
            amount_rub=amount_rub,
            duration_days=duration_days,
        )
        await state.clear()
        await message.answer("Тариф обновлен.", reply_markup=admin_menu())

    @dp.message(F.text == "Скачать БД")
    async def admin_download_db(message: Message) -> None:
        if not is_admin(message.from_user.id, admin_ids):
            return
        if not DB_PATH.exists():
            await message.answer("Файл базы данных не найден.")
            return
        db_file = FSInputFile(DB_PATH)
        await message.answer_document(document=db_file, caption="Текущая база данных бота.")

    @dp.pre_checkout_query()
    async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery) -> None:
        payload_data = parse_payload(pre_checkout_query.invoice_payload)
        if not payload_data:
            await pre_checkout_query.answer(ok=False, error_message="Некорректный платеж.")
            return
        tariff_code, user_id = payload_data
        if not get_tariff(tariff_code) or user_id != pre_checkout_query.from_user.id:
            await pre_checkout_query.answer(ok=False, error_message="Платеж отклонен.")
            return

        await pre_checkout_query.answer(ok=True)

    @dp.message(F.successful_payment)
    async def process_successful_payment(message: Message) -> None:
        payment = message.successful_payment
        payload_data = parse_payload(payment.invoice_payload)
        if not payload_data:
            await message.answer("Платеж получен, но не удалось обработать тариф. Напишите в поддержку.")
            return

        tariff_code, user_id = payload_data
        tariff = get_tariff(tariff_code)
        if user_id != message.from_user.id or not tariff:
            await message.answer("Платеж не прошел верификацию. Напишите в поддержку.")
            return

        upsert_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
        vpn_key, new_until = apply_tariff_and_issue_key(message.from_user.id, tariff)
        save_payment(
            telegram_id=message.from_user.id,
            tariff_code=tariff.code,
            amount_rub=payment.total_amount // 100,
            currency=payment.currency,
            telegram_payment_charge_id=payment.telegram_payment_charge_id,
            provider_payment_charge_id=payment.provider_payment_charge_id,
        )

        await message.answer(
            "Оплата подтверждена.\n"
            f"Ваш VPN-ключ: {vpn_key}\n"
            f"Подписка активна до: {new_until.astimezone().strftime('%d.%m.%Y %H:%M')}\n\n"
            "Сохраните ключ в надежном месте.",
            reply_markup=main_menu(message.from_user.id, admin_ids),
        )

    return dp


async def main() -> None:
    load_dotenv()

    bot_token = os.getenv("BOT_TOKEN")
    provider_token = os.getenv("PAYMENT_PROVIDER_TOKEN")
    support_username = os.getenv("SUPPORT_USERNAME", "support")
    admin_ids = parse_admin_ids(os.getenv("ADMIN_IDS"))

    if not bot_token:
        raise RuntimeError("BOT_TOKEN is not set in .env")
    if not provider_token:
        raise RuntimeError("PAYMENT_PROVIDER_TOKEN is not set in .env")

    init_db()
    bot = Bot(token=bot_token)
    dp = create_dispatcher(
        provider_token=provider_token,
        support_username=support_username,
        admin_ids=admin_ids,
    )

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
