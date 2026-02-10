
import logging
from logging.handlers import RotatingFileHandler
import json
import os
import pickle
import hashlib
import shutil
from datetime import datetime, timedelta
from enum import Enum
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, asdict, field
from collections import defaultdict
import asyncio
import re
from contextlib import suppress
from threading import RLock

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, KeyboardButton, CallbackQuery, FSInputFile, ContentType, BotCommand, MenuButtonCommands
from aiogram.enums import ParseMode, ChatType
from aiogram.client.default import DefaultBotProperties
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from dotenv import load_dotenv

# Загрузка переменных окружения
load_dotenv()

# ==================== ENV HELPERS ====================

ENV_WARNINGS: List[str] = []
SETTINGS_WARNINGS: List[str] = []

def _record_env_warning(message: str) -> None:
    ENV_WARNINGS.append(message)

def _record_settings_warning(message: str) -> None:
    SETTINGS_WARNINGS.append(message)

def get_env_int(name: str, default: Optional[int], min_value: Optional[int] = None, max_value: Optional[int] = None) -> Optional[int]:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        _record_env_warning(f"Некорректное значение {name}={raw!r}, используется {default}")
        return default
    if min_value is not None and value < min_value:
        _record_env_warning(f"{name} ниже минимума ({value} < {min_value}), используется {min_value}")
        return min_value
    if max_value is not None and value > max_value:
        _record_env_warning(f"{name} выше максимума ({value} > {max_value}), используется {max_value}")
        return max_value
    return value

def get_env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_id_list(raw: str) -> List[int]:
    if not raw:
        return []
    parts = re.split(r"[,\s]+", raw.strip())
    ids: List[int] = []
    for part in parts:
        if not part:
            continue
        value = _safe_int(part)
        if value is not None:
            ids.append(value)
        else:
            _record_env_warning(f"Некорректный ADMIN_ID: {part!r}, пропущен")
    return ids


def _safe_int(value: str) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_data_path(path: str, default_name: str) -> str:
    if not path:
        path = default_name
    if os.path.isabs(path):
        return path
    if os.path.isdir("data"):
        if path.startswith("data" + os.sep) or path.startswith("data/") or path.startswith("data\\"):
            return path
        return os.path.join("data", path)
    return path


def _load_settings_file(path: str) -> Dict[str, Any]:
    if not path:
        return {}
    if not os.path.exists(path):
        # Миграция старого settings.json в data/settings.json
        legacy_path = "settings.json"
        if os.path.basename(path) == "settings.json" and path != legacy_path and os.path.exists(legacy_path):
            try:
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                shutil.move(legacy_path, path)
            except OSError as exc:
                _record_settings_warning(f"Не удалось перенести settings.json: {exc}")
                return {}
        else:
            return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        _record_settings_warning("settings.json должен быть объектом JSON")
    except (json.JSONDecodeError, OSError) as exc:
        _record_settings_warning(f"Не удалось прочитать settings.json: {exc}")
    return {}

# ==================== КОНСТАНТЫ И КОНФИГУРАЦИЯ ====================

class Config:
    """Конфигурация бота"""
    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    ADMIN_IDS = parse_id_list(os.getenv("ADMIN_ID", ""))
    ADMIN_ID = ADMIN_IDS[0] if ADMIN_IDS else None
    # GROUP ID может быть отрицательным (например -100...)
    ADMIN_GROUP_ID = get_env_int("ADMIN_GROUP_ID", None)
    _RAW_DATA_FILE = os.getenv("DATA_FILE", "data.json").strip()
    _RAW_BACKUP_DIR = os.getenv("BACKUP_DIR", "backups").strip()
    BACKUP_COUNT = get_env_int("BACKUP_COUNT", 10, min_value=1, max_value=100)
    _RAW_SETTINGS_FILE = os.getenv("SETTINGS_FILE", "settings.json").strip()
    
    # Лимиты
    MAX_TICKETS_PER_USER = get_env_int("MAX_TICKETS_PER_USER", 5, min_value=1, max_value=50)
    MAX_MESSAGE_LENGTH = get_env_int("MAX_MESSAGE_LENGTH", 4000, min_value=100, max_value=5000)
    MAX_TICKETS_PER_PAGE = get_env_int("MAX_TICKETS_PER_PAGE", 10, min_value=5, max_value=50)
    AUTO_CLOSE_DAYS = get_env_int("AUTO_CLOSE_DAYS", 30, min_value=1, max_value=365)
    
    # Безопасность
    ENABLE_ENCRYPTION = get_env_bool("ENABLE_ENCRYPTION", False)
    ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY", "").strip()

    # Логи
    LOG_FILE = os.getenv("LOG_FILE", "ticket_bot.log").strip()
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    LOG_MAX_BYTES = get_env_int("LOG_MAX_BYTES", 5_000_000, min_value=100_000, max_value=100_000_000)
    LOG_BACKUP_COUNT = get_env_int("LOG_BACKUP_COUNT", 5, min_value=1, max_value=30)

    DATA_FILE = normalize_data_path(_RAW_DATA_FILE, "data.json")
    BACKUP_DIR = normalize_data_path(_RAW_BACKUP_DIR, "backups")
    SETTINGS_FILE = normalize_data_path(_RAW_SETTINGS_FILE, "settings.json")

    @classmethod
    def validate(cls, logger: logging.Logger) -> bool:
        """Валидация конфигурации при старте"""
        errors = []
        if not cls.BOT_TOKEN:
            errors.append("BOT_TOKEN не указан")
        if cls.ENABLE_ENCRYPTION and not cls.ENCRYPTION_KEY:
            errors.append("ENCRYPTION_KEY обязателен при ENABLE_ENCRYPTION=true")

        if errors:
            for error in errors:
                logger.error(f"❌ Ошибка конфигурации: {error}")
            return False

        if not cls.ADMIN_GROUP_ID:
            logger.warning("ADMIN_GROUP_ID не настроен: темы форума будут отключены")

        if cls.ENABLE_ENCRYPTION and len(cls.ENCRYPTION_KEY) < 8:
            logger.warning("ENCRYPTION_KEY слишком короткий; шифрование будет слабым")

        return True


SETTINGS_RULES = {
    "MAX_TICKETS_PER_USER": {"min": 1, "max": 50},
    "MAX_MESSAGE_LENGTH": {"min": 100, "max": 5000},
    "MAX_TICKETS_PER_PAGE": {"min": 5, "max": 50},
    "AUTO_CLOSE_DAYS": {"min": 1, "max": 365},
    "BACKUP_COUNT": {"min": 1, "max": 100},
}


def _apply_setting(param: str, value: str) -> Tuple[bool, str]:
    param = param.strip().upper()
    if param not in SETTINGS_RULES:
        return False, f"Неизвестный параметр: {param}"

    int_value = _safe_int(value)
    if int_value is None:
        return False, "Значение должно быть числом"

    rules = SETTINGS_RULES[param]
    if int_value < rules["min"] or int_value > rules["max"]:
        return False, f"Значение должно быть от {rules['min']} до {rules['max']}"

    setattr(Config, param, int_value)
    os.environ[param] = str(int_value)
    return True, f"{param} установлен в {int_value}"


def _validate_setting_value(param: str, value: str) -> Tuple[bool, str]:
    param = param.strip().upper()
    if param not in SETTINGS_RULES:
        return False, f"Неизвестный параметр: {param}"

    int_value = _safe_int(value)
    if int_value is None:
        return False, "Значение должно быть числом"

    rules = SETTINGS_RULES[param]
    if int_value < rules["min"] or int_value > rules["max"]:
        return False, f"Значение должно быть от {rules['min']} до {rules['max']}"

    return True, "OK"


def _apply_settings_overrides() -> None:
    settings = _load_settings_file(Config.SETTINGS_FILE)
    for param, value in settings.items():
        if param in SETTINGS_RULES:
            ok, msg = _apply_setting(param, str(value))
            if not ok:
                _record_settings_warning(f"{param}: {msg}")


