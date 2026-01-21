import logging
import json
from datetime import datetime
from enum import Enum
from typing import Dict, Optional

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, KeyboardButton
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

import asyncio
import os
from dotenv import load_dotenv

# Загрузка переменных окружения
load_dotenv()

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Статусы заявок
class TicketStatus(Enum):
    OPEN = "open"
    CLOSED = "closed"

# Состояния FSM
class TicketStates(StatesGroup):
    waiting_for_ticket_message = State()
    in_active_ticket = State()

# Хранилище данных
class DataStorage:
    def __init__(self):
        self.tickets = {}  # ticket_id -> ticket_data
        self.user_tickets = {}  # user_id -> list[ticket_id]
        self.user_active_tickets = {}  # user_id -> active_ticket_id
        self.topic_messages = {}  # message_id -> (ticket_id, is_from_user)
        
    def save_to_file(self, filename="data.json"):
        data = {
            "tickets": self.tickets,
            "user_tickets": self.user_tickets,
            "user_active_tickets": self.user_active_tickets,
            "topic_messages": self.topic_messages
        }
        with open(filename, 'w') as f:
            json.dump(data, f, default=str)
            
    def load_from_file(self, filename="data.json"):
        try:
            with open(filename, 'r') as f:
                data = json.load(f)
                self.tickets = {k: v for k, v in data.get("tickets", {}).items()}
                self.user_tickets = {k: v for k, v in data.get("user_tickets", {}).items()}
                self.user_active_tickets = {k: v for k, v in data.get("user_active_tickets", {}).items()}
                self.topic_messages = {k: v for k, v in data.get("topic_messages", {}).items()}
        except FileNotFoundError:
            pass
        except json.JSONDecodeError:
            logger.error("Ошибка чтения JSON файла")

# Глобальные переменные
storage = DataStorage()

def format_ticket_info(ticket: dict) -> str:
    """Форматирование информации о заявке"""
    status_emoji = "🟢" if ticket['status'] == TicketStatus.OPEN.value else "🔴"
    status_text = "Открыта" if ticket['status'] == TicketStatus.OPEN.value else "Закрыта"
    
    return (
        f"<b>Заявка #{ticket['id']}</b>\n"
        f"👤 Пользователь: @{ticket['user_name']}\n"
        f"📅 Создана: {ticket['created_at']}\n"
        f"📊 Статус: {status_emoji} {status_text}\n"
        f"📝 Сообщение: {ticket['message']}"
    )

async def create_topic_for_ticket(bot: Bot, admin_group_id: int, ticket: dict) -> int:
    """Создание темы в группе для заявки"""
    try:
        # Создаем тему в группе
        topic = await bot.create_forum_topic(
            chat_id=admin_group_id,
            name=f"#{ticket['id']} @{ticket['user_name']}"
        )
        
        # Отправляем информацию о заявке в тему
        message = await bot.send_message(
            chat_id=admin_group_id,
            text=format_ticket_info(ticket),
            message_thread_id=topic.message_thread_id,
            parse_mode=ParseMode.HTML
        )
        
        return topic.message_thread_id
    except Exception as e:
        logger.error(f"Ошибка создания темы: {e}")
        return None

async def send_to_topic(bot: Bot, admin_group_id: int, ticket_id: int, text: str, from_user: bool = True):
    """Отправка сообщения в тему заявки"""
    try:
        ticket = storage.tickets.get(str(ticket_id))
        if not ticket:
            return
            
        message_thread_id = ticket.get('topic_id')
        if not message_thread_id:
            return
            
        sender = "👤 Пользователь" if from_user else "🛡️ Админ"
        message = await bot.send_message(
            chat_id=admin_group_id,
            text=f"{sender}:\n{text}",
            message_thread_id=message_thread_id
        )
        
        # Сохраняем связь сообщения
        storage.topic_messages[str(message.message_id)] = {
            'ticket_id': ticket_id,
            'is_from_user': from_user,
            'text': text
        }
        storage.save_to_file()
        
    except Exception as e:
        logger.error(f"Ошибка отправки в тему: {e}")