def _save_settings_file(settings: Dict[str, Any]) -> bool:
    if not Config.SETTINGS_FILE:
        return False
    try:
        settings_dir = os.path.dirname(os.path.abspath(Config.SETTINGS_FILE))
        if settings_dir:
            os.makedirs(settings_dir, exist_ok=True)
        with open(Config.SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
        return True
    except OSError as exc:
        _record_settings_warning(f"Не удалось записать settings.json: {exc}")
        return False


_apply_settings_overrides()


def _append_settings_history(
    settings: Dict[str, Any],
    user_id: int,
    username: Optional[str],
    param: str,
    old_value: Any,
    new_value: Any,
    max_entries: int = 100,
) -> Dict[str, Any]:
    history = settings.get("_history")
    if not isinstance(history, list):
        history = []
    history.append({
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "user_id": user_id,
        "username": username or "",
        "param": param,
        "old": old_value,
        "new": new_value,
    })
    settings["_history"] = history[-max_entries:]
    return settings


def setup_logging() -> logging.Logger:
    """Настройка логирования с ротацией"""
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    level = getattr(logging, Config.LOG_LEVEL, logging.INFO)
    root_logger.setLevel(level)

    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

    file_handler = RotatingFileHandler(
        Config.LOG_FILE,
        maxBytes=Config.LOG_MAX_BYTES,
        backupCount=Config.LOG_BACKUP_COUNT,
        encoding='utf-8'
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)

    logger = logging.getLogger(__name__)
    for warning in ENV_WARNINGS:
        logger.warning(warning)
    for warning in SETTINGS_WARNINGS:
        logger.warning(warning)
    return logger


logger = setup_logging()

# ==================== ENUMS ====================

class TicketStatus(Enum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    CLOSED = "closed"
    CLOSE_REQUESTED = "close_requested"
    AWAITING_USER_RESPONSE = "awaiting_user"

class UserRole(Enum):
    USER = "user"
    MANAGER = "manager"
    ADMIN = "admin"

# ==================== DATACLASSES ====================

@dataclass
class Category:
    id: int
    name: str
    manager_id: Optional[int] = None
    manager_username: Optional[str] = None
    description: Optional[str] = None
    is_active: bool = True
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%d.%m.%Y %H:%M"))

@dataclass
class Ticket:
    id: int
    user_id: int
    user_name: str
    category_id: int
    message: str
    status: str
    created_at: str
    manager_id: Optional[int] = None
    manager_username: Optional[str] = None
    topic_id: Optional[int] = None
    close_requested_by: Optional[int] = None
    close_reason: Optional[str] = None
    rating: Optional[int] = None
    comment: Optional[str] = None
    closed_at: Optional[str] = None
    last_message_at: Optional[str] = None
    message_count: int = 0

@dataclass
class User:
    id: int
    username: Optional[str] = None
    first_name: Optional[str] = None
    role: str = UserRole.USER.value
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%d.%m.%Y %H:%M"))
    last_activity: Optional[str] = None
    ticket_count: int = 0

# ==================== СЕРИАЛИЗАТОРЫ JSON ====================

class EnhancedJSONEncoder(json.JSONEncoder):
    """Кастомный JSON encoder для обработки Enum и datetime"""
    def default(self, obj):
        if isinstance(obj, Enum):
            return obj.value
        if isinstance(obj, datetime):
            return obj.isoformat()
        if hasattr(obj, '__dict__'):
            return obj.__dict__
        return super().default(obj)

def json_serializer(obj):
    """Функция для сериализации объектов в JSON"""
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Type {type(obj)} not serializable")

# ==================== ШИФРОВАНИЕ ====================

class DataEncryptor:
    """Простое шифрование данных"""
    
    @staticmethod
    def encrypt(data: str, key: str) -> str:
        """Простое XOR шифрование (для демонстрации)"""
        if not key:
            return data
            
        key_bytes = key.encode()
        data_bytes = data.encode()
        encrypted = bytearray()
        
        for i in range(len(data_bytes)):
            encrypted.append(data_bytes[i] ^ key_bytes[i % len(key_bytes)])
        
        return encrypted.hex()
    
    @staticmethod
    def decrypt(encrypted: str, key: str) -> str:
        """Расшифровка XOR"""
        if not key:
            return encrypted
            
        key_bytes = key.encode()
        encrypted_bytes = bytes.fromhex(encrypted)
        decrypted = bytearray()
        
        for i in range(len(encrypted_bytes)):
            decrypted.append(encrypted_bytes[i] ^ key_bytes[i % len(key_bytes)])
        
        return decrypted.decode()

# ==================== STORAGE ====================

class DataStorage:
    def __init__(self):
        self._lock = RLock()
        self.tickets: Dict[str, Dict] = {}
        self.categories: Dict[str, Dict] = {}
        self.users: Dict[str, Dict] = {}
        self.user_tickets: Dict[str, List[int]] = defaultdict(list)
        self.manager_tickets: Dict[str, List[int]] = defaultdict(list)
        self.user_active_tickets: Dict[str, int] = {}
        self.topic_messages: Dict[str, Dict] = {}
        self.topic_to_ticket: Dict[str, int] = {}  # Обратный индекс для быстрого поиска
        self.last_ticket_id: int = 0
        self.last_category_id: int = 0
        
    def save_to_file(self, filename: str = None, make_backup: bool = True):
        """Сохранить данные в файл с резервной копией"""
        filename = filename or Config.DATA_FILE
        with self._lock:
            data_dir = os.path.dirname(os.path.abspath(filename))
            if data_dir:
                os.makedirs(data_dir, exist_ok=True)

            # Создаем резервную копию только для основного файла данных
            if make_backup and filename == Config.DATA_FILE and os.path.exists(filename):
                backup_dir = Config.BACKUP_DIR
                legacy_backup_dir = "backups"
                if backup_dir != legacy_backup_dir and not os.path.exists(backup_dir) and os.path.exists(legacy_backup_dir):
                    try:
                        os.makedirs(os.path.dirname(os.path.abspath(backup_dir)), exist_ok=True)
                        shutil.move(legacy_backup_dir, backup_dir)
                    except OSError as exc:
                        logger.warning(f"Не удалось перенести папку бэкапов: {exc}")
                os.makedirs(backup_dir, exist_ok=True)
                backup_file = os.path.join(backup_dir, f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
                with open(filename, 'r', encoding='utf-8') as src, open(backup_file, 'w', encoding='utf-8') as dst:
                    dst.write(src.read())

                # Удаляем старые бэкапы (оставляем последние BACKUP_COUNT)
                backups = sorted([f for f in os.listdir(backup_dir) if f.endswith('.json')])
                for old_backup in backups[:-Config.BACKUP_COUNT]:
                    os.remove(os.path.join(backup_dir, old_backup))

            # Подготавливаем данные для сохранения
            data = {
                "tickets": self.tickets,
                "categories": self.categories,
                "users": self.users,
                "user_tickets": dict(self.user_tickets),
                "manager_tickets": dict(self.manager_tickets),
                "user_active_tickets": self.user_active_tickets,
                "topic_messages": self.topic_messages,
                "topic_to_ticket": self.topic_to_ticket,
                "last_ticket_id": self.last_ticket_id,
                "last_category_id": self.last_category_id,
                "version": "1.0",
                "saved_at": datetime.now().isoformat()
            }

            # Сериализуем и шифруем если нужно
            json_data = json.dumps(data, ensure_ascii=False, default=json_serializer, indent=2)

            if Config.ENABLE_ENCRYPTION and Config.ENCRYPTION_KEY:
                json_data = DataEncryptor.encrypt(json_data, Config.ENCRYPTION_KEY)

            # Атомарная запись во временный файл
            temp_file = filename + '.tmp'
            with open(temp_file, 'w', encoding='utf-8') as f:
                f.write(json_data)

            # Перемещаем временный файл в основной
            os.replace(temp_file, filename)

            logger.info(f"Данные сохранены в {filename}")
            
    def load_from_file(self, filename: str = None):
        """Загрузить данные из файла"""
        filename = filename or Config.DATA_FILE
        with self._lock:
            try:
                # Миграция старого data.json в data/data.json
                if not os.path.exists(filename):
                    legacy_path = "data.json"
                    if os.path.basename(filename) == "data.json" and filename != legacy_path and os.path.exists(legacy_path):
                        os.makedirs(os.path.dirname(os.path.abspath(filename)), exist_ok=True)
                        shutil.move(legacy_path, filename)

                if not os.path.exists(filename):
                    logger.info(f"Файл {filename} не найден, создаем начальные данные")
                    self._create_initial_data()
                    return

                with open(filename, 'r', encoding='utf-8') as f:
                    content = f.read()

                # Дешифруем если нужно
                if Config.ENABLE_ENCRYPTION and Config.ENCRYPTION_KEY:
                    content = DataEncryptor.decrypt(content, Config.ENCRYPTION_KEY)

                data = json.loads(content)

                # Восстанавливаем данные
                self.tickets = data.get("tickets", {})
                self.categories = data.get("categories", {})
                self.users = data.get("users", {})
                self.user_tickets = defaultdict(list, data.get("user_tickets", {}))
                self.manager_tickets = defaultdict(list, data.get("manager_tickets", {}))
                self.user_active_tickets = data.get("user_active_tickets", {})
                self.topic_messages = data.get("topic_messages", {})
                self.topic_to_ticket = data.get("topic_to_ticket", {})
                self.last_ticket_id = data.get("last_ticket_id", 0)
                self.last_category_id = data.get("last_category_id", 0)

                # Восстанавливаем обратный индекс если его нет
                if not self.topic_to_ticket:
                    for ticket_id, ticket in self.tickets.items():
                        if ticket.get('topic_id'):
                            self.topic_to_ticket[str(ticket['topic_id'])] = int(ticket_id)

                # Синхронизируем роли админов с ADMIN_ID из .env
                for user_id, user_data in self.users.items():
                    if user_data.get("role") == UserRole.ADMIN.value and int(user_id) not in Config.ADMIN_IDS:
                        user_data["role"] = UserRole.USER.value
                for admin_id in Config.ADMIN_IDS:
                    admin_id_str = str(admin_id)
                    if admin_id_str in self.users:
                        self.users[admin_id_str]["role"] = UserRole.ADMIN.value
                    else:
                        self.users[admin_id_str] = {
                            "id": admin_id,
                            "role": UserRole.ADMIN.value,
                            "username": "admin",
                            "created_at": datetime.now().strftime("%d.%m.%Y %H:%M")
                        }
                self.save_to_file()

                logger.info(f"Данные загружены из {filename}")

            except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
                logger.error(f"Ошибка чтения файла данных: {e}")
                self._create_initial_data()
            except Exception as e:
                logger.error(f"Ошибка загрузки данных: {e}")
                self._create_initial_data()
    
    def _create_initial_data(self):
        """Создать начальные данные"""
        for admin_id in Config.ADMIN_IDS:
            self.users[str(admin_id)] = {
                "id": admin_id,
                "role": UserRole.ADMIN.value,
                "username": "admin",
                "created_at": datetime.now().strftime("%d.%m.%Y %H:%M")
            }
        
        # Начальные категории
        initial_categories = [
            {"id": 1, "name": "Техническая поддержка", "manager_id": None, "is_active": True, "description": ""},
            {"id": 2, "name": "Финансовые вопросы", "manager_id": None, "is_active": True, "description": ""},
            {"id": 3, "name": "Общие вопросы", "manager_id": None, "is_active": True, "description": ""}
        ]
        
        for cat in initial_categories:
            self.categories[str(cat["id"])] = cat
            self.last_category_id = max(self.last_category_id, cat["id"])
        
        self.save_to_file()
    
    def get_user(self, user_id: int) -> Optional[Dict]:
        """Получить данные пользователя"""
        user_data = self.users.get(str(user_id))
        if user_data:
            # Обновляем последнюю активность
            user_data["last_activity"] = datetime.now().strftime("%d.%m.%Y %H:%M")
        return user_data
    
    def get_or_create_user(self, user_id: int, username: str = None, first_name: str = None) -> Dict:
        """Получить или создать пользователя"""
        user = self.get_user(user_id)
        if not user:
            role = UserRole.ADMIN.value if user_id in Config.ADMIN_IDS else UserRole.USER.value
            user = {
                "id": user_id,
                "username": username,
                "first_name": first_name,
                "role": role,
                "created_at": datetime.now().strftime("%d.%m.%Y %H:%M"),
                "last_activity": datetime.now().strftime("%d.%m.%Y %H:%M"),
                "ticket_count": 0
            }
            self.users[str(user_id)] = user
            self.save_to_file()
        elif user_id in Config.ADMIN_IDS and user.get("role") != UserRole.ADMIN.value:
            user["role"] = UserRole.ADMIN.value
            self.save_to_file()
        return user
    
    def get_user_role(self, user_id: int) -> UserRole:
        """Получить роль пользователя"""
        if user_id in Config.ADMIN_IDS:
            return UserRole.ADMIN
        user = self.get_user(user_id)
        if not user:
            return UserRole.USER
        return UserRole(user.get("role", UserRole.USER.value))
    
    def set_user_role(self, user_id: int, role: UserRole, username: str = None):
        """Установить роль пользователя"""
        user = self.get_or_create_user(user_id, username)
        user["role"] = role.value
        if username:
            user["username"] = username
        self.save_to_file()
    
    def remove_manager(self, user_id: int):
        """Удалить менеджера"""
        user = self.get_user(user_id)
        if user and user.get("role") == UserRole.MANAGER.value:
            # Меняем роль на USER
            user["role"] = UserRole.USER.value
            
            # Убираем менеджера из категорий
            for cat_id, category in self.categories.items():
                if category.get('manager_id') == user_id:
                    category['manager_id'] = None
                    category['manager_username'] = None
            
            # Сохраняем изменения
            self.save_to_file()
            return True
        return False
    
    def add_category(self, name: str, manager_id: Optional[int] = None, manager_username: Optional[str] = None, description: Optional[str] = None) -> int:
        """Добавить категорию"""
        self.last_category_id += 1
        category_id = self.last_category_id
        
        self.categories[str(category_id)] = {
            "id": category_id,
            "name": name,
            "manager_id": manager_id,
            "manager_username": manager_username,
            "description": description or "",
            "is_active": True,
            "created_at": datetime.now().strftime("%d.%m.%Y %H:%M")
        }
        
        self.save_to_file()
        return category_id
    
    def update_category(self, category_id: int, updates: Dict):
        """Обновить категорию"""
        category = self.get_category(category_id)
        if category:
            category.update(updates)
            self.save_to_file()
    
    def delete_category(self, category_id: int) -> bool:
        """Удалить категорию"""
        category_id_str = str(category_id)
        if category_id_str in self.categories:
            del self.categories[category_id_str]
            self.save_to_file()
            return True
        return False
    
    def get_categories(self, active_only: bool = True) -> List[Dict]:
        """Получить все категории"""
        categories = list(self.categories.values())
        if active_only:
            categories = [c for c in categories if c.get('is_active', True)]
        return categories
    
    def get_category(self, category_id: int) -> Optional[Dict]:
        """Получить категорию по ID"""
        return self.categories.get(str(category_id))
    
    def add_ticket(self, ticket: Ticket) -> int:
        """Добавить заявку"""
        self.last_ticket_id += 1
        ticket.id = self.last_ticket_id
        
        ticket_dict = asdict(ticket)
        self.tickets[str(ticket.id)] = ticket_dict
        
        # Добавляем в индексы
        user_id_str = str(ticket.user_id)
        self.user_tickets[user_id_str].append(ticket.id)
        
        # Обновляем счетчик заявок пользователя
        user = self.get_user(ticket.user_id)
        if user:
            user["ticket_count"] = user.get("ticket_count", 0) + 1
        
        if ticket.manager_id:
            manager_id_str = str(ticket.manager_id)
            self.manager_tickets[manager_id_str].append(ticket.id)
        
        # Обновляем активную заявку пользователя
        self.user_active_tickets[user_id_str] = ticket.id
        
        self.save_to_file()
        return ticket.id
    
    def update_ticket(self, ticket_id: int, updates: Dict):
        """Обновить заявку"""
        ticket = self.get_ticket(ticket_id)
        if ticket:
            ticket.update(updates)
            
            # Обновляем обратный индекс если меняется topic_id
            if 'topic_id' in updates and updates['topic_id']:
                self.topic_to_ticket[str(updates['topic_id'])] = ticket_id
            
            self.save_to_file()
    
    def get_ticket(self, ticket_id: int) -> Optional[Dict]:
        """Получить заявку по ID"""
        return self.tickets.get(str(ticket_id))
    
    def get_ticket_by_topic(self, topic_id: int) -> Optional[Dict]:
        """Получить заявку по ID темы"""
        ticket_id = self.topic_to_ticket.get(str(topic_id))
        if ticket_id:
            return self.get_ticket(ticket_id)
        return None
    
    def get_user_tickets(self, user_id: int, page: int = 1, per_page: int = 10) -> Tuple[List[Dict], int]:
        """Получить заявки пользователя с пагинацией"""
        user_id_str = str(user_id)
        ticket_ids = self.user_tickets.get(user_id_str, [])
        
        # Сортируем по ID (новые первые)
        ticket_ids.sort(reverse=True)
        
        # Пагинация
        total = len(ticket_ids)
        start = (page - 1) * per_page
        end = start + per_page
        
        paginated_ids = ticket_ids[start:end]
        tickets = [self.get_ticket(tid) for tid in paginated_ids if self.get_ticket(tid)]
        
        return tickets, total
    
    def get_user_open_tickets_count(self, user_id: int) -> int:
        """Получить количество открытых заявок пользователя"""
        tickets = [self.get_ticket(tid) for tid in self.user_tickets.get(str(user_id), [])]
        open_tickets = [t for t in tickets if t and t['status'] in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value]]
        return len(open_tickets)
    
    def get_manager_tickets(self, manager_id: int, status: Optional[str] = None) -> List[Dict]:
        """Получить заявки менеджера"""
        manager_id_str = str(manager_id)
        ticket_ids = self.manager_tickets.get(manager_id_str, [])
        tickets = [self.get_ticket(tid) for tid in ticket_ids if self.get_ticket(tid)]
        
        if status:
            tickets = [t for t in tickets if t['status'] == status]
        
        return tickets
    
    def get_all_tickets(self, filters: Optional[Dict] = None) -> List[Dict]:
        """Получить все заявки с фильтрами"""
        tickets = list(self.tickets.values())
        
        if filters:
            for key, value in filters.items():
                if value is not None:
                    tickets = [t for t in tickets if t.get(key) == value]
        
        return tickets
    
    def get_manager_detailed_stats(self, manager_id: int) -> Dict:
        """Получить детальную статистику менеджера"""
        tickets = self.get_manager_tickets(manager_id)
        closed_tickets = [t for t in tickets if t['status'] == TicketStatus.CLOSED.value]
        
        # Распределение по статусам
        status_distribution = defaultdict(int)
        for ticket in tickets:
            status_distribution[ticket['status']] += 1
        
        # Оценки и комментарии
        ratings = [t['rating'] for t in closed_tickets if t.get('rating')]
        comments = []
        for ticket in closed_tickets:
            if ticket.get('comment'):
                comments.append({
                    'ticket_id': ticket['id'],
                    'comment': ticket['comment'],
                    'rating': ticket.get('rating'),
                    'closed_at': ticket.get('closed_at')
                })
        
        # Распределение оценок
        ratings_count = defaultdict(int)
        for rating in ratings:
            ratings_count[rating] += 1
        
        # Средние значения
        avg_rating = sum(ratings) / len(ratings) if ratings else 0
        
        # Время ответа
        response_times = []
        for ticket in closed_tickets:
            if ticket.get('created_at') and ticket.get('closed_at'):
                try:
                    created = datetime.strptime(ticket['created_at'], "%d.%m.%Y %H:%M")
                    closed = datetime.strptime(ticket['closed_at'], "%d.%m.%Y %H:%M")
                    response_times.append((closed - created).total_seconds() / 3600)  # часы
                except (ValueError, TypeError) as exc:
                    logger.debug(f"Не удалось распарсить даты тикета {ticket.get('id')}: {exc}")
        
        avg_response_time = sum(response_times) / len(response_times) if response_times else 0
        
        # Заявки по категориям
        category_stats = defaultdict(int)
        for ticket in tickets:
            category = self.get_category(ticket['category_id'])
            if category:
                category_name = category['name']
                category_stats[category_name] += 1
        
        return {
            "manager_id": manager_id,
            "username": self.get_user(manager_id).get('username', 'Неизвестно'),
            "total_tickets": len(tickets),
            "closed_tickets": len(closed_tickets),
            "avg_rating": round(avg_rating, 2),
            "total_ratings": len(ratings),
            "ratings_distribution": dict(ratings_count),
            "avg_response_time_hours": round(avg_response_time, 2),
            "status_distribution": dict(status_distribution),
            "category_stats": dict(category_stats),
            "recent_comments": comments[-10:],  # последние 10 комментариев
            "last_activity": self.get_user(manager_id).get('last_activity', 'Неизвестно')
        }
    
    def get_managers_stats(self) -> List[Dict]:
        """Получить статистику всех менеджеров"""
        managers_stats = []
        
        for user_id, user_data in self.users.items():
            if user_data.get('role') == UserRole.MANAGER.value:
                stats = self.get_manager_detailed_stats(int(user_id))
                managers_stats.append(stats)
        
        # Сортируем по количеству заявок
        managers_stats.sort(key=lambda x: x['total_tickets'], reverse=True)
        return managers_stats
    
    def get_all_stats(self, days: int = 30) -> Dict:
        """Получить общую статистику"""
        all_tickets = self.get_all_tickets()
        
        # Фильтр по дате
        cutoff_date = datetime.now() - timedelta(days=days)
        recent_tickets = []
        
        for ticket in all_tickets:
            try:
                created = datetime.strptime(ticket['created_at'], "%d.%m.%Y %H:%M")
                if created >= cutoff_date:
                    recent_tickets.append(ticket)
            except (ValueError, TypeError) as exc:
                logger.debug(f"Не удалось распарсить дату тикета {ticket.get('id')}: {exc}")
                recent_tickets.append(ticket)
        
        closed_tickets = [t for t in recent_tickets if t['status'] == TicketStatus.CLOSED.value]
        
        stats = {
            "period_days": days,
            "total_tickets": len(recent_tickets),
            "open_tickets": len([t for t in recent_tickets if t['status'] == TicketStatus.OPEN.value]),
            "in_progress_tickets": len([t for t in recent_tickets if t['status'] == TicketStatus.IN_PROGRESS.value]),
            "closed_tickets": len(closed_tickets),
            "close_requests": len([t for t in recent_tickets if t['status'] == TicketStatus.CLOSE_REQUESTED.value]),
            "avg_rating_all": 0,
            "total_ratings": 0,
            "managers_stats": {},
            "categories_stats": {},
            "system_stats": self.get_system_stats()
        }
        
        ratings = []
        for ticket in closed_tickets:
            if ticket.get('rating'):
                ratings.append(ticket['rating'])
            
            if ticket.get('manager_id'):
                manager_id = ticket['manager_id']
                if manager_id not in stats['managers_stats']:
                    stats['managers_stats'][manager_id] = {
                        "name": ticket.get('manager_username', 'Неизвестно'),
                        "total": 0,
                        "ratings": []
                    }
                stats['managers_stats'][manager_id]["total"] += 1
                if ticket.get('rating'):
                    stats['managers_stats'][manager_id]["ratings"].append(ticket['rating'])
        
        if ratings:
            stats['avg_rating_all'] = round(sum(ratings) / len(ratings), 2)
            stats['total_ratings'] = len(ratings)
        
        for manager_id, manager_stats in stats['managers_stats'].items():
            if manager_stats["ratings"]:
                manager_stats["avg_rating"] = round(sum(manager_stats["ratings"]) / len(manager_stats["ratings"]), 2)
            else:
                manager_stats["avg_rating"] = 0
            del manager_stats["ratings"]
        
        # Статистика по категориям
        for category in self.get_categories():
            cat_tickets = [t for t in recent_tickets if t['category_id'] == category['id']]
            if cat_tickets:
                stats["categories_stats"][category['name']] = {
                    "total": len(cat_tickets),
                    "open": len([t for t in cat_tickets if t['status'] == TicketStatus.OPEN.value]),
                    "closed": len([t for t in cat_tickets if t['status'] == TicketStatus.CLOSED.value])
                }
        
        return stats
    
    def get_system_stats(self) -> Dict:
        """Получить системную статистику"""
        total_users = len(self.users)
        total_tickets = len(self.tickets)
        total_categories = len([c for c in self.categories.values() if c.get('is_active', True)])
        
        # Активные заявки
        active_tickets = [t for t in self.tickets.values() if t['status'] in [
            TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value
        ]]
        
        # Распределение пользователей по ролям
        roles_distribution = defaultdict(int)
        for user in self.users.values():
            roles_distribution[user.get('role', UserRole.USER.value)] += 1
        
        # Размер файла данных
        data_file_size = 0
        if os.path.exists(Config.DATA_FILE):
            data_file_size = os.path.getsize(Config.DATA_FILE)
        
        # Количество бэкапов
        backup_count = 0
        if os.path.exists(Config.BACKUP_DIR):
            backup_count = len([f for f in os.listdir(Config.BACKUP_DIR) if f.endswith('.json')])
        
        return {
            "total_users": total_users,
            "total_tickets": total_tickets,
            "active_tickets": len(active_tickets),
            "total_categories": total_categories,
            "roles_distribution": dict(roles_distribution),
            "data_file_size_mb": round(data_file_size / (1024 * 1024), 2),
            "backup_count": backup_count,
            "last_save": datetime.now().strftime("%d.%m.%Y %H:%M") if self.tickets else "Никогда"
        }

# ==================== STATES ====================

class UserStates(StatesGroup):
    waiting_for_category = State()
    waiting_for_category_confirm = State()
    waiting_for_ticket_message = State()
    in_active_ticket = State()
    waiting_for_comment = State()

class AdminStates(StatesGroup):
    waiting_for_manager_username = State()
    waiting_for_manager_id = State()
    waiting_for_category_name = State()
    waiting_for_category_manager = State()
    waiting_for_edit_category = State()
    waiting_for_new_category_name = State()
    waiting_for_new_category_manager = State()
    waiting_for_category_description = State()
    waiting_for_remove_manager = State()
    waiting_for_settings_update = State()
    waiting_for_settings_value = State()

class ManagerStates(StatesGroup):
    managing_ticket = State()

# ==================== ГЛОБАЛЬНЫЕ ПЕРЕМЕННЫЕ ====================

storage = DataStorage()
bot_instance = None  # Переименовали чтобы избежать конфликта

# ==================== ВАЛИДАЦИЯ ====================

def validate_message_length(text: str, max_length: int = Config.MAX_MESSAGE_LENGTH) -> Tuple[bool, Optional[str]]:
    """Проверить длину сообщения"""
    if len(text) > max_length:
        return False, f"Сообщение слишком длинное ({len(text)}/{max_length} символов)"
    return True, None

def validate_username(username: str) -> Tuple[bool, Optional[str]]:
    """Проверить username"""
    username = username.strip()
    if not username:
        return False, "Username не может быть пустым"
    if not re.match(r'^@?[a-zA-Z0-9_]{5,32}$', username):
        return False, "Некорректный формат username"
    return True, username if username.startswith('@') else f'@{username}'

def sanitize_input(text: str) -> str:
    """Очистить ввод от опасных символов"""
    if not text:
        return text
    # Удаляем HTML теги
    text = re.sub(r'<[^>]+>', '', text)
    # Ограничиваем длину
    return text[:Config.MAX_MESSAGE_LENGTH]

# ==================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ====================

def format_ticket_info(ticket: Dict, category: Optional[Dict] = None) -> str:
    """Форматировать информацию о заявке"""
    status_emoji = {
        TicketStatus.OPEN.value: "🟢",
        TicketStatus.IN_PROGRESS.value: "🟡",
        TicketStatus.CLOSE_REQUESTED.value: "🟠",
        TicketStatus.AWAITING_USER_RESPONSE.value: "🔵",
        TicketStatus.CLOSED.value: "🔴"
    }.get(ticket['status'], "⚪")
    
    status_text = {
        TicketStatus.OPEN.value: "Открыта",
        TicketStatus.IN_PROGRESS.value: "В работе",
        TicketStatus.CLOSE_REQUESTED.value: "Ожидает закрытия",
        TicketStatus.AWAITING_USER_RESPONSE.value: "Ожидает ответа",
        TicketStatus.CLOSED.value: "Закрыта"
    }.get(ticket['status'], "Неизвестно")
    
    category_name = category['name'] if category else "Неизвестно"
    manager_info = f"👤 Ответственный: @{ticket.get('manager_username', 'не назначен')}" if ticket.get('manager_username') else ""
    
    text = (
        f"<b>Заявка #{ticket['id']}</b>\n"
        f"📁 Категория: {category_name}\n"
        f"👤 Пользователь: @{ticket['user_name']}\n"
        f"{manager_info}\n"
        f"📅 Создана: {ticket['created_at']}\n"
        f"📊 Статус: {status_emoji} {status_text}\n"
        f"📝 Сообщение: {ticket['message'][:200]}..."
    )
    
    if ticket.get('rating'):
        stars = '⭐' * ticket['rating'] + '☆' * (5 - ticket['rating'])
        text += f"\n\n⭐ Оценка: {stars}"
        if ticket.get('comment'):
            text += f"\n💬 Комментарий: {ticket['comment'][:100]}..."
    
    if ticket.get('last_message_at'):
        text += f"\n\n🕒 Последнее сообщение: {ticket['last_message_at']}"
    
    text += f"\n✉️ Сообщений: {ticket.get('message_count', 0)}"
    
    return text

async def create_topic_for_ticket(bot: Bot, admin_group_id: int, ticket: Dict, category: Dict) -> Optional[int]:
    """Создать тему для заявки в группе"""
    try:
        if not admin_group_id:
            logger.warning("ADMIN_GROUP_ID не настроен")
            return None
        
        manager_name = ticket.get('manager_username', 'не назначен')
        topic_name = f"#{ticket['id']} @{ticket['user_name']} | {category['name']} | @{manager_name}"
        
        # Обрезаем если слишком длинное
        if len(topic_name) > 128:
            topic_name = topic_name[:125] + "..."
        
        topic = await bot.create_forum_topic(
            chat_id=admin_group_id,
            name=topic_name
        )
        
        await bot.send_message(
            chat_id=admin_group_id,
            text=format_ticket_info(ticket, category),
            message_thread_id=topic.message_thread_id,
            parse_mode=ParseMode.HTML
        )
        
        logger.info(f"Создана тема #{topic.message_thread_id} для заявки #{ticket['id']}")
        return topic.message_thread_id
        
    except TelegramBadRequest as e:
        logger.error(f"Ошибка создания темы: {e}")
        return None
    except Exception as e:
        logger.error(f"Неизвестная ошибка создания темы: {e}")
        return None

async def send_to_topic(bot: Bot, admin_group_id: int, ticket_id: int, content: Any, from_user: bool = True, content_type: str = "text") -> bool:
    """Отправить сообщение в тему"""
    try:
        if not admin_group_id:
            return False
            
        ticket = storage.get_ticket(ticket_id)
        if not ticket or not ticket.get('topic_id'):
            return False
        
        sender = "👤 Пользователь" if from_user else "🛡️ Ответственный"
        
        if content_type == "text":
            message = await bot.send_message(
                chat_id=admin_group_id,
                text=f"{sender}:\n{content}",
                message_thread_id=ticket['topic_id']
            )
        elif content_type == "photo":
            message = await bot.send_photo(
                chat_id=admin_group_id,
                photo=content,
                caption=sender,
                message_thread_id=ticket['topic_id']
            )
        elif content_type == "document":
            message = await bot.send_document(
                chat_id=admin_group_id,
                document=content,
                caption=sender,
                message_thread_id=ticket['topic_id']
            )
        elif content_type == "voice":
            message = await bot.send_voice(
                chat_id=admin_group_id,
                voice=content,
                caption=sender,
                message_thread_id=ticket['topic_id']
            )
        elif content_type == "video_note":
            await bot.send_video_note(
                chat_id=admin_group_id,
                video_note=content,
                message_thread_id=ticket['topic_id']
            )
            storage.topic_messages[str(datetime.now().timestamp())] = {
                'ticket_id': ticket_id,
                'is_from_user': from_user,
                'text': '[VIDEO_NOTE]',
                'content_type': content_type
            }
            storage.save_to_file()
            return True
        elif content_type == "sticker":
            await bot.send_sticker(
                chat_id=admin_group_id,
                sticker=content,
                message_thread_id=ticket['topic_id']
            )
            storage.topic_messages[str(datetime.now().timestamp())] = {
                'ticket_id': ticket_id,
                'is_from_user': from_user,
                'text': '[STICKER]',
                'content_type': content_type
            }
            storage.save_to_file()
            return True
        else:
            logger.warning(f"Неизвестный тип контента: {content_type}")
            return False
        
        if message:
            storage.topic_messages[str(message.message_id)] = {
                'ticket_id': ticket_id,
                'is_from_user': from_user,
                'text': content if content_type == "text" else f"[{content_type.upper()}]",
                'content_type': content_type
            }
            
            # Обновляем счетчик сообщений
            ticket['message_count'] = ticket.get('message_count', 0) + 1
            ticket['last_message_at'] = datetime.now().strftime("%d.%m.%Y %H:%M")
            
            # Меняем статус если нужно
            if from_user and ticket['status'] == TicketStatus.AWAITING_USER_RESPONSE.value:
                ticket['status'] = TicketStatus.IN_PROGRESS.value
            elif not from_user and ticket['status'] == TicketStatus.OPEN.value:
                ticket['status'] = TicketStatus.IN_PROGRESS.value
            
            storage.save_to_file()
        
        return True
        
    except TelegramBadRequest as e:
        logger.error(f"Ошибка отправки в тему: {e}")
        return False
    except Exception as e:
        logger.error(f"Неизвестная ошибка отправки в тему: {e}")
        return False

async def notify_manager(ticket: Dict, message: str = "Новая заявка"):
    """Уведомить менеджера"""
    global bot_instance
    if not bot_instance or not ticket.get('manager_id'):
        return
    
    try:
        await bot_instance.send_message(
            chat_id=ticket['manager_id'],
            text=f"🔔 {message} #{ticket['id']}\n"
                 f"👤 Пользователь: @{ticket['user_name']}\n"
                 f"📁 Категория: {storage.get_category(ticket['category_id']).get('name', 'Неизвестно')}\n"
                 f"💬 Сообщение: {ticket['message'][:100]}...",
            parse_mode=ParseMode.HTML
        )
    except TelegramForbiddenError:
        logger.warning(f"Менеджер {ticket['manager_id']} заблокировал бота")
    except Exception as e:
        logger.error(f"Ошибка уведомления менеджера: {e}")

# ==================== USER HANDLERS ====================

async def cmd_start(message: Message, state: FSMContext):
    """Главная команда"""
    await state.clear()
    
    # Регистрируем/обновляем пользователя
    storage.get_or_create_user(
        message.from_user.id,
        message.from_user.username,
        message.from_user.first_name
    )
    
    user_role = storage.get_user_role(message.from_user.id)
    
    if user_role == UserRole.ADMIN:
        await show_admin_menu(message)
    elif user_role == UserRole.MANAGER:
        await show_manager_menu(message)
    else:
        await show_user_menu(message)

async def show_user_menu(message: Message):
    """Меню пользователя"""
    open_tickets = storage.get_user_open_tickets_count(message.from_user.id)
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📝 Новая заявка"))
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    if open_tickets > 0:
        keyboard.add(KeyboardButton(text="🔄 Активные заявки"))
    keyboard.add(KeyboardButton(text="❓ Помощь"))
    keyboard.adjust(2, 1)
    
    await message.answer(
        f"👋 Добро пожаловать в службу поддержки!\n\n"
        f"📊 <b>Ваша статистика:</b>\n"
        f"• Открытых заявок: {open_tickets}/{Config.MAX_TICKETS_PER_USER}\n"
        f"• Всего заявок: {storage.get_user(message.from_user.id).get('ticket_count', 0)}\n\n"
        f"💬 <b>Как это работает:</b>\n"
        f"1. Нажмите 'Новая заявка'\n"
        f"2. Выберите категорию\n"
        f"3. Опишите проблему (можно с фото/файлом)\n"
        f"4. Ответственный специалист поможет вам\n\n"
        f"📋 Нажмите 'Мои заявки' чтобы увидеть все обращения.",
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def cmd_help(message: Message):
    """Помощь"""
    await message.answer(
        "ℹ️ <b>Справка:</b>\n\n"
        f"📝 <b>Новая заявка:</b>\n"
        f"1. Выберите категорию\n"
        f"2. Опишите проблему (до {Config.MAX_MESSAGE_LENGTH} символов)\n"
        f"3. Можно прикрепить фото, файл, голосовое\n"
        f"4. Максимум {Config.MAX_TICKETS_PER_USER} открытых заявок\n\n"
        f"📋 <b>Мои заявки:</b>\n"
        f"• Просмотр всех ваших обращений\n"
        f"• Продолжение общения в открытых заявках\n"
        f"• Оценка закрытых заявок\n\n"
        f"🔄 <b>Общение:</b>\n"
        f"• В открытой заявке просто пишите сообщения\n"
        f"• Ответственный ответит здесь же\n"
        f"• Поддерживаются все типы медиа\n\n"
        f"⭐ <b>Оценка:</b>\n"
        f"• После закрытия вы можете оценить работу\n"
        f"• Оценка от 1 до 5 звезд\n"
        f"• Можно оставить комментарий\n\n"
        f"🛡️ <b>Поддержка:</b>\n"
        f"Если возникли проблемы, напишите администратору.",
        parse_mode=ParseMode.HTML
    )

async def start_new_ticket(message: Message, state: FSMContext):
    """Начать новую заявку"""
    # Проверяем лимит заявок
    open_tickets = storage.get_user_open_tickets_count(message.from_user.id)
    if open_tickets >= Config.MAX_TICKETS_PER_USER:
        await message.answer(
            f"❌ <b>Достигнут лимит открытых заявок!</b>\n\n"
            f"У вас уже {open_tickets} открытых заявок из {Config.MAX_TICKETS_PER_USER} возможных.\n"
            f"Пожалуйста, закройте некоторые заявки или дождитесь ответа.",
            parse_mode=ParseMode.HTML
        )
        return
    
    categories = storage.get_categories()
    
    if not categories:
        await message.answer("⚠️ Категории пока не настроены.")
        return
    
    keyboard = InlineKeyboardBuilder()
    for category in categories:
        manager_info = f" (@{category.get('manager_username', 'не назначен')})" if category.get('manager_username') else ""
        keyboard.add(InlineKeyboardButton(
            text=f"{category['name']}{manager_info}",
            callback_data=f"category_{category['id']}"
        ))
    
    keyboard.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_ticket"))
    keyboard.adjust(1)
    
    await message.answer(
        "📁 <b>Выберите категорию:</b>",
        reply_markup=keyboard.as_markup(),
        parse_mode=ParseMode.HTML
    )
    await state.set_state(UserStates.waiting_for_category)

async def callback_select_category(callback_query: CallbackQuery, state: FSMContext):
    """Выбор категории"""
    if callback_query.data == "cancel_ticket":
        await state.clear()
        await callback_query.message.edit_text("❌ Создание заявки отменено")
        await callback_query.answer()
        return
    
    category_id = int(callback_query.data.replace("category_", ""))
    category = storage.get_category(category_id)
    
    if not category or not category.get('is_active', True):
        await callback_query.answer("Категория не найдена или не активна", show_alert=True)
        return
    
    await state.update_data(category_id=category_id)

    description = category.get("description") or "Описание не задано"
    manager_name = category.get('manager_username', 'не назначен')

    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(
        text="✅ Создать заявку",
        callback_data=f"confirm_category_{category_id}"
    ))
    keyboard.add(InlineKeyboardButton(
        text="⬅️ Назад к списку",
        callback_data="back_to_category_list"
    ))
    keyboard.adjust(1)

    await callback_query.message.edit_text(
        f"📁 <b>Категория:</b> {category['name']}\n"
        f"👤 <b>Ответственный:</b> @{manager_name}\n"
        f"📝 <b>Описание:</b> {description}\n\n"
        f"Нажмите «Создать заявку», чтобы продолжить.",
        reply_markup=keyboard.as_markup(),
        parse_mode=ParseMode.HTML
    )
    await state.set_state(UserStates.waiting_for_category_confirm)
    await callback_query.answer()


async def callback_confirm_category(callback_query: CallbackQuery, state: FSMContext):
    """Подтверждение категории и переход к описанию проблемы"""
    category_id = int(callback_query.data.replace("confirm_category_", ""))
    category = storage.get_category(category_id)
    if not category or not category.get('is_active', True):
        await callback_query.answer("Категория не найдена или не активна", show_alert=True)
        return

    await state.update_data(category_id=category_id)
    await callback_query.message.edit_text(
        f"📁 <b>Выбрана категория:</b> {category['name']}\n"
        f"👤 <b>Ответственный:</b> @{category.get('manager_username', 'не назначен')}\n\n"
        f"📝 <b>Теперь опишите вашу проблему:</b>\n"
        f"Можно отправить текст, фото, файл, голосовое сообщение или стикер.\n\n"
        f"⚠️ <i>Максимальная длина текста: {Config.MAX_MESSAGE_LENGTH} символов</i>",
        parse_mode=ParseMode.HTML
    )
    await state.set_state(UserStates.waiting_for_ticket_message)
    await callback_query.answer()


async def callback_back_to_category_list(callback_query: CallbackQuery, state: FSMContext):
    """Назад к списку категорий"""
    await state.set_state(UserStates.waiting_for_category)
    await callback_query.answer()
    await start_new_ticket(callback_query.message, state)

async def process_ticket_creation(message: Message, state: FSMContext):
    """Создание заявки"""
    data = await state.get_data()
    category_id = data.get('category_id')
    
    if not category_id:
        await message.answer("❌ Ошибка: категория не выбрана")
        await state.clear()
        return
    
    category = storage.get_category(category_id)
    if not category or not category.get('is_active', True):
        await message.answer("❌ Ошибка: категория не найдена или не активна")
        await state.clear()
        return
    
    # Проверяем лимит заявок
    open_tickets = storage.get_user_open_tickets_count(message.from_user.id)
    if open_tickets >= Config.MAX_TICKETS_PER_USER:
        await message.answer(
            f"❌ <b>Достигнут лимит открытых заявок!</b>\n"
            f"Пожалуйста, закройте некоторые заявки.",
            parse_mode=ParseMode.HTML
        )
        await state.clear()
        return
    
    # Определяем тип контента
    content = ""
    content_type = "text"
    
    if message.text:
        content = sanitize_input(message.text)
        is_valid, error = validate_message_length(content)
        if not is_valid:
            await message.answer(f"❌ {error}")
            return
        content_type = "text"
    elif message.photo:
        content = message.photo[-1].file_id
        content_type = "photo"
    elif message.document:
        content = message.document.file_id
        content_type = "document"
    elif message.voice:
        content = message.voice.file_id
        content_type = "voice"
    elif message.video_note:
        content = message.video_note.file_id
        content_type = "video_note"
    elif message.sticker:
        content = message.sticker.file_id
        content_type = "sticker"
    else:
        await message.answer("❌ Неподдерживаемый тип сообщения")
        return
    
    # Создаем заявку
    global bot_instance
    
    ticket_id = storage.last_ticket_id + 1
    ticket = Ticket(
        id=ticket_id,
        user_id=message.from_user.id,
        user_name=message.from_user.username or message.from_user.first_name,
        category_id=category_id,
        message=content if content_type == "text" else f"[{content_type.upper()}]",
        status=TicketStatus.OPEN.value,
        created_at=datetime.now().strftime("%d.%m.%Y %H:%M"),
        last_message_at=datetime.now().strftime("%d.%m.%Y %H:%M"),
        manager_id=category.get('manager_id'),
        manager_username=category.get('manager_username'),
        message_count=1
    )
    
    storage.add_ticket(ticket)
    
    # Создаем тему в группе
    if Config.ADMIN_GROUP_ID and bot_instance:
        topic_id = await create_topic_for_ticket(bot_instance, Config.ADMIN_GROUP_ID, asdict(ticket), category)
        if topic_id:
            storage.update_ticket(ticket_id, {"topic_id": topic_id})
            await send_to_topic(bot_instance, Config.ADMIN_GROUP_ID, ticket_id, content, True, content_type)
    
    # Уведомляем менеджера
    asyncio.create_task(notify_manager(storage.get_ticket(ticket_id)))
    
    await state.set_state(UserStates.in_active_ticket)
    
    # Улучшенная клавиатура с возможностью создания новой заявки
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📝 Новая заявка"))
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.add(KeyboardButton(text="❌ Закрыть заявку"))
    keyboard.add(KeyboardButton(text="ℹ️ Справка"))
    keyboard.adjust(2, 2, 1)
    
    await message.answer(
        f"✅ <b>Заявка #{ticket_id} создана!</b>\n\n"
        f"📁 Категория: {category['name']}\n"
        f"👤 Ответственный: @{category.get('manager_username', 'не назначен')}\n\n"
        f"💬 Теперь вы можете общаться здесь. Просто отправьте сообщение.\n"
        f"📝 Или создайте новую заявку, не закрывая эту.\n\n"
        f"⚠️ <i>Не закрывайте этот чат для получения уведомлений</i>",
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def show_user_tickets(message: Message, page: int = 1):
    """Показать заявки пользователя с пагинацией"""
    tickets, total = storage.get_user_tickets(message.from_user.id, page, Config.MAX_TICKETS_PER_PAGE)
    
    if not tickets:
        await message.answer("📭 У вас пока нет заявок.")
        return
    
    text = f"📋 <b>Ваши заявки (стр. {page}):</b>\n\n"
    
    for ticket in tickets:
        category = storage.get_category(ticket['category_id'])
        status_emoji = {
            TicketStatus.OPEN.value: "🟢",
            TicketStatus.IN_PROGRESS.value: "🟡",
            TicketStatus.CLOSE_REQUESTED.value: "🟠",
            TicketStatus.AWAITING_USER_RESPONSE.value: "🔵",
            TicketStatus.CLOSED.value: "🔴"
        }.get(ticket['status'], "⚪")
        
        rating_info = f" ⭐{ticket['rating']}" if ticket.get('rating') else ""
        category_name = category['name'] if category else 'Неизвестно'
        text += f"{status_emoji} <b>#{ticket['id']}</b> - {category_name}{rating_info}\n"
    
    keyboard = InlineKeyboardBuilder()
    
    # Кнопки для заявок
    for ticket in tickets:
        if ticket['status'] in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value, TicketStatus.AWAITING_USER_RESPONSE.value]:
            keyboard.add(InlineKeyboardButton(
                text=f"🟢 #{ticket['id']}",
                callback_data=f"view_ticket_{ticket['id']}"
            ))
        else:
            keyboard.add(InlineKeyboardButton(
                text=f"🔴 #{ticket['id']}",
                callback_data=f"view_ticket_{ticket['id']}"
            ))
    
    keyboard.adjust(3)
    
    # Кнопки пагинации
    pagination_row = InlineKeyboardBuilder()
    if page > 1:
        pagination_row.add(InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=f"mytickets_page_{page-1}"
        ))
    
    if total > page * Config.MAX_TICKETS_PER_PAGE:
        pagination_row.add(InlineKeyboardButton(
            text="Вперед ➡️",
            callback_data=f"mytickets_page_{page+1}"
        ))
    
    if pagination_row.buttons:
        keyboard.attach(pagination_row)
    
    await message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)

async def callback_view_ticket(callback_query: CallbackQuery, state: FSMContext):
    """Просмотр заявки"""
    ticket_id = int(callback_query.data.replace("view_ticket_", ""))
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket['user_id'] != callback_query.from_user.id:
        await callback_query.answer("Заявка не найдена", show_alert=True)
        return
    
    category = storage.get_category(ticket['category_id'])
    
    if ticket['status'] == TicketStatus.CLOSE_REQUESTED.value:
        # Запрос на закрытие
        keyboard = InlineKeyboardBuilder()
        keyboard.add(InlineKeyboardButton(
            text="✅ Согласен",
            callback_data=f"confirm_close_{ticket_id}"
        ))
        keyboard.add(InlineKeyboardButton(
            text="❌ Не согласен",
            callback_data=f"reject_close_{ticket_id}"
        ))
        
        await callback_query.message.answer(
            f"🟠 <b>Заявка #{ticket_id}</b> ожидает закрытия.\n\n"
            f"Администратор запросил закрытие этой заявки.\n"
            f"Согласны ли вы закрыть заявку?",
            reply_markup=keyboard.as_markup()
        )
    elif ticket['status'] == TicketStatus.CLOSED.value and not ticket.get('rating'):
        # Оценка закрытой заявки
        keyboard = InlineKeyboardBuilder()
        for i in range(1, 6):
            keyboard.add(InlineKeyboardButton(
                text=f"{i} ⭐",
                callback_data=f"rate_{ticket_id}_{i}"
            ))
        keyboard.adjust(5)
        
        await callback_query.message.answer(
            f"🔴 <b>Заявка #{ticket_id} закрыта</b>\n\n"
            f"Пожалуйста, оцените работу специалиста:",
            reply_markup=keyboard.as_markup()
        )
    else:
        # Обычный просмотр
        storage.user_active_tickets[str(callback_query.from_user.id)] = ticket_id
        
        if ticket['status'] in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value, TicketStatus.AWAITING_USER_RESPONSE.value]:
            await state.set_state(UserStates.in_active_ticket)
            
            keyboard = ReplyKeyboardBuilder()
            keyboard.add(KeyboardButton(text="📋 Мои заявки"))
            keyboard.add(KeyboardButton(text="❌ Закрыть заявку"))
            keyboard.add(KeyboardButton(text="ℹ️ Справка"))
            keyboard.adjust(2, 1)
            
            await callback_query.message.answer(
                f"🟢 <b>Заявка #{ticket_id} активна</b>\n\n"
                f"Теперь вы можете общаться здесь.\n"
                f"Статус: {ticket['status']}\n\n"
                f"💬 Отправьте сообщение, чтобы продолжить общение.",
                reply_markup=keyboard.as_markup(resize_keyboard=True),
                parse_mode=ParseMode.HTML
            )
        else:
            text = format_ticket_info(ticket, category)
            keyboard = InlineKeyboardBuilder()
            keyboard.add(InlineKeyboardButton(
                text="📋 Назад к заявкам",
                callback_data="back_to_tickets"
            ))
            await callback_query.message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    
    await callback_query.answer()