async def update_ticket_status(ticket_id: int, status: TicketStatus):
    """Обновление статуса заявки"""
    ticket_id_str = str(ticket_id)
    if ticket_id_str in storage.tickets:
        storage.tickets[ticket_id_str]['status'] = status.value
        storage.save_to_file()

async def cmd_start(message: Message, state: FSMContext):
    """Обработчик команды /start"""
    await state.clear()
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📝 Новая заявка"))
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.add(KeyboardButton(text="❓ Помощь"))
    keyboard.adjust(2, 1)
    
    await message.answer(
        "👋 Добро пожаловать!\n\n"
        "💬 <b>Как это работает:</b>\n"
        "1. Нажмите 'Новая заявка'\n"
        "2. Опшите вашу потребность в автоматизации\n"
        "3. Специалист ответит вам здесь же\n"
        "4. Просто продолжайте общаться как в обычном чате!\n\n"
        "📋 Нажмите 'Мои заявки' чтобы увидеть все ваши обращения.",
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def cmd_help(message: Message):
    """Обработчик команды /help"""
    await message.answer(
        "ℹ️ <b>Справка по боту:</b>\n\n"
        "💬 <b>Чтобы получить помощь:</b>\n"
        "• Просто напишите сообщение - создастся новая заявка\n"
        "• Или нажмите 'Новая заявка'\n\n"
        "📋 <b>Мои заявки:</b>\n"
        "• Показывает все ваши обращения\n"
        "• Выберите заявку чтобы продолжить общение\n\n"
        "🔄 <b>Общение:</b>\n"
        "• В открытой заявке просто пишите сообщения\n"
        "• Администратор ответит здесь же\n"
        "• Закройте заявку когда проблема решена\n\n"
        "📞 <b>Команды:</b>\n"
        "/start - главное меню\n"
        "/help - эта справка\n"
        "/cancel - отменить текущее действие",
        parse_mode=ParseMode.HTML
    )

async def cmd_cancel(message: Message, state: FSMContext):
    """Обработчик команды /cancel"""
    current_state = await state.get_state()
    
    if current_state is None:
        await message.answer("✅ Ничего не отменено")
        return
    
    await state.clear()
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📝 Новая заявка"))
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.adjust(2)
    
    await message.answer(
        "❌ Действие отменено\n"
        "Вы вернулись в главное меню.",
        reply_markup=keyboard.as_markup(resize_keyboard=True)
    )

async def create_new_ticket(message: Message, state: FSMContext):
    """Начать создание новой заявки"""
    await message.answer(
        "📝 <b>Опишите вашу проблему или вопрос:</b>\n\n"
        "Просто напишите сообщение, и мы создадим заявку.\n"
        "Администратор ответит вам здесь же.",
        reply_markup=ReplyKeyboardRemove(),
        parse_mode=ParseMode.HTML
    )
    await state.set_state(TicketStates.waiting_for_ticket_message)

async def show_user_tickets(message: Message, state: FSMContext):
    """Показать заявки пользователя"""
    user_id_str = str(message.from_user.id)
    ticket_ids = storage.user_tickets.get(user_id_str, [])
    
    if not ticket_ids:
        await message.answer("📭 У вас пока нет заявок.")
        return
    
    tickets_info = "📋 <b>Ваши заявки:</b>\n\n"
    
    for ticket_id in ticket_ids[-10:]:  # Показываем последние 10 заявок
        ticket = storage.tickets.get(str(ticket_id))
        if ticket:
            status_emoji = "🟢" if ticket['status'] == TicketStatus.OPEN.value else "🔴"
            status_text = "Открыта" if ticket['status'] == TicketStatus.OPEN.value else "Закрыта"
            tickets_info += f"{status_emoji} <b>Заявка #{ticket_id}</b> ({status_text})\n"
            tickets_info += f"📅 {ticket['created_at']}\n"
            tickets_info += f"💬 {ticket['message'][:50]}..."
            if len(ticket.get('messages', [])) > 0:
                tickets_info += f" ({len(ticket['messages'])} сообщ.)"
            tickets_info += "\n\n"
    
    if len(ticket_ids) > 10:
        tickets_info += f"📄 Показаны последние 10 из {len(ticket_ids)} заявок\n\n"
    
    keyboard = InlineKeyboardBuilder()
    
    for ticket_id in ticket_ids[-5:]:  # Кнопки для последних 5 заявок
        ticket = storage.tickets.get(str(ticket_id))
        if ticket:
            status_emoji = "🟢" if ticket['status'] == TicketStatus.OPEN.value else "🔴"
            button_text = f"{status_emoji} Заявка #{ticket_id}"
            keyboard.add(InlineKeyboardButton(
                text=button_text,
                callback_data=f"select_ticket_{ticket_id}"
            ))
    
    keyboard.adjust(1)
    
    await message.answer(
        tickets_info,
        reply_markup=keyboard.as_markup(),
        parse_mode=ParseMode.HTML
    )

async def process_new_ticket_message(message: Message, state: FSMContext, bot: Bot, admin_group_id: int):
    """Обработка сообщения для новой заявки"""
    # Генерируем ID заявки
    ticket_id = len(storage.tickets) + 1
    
    # Создаем заявку
    ticket = {
        'id': ticket_id,
        'user_id': message.from_user.id,
        'user_name': message.from_user.username or message.from_user.first_name,
        'message': message.text,
        'status': TicketStatus.OPEN.value,
        'created_at': datetime.now().strftime("%d.%m.%Y %H:%M"),
        'messages': []  # История сообщений
    }
    
    # Сохраняем заявку
    storage.tickets[str(ticket_id)] = ticket
    
    # Добавляем в список заявок пользователя
    user_id_str = str(message.from_user.id)
    if user_id_str not in storage.user_tickets:
        storage.user_tickets[user_id_str] = []
    storage.user_tickets[user_id_str].append(ticket_id)
    
    # Устанавливаем эту заявку как активную для пользователя
    storage.user_active_tickets[user_id_str] = ticket_id
    storage.save_to_file()
    
    # Создаем тему в группе
    if admin_group_id:
        topic_id = await create_topic_for_ticket(bot, admin_group_id, ticket)
        if topic_id:
            ticket['topic_id'] = topic_id
            storage.tickets[str(ticket_id)] = ticket
    
    # Сохраняем данные
    storage.save_to_file()
    
    await state.set_state(TicketStates.in_active_ticket)
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.add(KeyboardButton(text="❌ Закрыть заявку"))
    keyboard.adjust(2)
    
    await message.answer(
        f"✅ <b>Заявка #{ticket_id} создана!</b>\n\n"
        f"📝 <b>Ваше сообщение:</b>\n{message.text}\n\n"
        f"Администратор ответит вам здесь же.\n"
        f"Просто продолжайте писать сообщения в этом чате.",
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def handle_user_in_ticket(message: Message, bot: Bot, admin_group_id: int):
    """Обработка сообщения пользователя в активной заявке"""
    user_id_str = str(message.from_user.id)
    ticket_id = storage.user_active_tickets.get(user_id_str)
    
    if not ticket_id:
        await message.answer("❌ У вас нет активной заявки. Создайте новую или выберите существующую.")
        return
    
    ticket = storage.tickets.get(str(ticket_id))
    
    if not ticket:
        await message.answer("❌ Заявка не найдена.")
        storage.user_active_tickets.pop(user_id_str, None)
        storage.save_to_file()
        return
    
    if ticket['status'] != TicketStatus.OPEN.value:
        keyboard = InlineKeyboardBuilder()
        keyboard.add(InlineKeyboardButton(
            text="🔄 Открыть заново",
            callback_data=f"reopen_ticket_{ticket_id}"
        ))
        
        await message.answer(
            f"❌ Заявка #{ticket_id} закрыта.\n"
            f"Вы не можете отправлять сообщения в закрытую заявку.",
            reply_markup=keyboard.as_markup()
        )
        return
    
    # Отправляем сообщение в тему
    if admin_group_id:
        await send_to_topic(bot, admin_group_id, ticket_id, message.text, from_user=True)
    
    # Сохраняем в историю
    if 'messages' not in ticket:
        ticket['messages'] = []
    ticket['messages'].append({
        'from': 'user',
        'text': message.text,
        'timestamp': datetime.now().isoformat()
    })
    storage.save_to_file()
    
    await message.answer("📤 <i>Сообщение отправлено администратору</i>", parse_mode=ParseMode.HTML)

async def callback_select_ticket(callback_query: types.CallbackQuery, state: FSMContext):
    """Выбор заявки для общения"""
    ticket_id = callback_query.data.replace("select_ticket_", "")
    ticket = storage.tickets.get(ticket_id)
    
    if not ticket:
        await callback_query.answer("Заявка не найдена", show_alert=True)
        return
    
    user_id_str = str(callback_query.from_user.id)
    
    # Устанавливаем эту заявку как активную
    storage.user_active_tickets[user_id_str] = int(ticket_id)
    storage.save_to_file()
    
    await state.set_state(TicketStates.in_active_ticket)
    
    status_emoji = "🟢" if ticket['status'] == TicketStatus.OPEN.value else "🔴"
    status_text = "Открыта" if ticket['status'] == TicketStatus.OPEN.value else "Закрыта"
    
    keyboard = ReplyKeyboardBuilder()
    
    if ticket['status'] == TicketStatus.OPEN.value:
        keyboard.add(KeyboardButton(text="📋 Мои заявки"))
        keyboard.add(KeyboardButton(text="❌ Закрыть заявку"))
    else:
        keyboard.add(KeyboardButton(text="📋 Мои заявки"))
        keyboard.add(KeyboardButton(text="🔄 Открыть заново"))
    
    keyboard.adjust(2)
    
    await callback_query.message.answer(
        f"{status_emoji} <b>Заявка #{ticket_id}</b> ({status_text})\n"
        f"📅 Создана: {ticket['created_at']}\n\n"
        f"📝 <b>Первое сообщение:</b>\n{ticket['message']}\n\n"
        f"💬 <b>Общение:</b>\n"
        f"Просто пишите сообщения здесь, и они отправятся администратору.\n"
        f"Ответы администратора будут приходить сюда же.",
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )
    
    # Показываем последние сообщения если они есть
    if ticket.get('messages'):
        last_messages = ticket['messages'][-3:]  # Последние 3 сообщения
        if last_messages:
            history_text = "\n📜 <b>Последние сообщения:</b>\n"
            for msg in last_messages:
                sender = "🛡️ Админ" if msg['from'] == 'admin' else "👤 Вы"
                history_text += f"\n{sender}: {msg['text'][:100]}"
                if len(msg['text']) > 100:
                    history_text += "..."
            
            await callback_query.message.answer(history_text, parse_mode=ParseMode.HTML)
    
    await callback_query.answer()

async def callback_close_ticket(callback_query: types.CallbackQuery, bot: Bot, admin_group_id: int):
    """Закрытие заявки через inline кнопку"""
    ticket_id = callback_query.data.replace("close_ticket_", "")
    await close_ticket_logic(callback_query.message, int(ticket_id), bot, admin_group_id)
    await callback_query.answer()

async def close_ticket_logic(message: Message, ticket_id: int, bot: Bot, admin_group_id: int):
    """Логика закрытия заявки"""
    await update_ticket_status(ticket_id, TicketStatus.CLOSED)
    
    # Отправляем уведомление в тему
    if admin_group_id:
        await send_to_topic(bot, admin_group_id, ticket_id, "❌ Заявка закрыта пользователем", from_user=True)
    
    # Убираем из активных
    user_id_str = str(message.from_user.id)
    if storage.user_active_tickets.get(user_id_str) == ticket_id:
        storage.user_active_tickets.pop(user_id_str, None)
        storage.save_to_file()
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📝 Новая заявка"))
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.adjust(2)
    
    await message.answer(
        f"✅ <b>Заявка #{ticket_id} закрыта.</b>\n\n"
        f"Если проблема не решена, создайте новую заявку.",
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def callback_reopen_ticket(callback_query: types.CallbackQuery, bot: Bot, admin_group_id: int):
    """Переоткрытие заявки через inline кнопку"""
    ticket_id = callback_query.data.replace("reopen_ticket_", "")
    await reopen_ticket_logic(callback_query.message, int(ticket_id), bot, admin_group_id)
    await callback_query.answer()

async def reopen_ticket_logic(message: Message, ticket_id: int, bot: Bot, admin_group_id: int):
    """Логика переоткрытия заявки"""
    await update_ticket_status(ticket_id, TicketStatus.OPEN)
    
    # Устанавливаем как активную
    user_id_str = str(message.from_user.id)
    storage.user_active_tickets[user_id_str] = ticket_id
    storage.save_to_file()
    
    # Отправляем уведомление в тему
    if admin_group_id:
        await send_to_topic(bot, admin_group_id, ticket_id, "🔄 Заявка открыта заново", from_user=True)
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.add(KeyboardButton(text="❌ Закрыть заявку"))
    keyboard.adjust(2)
    
    await message.answer(
        f"🔄 <b>Заявка #{ticket_id} открыта заново.</b>\n\n"
        f"Теперь вы можете продолжить общение с администратором.\n"
        f"Просто пишите сообщения здесь.",
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def handle_group_message(message: Message, bot: Bot, admin_group_id: int):
    """Обработка сообщений в группе (от администраторов)"""
    # Игнорируем команды в группе
    if message.text and message.text.startswith('/'):
        return
    
    # Проверяем, что сообщение в теме
    if not message.message_thread_id:
        return
    
    # Ищем заявку по ID темы
    ticket_id = None
    for tid, ticket in storage.tickets.items():
        if ticket.get('topic_id') == message.message_thread_id:
            ticket_id = int(tid)
            break
    
    if not ticket_id:
        logger.warning(f"Не найдена заявка для темы {message.message_thread_id}")
        return
    
    # Проверяем статус заявки
    ticket = storage.tickets.get(str(ticket_id))
    if not ticket:
        logger.warning(f"Заявка #{ticket_id} не найдена в хранилище")
        return
        
    if ticket['status'] != TicketStatus.OPEN.value:
        await message.reply("⚠️ Эта заявка закрыта. Новые сообщения не принимаются.")
        return
    
    # Отправляем сообщение пользователю
    try:
        await bot.send_message(
            chat_id=ticket['user_id'],
            text=f"🛡️ <b>Администратор:</b>\n{message.text}",
            parse_mode=ParseMode.HTML
        )
        
        # Сохраняем в историю сообщений
        if 'messages' not in ticket:
            ticket['messages'] = []
        ticket['messages'].append({
            'from': 'admin',
            'text': message.text,
            'timestamp': datetime.now().isoformat()
        })
        storage.save_to_file()
        
        # Сохраняем связь сообщения в теме
        storage.topic_messages[str(message.message_id)] = {
            'ticket_id': ticket_id,
            'is_from_user': False,
            'text': message.text
        }
        storage.save_to_file()
        
        logger.info(f"Сообщение из темы {message.message_thread_id} отправлено пользователю {ticket['user_id']}")
        
    except Exception as e:
        logger.error(f"Ошибка отправки сообщения пользователю: {e}")
        await message.reply(f"❌ Ошибка отправки пользователю: {str(e)}")

def register_handlers(dp: Dispatcher, bot: Bot, admin_group_id: int):
    """Регистрация обработчиков"""
    
    # Команды
    dp.message.register(cmd_start, Command("start"), F.chat.type == "private")
    dp.message.register(cmd_help, Command("help"), F.chat.type == "private")
    dp.message.register(cmd_cancel, Command("cancel"), F.chat.type == "private")
    
    # Обработка кнопок Reply Keyboard
    dp.message.register(create_new_ticket, F.text == "📝 Новая заявка", F.chat.type == "private")
    dp.message.register(show_user_tickets, F.text == "📋 Мои заявки", F.chat.type == "private")
    dp.message.register(cmd_help, F.text == "❓ Помощь", F.chat.type == "private")
    
    # Закрытие заявки через Reply Keyboard
    async def close_ticket_reply(message: Message):
        user_id_str = str(message.from_user.id)
        ticket_id = storage.user_active_tickets.get(user_id_str)
        
        if ticket_id:
            await close_ticket_logic(message, ticket_id, bot, admin_group_id)
        else:
            await message.answer("❌ У вас нет активной заявки для закрытия.")
    
    dp.message.register(close_ticket_reply, F.text == "❌ Закрыть заявку", F.chat.type == "private")
    
    # Открытие заявки заново через Reply Keyboard
    async def reopen_ticket_reply(message: Message):
        user_id_str = str(message.from_user.id)
        ticket_id = storage.user_active_tickets.get(user_id_str)
        
        if ticket_id:
            await reopen_ticket_logic(message, ticket_id, bot, admin_group_id)
        else:
            await message.answer("❌ У вас нет активной заявки для открытия.")
    
    dp.message.register(reopen_ticket_reply, F.text == "🔄 Открыть заново", F.chat.type == "private")
    
    # Callback queries
    dp.callback_query.register(callback_select_ticket, F.data.startswith("select_ticket_"))
    
    async def close_ticket_wrapper(callback_query: types.CallbackQuery):
        return await callback_close_ticket(callback_query, bot, admin_group_id)
    
    async def reopen_ticket_wrapper(callback_query: types.CallbackQuery):
        return await callback_reopen_ticket(callback_query, bot, admin_group_id)
    
    dp.callback_query.register(
        close_ticket_wrapper,
        F.data.startswith("close_ticket_")
    )
    dp.callback_query.register(
        reopen_ticket_wrapper,
        F.data.startswith("reopen_ticket_")
    )
    
    # Создание новой заявки (любое сообщение в состоянии ожидания)
    async def create_ticket_wrapper(message: Message, state: FSMContext):
        return await process_new_ticket_message(message, state, bot, admin_group_id)
    
    dp.message.register(
        create_ticket_wrapper,
        TicketStates.waiting_for_ticket_message,
        F.chat.type == "private"
    )
    
    # Общение в активной заявке
    async def in_ticket_wrapper(message: Message):
        return await handle_user_in_ticket(message, bot, admin_group_id)
    
    dp.message.register(
        in_ticket_wrapper,
        TicketStates.in_active_ticket,
        F.chat.type == "private"
    )
    
    # Автоматическое создание заявки при первом сообщении
    async def auto_create_ticket(message: Message, state: FSMContext):
        # Если пользователь просто написал сообщение без выбора меню
        await process_new_ticket_message(message, state, bot, admin_group_id)
    
    dp.message.register(
        auto_create_ticket,
        F.chat.type == "private",
        F.text  # Только текстовые сообщения
    )
    
    # Сообщения в группах (от админов)
    async def handle_group_message_wrapper(message: Message):
        return await handle_group_message(message, bot, admin_group_id)
    
    dp.message.register(
        handle_group_message_wrapper,
        lambda m: m.chat.type in ["group", "supergroup"] and 
                 not (m.text and m.text.startswith('/')) and
                 m.message_thread_id is not None
    )

async def main():
    """Основная функция"""
    
    # Получаем токен из переменных окружения
    BOT_TOKEN = os.getenv("BOT_TOKEN")
    
    if not BOT_TOKEN:
        logger.error("Не указан BOT_TOKEN в переменных окружения!")
        return
    
    # Получаем ID группы админов
    try:
        admin_group_id = int(os.getenv("ADMIN_GROUP_ID")) if os.getenv("ADMIN_GROUP_ID") else None
    except:
        admin_group_id = None
        logger.warning("ADMIN_GROUP_ID не указан или неверный формат")
    
    # Инициализация бота
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    
    # Инициализация диспетчера
    storage_fsm = MemoryStorage()
    dp = Dispatcher(storage=storage_fsm)
    
    # Загружаем данные
    storage.load_from_file()
    
    # Регистрируем обработчики
    register_handlers(dp, bot, admin_group_id)
    
    logger.info("Бот запущен...")
    logger.info(f"ID группы администраторов: {admin_group_id}")
    
    # Запуск бота
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())