async def handle_user_in_ticket(message: Message):
    """Общение в заявке"""
    user_id_str = str(message.from_user.id)
    ticket_id = storage.user_active_tickets.get(user_id_str)
    
    if not ticket_id:
        # Проверяем, есть ли у пользователя активные заявки
        open_tickets = storage.get_user_tickets(message.from_user.id)[0]
        open_tickets = [t for t in open_tickets if t['status'] in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value]]
        
        if open_tickets:
            # Предлагаем выбрать заявку
            keyboard = InlineKeyboardBuilder()
            for ticket in open_tickets[:5]:
                keyboard.add(InlineKeyboardButton(
                    text=f"🟢 #{ticket['id']}",
                    callback_data=f"view_ticket_{ticket['id']}"
                ))
            keyboard.adjust(2)
            
            await message.answer(
                "📋 <b>У вас есть активные заявки:</b>\n"
                "Выберите заявку для общения:",
                reply_markup=keyboard.as_markup(),
                parse_mode=ParseMode.HTML
            )
        else:
            await message.answer("❌ У вас нет активной заявки.")
        return
    
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket['status'] not in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value, TicketStatus.AWAITING_USER_RESPONSE.value]:
        await message.answer("❌ Заявка не открыта для общения.")
        storage.user_active_tickets.pop(user_id_str, None)
        return
    
    # Определяем тип контента
    content = ""
    content_type = "text"
    
    if message.text:
        content = sanitize_input(message.text)
        is_valid, error = validate_message_length(content)
        if not is_valid:
            await message.answer(f"❌ {error}")
            return
        content_type = "text"
    elif message.photo:
        content = message.photo[-1].file_id
        content_type = "photo"
    elif message.document:
        content = message.document.file_id
        content_type = "document"
    elif message.voice:
        content = message.voice.file_id
        content_type = "voice"
    elif message.video_note:
        content = message.video_note.file_id
        content_type = "video_note"
    elif message.sticker:
        content = message.sticker.file_id
        content_type = "sticker"
    else:
        await message.answer("❌ Неподдерживаемый тип сообщения")
        return
    
    # Отправляем в тему
    global bot_instance
    if Config.ADMIN_GROUP_ID and bot_instance:
        success = await send_to_topic(bot_instance, Config.ADMIN_GROUP_ID, ticket_id, content, True, content_type)
        if success:
            await message.answer("📤 <i>Сообщение отправлено</i>", parse_mode=ParseMode.HTML)
        else:
            await message.answer("❌ <i>Не удалось отправить сообщение</i>", parse_mode=ParseMode.HTML)
    else:
        await message.answer("📤 <i>Сообщение сохранено</i>", parse_mode=ParseMode.HTML)

async def close_ticket_user(message: Message):
    """Закрытие заявки пользователем"""
    user_id_str = str(message.from_user.id)
    ticket_id = storage.user_active_tickets.get(user_id_str)
    
    if not ticket_id:
        await message.answer("❌ У вас нет активной заявки.")
        return
    
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket['status'] not in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value, TicketStatus.AWAITING_USER_RESPONSE.value]:
        await message.answer("❌ Заявка не найдена или не открыта.")
        return
    
    # Закрываем заявку
    storage.update_ticket(ticket_id, {
        "status": TicketStatus.CLOSED.value,
        "closed_at": datetime.now().strftime("%d.%m.%Y %H:%M"),
        "close_requested_by": message.from_user.id
    })
    
    # Уведомляем в теме
    global bot_instance
    if Config.ADMIN_GROUP_ID and bot_instance:
        await send_to_topic(bot_instance, Config.ADMIN_GROUP_ID, ticket_id, "❌ Заявка закрыта пользователем", True)
    
    storage.user_active_tickets.pop(user_id_str, None)
    
    # Предлагаем оценку
    keyboard = InlineKeyboardBuilder()
    for i in range(1, 6):
        keyboard.add(InlineKeyboardButton(
            text=f"{i} ⭐",
            callback_data=f"rate_{ticket_id}_{i}"
        ))
    keyboard.adjust(5)
    
    await message.answer(
        f"✅ <b>Заявка #{ticket_id} закрыта</b>\n\n"
        f"Пожалуйста, оцените работу специалиста:",
        reply_markup=keyboard.as_markup()
    )

async def callback_rate_ticket(callback_query: CallbackQuery, state: FSMContext):
    """Оценка заявки"""
    _, ticket_id, rating = callback_query.data.split("_")
    ticket_id = int(ticket_id)
    rating = int(rating)
    
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket['user_id'] != callback_query.from_user.id:
        await callback_query.answer("Заявка не найдена", show_alert=True)
        return
    
    await state.update_data(ticket_id=ticket_id, rating=rating)
    await callback_query.message.answer(
        f"⭐ Вы поставили оценку: {rating}/5\n\n"
        f"💬 Хотите оставить комментарий? (необязательно)\n"
        f"Напишите текст или /skip чтобы пропустить."
    )
    await state.set_state(UserStates.waiting_for_comment)
    await callback_query.answer()

async def process_comment(message: Message, state: FSMContext):
    """Обработка комментария"""
    data = await state.get_data()
    ticket_id = data.get('ticket_id')
    rating = data.get('rating')
    
    if message.text == "/skip":
        comment = None
    else:
        comment = sanitize_input(message.text)
    
    storage.update_ticket(ticket_id, {
        "rating": rating,
        "comment": comment
    })
    
    stars = '⭐' * rating + '☆' * (5 - rating)
    
    await message.answer(
        f"✅ <b>Спасибо за обратную связь!</b>\n\n"
        f"Оценка: {stars}\n"
        f"{f'Комментарий: {comment}' if comment else ''}",
        parse_mode=ParseMode.HTML
    )
    
    await state.clear()
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📝 Новая заявка"))
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.add(KeyboardButton(text="❓ Помощь"))
    keyboard.adjust(2, 1)
    
    await message.answer(
        "Что вы хотите сделать дальше?",
        reply_markup=keyboard.as_markup(resize_keyboard=True)
    )

async def callback_confirm_close(callback_query: CallbackQuery):
    """Подтверждение закрытия"""
    ticket_id = int(callback_query.data.replace("confirm_close_", ""))
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket['user_id'] != callback_query.from_user.id:
        await callback_query.answer("Заявка не найдена", show_alert=True)
        return
    
    storage.update_ticket(ticket_id, {
        "status": TicketStatus.CLOSED.value,
        "closed_at": datetime.now().strftime("%d.%m.%Y %H:%M")
    })
    
    keyboard = InlineKeyboardBuilder()
    for i in range(1, 6):
        keyboard.add(InlineKeyboardButton(
            text=f"{i} ⭐",
            callback_data=f"rate_{ticket_id}_{i}"
        ))
    keyboard.adjust(5)
    
    await callback_query.message.answer(
        f"✅ <b>Заявка #{ticket_id} закрыта</b>\n\n"
        f"Пожалуйста, оцените работу специалиста:",
        reply_markup=keyboard.as_markup()
    )
    await callback_query.answer()

async def callback_reject_close(callback_query: CallbackQuery):
    """Отклонение закрытия"""
    ticket_id = int(callback_query.data.replace("reject_close_", ""))
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket['user_id'] != callback_query.from_user.id:
        await callback_query.answer("Заявка не найдена", show_alert=True)
        return
    
    storage.update_ticket(ticket_id, {
        "status": TicketStatus.IN_PROGRESS.value,
        "close_requested_by": None
    })
    
    global bot_instance
    if Config.ADMIN_GROUP_ID and bot_instance:
        await send_to_topic(bot_instance, Config.ADMIN_GROUP_ID, ticket_id, "❌ Пользователь не согласен с закрытием заявки", True)
    
    await callback_query.message.answer(
        f"🟡 <b>Заявка #{ticket_id} открыта заново</b>\n\n"
        f"Вы отклонили запрос на закрытие."
    )
    await callback_query.answer()

# ==================== MANAGER HANDLERS ====================

async def show_manager_menu(message: Message):
    """Меню менеджера"""
    stats = storage.get_manager_detailed_stats(message.from_user.id)
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📋 Мои заявки"))
    keyboard.add(KeyboardButton(text="📊 Моя статистика"))
    keyboard.add(KeyboardButton(text="🔄 Активные заявки"))
    keyboard.adjust(2, 1)
    
    text = (
        f"👨‍💼 <b>Панель менеджера</b>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"• Всего заявок: {stats['total_tickets']}\n"
        f"• Закрыто: {stats['closed_tickets']}\n"
        f"• Средняя оценка: {stats['avg_rating']}\n"
        f"• Всего оценок: {stats['total_ratings']}\n"
        f"• Среднее время ответа: {stats['avg_response_time_hours']} ч\n\n"
    )
    
    # Распределение по статусам
    if stats['status_distribution']:
        text += f"📈 <b>По статусам:</b>\n"
        for status, count in stats['status_distribution'].items():
            status_text = {
                TicketStatus.OPEN.value: "🟢 Открыты",
                TicketStatus.IN_PROGRESS.value: "🟡 В работе",
                TicketStatus.CLOSE_REQUESTED.value: "🟠 Ожидают",
                TicketStatus.CLOSED.value: "🔴 Закрыты"
            }.get(status, status)
            text += f"• {status_text}: {count}\n"
    
    await message.answer(
        text,
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def show_manager_tickets(message: Message):
    """Заявки менеджера"""
    tickets = storage.get_manager_tickets(message.from_user.id)
    
    if not tickets:
        await message.answer("📭 У вас пока нет заявок.")
        return
    
    # Разделяем по статусам
    open_tickets = [t for t in tickets if t['status'] in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value]]
    closed_tickets = [t for t in tickets if t['status'] == TicketStatus.CLOSED.value]
    pending_tickets = [t for t in tickets if t['status'] == TicketStatus.CLOSE_REQUESTED.value]
    
    text = f"📋 <b>Ваши заявки:</b>\n\n"
    text += f"🟢 Открытые/в работе: {len(open_tickets)}\n"
    text += f"🟠 Ожидают закрытия: {len(pending_tickets)}\n"
    text += f"🔴 Закрытые: {len(closed_tickets)}\n"
    text += f"📊 Всего: {len(tickets)}\n\n"
    
    if open_tickets:
        text += "<b>Открытые заявки:</b>\n"
        for ticket in open_tickets[:5]:
            category = storage.get_category(ticket['category_id'])
            text += f"• #{ticket['id']} - {category['name'] if category else 'Неизвестно'} - @{ticket['user_name']}\n"
    
    keyboard = InlineKeyboardBuilder()
    for ticket in open_tickets[:6]:
        status_emoji = "🟢" if ticket['status'] == TicketStatus.OPEN.value else "🟡"
        keyboard.add(InlineKeyboardButton(
            text=f"{status_emoji} #{ticket['id']}",
            callback_data=f"manager_view_{ticket['id']}"
        ))
    
    keyboard.adjust(3)
    
    await message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)

async def callback_manager_view_ticket(callback_query: CallbackQuery):
    """Просмотр заявки менеджером"""
    ticket_id = int(callback_query.data.replace("manager_view_", ""))
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket.get('manager_id') != callback_query.from_user.id:
        await callback_query.answer("Заявка не найдена", show_alert=True)
        return
    
    category = storage.get_category(ticket['category_id'])
    text = format_ticket_info(ticket, category)
    
    keyboard = InlineKeyboardBuilder()
    
    if ticket['status'] in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value]:
        keyboard.add(InlineKeyboardButton(
            text="❌ Запросить закрытие",
            callback_data=f"request_close_{ticket_id}"
        ))
        keyboard.add(InlineKeyboardButton(
            text="💬 Ответить",
            callback_data=f"manager_reply_{ticket_id}"
        ))
        text += "\n\nВы можете запросить закрытие или ответить пользователю."
    
    keyboard.adjust(1)
    
    await callback_query.message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    await callback_query.answer()

async def callback_request_close(callback_query: CallbackQuery):
    """Запрос закрытия заявки"""
    ticket_id = int(callback_query.data.replace("request_close_", ""))
    ticket = storage.get_ticket(ticket_id)
    
    if not ticket or ticket.get('manager_id') != callback_query.from_user.id:
        await callback_query.answer("Заявка не найдена", show_alert=True)
        return
    
    if ticket['status'] not in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value]:
        await callback_query.answer("Заявка уже закрыта", show_alert=True)
        return
    
    storage.update_ticket(ticket_id, {
        "status": TicketStatus.CLOSE_REQUESTED.value,
        "close_requested_by": callback_query.from_user.id
    })
    
    global bot_instance
    try:
        await bot_instance.send_message(
            chat_id=ticket['user_id'],
            text=f"🟠 <b>Заявка #{ticket_id}</b>\n\n"
                 f"Ответственный специалист запросил закрытие заявки.\n"
                 f"Пожалуйста, подтвердите закрытие в разделе 'Мои заявки'.",
            parse_mode=ParseMode.HTML
        )
    except TelegramForbiddenError:
        logger.warning(f"Пользователь {ticket['user_id']} заблокировал бота")
    except Exception as e:
        logger.error(f"Не удалось уведомить пользователя: {e}")
    
    if Config.ADMIN_GROUP_ID and bot_instance:
        await send_to_topic(bot_instance, Config.ADMIN_GROUP_ID, ticket_id, "🟠 Запрошено закрытие заявки", False)
    
    await callback_query.answer("✅ Запрос отправлен пользователю")
    await callback_query.message.answer("✅ Запрос на закрытие отправлен")

# ==================== ADMIN HANDLERS ====================

async def show_admin_menu(message: Message):
    """Меню администратора"""
    stats = storage.get_all_stats(7)  # Статистика за 7 дней
    
    keyboard = ReplyKeyboardBuilder()
    keyboard.add(KeyboardButton(text="📊 Общая статистика"))
    keyboard.add(KeyboardButton(text="📈 Детальная статистика"))
    keyboard.add(KeyboardButton(text="👥 Управление менеджерами"))
    keyboard.add(KeyboardButton(text="📁 Управление категориями"))
    keyboard.add(KeyboardButton(text="📋 Все заявки"))
    keyboard.add(KeyboardButton(text="⚙️ Настройки"))
    keyboard.adjust(2)
    
    text = (
        f"🛡️ <b>Панель администратора</b>\n\n"
        f"📊 <b>Статистика за 7 дней:</b>\n"
        f"• Всего заявок: {stats['total_tickets']}\n"
        f"• Открыто: {stats['open_tickets']}\n"
        f"• В работе: {stats['in_progress_tickets']}\n"
        f"• Закрыто: {stats['closed_tickets']}\n"
        f"• Ожидают: {stats['close_requests']}\n"
        f"• Средняя оценка: {stats['avg_rating_all']}\n\n"
        f"👥 <b>Менеджеров:</b> {len(stats['managers_stats'])}"
    )
    
    await message.answer(
        text,
        reply_markup=keyboard.as_markup(resize_keyboard=True),
        parse_mode=ParseMode.HTML
    )

async def show_all_stats(message: Message):
    """Вся статистика"""
    stats_7 = storage.get_all_stats(7)
    stats_30 = storage.get_all_stats(30)
    
    text = f"📊 <b>Подробная статистика:</b>\n\n"
    text += f"📈 <b>За 7 дней:</b>\n"
    text += f"• Заявок: {stats_7['total_tickets']}\n"
    text += f"• Открыто: {stats_7['open_tickets']}\n"
    text += f"• В работе: {stats_7['in_progress_tickets']}\n"
    text += f"• Закрыто: {stats_7['closed_tickets']}\n"
    text += f"• Ожидают: {stats_7['close_requests']}\n"
    text += f"• Средняя оценка: {stats_7['avg_rating_all']}\n"
    text += f"• Оценок: {stats_7['total_ratings']}\n\n"
    
    text += f"📅 <b>За 30 дней:</b>\n"
    text += f"• Заявок: {stats_30['total_tickets']}\n"
    text += f"• Открыто: {stats_30['open_tickets']}\n"
    text += f"• В работе: {stats_30['in_progress_tickets']}\n"
    text += f"• Закрыто: {stats_30['closed_tickets']}\n"
    text += f"• Ожидают: {stats_30['close_requests']}\n"
    text += f"• Средняя оценка: {stats_30['avg_rating_all']}\n"
    text += f"• Оценок: {stats_30['total_ratings']}\n\n"
    
    text += f"👥 <b>Менеджеры (за 30 дней):</b>\n"
    for manager_id, manager_stats in stats_30['managers_stats'].items():
        text += f"\n@{manager_stats['name']}:\n"
        text += f"• Заявок: {manager_stats['total']}\n"
        text += f"• Средняя оценка: {manager_stats['avg_rating']}\n"
    
    await message.answer(text, parse_mode=ParseMode.HTML)

async def show_detailed_stats(message: Message):
    """Детальная статистика"""
    stats = storage.get_all_stats(30)
    
    text = "📈 <b>Детальная статистика (30 дней):</b>\n\n"
    
    text += "📊 <b>По категориям:</b>\n"
    for category_name, cat_stats in stats.get('categories_stats', {}).items():
        text += f"• {category_name}: {cat_stats['total']} заявок ({cat_stats['closed']} закрыто)\n"
    
    text += "\n👥 <b>По менеджерам:</b>\n"
    for manager_id, manager_stats in stats['managers_stats'].items():
        text += f"\n@{manager_stats['name']}:\n"
        text += f"  • Заявок: {manager_stats['total']}\n"
        text += f"  • Средняя оценка: {manager_stats['avg_rating']}\n"
    
    # Информация о системе
    text += f"\n⚙️ <b>Система:</b>\n"
    text += f"• Всего пользователей: {len(storage.users)}\n"
    text += f"• Всего заявок: {len(storage.tickets)}\n"
    text += f"• Категорий: {len(storage.categories)}\n"
    text += f"• Активных заявок: {len([t for t in storage.tickets.values() if t['status'] in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value]])}\n"
    
    await message.answer(text, parse_mode=ParseMode.HTML)

async def manage_managers(message: Message, state: FSMContext):
    """Управление менеджерами"""
    # Получаем всех менеджеров
    managers = []
    for user_id, user_data in storage.users.items():
        if user_data.get('role') == UserRole.MANAGER.value:
            managers.append({
                'id': int(user_id),
                'username': user_data.get('username', 'Неизвестно'),
                'created_at': user_data.get('created_at', 'Неизвестно')
            })
    
    text = "👥 <b>Управление менеджерами</b>\n\n"
    if managers:
        text += "<b>Текущие менеджеры:</b>\n"
        for i, manager in enumerate(managers, 1):
            text += f"{i}. @{manager['username']} (ID: {manager['id']})\n"
    else:
        text += "❌ Менеджеров пока нет\n"
    
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(
        text="➕ Добавить менеджера",
        callback_data="add_manager"
    ))
    if managers:
        keyboard.add(InlineKeyboardButton(
            text="➖ Удалить менеджера",
            callback_data="remove_manager"
        ))
    keyboard.add(InlineKeyboardButton(
        text="📊 Статистика менеджеров",
        callback_data="managers_stats"
    ))
    keyboard.adjust(1)
    
    await message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    await state.set_state(AdminStates.waiting_for_manager_username)

async def callback_add_manager(callback_query: CallbackQuery, state: FSMContext):
    """Добавить менеджера"""
    await callback_query.message.answer(
        "📝 <b>Добавление менеджера</b>\n\n"
        "Введите username менеджера (например, @username или просто username):",
        parse_mode=ParseMode.HTML
    )
    await state.set_state(AdminStates.waiting_for_manager_username)
    await callback_query.answer()

async def callback_remove_manager(callback_query: CallbackQuery, state: FSMContext):
    """Удалить менеджера"""
    # Получаем всех менеджеров
    managers = []
    for user_id, user_data in storage.users.items():
        if user_data.get('role') == UserRole.MANAGER.value:
            managers.append({
                'id': int(user_id),
                'username': user_data.get('username', 'Неизвестно')
            })
    
    if not managers:
        await callback_query.answer("Нет менеджеров для удаления", show_alert=True)
        return
    
    keyboard = InlineKeyboardBuilder()
    for manager in managers:
        keyboard.add(InlineKeyboardButton(
            text=f"@{manager['username']}",
            callback_data=f"remove_manager_{manager['id']}"
        ))
    
    keyboard.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_remove"))
    keyboard.adjust(1)
    
    await callback_query.message.answer(
        "➖ <b>Удаление менеджера</b>\n\n"
        "Выберите менеджера для удаления:",
        reply_markup=keyboard.as_markup(),
        parse_mode=ParseMode.HTML
    )
    await callback_query.answer()

async def callback_remove_manager_confirm(callback_query: CallbackQuery):
    """Подтверждение удаления менеджера"""
    manager_id = int(callback_query.data.replace("remove_manager_", ""))
    
    manager = storage.get_user(manager_id)
    if not manager or manager.get('role') != UserRole.MANAGER.value:
        await callback_query.answer("Менеджер не найден", show_alert=True)
        return
    
    # Удаляем менеджера
    if storage.remove_manager(manager_id):
        await callback_query.message.answer(
            f"✅ <b>Менеджер удален!</b>\n\n"
            f"👤 @{manager.get('username', 'Неизвестно')}\n"
            f"🆔 ID: {manager_id}\n\n"
            f"Его роль изменена на 'Пользователь'.",
            parse_mode=ParseMode.HTML
        )
    else:
        await callback_query.message.answer(
            "❌ Не удалось удалить менеджера",
            parse_mode=ParseMode.HTML
        )
    
    await callback_query.answer()

async def callback_managers_stats(callback_query: CallbackQuery):
    """Статистика менеджеров"""
    managers_stats = storage.get_managers_stats()
    
    if not managers_stats:
        await callback_query.answer("Нет менеджеров для статистики", show_alert=True)
        return
    
    text = "📊 <b>Статистика менеджеров:</b>\n\n"
    
    for i, stats in enumerate(managers_stats, 1):
        text += f"<b>{i}. @{stats['username']}</b>\n"
        text += f"   • Заявок всего: {stats['total_tickets']}\n"
        text += f"   • Закрыто: {stats['closed_tickets']}\n"
        text += f"   • Средняя оценка: {stats['avg_rating']} ({stats['total_ratings']} оценок)\n"
        
        # Распределение оценок
        if stats['ratings_distribution']:
            ratings_text = []
            for rating in sorted(stats['ratings_distribution'].keys()):
                count = stats['ratings_distribution'][rating]
                stars = '⭐' * int(rating)
                ratings_text.append(f"{stars}: {count}")
            text += f"   • Оценки: {', '.join(ratings_text)}\n"
        
        # Статистика по статусам
        if stats['status_distribution']:
            statuses = []
            for status, count in stats['status_distribution'].items():
                if status == TicketStatus.OPEN.value:
                    statuses.append(f"🟢: {count}")
                elif status == TicketStatus.IN_PROGRESS.value:
                    statuses.append(f"🟡: {count}")
                elif status == TicketStatus.CLOSED.value:
                    statuses.append(f"🔴: {count}")
            if statuses:
                text += f"   • Статусы: {', '.join(statuses)}\n"
        
        # Последние комментарии
        if stats['recent_comments']:
            text += f"   • Комментарии: {len(stats['recent_comments'])} последних\n"
        
        text += f"   • Последняя активность: {stats.get('last_activity', 'Неизвестно')}\n\n"
    
    # Кнопки для просмотра детальной статистики
    keyboard = InlineKeyboardBuilder()
    for stats in managers_stats[:5]:  # Ограничиваем 5 кнопками
        keyboard.add(InlineKeyboardButton(
            text=f"📊 @{stats['username']}",
            callback_data=f"manager_detail_{stats['manager_id']}"
        ))
    
    keyboard.adjust(2)
    
    await callback_query.message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    await callback_query.answer()

async def callback_manager_detail(callback_query: CallbackQuery):
    """Детальная статистика менеджера"""
    manager_id = int(callback_query.data.replace("manager_detail_", ""))
    stats = storage.get_manager_detailed_stats(manager_id)
    
    text = f"📊 <b>Детальная статистика @{stats['username']}</b>\n\n"
    
    text += f"📈 <b>Основные показатели:</b>\n"
    text += f"• Всего заявок: {stats['total_tickets']}\n"
    text += f"• Закрыто: {stats['closed_tickets']}\n"
    text += f"• Средняя оценка: {stats['avg_rating']}\n"
    text += f"• Всего оценок: {stats['total_ratings']}\n"
    text += f"• Среднее время ответа: {stats['avg_response_time_hours']} часов\n\n"
    
    # Распределение по статусам
    text += f"📊 <b>Распределение по статусам:</b>\n"
    for status, count in stats['status_distribution'].items():
        status_text = {
            TicketStatus.OPEN.value: "🟢 Открыты",
            TicketStatus.IN_PROGRESS.value: "🟡 В работе",
            TicketStatus.CLOSE_REQUESTED.value: "🟠 Ожидают закрытия",
            TicketStatus.CLOSED.value: "🔴 Закрыты"
        }.get(status, status)
        text += f"• {status_text}: {count}\n"
    
    text += f"\n📊 <b>Распределение оценок:</b>\n"
    for rating in sorted(stats['ratings_distribution'].keys()):
        count = stats['ratings_distribution'][rating]
        stars = '⭐' * int(rating)
        text += f"• {stars}: {count}\n"
    
    # Статистика по категориям
    if stats['category_stats']:
        text += f"\n📁 <b>По категориям:</b>\n"
        for category, count in stats['category_stats'].items():
            text += f"• {category}: {count}\n"
    
    # Последние комментарии
    if stats['recent_comments']:
        text += f"\n💬 <b>Последние комментарии ({len(stats['recent_comments'])}):</b>\n"
        for comment_data in stats['recent_comments'][-3:]:  # Последние 3 комментария
            text += f"• Заявка #{comment_data['ticket_id']}: {comment_data['comment'][:50]}...\n"
            if comment_data.get('rating'):
                text += f"  Оценка: {'⭐' * comment_data['rating']}\n"
    
    text += f"\n🕒 <b>Последняя активность:</b> {stats.get('last_activity', 'Неизвестно')}"
    
    await callback_query.message.answer(text, parse_mode=ParseMode.HTML)
    await callback_query.answer()

async def process_manager_username(message: Message, state: FSMContext):
    """Обработка username менеджера"""
    username = message.text.strip()
    
    # Валидация username
    is_valid, validated_username = validate_username(username)
    if not is_valid:
        await message.answer(f"❌ Некорректный username: {validated_username}")
        return
    
    await state.update_data(manager_username=validated_username)
    await message.answer(
        f"👤 Менеджер: {validated_username}\n\n"
        f"Теперь введите ID пользователя (цифровой):\n\n"
        f"<i>Примечание: пользователь должен был хотя бы раз написать боту</i>",
        parse_mode=ParseMode.HTML
    )
    await state.set_state(AdminStates.waiting_for_manager_id)

async def process_manager_id(message: Message, state: FSMContext):
    """Обработка ID менеджера"""
    try:
        manager_id = int(message.text)
    except ValueError:
        await message.answer("❌ Неверный формат ID. Введите число.")
        return
    
    # Проверяем, существует ли пользователь
    try:
        global bot_instance
        user = await bot_instance.get_chat(manager_id)
        
        data = await state.get_data()
        username = data.get('manager_username')
        
        # Проверяем, не является ли пользователь уже менеджером
        existing_role = storage.get_user_role(manager_id)
        if existing_role == UserRole.MANAGER:
            await message.answer(f"❌ Пользователь @{username.lstrip('@')} уже является менеджером")
            await state.clear()
            return
        
        storage.set_user_role(manager_id, UserRole.MANAGER, username.lstrip('@'))
        
        # Пытаемся уведомить нового менеджера
        try:
            await bot_instance.send_message(
                chat_id=manager_id,
                text=f"🎉 <b>Поздравляем!</b>\n\n"
                     f"Вы были назначены менеджером поддержки.\n"
                     f"Используйте /start для доступа к панели менеджера.",
                parse_mode=ParseMode.HTML
            )
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.info(f"Не удалось уведомить менеджера {manager_id}: {exc}")
        except Exception as exc:
            logger.warning(f"Не удалось уведомить менеджера {manager_id}: {exc}")
        
        await message.answer(
            f"✅ <b>Менеджер добавлен!</b>\n\n"
            f"👤 Username: {username}\n"
            f"🆔 ID: {manager_id}\n"
            f"👤 Имя: {user.first_name or 'Не указано'}\n\n"
            f"Теперь вы можете назначить его на категории.",
            parse_mode=ParseMode.HTML
        )
        
    except TelegramBadRequest:
        await message.answer(
            "❌ <b>Пользователь не найден!</b>\n\n"
            "Убедитесь, что:\n"
            "1. Пользователь существует\n"
            "2. Пользователь писал боту хотя бы раз\n"
            "3. ID указан верно",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.error(f"Ошибка при добавлении менеджера: {e}")
        await message.answer(f"❌ Ошибка: {str(e)}")
    
    await state.clear()

async def manage_categories(message: Message, state: FSMContext):
    """Управление категориями"""
    categories = storage.get_categories(active_only=False)
    
    text = "📁 <b>Управление категориями</b>\n\n"
    
    active_categories = [c for c in categories if c.get('is_active', True)]
    inactive_categories = [c for c in categories if not c.get('is_active', True)]
    
    if active_categories:
        text += "<b>Активные категории:</b>\n"
        for category in active_categories:
            manager_info = f" (@{category.get('manager_username', 'не назначен')})" if category.get('manager_username') else ""
            text += f"• {category['name']}{manager_info}\n"
    
    if inactive_categories:
        text += "\n<b>Неактивные категории:</b>\n"
        for category in inactive_categories:
            text += f"• {category['name']} (неактивна)\n"
    
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(
        text="➕ Добавить категорию",
        callback_data="add_category"
    ))
    if categories:
        keyboard.add(InlineKeyboardButton(
            text="✏️ Изменить категорию",
            callback_data="edit_category"
        ))
        keyboard.add(InlineKeyboardButton(
            text="🗑️ Удалить категорию",
            callback_data="delete_category"
        ))
    keyboard.adjust(1)
    
    await message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    await state.set_state(AdminStates.waiting_for_category_name)

async def callback_add_category(callback_query: CallbackQuery, state: FSMContext):
    """Добавить категорию"""
    await callback_query.message.answer("📝 Введите название новой категории:")
    await state.set_state(AdminStates.waiting_for_category_name)
    await callback_query.answer()

async def callback_edit_category(callback_query: CallbackQuery, state: FSMContext):
    """Изменить категорию"""
    categories = storage.get_categories(active_only=False)
    
    if not categories:
        await callback_query.answer("Нет категорий для изменения", show_alert=True)
        return
    
    keyboard = InlineKeyboardBuilder()
    for category in categories:
        status = "✅" if category.get('is_active', True) else "❌"
        keyboard.add(InlineKeyboardButton(
            text=f"{status} {category['name']}",
            callback_data=f"edit_cat_{category['id']}"
        ))
    
    keyboard.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_edit"))
    keyboard.adjust(1)
    
    await callback_query.message.answer(
        "✏️ <b>Изменение категории</b>\n\n"
        "Выберите категорию для изменения:",
        reply_markup=keyboard.as_markup(),
        parse_mode=ParseMode.HTML
    )
    await state.set_state(AdminStates.waiting_for_edit_category)
    await callback_query.answer()

async def callback_edit_category_selected(callback_query: CallbackQuery, state: FSMContext):
    """Выбрана категория для изменения"""
    category_id = int(callback_query.data.replace("edit_cat_", ""))
    category = storage.get_category(category_id)
    
    if not category:
        await callback_query.answer("Категория не найдена", show_alert=True)
        return
    
    await state.update_data(edit_category_id=category_id)
    
    text = f"✏️ <b>Изменение категории:</b> {category['name']}\n\n"
    text += f"📝 Текущее название: {category['name']}\n"
    text += f"👤 Текущий менеджер: @{category.get('manager_username', 'не назначен')}\n"
    text += f"📝 Описание: {category.get('description') or 'не задано'}\n"
    text += f"📊 Статус: {'Активна ✅' if category.get('is_active', True) else 'Неактивна ❌'}\n\n"
    text += "Выберите действие:"
    
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(
        text="📝 Изменить название",
        callback_data="change_name"
    ))
    keyboard.add(InlineKeyboardButton(
        text="📝 Изменить описание",
        callback_data="change_description"
    ))
    keyboard.add(InlineKeyboardButton(
        text="👤 Сменить менеджера",
        callback_data="change_manager"
    ))
    keyboard.add(InlineKeyboardButton(
        text="✅/❌ Активировать/Деактивировать",
        callback_data="toggle_active"
    ))
    keyboard.add(InlineKeyboardButton(
        text="❌ Удалить категорию",
        callback_data=f"delete_cat_{category_id}"
    ))
    keyboard.add(InlineKeyboardButton(
        text="⬅️ Назад",
        callback_data="back_to_categories"
    ))
    keyboard.adjust(1)
    
    await callback_query.message.edit_text(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    await callback_query.answer()

async def callback_change_category_name(callback_query: CallbackQuery, state: FSMContext):
    """Изменить название категории"""
    await callback_query.message.answer("📝 Введите новое название категории:")
    await state.set_state(AdminStates.waiting_for_new_category_name)
    await callback_query.answer()


async def callback_change_category_description(callback_query: CallbackQuery, state: FSMContext):
    """Изменить описание категории"""
    await callback_query.message.answer(
        "📝 Введите описание категории:\n"
        "Можно использовать обычный текст. Для удаления описания отправьте '-'"
    )
    await state.set_state(AdminStates.waiting_for_category_description)
    await callback_query.answer()

async def process_new_category_name(message: Message, state: FSMContext):
    """Обработка нового названия категории"""
    new_name = message.text.strip()
    
    if len(new_name) < 2 or len(new_name) > 50:
        await message.answer("❌ Название категории должно быть от 2 до 50 символов")
        return
    
    data = await state.get_data()
    category_id = data.get('edit_category_id')
    
    if not category_id:
        await message.answer("❌ Категория не выбрана")
        await state.clear()
        return
    
    # Проверяем, нет ли уже такой категории
    categories = storage.get_categories(active_only=False)
    for category in categories:
        if category['id'] != category_id and category['name'].lower() == new_name.lower():
            await message.answer(f"❌ Категория '{new_name}' уже существует")
            return
    
    storage.update_category(category_id, {"name": new_name})
    
    await message.answer(f"✅ Название категории изменено на '{new_name}'")
    await state.clear()
    
    # Возвращаемся к управлению категориями
    await manage_categories(message, state)


async def process_category_description(message: Message, state: FSMContext):
    """Обработка описания категории"""
    data = await state.get_data()
    category_id = data.get('edit_category_id')
    if not category_id:
        await message.answer("❌ Категория не выбрана")
        await state.clear()
        return

    description = message.text.strip()
    if description == "-":
        description = ""

    if len(description) > 1000:
        await message.answer("❌ Описание слишком длинное (макс. 1000 символов)")
        return

    storage.update_category(category_id, {"description": description})
    await message.answer("✅ Описание категории обновлено")
    await state.clear()
    await manage_categories(message, state)

async def callback_change_category_manager(callback_query: CallbackQuery, state: FSMContext):
    """Сменить менеджера категории"""
    managers = []
    for user_id, user_data in storage.users.items():
        if user_data.get('role') == UserRole.MANAGER.value:
            managers.append({
                'id': int(user_id),
                'username': user_data.get('username', '')
            })
    
    if not managers:
        await callback_query.answer("Нет доступных менеджеров", show_alert=True)
        return
    
    keyboard = InlineKeyboardBuilder()
    for manager in managers:
        keyboard.add(InlineKeyboardButton(
            text=f"@{manager['username']}",
            callback_data=f"set_manager_{manager['id']}"
        ))
    keyboard.add(InlineKeyboardButton(
        text="Без менеджера",
        callback_data="set_manager_none"
    ))
    keyboard.add(InlineKeyboardButton(
        text="❌ Отмена",
        callback_data="cancel_manager_change"
    ))
    keyboard.adjust(1)
    
    await callback_query.message.answer(
        "👤 <b>Смена менеджера категории</b>\n\n"
        "Выберите нового менеджера:",
        reply_markup=keyboard.as_markup(),
        parse_mode=ParseMode.HTML
    )
    await callback_query.answer()

async def callback_set_category_manager(callback_query: CallbackQuery, state: FSMContext):
    """Установить менеджера категории"""
    manager_data = callback_query.data.replace("set_manager_", "")
    data = await state.get_data()
    category_id = data.get('edit_category_id')
    
    if not category_id:
        await callback_query.answer("Категория не выбрана", show_alert=True)
        return
    
    category = storage.get_category(category_id)
    if not category:
        await callback_query.answer("Категория не найдена", show_alert=True)
        return
    
    if manager_data == "none":
        manager_id = None
        manager_username = None
    else:
        manager_id = int(manager_data)
        manager_info = storage.users.get(str(manager_id), {})
        manager_username = manager_info.get('username')
    
    storage.update_category(category_id, {
        "manager_id": manager_id,
        "manager_username": manager_username
    })
    
    await callback_query.message.answer(
        f"✅ Менеджер категории изменен\n"
        f"📁 Категория: {category['name']}\n"
        f"👤 Новый менеджер: @{manager_username if manager_username else 'не назначен'}"
    )
    await callback_query.answer()
    
    # Возвращаемся к управлению категориями
    await manage_categories(callback_query.message, state)

async def callback_toggle_category_active(callback_query: CallbackQuery, state: FSMContext):
    """Активировать/деактивировать категорию"""
    data = await state.get_data()
    category_id = data.get('edit_category_id')
    
    if not category_id:
        await callback_query.answer("Категория не выбрана", show_alert=True)
        return
    
    category = storage.get_category(category_id)
    if not category:
        await callback_query.answer("Категория не найдена", show_alert=True)
        return
    
    new_status = not category.get('is_active', True)
    storage.update_category(category_id, {"is_active": new_status})
    
    status_text = "активирована" if new_status else "деактивирована"
    await callback_query.message.answer(
        f"✅ Категория '{category['name']}' {status_text}"
    )
    await callback_query.answer()
    
    # Возвращаемся к управлению категориями
    await manage_categories(callback_query.message, state)

async def callback_delete_category(callback_query: CallbackQuery, state: FSMContext):
    """Удалить категорию"""
    categories = storage.get_categories(active_only=False)
    
    if not categories:
        await callback_query.answer("Нет категорий для удаления", show_alert=True)
        return
    
    keyboard = InlineKeyboardBuilder()
    for category in categories:
        keyboard.add(InlineKeyboardButton(
            text=f"{category['name']}",
            callback_data=f"delete_cat_{category['id']}"
        ))
    
    keyboard.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_delete"))
    keyboard.adjust(1)
    
    await callback_query.message.answer(
        "🗑️ <b>Удаление категории</b>\n\n"
        "Выберите категорию для удаления:\n"
        "<i>Примечание: категория будет удалена полностью</i>",
        reply_markup=keyboard.as_markup(),
        parse_mode=ParseMode.HTML
    )
    await callback_query.answer()

async def callback_confirm_delete_category(callback_query: CallbackQuery):
    """Подтверждение удаления категории"""
    data = callback_query.data
    
    if data == "confirm_delete":
        # Удаление из меню редактирования
        await callback_query.answer("Используйте кнопку 'Удалить категорию' из главного меню", show_alert=True)
        return
    
    category_id = int(data.replace("delete_cat_", ""))
    category = storage.get_category(category_id)
    
    if not category:
        await callback_query.answer("Категория не найдена", show_alert=True)
        return
    
    # Проверяем, есть ли активные заявки в этой категории
    active_tickets = storage.get_all_tickets({"category_id": category_id})
    active_tickets = [t for t in active_tickets if t['status'] in [
        TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value
    ]]
    
    if active_tickets:
        await callback_query.message.answer(
            f"❌ <b>Нельзя удалить категорию с активными заявками!</b>\n\n"
            f"В категории '{category['name']}' есть {len(active_tickets)} активных заявок.\n"
            f"Пожалуйста, сначала закройте эти заявки или переместите их в другую категорию.",
            parse_mode=ParseMode.HTML
        )
        await callback_query.answer()
        return
    
    # Удаляем категорию полностью
    if storage.delete_category(category_id):
        await callback_query.message.answer(
            f"✅ Категория '{category['name']}' удалена"
        )
    else:
        await callback_query.message.answer(
            f"❌ Не удалось удалить категорию '{category['name']}'"
        )
    
    await callback_query.answer()

async def process_category_name(message: Message, state: FSMContext):
    """Обработка названия категории"""
    category_name = message.text.strip()
    
    if len(category_name) < 2 or len(category_name) > 50:
        await message.answer("❌ Название категории должно быть от 2 до 50 символов")
        return
    
    # Проверяем, нет ли уже такой категории
    categories = storage.get_categories(active_only=False)
    for category in categories:
        if category['name'].lower() == category_name.lower():
            await message.answer(f"❌ Категория '{category_name}' уже существует")
            return
    
    managers = []
    for user_id, user_data in storage.users.items():
        if user_data.get('role') == UserRole.MANAGER.value:
            managers.append({
                'id': int(user_id),
                'username': user_data.get('username', '')
            })
    
    if not managers:
        category_id = storage.add_category(category_name)
        await message.answer(f"✅ Категория '{category_name}' создана (без менеджера)")
        await state.clear()
        return
    
    keyboard = InlineKeyboardBuilder()
    for manager in managers:
        keyboard.add(InlineKeyboardButton(
            text=f"@{manager['username']}",
            callback_data=f"cat_manager_{manager['id']}"
        ))
    keyboard.add(InlineKeyboardButton(
        text="Без менеджера",
        callback_data="cat_manager_none"
    ))
    keyboard.adjust(1)
    
    await state.update_data(category_name=category_name)
    await message.answer(
        "👤 Выберите менеджера для этой категории:",
        reply_markup=keyboard.as_markup()
    )
    await state.set_state(AdminStates.waiting_for_category_manager)

async def callback_category_manager(callback_query: CallbackQuery, state: FSMContext):
    """Выбор менеджера для категории"""
    manager_data = callback_query.data.replace("cat_manager_", "")
    data = await state.get_data()
    category_name = data.get('category_name')
    
    if manager_data == "none":
        manager_id = None
        manager_username = None
    else:
        manager_id = int(manager_data)
        manager_info = storage.users.get(str(manager_id), {})
        manager_username = manager_info.get('username')
    
    category_id = storage.add_category(category_name, manager_id, manager_username)
    
    await callback_query.message.answer(
        f"✅ Категория '{category_name}' создана\n"
        f"👤 Менеджер: @{manager_username if manager_username else 'не назначен'}"
    )
    await state.clear()
    await callback_query.answer()

async def show_all_tickets(message: Message, page: int = 1):
    """Все заявки с пагинацией"""
    all_tickets = storage.get_all_tickets()
    
    if not all_tickets:
        await message.answer("📭 Заявок пока нет.")
        return
    
    # Сортируем по дате создания (новые первые)
    all_tickets.sort(key=lambda x: x.get('created_at', ''), reverse=True)
    
    # Пагинация
    per_page = Config.MAX_TICKETS_PER_PAGE
    total = len(all_tickets)
    start = (page - 1) * per_page
    end = start + per_page
    
    current_tickets = all_tickets[start:end]
    
    text = f"📋 <b>Все заявки (стр. {page}):</b>\n\n"
    
    for ticket in current_tickets:
        status_emoji = {
            TicketStatus.OPEN.value: "🟢",
            TicketStatus.IN_PROGRESS.value: "🟡",
            TicketStatus.CLOSE_REQUESTED.value: "🟠",
            TicketStatus.AWAITING_USER_RESPONSE.value: "🔵",
            TicketStatus.CLOSED.value: "🔴"
        }.get(ticket['status'], "⚪")
        
        category = storage.get_category(ticket['category_id'])
        category_name = category['name'] if category else 'Неизвестно'
        
        text += f"{status_emoji} #{ticket['id']} - {category_name} - @{ticket['user_name']}\n"
    
    keyboard = InlineKeyboardBuilder()
    
    # Кнопки пагинации
    if page > 1:
        keyboard.add(InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=f"alltickets_page_{page-1}"
        ))
    
    if total > page * per_page:
        keyboard.add(InlineKeyboardButton(
            text="Вперед ➡️",
            callback_data=f"alltickets_page_{page+1}"
        ))
    
    # Кнопки фильтров
    filters_row = InlineKeyboardBuilder()
    filters_row.add(InlineKeyboardButton(
        text="🟢 Открытые",
        callback_data="filter_open"
    ))
    filters_row.add(InlineKeyboardButton(
        text="🔴 Закрытые",
        callback_data="filter_closed"
    ))
    filters_row.adjust(2)
    
    if keyboard.buttons:
        keyboard.attach(filters_row)
    else:
        keyboard = filters_row
    
    await message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)

async def admin_settings(message: Message):
    """Настройки администратора"""
    system_stats = storage.get_system_stats()
    
    text = (
        f"⚙️ <b>Настройки системы</b>\n\n"
        f"📊 <b>Текущие настройки:</b>\n"
        f"• Макс. заявок на пользователя: {Config.MAX_TICKETS_PER_USER}\n"
        f"• Макс. длина сообщения: {Config.MAX_MESSAGE_LENGTH}\n"
        f"• Заявок на странице: {Config.MAX_TICKETS_PER_PAGE}\n"
        f"• Автозакрытие через: {Config.AUTO_CLOSE_DAYS} дней\n"
        f"• Шифрование данных: {'✅ Включено' if Config.ENABLE_ENCRYPTION else '❌ Выключено'}\n"
        f"• Количество бэкапов: {Config.BACKUP_COUNT}\n\n"
        f"📁 <b>Файлы:</b>\n"
        f"• Файл данных: {Config.DATA_FILE}\n"
        f"• Директория бэкапов: {Config.BACKUP_DIR}\n"
        f"• Файл настроек: {Config.SETTINGS_FILE}\n"
        f"• Размер файла данных: {system_stats['data_file_size_mb']} MB\n"
        f"• Количество бэкапов: {system_stats['backup_count']}\n\n"
        f"👥 <b>Пользователи:</b>\n"
        f"• Всего пользователей: {system_stats['total_users']}\n"
        f"• Менеджеров: {system_stats['roles_distribution'].get(UserRole.MANAGER.value, 0)}\n"
        f"• Администраторов: {system_stats['roles_distribution'].get(UserRole.ADMIN.value, 0)}\n\n"
        f"📋 <b>Заявки:</b>\n"
        f"• Всего заявок: {system_stats['total_tickets']}\n"
        f"• Активных заявок: {system_stats['active_tickets']}\n"
        f"• Категорий: {system_stats['total_categories']}\n\n"
        f"🕒 <b>Последнее сохранение:</b> {system_stats['last_save']}"
    )
    
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(
        text="🔄 Обновить настройки",
        callback_data="update_settings"
    ))
    keyboard.add(InlineKeyboardButton(
        text="💾 Создать бэкап",
        callback_data="create_backup"
    ))
    keyboard.add(InlineKeyboardButton(
        text="⚙️ Настройки бэкапа",
        callback_data="backup_settings"
    ))
    keyboard.add(InlineKeyboardButton(
        text="📊 Статистика системы",
        callback_data="system_stats"
    ))
    keyboard.add(InlineKeyboardButton(
        text="🕘 История изменений",
        callback_data="settings_history"
    ))
    keyboard.adjust(1)
    
    await message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)

async def callback_update_settings(callback_query: CallbackQuery, state: FSMContext):
    """Обновление настроек"""
    text = (
        "🔄 <b>Обновление настроек</b>\n\n"
        "Выберите параметр кнопкой ниже или введите вручную.\n\n"
        "Формат ручного ввода:\n"
        "<code>параметр=значение</code>\n\n"
        "<b>Доступные параметры:</b>\n"
        f"• MAX_TICKETS_PER_USER ({SETTINGS_RULES['MAX_TICKETS_PER_USER']['min']}-{SETTINGS_RULES['MAX_TICKETS_PER_USER']['max']})\n"
        f"• MAX_MESSAGE_LENGTH ({SETTINGS_RULES['MAX_MESSAGE_LENGTH']['min']}-{SETTINGS_RULES['MAX_MESSAGE_LENGTH']['max']})\n"
        f"• MAX_TICKETS_PER_PAGE ({SETTINGS_RULES['MAX_TICKETS_PER_PAGE']['min']}-{SETTINGS_RULES['MAX_TICKETS_PER_PAGE']['max']})\n"
        f"• AUTO_CLOSE_DAYS ({SETTINGS_RULES['AUTO_CLOSE_DAYS']['min']}-{SETTINGS_RULES['AUTO_CLOSE_DAYS']['max']})\n"
        f"• BACKUP_COUNT ({SETTINGS_RULES['BACKUP_COUNT']['min']}-{SETTINGS_RULES['BACKUP_COUNT']['max']})\n\n"
        "<b>Пример:</b>\n"
        "<code>MAX_TICKETS_PER_USER=10</code>\n\n"
        f"Изменения сохраняются в {Config.SETTINGS_FILE}\n"
        "Или введите 'cancel' для отмены."
    )

    keyboard = InlineKeyboardBuilder()
    for key in SETTINGS_RULES.keys():
        current_value = getattr(Config, key)
        keyboard.add(InlineKeyboardButton(
            text=f"{key} = {current_value}",
            callback_data=f"select_setting_{key}"
        ))
    keyboard.add(InlineKeyboardButton(
        text="❌ Отмена",
        callback_data="cancel_settings_update"
    ))
    keyboard.adjust(1)

    await callback_query.message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    await state.set_state(AdminStates.waiting_for_settings_update)
    await callback_query.answer()


async def callback_select_setting(callback_query: CallbackQuery, state: FSMContext):
    """Выбор параметра для изменения"""
    param = callback_query.data.replace("select_setting_", "").strip().upper()
    if param not in SETTINGS_RULES:
        await callback_query.answer("Неизвестный параметр", show_alert=True)
        return
    await state.update_data(pending_setting_param=param)
    await state.set_state(AdminStates.waiting_for_settings_value)

    rules = SETTINGS_RULES[param]
    await callback_query.message.answer(
        f"Введите новое значение для {param}\n"
        f"Диапазон: {rules['min']}–{rules['max']}\n"
        f"Текущее: {getattr(Config, param)}\n\n"
        "Или введите 'cancel' для отмены."
    )
    await callback_query.answer()


async def callback_apply_setting(callback_query: CallbackQuery, state: FSMContext):
    """Подтверждение применения настройки"""
    data = callback_query.data.replace("apply_setting_", "")
    if "|" not in data:
        await callback_query.answer("Некорректные данные", show_alert=True)
        return
    param, value = data.split("|", 1)

    old_value = getattr(Config, param, None)
    ok, msg = _apply_setting(param, value)
    if not ok:
        await callback_query.message.answer(f"❌ {msg}")
        await callback_query.answer()
        return

    settings = _load_settings_file(Config.SETTINGS_FILE)
    settings[param] = _safe_int(value)
    settings = _append_settings_history(
        settings=settings,
        user_id=callback_query.from_user.id,
        username=callback_query.from_user.username,
        param=param,
        old_value=old_value,
        new_value=_safe_int(value),
    )
    if _save_settings_file(settings):
        await callback_query.message.answer(f"✅ {msg}\n💾 Сохранено в {Config.SETTINGS_FILE}")
    else:
        await callback_query.message.answer(f"⚠️ {msg}\nНе удалось сохранить settings.json")

    # После применения показываем обновленные настройки
    await admin_settings(callback_query.message)

    await state.clear()
    await callback_query.answer()


async def callback_cancel_settings_update(callback_query: CallbackQuery, state: FSMContext):
    """Отмена изменения настроек"""
    await state.clear()
    await callback_query.message.answer("❌ Обновление настроек отменено")
    await callback_query.answer()

async def process_settings_update(message: Message, state: FSMContext):
    """Обработка обновления настроек"""
    if message.text.lower() == 'cancel':
        await message.answer("❌ Обновление настроек отменено")
        await state.clear()
        return
    
    try:
        # Парсим параметры
        data = await state.get_data()
        pending_param = data.get("pending_setting_param")

        if pending_param and '=' not in message.text:
            param = pending_param
            value = message.text.strip()
        else:
            if '=' not in message.text:
                await message.answer("❌ Неверный формат. Используйте: параметр=значение")
                return
            param, value = message.text.strip().split('=', 1)
            param = param.strip().upper()
            value = value.strip()

        ok, msg = _validate_setting_value(param, value)
        if not ok:
            await message.answer(f"❌ {msg}")
            return

        # Просим подтвердить изменение
        old_value = getattr(Config, param, None)
        keyboard = InlineKeyboardBuilder()
        keyboard.add(InlineKeyboardButton(
            text="✅ Применить",
            callback_data=f"apply_setting_{param}|{value}"
        ))
        keyboard.add(InlineKeyboardButton(
            text="❌ Отмена",
            callback_data="cancel_settings_update"
        ))
        keyboard.adjust(2)

        await message.answer(
            f"Подтвердите изменение:\n"
            f"{param}: {old_value} → {value}",
            reply_markup=keyboard.as_markup()
        )
        return

    except Exception as e:
        await message.answer(f"❌ Ошибка: {str(e)}")
    
    await state.clear()
    # Показываем обновленные настройки
    await admin_settings(message)

async def callback_create_backup(callback_query: CallbackQuery):
    """Создание бэкапа"""
    try:
        # Сохраняем актуальные данные
        storage.save_to_file()

        # Создаем бэкап вручную
        backup_dir = Config.BACKUP_DIR
        os.makedirs(backup_dir, exist_ok=True)
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_file = os.path.join(backup_dir, f"manual_backup_{timestamp}.json")
        
        # Копируем текущий файл данных в бэкап
        shutil.copy2(Config.DATA_FILE, backup_file)
        
        # Удаляем старые бэкапы (оставляем последние BACKUP_COUNT)
        backups = sorted([f for f in os.listdir(backup_dir) if f.endswith('.json')])
        for old_backup in backups[:-Config.BACKUP_COUNT]:
            os.remove(os.path.join(backup_dir, old_backup))
        
        # Получаем размер файла
        file_size = os.path.getsize(backup_file) / 1024  # KB
        
        await callback_query.message.answer(
            f"✅ <b>Бэкап создан успешно!</b>\n\n"
            f"📁 Файл: {os.path.basename(backup_file)}\n"
            f"📊 Размер: {file_size:.2f} KB\n"
            f"🕒 Время: {timestamp}\n\n"
            f"Всего бэкапов: {len([f for f in os.listdir(backup_dir) if f.endswith('.json')])}",
            parse_mode=ParseMode.HTML
        )
        
    except Exception as e:
        logger.error(f"Ошибка создания бэкапа: {e}")
        await callback_query.message.answer(
            f"❌ <b>Ошибка создания бэкапа:</b>\n{str(e)}",
            parse_mode=ParseMode.HTML
        )
    
    await callback_query.answer()

async def callback_backup_settings(callback_query: CallbackQuery):
    """Настройки бэкапа"""
    backup_dir = Config.BACKUP_DIR
    
    # Проверяем существование директории
    if not os.path.exists(backup_dir):
        os.makedirs(backup_dir, exist_ok=True)
    
    # Получаем список бэкапов
    backups = []
    if os.path.exists(backup_dir):
        backups = sorted([f for f in os.listdir(backup_dir) if f.endswith('.json')])
    
    total_size = 0
    for backup in backups:
        backup_path = os.path.join(backup_dir, backup)
        total_size += os.path.getsize(backup_path)
    
    text = (
        f"⚙️ <b>Настройки бэкапа</b>\n\n"
        f"📊 <b>Текущие настройки:</b>\n"
        f"• Директория: {backup_dir}\n"
        f"• Макс. количество бэкапов: {Config.BACKUP_COUNT}\n"
        f"• Автобэкап: каждые 5 минут\n\n"
        f"📁 <b>Бэкапы:</b>\n"
        f"• Всего бэкапов: {len(backups)}\n"
        f"• Общий размер: {total_size / 1024:.2f} KB\n"
        f"• Последние бэкапы:\n"
    )
    
    for backup in backups[-5:]:  # Последние 5 бэкапов
        backup_path = os.path.join(backup_dir, backup)
        size = os.path.getsize(backup_path) / 1024
        text += f"  • {backup} ({size:.1f} KB)\n"
    
    keyboard = InlineKeyboardBuilder()
    keyboard.add(InlineKeyboardButton(
        text="🗑️ Очистить старые бэкапы",
        callback_data="cleanup_backups"
    ))
    keyboard.add(InlineKeyboardButton(
        text="📊 Детальная статистика",
        callback_data="backup_stats"
    ))
    keyboard.adjust(1)
    
    await callback_query.message.answer(text, reply_markup=keyboard.as_markup(), parse_mode=ParseMode.HTML)
    await callback_query.answer()


async def callback_settings_history(callback_query: CallbackQuery):
    """История изменений настроек"""
    settings = _load_settings_file(Config.SETTINGS_FILE)
    history = settings.get("_history", [])
    if not isinstance(history, list) or not history:
        await callback_query.message.answer("История изменений пуста.")
        await callback_query.answer()
        return

    last_entries = history[-10:]
    text = "🕘 <b>Последние изменения настроек</b>\n\n"
    for entry in last_entries:
        ts = entry.get("ts", "")
        user_id = entry.get("user_id", "")
        username = entry.get("username", "")
        param = entry.get("param", "")
        old = entry.get("old", "")
        new = entry.get("new", "")
        who = f"@{username}" if username else f"ID {user_id}"
        text += f"• {ts}: {param} {old} → {new} ({who})\n"

    await callback_query.message.answer(text, parse_mode=ParseMode.HTML)
    await callback_query.answer()

async def callback_cleanup_backups(callback_query: CallbackQuery):
    """Очистка старых бэкапов"""
    backup_dir = Config.BACKUP_DIR
    
    if not os.path.exists(backup_dir):
        await callback_query.answer("Директория бэкапов не существует", show_alert=True)
        return
    
    backups = sorted([f for f in os.listdir(backup_dir) if f.endswith('.json')])
    
    if len(backups) <= Config.BACKUP_COUNT:
        await callback_query.answer(f"Нет лишних бэкапов для удаления (всего {len(backups)} из {Config.BACKUP_COUNT})", show_alert=True)
        return
    
    # Удаляем старые бэкапы
    removed_count = 0
    removed_size = 0
    for old_backup in backups[:-Config.BACKUP_COUNT]:
        backup_path = os.path.join(backup_dir, old_backup)
        removed_size += os.path.getsize(backup_path)
        os.remove(backup_path)
        removed_count += 1
    
    await callback_query.message.answer(
        f"✅ <b>Очистка бэкапов завершена!</b>\n\n"
        f"🗑️ Удалено: {removed_count} бэкапов\n"
        f"📊 Освобождено: {removed_size / 1024:.2f} KB\n"
        f"📁 Осталось: {len(backups) - removed_count} бэкапов",
        parse_mode=ParseMode.HTML
    )
    await callback_query.answer()

async def callback_backup_stats(callback_query: CallbackQuery):
    """Детальная статистика бэкапов"""
    backup_dir = Config.BACKUP_DIR
    
    if not os.path.exists(backup_dir):
        await callback_query.answer("Директория бэкапов не существует", show_alert=True)
        return
    
    backups = sorted([f for f in os.listdir(backup_dir) if f.endswith('.json')])
    
    if not backups:
        await callback_query.answer("Нет бэкапов для статистики", show_alert=True)
        return
    
    total_size = 0
    manual_count = 0
    auto_count = 0
    manual_size = 0
    auto_size = 0
    
    for backup in backups:
        backup_path = os.path.join(backup_dir, backup)
        size = os.path.getsize(backup_path)
        total_size += size
        
        if backup.startswith('manual_backup_'):
            manual_count += 1
            manual_size += size
        else:
            auto_count += 1
            auto_size += size
    
    # Самый старый и самый новый бэкап
    oldest_backup = backups[0] if backups else "Нет"
    newest_backup = backups[-1] if backups else "Нет"
    
    text = (
        f"📊 <b>Детальная статистика бэкапов</b>\n\n"
        f"📈 <b>Общее:</b>\n"
        f"• Всего бэкапов: {len(backups)}\n"
        f"• Общий размер: {total_size / (1024*1024):.2f} MB\n"
        f"• Средний размер: {(total_size / len(backups)) / 1024:.2f} KB\n\n"
        f"📁 <b>По типам:</b>\n"
        f"• Ручные бэкапы: {manual_count} ({manual_size / 1024:.2f} KB)\n"
        f"• Автоматические бэкапы: {auto_count} ({auto_size / 1024:.2f} KB)\n\n"
        f"🕒 <b>Временные данные:</b>\n"
        f"• Самый старый: {oldest_backup}\n"
        f"• Самый новый: {newest_backup}\n\n"
        f"⚙️ <b>Настройки:</b>\n"
        f"• Макс. бэкапов: {Config.BACKUP_COUNT}\n"
        f"• Осталось мест: {max(0, Config.BACKUP_COUNT - len(backups))}"
    )
    
    await callback_query.message.answer(text, parse_mode=ParseMode.HTML)
    await callback_query.answer()

async def callback_system_stats(callback_query: CallbackQuery):
    """Статистика системы"""
    system_stats = storage.get_system_stats()
    
    text = (
        f"📊 <b>Статистика системы</b>\n\n"
        f"👥 <b>Пользователи:</b>\n"
        f"• Всего: {system_stats['total_users']}\n"
        f"• Пользователей: {system_stats['roles_distribution'].get(UserRole.USER.value, 0)}\n"
        f"• Менеджеров: {system_stats['roles_distribution'].get(UserRole.MANAGER.value, 0)}\n"
        f"• Администраторов: {system_stats['roles_distribution'].get(UserRole.ADMIN.value, 0)}\n\n"
        f"📋 <b>Заявки:</b>\n"
        f"• Всего: {system_stats['total_tickets']}\n"
        f"• Активных: {system_stats['active_tickets']}\n"
        f"• Сообщений в темах: {len(storage.topic_messages)}\n\n"
        f"📁 <b>Категории:</b>\n"
        f"• Всего: {system_stats['total_categories']}\n"
        f"• Активных: {len([c for c in storage.categories.values() if c.get('is_active', True)])}\n\n"
        f"💾 <b>Хранилище:</b>\n"
        f"• Файл данных: {system_stats['data_file_size_mb']} MB\n"
        f"• Бэкапов: {system_stats['backup_count']}\n"
        f"• Индексов: {len(storage.topic_to_ticket)}\n\n"
        f"⚡ <b>Производительность:</b>\n"
        f"• Последнее сохранение: {system_stats['last_save']}\n"
        f"• Активных сессий: {len(storage.user_active_tickets)}\n"
        f"• Распределение заявок: {len(storage.user_tickets)} пользователей имеют заявки"
    )
    
    # Дополнительная информация
    if system_stats['total_tickets'] > 0:
        avg_tickets_per_user = system_stats['total_tickets'] / system_stats['total_users'] if system_stats['total_users'] > 0 else 0
        text += f"\n\n📈 <b>Показатели:</b>\n"
        text += f"• Среднее заявок на пользователя: {avg_tickets_per_user:.2f}\n"
        
        # Самый активный пользователь
        max_tickets = 0
        max_user = None
        for user_id, ticket_ids in storage.user_tickets.items():
            if len(ticket_ids) > max_tickets:
                max_tickets = len(ticket_ids)
                user_data = storage.get_user(int(user_id))
                if user_data:
                    max_user = user_data.get('username', f'ID: {user_id}')
        
        if max_user and max_tickets > 0:
            text += f"• Самый активный: @{max_user} ({max_tickets} заявок)\n"
    
    await callback_query.message.answer(text, parse_mode=ParseMode.HTML)
    await callback_query.answer()

# ==================== GROUP HANDLERS ====================

async def handle_group_message(message: Message):
    """Сообщения в группе"""
    if message.text and message.text.startswith('/'):
        return
    
    if not message.message_thread_id:
        return
    
    global bot_instance
    ticket = storage.get_ticket_by_topic(message.message_thread_id)
    
    if not ticket or ticket['status'] not in [TicketStatus.OPEN.value, TicketStatus.IN_PROGRESS.value, TicketStatus.AWAITING_USER_RESPONSE.value]:
        return
    
    # Определяем отправителя
    sender_id = message.from_user.id
    sender_name = message.from_user.username or message.from_user.first_name
    is_manager = storage.get_user_role(sender_id) in [UserRole.MANAGER, UserRole.ADMIN]
    
    if not is_manager:
        # Если не менеджер и не админ, игнорируем
        return
    
    # Получаем информацию о категории
    category = storage.get_category(ticket['category_id'])
    category_name = category['name'] if category else 'Неизвестно'
    
    # Определяем тип контента
    content = ""
    content_type = "text"
    
    if message.text:
        content = sanitize_input(message.text)
        content_type = "text"
    elif message.photo:
        content = message.photo[-1].file_id
        content_type = "photo"
    elif message.document:
        content = message.document.file_id
        content_type = "document"
    elif message.voice:
        content = message.voice.file_id
        content_type = "voice"
    elif message.video_note:
        content = message.video_note.file_id
        content_type = "video_note"
    elif message.sticker:
        content = message.sticker.file_id
        content_type = "sticker"
    else:
        return
    
    # Отправляем пользователю с информацией о заявке
    try:
        # Формируем заголовок с информацией о заявке
        header = f"📨 <b>Ответ по заявке #{ticket['id']}</b>\n"
        header += f"📁 Категория: {category_name}\n"
        header += f"👤 Специалист: @{sender_name}\n\n"
        
        if content_type == "text":
            await bot_instance.send_message(
                chat_id=ticket['user_id'],
                text=f"{header}{content}",
                parse_mode=ParseMode.HTML
            )
        elif content_type == "photo":
            await bot_instance.send_photo(
                chat_id=ticket['user_id'],
                photo=content,
                caption=f"{header}",
                parse_mode=ParseMode.HTML
            )
        elif content_type == "document":
            await bot_instance.send_document(
                chat_id=ticket['user_id'],
                document=content,
                caption=f"{header}",
                parse_mode=ParseMode.HTML
            )
        elif content_type == "voice":
            await bot_instance.send_voice(
                chat_id=ticket['user_id'],
                voice=content,
                caption=f"{header}",
                parse_mode=ParseMode.HTML
            )
        elif content_type == "video_note":
            # Для видео-заметок добавляем текст отдельным сообщением
            await bot_instance.send_message(
                chat_id=ticket['user_id'],
                text=header,
                parse_mode=ParseMode.HTML
            )
            await bot_instance.send_video_note(
                chat_id=ticket['user_id'],
                video_note=content
            )
        elif content_type == "sticker":
            # Для стикеров добавляем текст отдельным сообщением
            await bot_instance.send_message(
                chat_id=ticket['user_id'],
                text=header,
                parse_mode=ParseMode.HTML
            )
            await bot_instance.send_sticker(
                chat_id=ticket['user_id'],
                sticker=content
            )
        
        # Обновляем статус заявки
        if ticket['status'] == TicketStatus.AWAITING_USER_RESPONSE.value:
            storage.update_ticket(ticket['id'], {
                "status": TicketStatus.IN_PROGRESS.value
            })

        # Переключаем активную заявку на ту, по которой пришел ответ
        user_id_str = str(ticket['user_id'])
        storage.user_active_tickets[user_id_str] = ticket['id']
        storage.save_to_file()
        
        # Отправляем подтверждение в группу
        await message.reply(
            f"✅ Сообщение отправлено пользователю @{ticket['user_name']} "
            f"по заявке #{ticket['id']}"
        )
        
    except TelegramForbiddenError:
        logger.warning(f"Пользователь {ticket['user_id']} заблокировал бота")
        await message.reply("❌ Пользователь заблокировал бота")
    except Exception as e:
        logger.error(f"Ошибка отправки пользователю: {e}")
        await message.reply(f"❌ Ошибка отправки: {str(e)}")

# ==================== PERIODIC TASKS ====================

async def periodic_tasks():
    """Периодические задачи"""
    while True:
        try:
            # Проверяем старые заявки для авто-закрытия
            all_tickets = storage.get_all_tickets()
            now = datetime.now()
            
            for ticket in all_tickets:
                if ticket['status'] == TicketStatus.CLOSED.value:
                    continue
                
                try:
                    last_message = datetime.strptime(ticket.get('last_message_at', ticket['created_at']), "%d.%m.%Y %H:%M")
                    days_passed = (now - last_message).days
                    
                    if days_passed > Config.AUTO_CLOSE_DAYS:
                        storage.update_ticket(ticket['id'], {
                            "status": TicketStatus.CLOSED.value,
                            "closed_at": now.strftime("%d.%m.%Y %H:%M"),
                            "close_reason": f"Автозакрытие через {days_passed} дней неактивности"
                        })
                        
                        logger.info(f"Автозакрыта заявка #{ticket['id']} через {days_passed} дней неактивности")
                except (ValueError, TypeError) as exc:
                    logger.debug(f"Не удалось проверить дату тикета {ticket.get('id')}: {exc}")
            
            # Сохраняем данные каждые 5 минут
            storage.save_to_file()
            
        except Exception as e:
            logger.error(f"Ошибка в периодических задачах: {e}")
        
        await asyncio.sleep(300)  # 5 минут

# ==================== MAIN ====================

async def main():
    """Главная функция"""
    global bot_instance
    
    if not Config.validate(logger):
        return
    
    # Загружаем данные
    storage.load_from_file()
    
    # Инициализируем бота
    bot_instance = Bot(token=Config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    # Команды для выпадающего меню
    await bot_instance.set_my_commands([
        BotCommand(command="start", description="Запуск бота"),
        BotCommand(command="help", description="Помощь"),
    ])
    await bot_instance.set_chat_menu_button(menu_button=MenuButtonCommands())
    
    # Запускаем периодические задачи
    asyncio.create_task(periodic_tasks())
    
    # Регистрация обработчиков команд
    
    # Общие команды
    dp.message.register(cmd_start, Command("start"), F.chat.type == "private")
    dp.message.register(cmd_help, Command("help"), F.chat.type == "private")
    dp.message.register(cmd_help, F.text == "❓ Помощь", F.chat.type == "private")
    
    # Пользователи
    dp.message.register(start_new_ticket, F.text == "📝 Новая заявка", F.chat.type == "private")
    dp.message.register(show_user_tickets, F.text == "📋 Мои заявки", F.chat.type == "private")
    dp.message.register(show_user_tickets, F.text == "🔄 Активные заявки", F.chat.type == "private")
    dp.message.register(close_ticket_user, F.text == "❌ Закрыть заявку", F.chat.type == "private")
    
    # Callback'и пользователей
    dp.callback_query.register(callback_select_category, F.data.startswith("category_"))
    dp.callback_query.register(callback_confirm_category, F.data.startswith("confirm_category_"))
    dp.callback_query.register(callback_back_to_category_list, F.data == "back_to_category_list")
    dp.callback_query.register(callback_view_ticket, F.data.startswith("view_ticket_"))
    dp.callback_query.register(callback_rate_ticket, F.data.startswith("rate_"))
    dp.callback_query.register(callback_confirm_close, F.data.startswith("confirm_close_"))
    dp.callback_query.register(callback_reject_close, F.data.startswith("reject_close_"))
    dp.callback_query.register(show_user_tickets, F.data.startswith("mytickets_page_"))
    dp.callback_query.register(lambda c: show_user_tickets(c.message, 1), F.data == "back_to_tickets")
    dp.callback_query.register(lambda c: c.message.delete(), F.data == "cancel_ticket")
    
    # Состояния пользователей
    dp.message.register(process_ticket_creation, UserStates.waiting_for_ticket_message, F.chat.type == "private")
    dp.message.register(process_comment, UserStates.waiting_for_comment, F.chat.type == "private")
    dp.message.register(handle_user_in_ticket, UserStates.in_active_ticket, F.chat.type == "private")
    
    # Менеджеры
    dp.message.register(show_manager_tickets, F.text == "📋 Мои заявки", F.chat.type == "private")
    dp.message.register(show_manager_menu, F.text == "📊 Моя статистика", F.chat.type == "private")
    dp.message.register(show_manager_tickets, F.text == "🔄 Активные заявки", F.chat.type == "private")
    
    # Callback'и менеджеров
    dp.callback_query.register(callback_manager_view_ticket, F.data.startswith("manager_view_"))
    dp.callback_query.register(callback_request_close, F.data.startswith("request_close_"))
    
    # Администраторы
    dp.message.register(show_all_stats, F.text == "📊 Общая статистика", F.chat.type == "private")
    dp.message.register(show_detailed_stats, F.text == "📈 Детальная статистика", F.chat.type == "private")
    dp.message.register(manage_managers, F.text == "👥 Управление менеджерами", F.chat.type == "private")
    dp.message.register(manage_categories, F.text == "📁 Управление категориями", F.chat.type == "private")
    dp.message.register(show_all_tickets, F.text == "📋 Все заявки", F.chat.type == "private")
    dp.message.register(admin_settings, F.text == "⚙️ Настройки", F.chat.type == "private")
    
    # Callback'и администраторов
    dp.callback_query.register(callback_add_manager, F.data == "add_manager")
    dp.callback_query.register(callback_remove_manager, F.data == "remove_manager")
    dp.callback_query.register(callback_remove_manager_confirm, F.data.startswith("remove_manager_"))
    dp.callback_query.register(callback_managers_stats, F.data == "managers_stats")
    dp.callback_query.register(callback_manager_detail, F.data.startswith("manager_detail_"))
    dp.callback_query.register(callback_add_category, F.data == "add_category")
    dp.callback_query.register(callback_edit_category, F.data == "edit_category")
    dp.callback_query.register(callback_edit_category_selected, F.data.startswith("edit_cat_"))
    dp.callback_query.register(callback_change_category_name, F.data == "change_name")
    dp.callback_query.register(callback_change_category_description, F.data == "change_description")
    dp.callback_query.register(callback_change_category_manager, F.data == "change_manager")
    dp.callback_query.register(callback_set_category_manager, F.data.startswith("set_manager_"))
    dp.callback_query.register(callback_toggle_category_active, F.data == "toggle_active")
    dp.callback_query.register(callback_delete_category, F.data == "delete_category")
    dp.callback_query.register(callback_confirm_delete_category, F.data.startswith("delete_cat_"))
    dp.callback_query.register(callback_category_manager, F.data.startswith("cat_manager_"))
    dp.callback_query.register(show_all_tickets, F.data.startswith("alltickets_page_"))
    
    # Настройки callback'и
    dp.callback_query.register(callback_update_settings, F.data == "update_settings")
    dp.callback_query.register(callback_select_setting, F.data.startswith("select_setting_"))
    dp.callback_query.register(callback_apply_setting, F.data.startswith("apply_setting_"))
    dp.callback_query.register(callback_cancel_settings_update, F.data == "cancel_settings_update")
    dp.callback_query.register(callback_settings_history, F.data == "settings_history")
    dp.callback_query.register(callback_create_backup, F.data == "create_backup")
    dp.callback_query.register(callback_backup_settings, F.data == "backup_settings")
    dp.callback_query.register(callback_cleanup_backups, F.data == "cleanup_backups")
    dp.callback_query.register(callback_backup_stats, F.data == "backup_stats")
    dp.callback_query.register(callback_system_stats, F.data == "system_stats")
    
    # Кнопки отмены
    dp.callback_query.register(lambda c: c.message.delete(), F.data.in_([
        "cancel_remove", "cancel_edit", "cancel_manager_change", 
        "cancel_delete", "cancel_manager_change", "back_to_categories"
    ]))
    
    # Состояния администраторов
    dp.message.register(process_manager_username, AdminStates.waiting_for_manager_username, F.chat.type == "private")
    dp.message.register(process_manager_id, AdminStates.waiting_for_manager_id, F.chat.type == "private")
    dp.message.register(process_category_name, AdminStates.waiting_for_category_name, F.chat.type == "private")
    dp.message.register(process_new_category_name, AdminStates.waiting_for_new_category_name, F.chat.type == "private")
    dp.message.register(process_category_description, AdminStates.waiting_for_category_description, F.chat.type == "private")
    dp.message.register(process_settings_update, AdminStates.waiting_for_settings_update, F.chat.type == "private")
    dp.message.register(process_settings_update, AdminStates.waiting_for_settings_value, F.chat.type == "private")
    
    # Группа
    dp.message.register(handle_group_message, F.chat.type.in_(["group", "supergroup"]))
    
    logger.info("✅ Бот запущен!")
    
    try:
        await dp.start_polling(bot_instance)
    finally:
        # Сохраняем данные при завершении
        storage.save_to_file()
        logger.info("✅ Данные сохранены, бот остановлен")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем")
    except Exception as e:
        logger.error(f"Критическая ошибка: {e}")