# -*- coding: utf-8 -*-
"""
================================================================================
Проект: CrowdSchedule Bot — Интеллектуальная система расписания с краудсорсингом
Роль: Разработчик + Технический писатель
Описание: 
    Полнофункциональный прототип Telegram-бота для отслеживания актуального 
    расписания учебных занятий в реальном времени. 
    Включает:
    1. Реляционную базу данных SQLite (автоматическое развертывание и сидирование).
    2. Алгоритм студенческого консенсуса (правило 3 уникальных голосов).
    3. Многоуровневую систему антифрода (защита от повторных нажатий, кулдауны,
       проверка уникальности связки User_ID + Virtual_Profile).
    4. Приоритетное право Вето для преподавателей с комментарием и блокировкой.
    5. Выбор причины отмены занятия (болезнь, перенос, занята аудитория и т.д.).
    6. Полное логирование действий (Audit Log) в БД и вывод статистики.
    7. Встроенный интерактивный Песочница-режим (Sandbox Mode) для демонстрации 
       работы алгоритма консенсуса с одного устройства при записи скринкаста.
================================================================================
"""

import os
import sys
import time
import logging
import sqlite3
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Any

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, CallbackQuery

# ==============================================================================
# 1. КОНФИГУРАЦИЯ И НАСТРОЙКА ЛОГИРОВАНИЯ
# ==============================================================================

# Вставьте токен вашего бота от @BotFather или задайте переменную окружения BOT_TOKEN
BOT_TOKEN = os.getenv("BOT_TOKEN", "8835188753:AAHc8h66whIAHqnbk2mUwpX7-BSKsmGykZc")
DB_PATH = "crowd_schedule.db"

# Порог голосов для достижения консенсуса об отмене пары
CONSENSUS_THRESHOLD = 3
# Минимальный интервал между действиями одного пользователя (анти-спам в секундах)
RATE_LIMIT_SECONDS = 1.5

# Настройка системного логгера
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler("bot_audit.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("CrowdScheduleBot")

# Справочник причин отмены пары
CANCEL_REASONS = {
    "sick": "🤒 Преподаватель заболел / в командировке",
    "room": "🚪 Аудитория закрыта / занята другой группой",
    "chat": "💬 Староста сообщил об отмене в чате",
    "moved": "🔄 Пара перенесена на другой день",
    "no_show": "⏳ Преподавателя нет более 20 минут"
}

# Справочник дней недели
DAYS_OF_WEEK = {
    "mon": "Понедельник",
    "tue": "Вторник",
    "wed": "Среда",
    "thu": "Четверг",
    "fri": "Пятница"
}


# ==============================================================================
# 2. СЛОЙ РАБОТЫ С БАЗОЙ ДАННЫХ (SQLite ORM-like Manager)
# ==============================================================================

class ScheduleDatabase:
    """
    Класс управления хранилищем данных SQLite.
    Обеспечивает атомарность транзакций, защиту от SQL-инъекций,
    хранение расписания, голосов студентов, статусов вето и журнала аудита.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init_db()
        self._seed_initial_data()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        """Создает таблицы базы данных, если они еще не существуют."""
        with self._get_connection() as conn:
            cursor = conn.cursor()

            # Таблица сессий и демо-профилей пользователей
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_sessions (
                    chat_id INTEGER PRIMARY KEY,
                    username TEXT,
                    role TEXT DEFAULT 'student',
                    virtual_profile TEXT DEFAULT 'Студент 1 (Иванов И.)',
                    selected_day TEXT DEFAULT 'mon',
                    last_action_ts REAL DEFAULT 0
                )
            """)

            # Таблица расписания занятий
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS lessons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    day_code TEXT NOT NULL,
                    pair_num INTEGER NOT NULL,
                    time_range TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    lesson_type TEXT NOT NULL,
                    room TEXT NOT NULL,
                    teacher TEXT NOT NULL,
                    veto_active INTEGER DEFAULT 0,
                    veto_comment TEXT DEFAULT '',
                    veto_by TEXT DEFAULT '',
                    veto_timestamp TEXT DEFAULT ''
                )
            """)

            # Таблица голосов за отмену (с уникальным индексом для антифрода)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS votes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lesson_id INTEGER NOT NULL,
                    voter_uid TEXT NOT NULL,
                    voter_display_name TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(lesson_id, voter_uid),
                    FOREIGN KEY(lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
                )
            """)

            # Таблица журнала аудита (Audit Log)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    actor_name TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    details TEXT NOT NULL
                )
            """)
            conn.commit()
            logger.info("Структура базы данных успешно инициализирована.")

    def _seed_initial_data(self) -> None:
        """Заполняет базу демонстрационным расписанием, если таблица пуста."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) as cnt FROM lessons")
            if cursor.fetchone()["cnt"] > 0:
                return

            initial_lessons = [
                # Понедельник
                ("mon", 1, "09:30 – 11:00", "Структуры и алгоритмы обработки данных", "Лекция", "Ауд. 32-04", "проф. Смирнов А.В."),
                ("mon", 2, "11:10 – 12:40", "Объектно-ориентированное программирование (C++)", "Лаб. работа", "Ауд. 51-10 (ВЦ)", "доц. Козлов Д.И."),
                ("mon", 3, "13:30 – 15:00", "Архитектура вычислительных систем", "Практика", "Ауд. 23-12", "ст. преп. Васильева Е.Н."),
                ("mon", 4, "15:10 – 16:40", "Иностранный язык в проф. сфере", "Практика", "Ауд. 14-08", "преп. Морозова О.С."),
                # Вторник
                ("tue", 1, "09:30 – 11:00", "Дискретная математика и теория графов", "Лекция", "Ауд. 41-01", "проф. Лебедев К.М."),
                ("tue", 2, "11:10 – 12:40", "Базы данных и экспертные системы", "Лаб. работа", "Ауд. 52-06 (ВЦ)", "доц. Новиков П.А."),
                ("tue", 3, "13:30 – 15:00", "Физика (Электромагнетизм)", "Практика", "Ауд. 21-09", "доц. Соколов И.В."),
                # Среда
                ("wed", 1, "11:10 – 12:40", "Операционные системы (Linux/POSIX)", "Лекция", "Ауд. 32-04", "доц. Козлов Д.И."),
                ("wed", 2, "13:30 – 15:00", "Управление программными проектами", "Семинар", "Ауд. 12-05", "ст. преп. Федорова А.Г."),
                # Четверг
                ("thu", 1, "09:30 – 11:00", "Компьютерные сети и телекоммуникации", "Лекция", "Ауд. 33-01", "проф. Зайцев В.Р."),
                ("thu", 2, "11:10 – 12:40", "Веб-разработка и проектирование API", "Лаб. работа", "Ауд. 51-12 (ВЦ)", "преп. Павлов С.С."),
                # Пятница
                ("fri", 1, "09:30 – 11:00", "Теория вероятностей и мат. статистика", "Лекция", "Ауд. 41-01", "проф. Лебедев К.М."),
                ("fri", 2, "11:10 – 12:40", "Структуры и алгоритмы обработки данных", "Лаб. работа", "Ауд. 51-10 (ВЦ)", "проф. Смирнов А.В.")
            ]

            cursor.executemany("""
                INSERT INTO lessons (day_code, pair_num, time_range, subject, lesson_type, room, teacher)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, initial_lessons)

            self.log_event("SYSTEM", "INIT_DB", "База данных заполнена учебным расписанием по умолчанию", conn)
            conn.commit()
            logger.info("Тестовое расписание успешно загружено в БД.")

    def log_event(self, actor: str, action: str, details: str, ext_conn: Optional[sqlite3.Connection] = None) -> None:
        """Записывает действие в таблицу аудита."""
        now_str = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        if ext_conn:
            ext_conn.execute(
                "INSERT INTO audit_logs (timestamp, actor_name, action_type, details) VALUES (?, ?, ?, ?)",
                (now_str, actor, action, details)
            )
        else:
            with self._get_connection() as conn:
                conn.execute(
                    "INSERT INTO audit_logs (timestamp, actor_name, action_type, details) VALUES (?, ?, ?, ?)",
                    (now_str, actor, action, details)
                )
                conn.commit()
        logger.info(f"[AUDIT] {actor} | {action} | {details}")

    # --- Управление сессиями пользователей ---

    def get_or_create_session(self, chat_id: int, username: str = "user") -> Dict[str, Any]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM user_sessions WHERE chat_id = ?", (chat_id,))
            row = cursor.fetchone()
            if not row:
                cursor.execute("""
                    INSERT INTO user_sessions (chat_id, username, role, virtual_profile, selected_day, last_action_ts)
                    VALUES (?, ?, 'student', 'Студент 1 (Иванов И.)', 'mon', ?)
                """, (chat_id, username or f"id_{chat_id}", time.time()))
                conn.commit()
                cursor.execute("SELECT * FROM user_sessions WHERE chat_id = ?", (chat_id,))
                row = cursor.fetchone()
            return dict(row)

    def check_and_update_rate_limit(self, chat_id: int) -> bool:
        """Проверяет, не слишком ли часто пользователь жмет кнопки (Анти-спам)."""
        now = time.time()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT last_action_ts FROM user_sessions WHERE chat_id = ?", (chat_id,))
            row = cursor.fetchone()
            if row and (now - row["last_action_ts"] < RATE_LIMIT_SECONDS):
                return False
            cursor.execute("UPDATE user_sessions SET last_action_ts = ? WHERE chat_id = ?", (now, chat_id))
            conn.commit()
            return True

    def update_session_field(self, chat_id: int, field: str, value: Any) -> None:
        allowed_fields = {"role", "virtual_profile", "selected_day"}
        if field not in allowed_fields:
            raise ValueError("Недопустимое поле сессии")
        with self._get_connection() as conn:
            conn.execute(f"UPDATE user_sessions SET {field} = ? WHERE chat_id = ?", (value, chat_id))
            conn.commit()

    # --- Получение расписания и голосов ---

    def get_lessons_by_day(self, day_code: str) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM lessons WHERE day_code = ? ORDER BY pair_num ASC", (day_code,))
            lessons = [dict(r) for r in cursor.fetchall()]
            for les in lessons:
                cursor.execute("SELECT * FROM votes WHERE lesson_id = ? ORDER BY id ASC", (les["id"],))
                les["votes"] = [dict(v) for v in cursor.fetchall()]
            return lessons

    def get_lesson_details(self, lesson_id: int) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,))
            row = cursor.fetchone()
            if not row:
                return None
            lesson = dict(row)
            cursor.execute("SELECT * FROM votes WHERE lesson_id = ? ORDER BY id ASC", (lesson_id,))
            lesson["votes"] = [dict(v) for v in cursor.fetchall()]
            return lesson

    # --- Голосование и Вето (Ядро алгоритма консенсуса) ---

    def cast_vote(self, lesson_id: int, voter_uid: str, voter_name: str, reason_code: str) -> Tuple[bool, str]:
        """
        Пытается зарегистрировать голос студента за отмену пары.
        Возвращает кортеж (Успех: bool, Сообщение: str).
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,))
            lesson = cursor.fetchone()
            if not lesson:
                return False, "❌ Ошибка: Занятие не найдено в базе данных."

            # Проверка 1: Не наложено ли Вето преподавателя
            if lesson["veto_active"] == 1:
                self.log_event(voter_name, "VOTE_REJECTED_VETO", f"Попытка голоса против вето по паре ID={lesson_id}", conn)
                conn.commit()
                msg = (
                    f"🔒 Защита расписания: Преподаватель ({lesson['veto_by']}) "
                    f"официально подтвердил проведение этой пары!\n"
                    f"Комментарий: «{lesson['veto_comment']}»\nГолосование заблокировано."
                )
                return False, msg

            # Проверка 2: Антифрод (проверка уникальности голоса данного студента)
            cursor.execute(
                "SELECT * FROM votes WHERE lesson_id = ? AND voter_uid = ?",
                (lesson_id, voter_uid)
            )
            existing = cursor.fetchone()
            if existing:
                self.log_event(voter_name, "ANTIFRAUD_BLOCK", f"Дубликат голоса по паре ID={lesson_id}", conn)
                conn.commit()
                msg = (
                    f"🛡 Система Антифрода: Профиль «{voter_name}» уже голосовал за отмену этого занятия!\n"
                    f"Повторная накрутка голосов с одного идентификатора заблокирована."
                )
                return False, msg

            # Регистрация голоса
            now_str = datetime.now().strftime("%H:%M:%S")
            cursor.execute("""
                INSERT INTO votes (lesson_id, voter_uid, voter_display_name, reason_code, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (lesson_id, voter_uid, voter_name, reason_code, now_str))

            # Подсчет текущего количества голосов
            cursor.execute("SELECT COUNT(*) as cnt FROM votes WHERE lesson_id = ?", (lesson_id,))
            total_votes = cursor.fetchone()["cnt"]

            reason_text = CANCEL_REASONS.get(reason_code, "Не указана")
            self.log_event(
                voter_name,
                "VOTE_ACCEPTED",
                f"Пара ID={lesson_id} ({lesson['subject']}), Голос {total_votes}/{CONSENSUS_THRESHOLD}, Причина: {reason_text}",
                conn
            )
            conn.commit()

            if total_votes >= CONSENSUS_THRESHOLD:
                msg = (
                    f"🔴 КОНСЕНСУС ДОСТИГНУТ ({total_votes}/{CONSENSUS_THRESHOLD})!\n"
                    f"Ваш голос ({voter_name}) стал решающим. Статус пары официально изменен на «ОТМЕНЕНО»."
                )
                return True, msg
            else:
                msg = (
                    f"✅ Ваш голос ({voter_name}) учтен!\n"
                    f"Текущий статус: «Возможна отмена» ({total_votes}/{CONSENSUS_THRESHOLD}). "
                    f"Для подтверждения отмены требуется еще голосов: {CONSENSUS_THRESHOLD - total_votes}."
                )
                return True, msg

    def revoke_own_vote(self, lesson_id: int, voter_uid: str, voter_name: str) -> Tuple[bool, str]:
        """Позволяет студенту отозвать свой голос, если он нажал по ошибке."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM votes WHERE lesson_id = ? AND voter_uid = ?", (lesson_id, voter_uid))
            if cursor.rowcount == 0:
                return False, "ℹ️ У текущего профиля нет активного голоса за отмену этой пары."
            self.log_event(voter_name, "VOTE_REVOKED", f"Отозван собственный голос по паре ID={lesson_id}", conn)
            conn.commit()
            return True, f"↩️ Голос профиля «{voter_name}» успешно отозван. Статус пары пересчитан."

    def apply_teacher_veto(self, lesson_id: int, teacher_name: str, comment: str) -> Tuple[bool, str]:
        """Применяет приоритетное право вето преподавателя: обнуляет голоса и блокирует отмену."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,))
            lesson = cursor.fetchone()
            if not lesson:
                return False, "❌ Пара не найдена."

            now_str = datetime.now().strftime("%H:%M")
            cursor.execute("DELETE FROM votes WHERE lesson_id = ?", (lesson_id,))
            cursor.execute("""
                UPDATE lessons 
                SET veto_active = 1, veto_comment = ?, veto_by = ?, veto_timestamp = ?
                WHERE id = ?
            """, (comment, teacher_name, now_str, lesson_id))

            self.log_event(
                teacher_name,
                "TEACHER_VETO_APPLIED",
                f"Опровержение отмены пары ID={lesson_id} ({lesson['subject']}). Комментарий: {comment}",
                conn
            )
            conn.commit()
            msg = (
                f"🔒 Вы наложили ВЕТО на отмену пары «{lesson['subject']}».\n"
                f"Все голоса студентов сброшены, статус зафиксирован!"
            )
            return True, msg

    def remove_teacher_veto(self, lesson_id: int, teacher_name: str) -> Tuple[bool, str]:
        """Снимает вето преподавателя, возвращая пару в обычный режим."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE lessons 
                SET veto_active = 0, veto_comment = '', veto_by = '', veto_timestamp = ''
                WHERE id = ?
            """, (lesson_id,))
            self.log_event(teacher_name, "TEACHER_VETO_REMOVED", f"Снята блокировка вето с пары ID={lesson_id}", conn)
            conn.commit()
            return True, "🔓 Вето снято. Студенты снова могут голосовать по этой паре."

    def reset_all_demo_data(self, actor_name: str) -> None:
        """Сбрасывает все голоса и статусы вето к исходному состоянию."""
        with self._get_connection() as conn:
            conn.execute("DELETE FROM votes")
            conn.execute("UPDATE lessons SET veto_active = 0, veto_comment = '', veto_by = '', veto_timestamp = ''")
            self.log_event(actor_name, "DEMO_RESET", "Полный сброс всех голосов и статусов вето", conn)
            conn.commit()

    def get_recent_logs(self, limit: int = 12) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in cursor.fetchall()]

    def get_statistics(self) -> Dict[str, int]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) as total_lessons FROM lessons")
            total_lessons = cursor.fetchone()["total_lessons"]

            cursor.execute("SELECT COUNT(*) as vetoed_lessons FROM lessons WHERE veto_active = 1")
            vetoed_lessons = cursor.fetchone()["vetoed_lessons"]

            cursor.execute("SELECT COUNT(*) as total_votes FROM votes")
            total_votes = cursor.fetchone()["total_votes"]

            cursor.execute("""
                SELECT COUNT(*) as cancelled_cnt FROM (
                    SELECT lesson_id FROM votes GROUP BY lesson_id HAVING COUNT(*) >= ?
                )
            """, (CONSENSUS_THRESHOLD,))
            cancelled_cnt = cursor.fetchone()["cancelled_cnt"]

            cursor.execute("""
                SELECT COUNT(*) as warning_cnt FROM (
                    SELECT lesson_id FROM votes GROUP BY lesson_id HAVING COUNT(*) BETWEEN 1 AND ?
                )
            """, (CONSENSUS_THRESHOLD - 1,))
            warning_cnt = cursor.fetchone()["warning_cnt"]

            cursor.execute("SELECT COUNT(*) as antifraud_blocks FROM audit_logs WHERE action_type = 'ANTIFRAUD_BLOCK'")
            antifraud_blocks = cursor.fetchone()["antifraud_blocks"]

            return {
                "total_lessons": total_lessons,
                "confirmed": total_lessons - cancelled_cnt - warning_cnt,
                "warning": warning_cnt,
                "cancelled": cancelled_cnt,
                "vetoed": vetoed_lessons,
                "total_votes": total_votes,
                "antifraud_blocks": antifraud_blocks
            }


# ==============================================================================
# 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ФОРМАТИРОВАНИЯ ИНТЕРФЕЙСА (UI BUILDERS)
# ==============================================================================

db = ScheduleDatabase(DB_PATH)
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")


def format_lesson_status(lesson: Dict[str, Any]) -> Tuple[str, str]:
    """
    Возвращает кортеж (Короткий_индикатор, Полное_описание_статуса)
    для конкретного занятия на основе алгоритма консенсуса.
    """
    if lesson["veto_active"] == 1:
        full_veto = (
            f"🔒 <b>ПОДТВЕРЖДЕНО ПРЕПОДАВАТЕЛЕМ</b> (Вето в {lesson['veto_timestamp']})\n"
            f"   └ 💬 <i>«{lesson['veto_comment']}»</i> ({lesson['veto_by']})"
        )
        return "🔒 Вето", full_veto

    vote_count = len(lesson["votes"])
    if vote_count == 0:
        return "🟢 По расписанию", f"🟢 <b>Подтверждено</b> (голосов за отмену: 0/{CONSENSUS_THRESHOLD})"
    elif vote_count < CONSENSUS_THRESHOLD:
        return (
            f"🟡 Под вопросом ({vote_count}/{CONSENSUS_THRESHOLD})",
            f"🟡 <b>Возможна отмена!</b> Проголосовало: <b>{vote_count} из {CONSENSUS_THRESHOLD}</b> студ."
        )
    else:
        return (
            f"🔴 ОТМЕНЕНО ({vote_count}/{CONSENSUS_THRESHOLD})",
            f"🔴 <b>ОТМЕНЕНО ПО КОНСЕНСУСУ ({vote_count}/{CONSENSUS_THRESHOLD})</b>"
        )


def render_day_schedule_text(session: Dict[str, Any]) -> str:
    """Формирует главный экран расписания на выбранный день."""
    day_code = session["selected_day"]
    day_name = DAYS_OF_WEEK.get(day_code, "Понедельник")
    lessons = db.get_lessons_by_day(day_code)

    role_badge = (
        "👨‍🏫 <b>Режим Преподавателя</b> (Право Вето)"
        if session["role"] == "teacher"
        else f"👨‍🎓 <b>Режим Студента</b> | Профиль: <code>{session['virtual_profile']}</code>"
    )

    lines = [
        "🏛 <b>CrowdSchedule — Краудсорсинг расписания</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"👤 {role_badge}",
        f"📅 День недели: <b>{day_name.upper()}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        ""
    ]

    for les in lessons:
        _, full_status = format_lesson_status(les)
        lines.append(f"<b>{les['pair_num']} пара ({les['time_range']})</b>")
        lines.append(f"📘 <b>{les['subject']}</b> <i>[{les['lesson_type']}]</i>")
        lines.append(f"📍 {les['room']}  |  👨‍🏫 {les['teacher']}")
        lines.append(f"📊 Статус: {full_status}")
        if les["votes"] and les["veto_active"] == 0:
            last_vote = les["votes"][-1]
            reason_str = CANCEL_REASONS.get(last_vote["reason_code"], "")
            lines.append(f"   └ 📌 <i>Последний сигнал: {reason_str}</i>")
        lines.append("")

    lines.append(
        "💡 <i>Нажмите на кнопку конкретной пары ниже, чтобы проголосовать за отмену, "
        "посмотреть список проголосовавших или наложить преподавательское вето.</i>"
    )
    return "\n".join(lines)


def build_main_keyboard(session: Dict[str, Any]) -> InlineKeyboardMarkup:
    """Строит интерактивную клавиатуру главного экрана расписания."""
    markup = InlineKeyboardMarkup(row_width=1)
    day_code = session["selected_day"]
    lessons = db.get_lessons_by_day(day_code)

    # 1. Ряд переключения дней недели
    day_buttons = []
    short_days = [("mon", "Пн"), ("tue", "Вт"), ("wed", "Ср"), ("thu", "Чт"), ("fri", "Пт")]
    for code, label in short_days:
        text = f"• {label} •" if code == day_code else label
        day_buttons.append(InlineKeyboardButton(text, callback_data=f"day:{code}"))
    markup.row(*day_buttons)

    # 2. Кнопки пар для взаимодействия
    for les in lessons:
        short_ind, _ = format_lesson_status(les)
        subj_short = les["subject"][:22] + ("…" if len(les["subject"]) > 22 else "")
        btn_label = f"{les['pair_num']} пара: {subj_short} [{short_ind}]"
        markup.add(InlineKeyboardButton(btn_label, callback_data=f"les:{les['id']}"))

    # 3. Панель быстрого переключения виртуальных профилей (Песочница для демонстрации)
    p_curr = session["virtual_profile"]
    prof_buttons = []
    for idx, p_name in enumerate(["Студент 1 (Иванов И.)", "Студент 2 (Петрова А.)", "Студент 3 (Сидоров М.)"], start=1):
        prefix = "🟢 " if (session["role"] == "student" and p_curr == p_name) else "👤 "
        prof_buttons.append(InlineKeyboardButton(f"{prefix}Студ.{idx}", callback_data=f"prof:{idx}"))
    markup.row(*prof_buttons)

    # 4. Переключение роли Студент <-> Преподаватель и служебные разделы
    if session["role"] == "teacher":
        role_btn = InlineKeyboardButton("🔄 Перейти в режим Студента", callback_data="role:student")
    else:
        role_btn = InlineKeyboardButton("👨‍🏫 Включить режим Преподавателя (Вето)", callback_data="role:teacher")
    markup.add(role_btn)

    markup.row(
        InlineKeyboardButton("📊 Статистика и Журнал", callback_data="menu:stats"),
        InlineKeyboardButton("📖 О системе / Справка", callback_data="menu:help"),
        InlineKeyboardButton("🧹 Сброс демо", callback_data="menu:reset")
    )
    return markup


def render_lesson_card(lesson: Dict[str, Any], session: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    """Формирует детальную карточку занятия с историей голосования и кнопками действий."""
    _, full_status = format_lesson_status(lesson)
    day_name = DAYS_OF_WEEK.get(lesson["day_code"], "")

    text_lines = [
        f"🔍 <b>Карточка учебного занятия #{lesson['id']}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📘 Предмет: <b>{lesson['subject']}</b>",
        f"🏷 Тип занятия: {lesson['lesson_type']}",
        f"🗓 День и время: {day_name}, {lesson['pair_num']} пара ({lesson['time_range']})",
        f"📍 Аудитория: <b>{lesson['room']}</b>",
        f"👨‍🏫 Преподаватель: <b>{lesson['teacher']}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "📊 Текущий статус:",
        full_status,
        ""
    ]

    # Отображение списка проголосовавших студентов
    votes = lesson["votes"]
    if votes:
        text_lines.append(f"👥 <b>Зафиксированные голоса студентов ({len(votes)}/{CONSENSUS_THRESHOLD}):</b>")
        for idx, v in enumerate(votes, start=1):
            r_text = CANCEL_REASONS.get(v["reason_code"], v["reason_code"])
            text_lines.append(f"  {idx}. <code>{v['voter_display_name']}</code> ({v['created_at']}) — <i>{r_text}</i>")
        text_lines.append("")
    else:
        text_lines.append("👥 <i>Голосов за отмену этой пары пока не поступало.</i>")
        text_lines.append("")

    markup = InlineKeyboardMarkup(row_width=1)

    if session["role"] == "teacher":
        text_lines.append("👨‍🏫 <b>Панель управления преподавателя:</b>")
        text_lines.append("Вы можете официально опровергнуть слухи об отмене и заблокировать голосование.")
        if lesson["veto_active"] == 0:
            markup.add(
                InlineKeyboardButton(
                    "🔒 Подтвердить пару (Наложить ВЕТО: «Пара состоится по расписанию»)",
                    callback_data=f"veto_apply:{lesson['id']}:std"
                ),
                InlineKeyboardButton(
                    "🔒 Вето: «Занятие перенесено в онлайн / другую аудиторию»",
                    callback_data=f"veto_apply:{lesson['id']}:online"
                )
            )
        else:
            markup.add(
                InlineKeyboardButton("🔓 Снять преподавательское вето", callback_data=f"veto_remove:{lesson['id']}")
            )
    else:
        text_lines.append(f"👨‍🎓 Вы действуете от имени: <code>{session['virtual_profile']}</code>")
        if lesson["veto_active"] == 1:
            markup.add(
                InlineKeyboardButton("🔒 Голосование закрыто преподавателем (Проверить)", callback_data=f"vote_reason:{lesson['id']}:sick")
            )
        else:
            text_lines.append("👇 <b>Выберите причину, чтобы отметить отмену пары:</b>")
            for r_code, r_label in CANCEL_REASONS.items():
                markup.add(InlineKeyboardButton(f"⚠️ {r_label}", callback_data=f"vote_reason:{lesson['id']}:{r_code}"))

            # Проверка, голосовал ли уже текущий профиль, чтобы показать кнопку отзыва
            voter_uid = f"{session['chat_id']}_{session['virtual_profile']}"
            if any(v["voter_uid"] == voter_uid for v in votes):
                markup.add(InlineKeyboardButton("↩️ Отозвать мой голос", callback_data=f"vote_revoke:{lesson['id']}"))

    # Быстрое переключение профилей прямо внутри карточки пары для удобства демонстрации
    p_curr = session["virtual_profile"]
    prof_row = []
    for idx, p_name in enumerate(["Студент 1 (Иванов И.)", "Студент 2 (Петрова А.)", "Студент 3 (Сидоров М.)"], start=1):
        prefix = "🟢 " if (session["role"] == "student" and p_curr == p_name) else "👤 "
        prof_row.append(InlineKeyboardButton(f"{prefix}Студ.{idx}", callback_data=f"card_prof:{lesson['id']}:{idx}"))
    markup.row(*prof_row)

    role_toggle_label = "🔄 В режим Студента" if session["role"] == "teacher" else "👨‍🏫 В режим Преподавателя"
    markup.row(
        InlineKeyboardButton(role_toggle_label, callback_data=f"card_role:{lesson['id']}"),
        InlineKeyboardButton("⬅️ Назад к расписанию", callback_data="back:main")
    )

    return "\n".join(text_lines), markup


# ==============================================================================
# 4. ОБРАБОТЧИКИ КОМАНД И CALLBACK-ЗАПРОСОВ TELEGRAM
# ==============================================================================

@bot.message_handler(commands=["start", "schedule"])
def cmd_start(message: Message) -> None:
    """Точка входа: инициализирует сессию пользователя и выводит расписание."""
    session = db.get_or_create_session(message.chat.id, message.from_user.username)
    db.log_event(session["virtual_profile"], "COMMAND_START", f"Запуск бота пользователем chat_id={message.chat.id}")
    bot.send_message(
        message.chat.id,
        render_day_schedule_text(session),
        reply_markup=build_main_keyboard(session)
    )


@bot.message_handler(commands=["help"])
def cmd_help(message: Message) -> None:
    """Выводит подробную инструкцию по работе с ботом и алгоритмом консенсуса."""
    help_lines = [
        "📖 <b>Справка и Архитектура системы CrowdSchedule</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "<b>1. Проблема:</b>",
        "Официальное расписание вуза часто запаздывает: преподаватели заболевают, аудитории закрываются, а информация теряется в десятках чатов.",
        "",
        "<b>2. Алгоритм студенческого консенсуса (Правило 3 голосов):</b>",
        "• 🟢 <b>Подтверждено (0/3)</b> — занятие идет по расписанию.",
        "• 🟡 <b>Возможна отмена (1/3 или 2/3)</b> — появились первые сигналы от студентов, но информации еще недостаточно.",
        "• 🔴 <b>Отменено (3/3)</b> — три разных верифицированных студента подтвердили отмену.",
        "",
        "<b>3. Система защиты от накрутки (Антифрод):</b>",
        "Каждый голос привязывается к уникальному идентификатору пользователя и паре в базе данных SQLite (<code>UNIQUE(lesson_id, voter_uid)</code>). Повторное нажатие с одного аккаунта блокируется.",
        "",
        "<b>4. Приоритетное право Вето преподавателя:</b>",
        "Если студенты ошиблись или решили сорвать пару, преподаватель в один клик накладывает <b>Вето</b>. Все голоса за отмену сбрасываются, а дальнейшее голосование по этой паре блокируется.",
        "",
        "🧪 <b>Как записать демо-видео (Песочница):</b>",
        "Используйте кнопки <code>👤 Студ.1</code>, <code>👤 Студ.2</code>, <code>👤 Студ.3</code> в нижней части меню для имитации голосования трех разных одногруппников с одного устройства!"
    ]
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton("📅 Перейти к расписанию", callback_data="back:main"))
    bot.send_message(message.chat.id, "\n".join(help_lines), reply_markup=markup)


@bot.message_handler(commands=["stats"])
def cmd_stats(message: Message) -> None:
    """Команда быстрого вызова статистики и логов аудита."""
    db.get_or_create_session(message.chat.id, message.from_user.username)
    text, markup = build_stats_and_logs_view()
    bot.send_message(message.chat.id, text, reply_markup=markup)


def build_stats_and_logs_view() -> Tuple[str, InlineKeyboardMarkup]:
    """Формирует экран аналитики и последних записей журнала безопасности."""
    stats = db.get_statistics()
    logs = db.get_recent_logs(limit=10)

    lines = [
        "📊 <b>Аналитика системы и Журнал аудита (Audit Log)</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📚 Всего пар в базе расписания: <b>{stats['total_lessons']}</b>",
        f"🟢 Идут по расписанию: <b>{stats['confirmed']}</b>",
        f"🟡 Статус «Возможна отмена»: <b>{stats['warning']}</b>",
        f"🔴 Отменено по консенсусу (3/3): <b>{stats['cancelled']}</b>",
        f"🔒 Под защитой Вето преподавателя: <b>{stats['vetoed']}</b>",
        f"🗳 Всего активных голосов: <b>{stats['total_votes']}</b>",
        f"🛡 Отражено попыток накрутки (Антифрод): <b>{stats['antifraud_blocks']}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "📜 <b>Последние события безопасности (SQLite Audit):</b>"
    ]

    if not logs:
        lines.append("<i>Журнал событий пуст.</i>")
    else:
        for log in logs:
            time_part = log["timestamp"].split(" ")[-1]
            lines.append(f"• <code>[{time_part}]</code> <b>{log['action_type']}</b> ({log['actor_name']}): <i>{log['details']}</i>")

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("🔄 Обновить данные", callback_data="menu:stats"),
        InlineKeyboardButton("⬅️ Назад к расписанию", callback_data="back:main")
    )
    return "\n".join(lines), markup


@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call: CallbackQuery) -> None:
    """Центральный диспетчер всех интерактивных кнопок бота."""
    chat_id = call.message.chat.id
    session = db.get_or_create_session(chat_id, call.from_user.username)
    data = call.data

    # Mapping виртуальных профилей
    profile_map = {
        "1": "Студент 1 (Иванов И.)",
        "2": "Студент 2 (Петрова А.)",
        "3": "Студент 3 (Сидоров М.)"
    }

    # 1. Навигация по дням недели
    if data.startswith("day:"):
        day_code = data.split(":")[1]
        db.update_session_field(chat_id, "selected_day", day_code)
        session["selected_day"] = day_code
        bot.answer_callback_query(call.id, f"📅 День: {DAYS_OF_WEEK.get(day_code, '')}")
        _safe_edit(call, render_day_schedule_text(session), build_main_keyboard(session))
        return

    # 2. Переключение виртуального профиля на главном экране
    if data.startswith("prof:"):
        idx = data.split(":")[1]
        new_prof = profile_map.get(idx, "Студент 1 (Иванов И.)")
        db.update_session_field(chat_id, "virtual_profile", new_prof)
        db.update_session_field(chat_id, "role", "student")
        session["virtual_profile"] = new_prof
        session["role"] = "student"
        bot.answer_callback_query(call.id, f"👤 Активен профиль: {new_prof}")
        _safe_edit(call, render_day_schedule_text(session), build_main_keyboard(session))
        return

    # 3. Переключение роли Студент <-> Преподаватель на главном экране
    if data.startswith("role:"):
        new_role = data.split(":")[1]
        db.update_session_field(chat_id, "role", new_role)
        session["role"] = new_role
        role_msg = "👨‍🏫 Режим Преподавателя активирован!" if new_role == "teacher" else "👨‍🎓 Режим Студента активирован!"
        bot.answer_callback_query(call.id, role_msg)
        _safe_edit(call, render_day_schedule_text(session), build_main_keyboard(session))
        return

    # 4. Открытие детальной карточки пары
    if data.startswith("les:"):
        lesson_id = int(data.split(":")[1])
        lesson = db.get_lesson_details(lesson_id)
        if not lesson:
            bot.answer_callback_query(call.id, "❌ Занятие не найдено", show_alert=True)
            return
        text, markup = render_lesson_card(lesson, session)
        bot.answer_callback_query(call.id)
        _safe_edit(call, text, markup)
        return

    # 5. Переключение профиля внутри карточки пары
    if data.startswith("card_prof:"):
        _, les_id_str, idx = data.split(":")
        lesson_id = int(les_id_str)
        new_prof = profile_map.get(idx, "Студент 1 (Иванов И.)")
        db.update_session_field(chat_id, "virtual_profile", new_prof)
        db.update_session_field(chat_id, "role", "student")
        session["virtual_profile"] = new_prof
        session["role"] = "student"
        lesson = db.get_lesson_details(lesson_id)
        bot.answer_callback_query(call.id, f"👤 Выбран профиль: {new_prof}")
        if lesson:
            text, markup = render_lesson_card(lesson, session)
            _safe_edit(call, text, markup)
        return

    # 6. Переключение роли внутри карточки пары
    if data.startswith("card_role:"):
        lesson_id = int(data.split(":")[1])
        new_role = "teacher" if session["role"] == "student" else "student"
        db.update_session_field(chat_id, "role", new_role)
        session["role"] = new_role
        lesson = db.get_lesson_details(lesson_id)
        bot.answer_callback_query(call.id, "🔄 Роль переключена!")
        if lesson:
            text, markup = render_lesson_card(lesson, session)
            _safe_edit(call, text, markup)
        return

    # 7. Голосование студента за отмену с указанием причины
    if data.startswith("vote_reason:"):
        if not db.check_and_update_rate_limit(chat_id):
            bot.answer_callback_query(call.id, "⏳ Пожалуйста, не нажимайте кнопки так быстро!", show_alert=True)
            return

        _, les_id_str, reason_code = data.split(":")
        lesson_id = int(les_id_str)
        voter_uid = f"{chat_id}_{session['virtual_profile']}"
        voter_name = session["virtual_profile"]

        success, msg = db.cast_vote(lesson_id, voter_uid, voter_name, reason_code)
        bot.answer_callback_query(call.id, msg, show_alert=True)

        lesson = db.get_lesson_details(lesson_id)
        if lesson:
            text, markup = render_lesson_card(lesson, session)
            _safe_edit(call, text, markup)
        return

    # 8. Отзыв собственного голоса студентом
    if data.startswith("vote_revoke:"):
        lesson_id = int(data.split(":")[1])
        voter_uid = f"{chat_id}_{session['virtual_profile']}"
        voter_name = session["virtual_profile"]

        success, msg = db.revoke_own_vote(lesson_id, voter_uid, voter_name)
        bot.answer_callback_query(call.id, msg, show_alert=True)

        lesson = db.get_lesson_details(lesson_id)
        if lesson:
            text, markup = render_lesson_card(lesson, session)
            _safe_edit(call, text, markup)
        return

    # 9. Наложение Вето преподавателем
    if data.startswith("veto_apply:"):
        _, les_id_str, mode = data.split(":")
        lesson_id = int(les_id_str)
        lesson_info = db.get_lesson_details(lesson_id)
        teacher_name = lesson_info["teacher"] if lesson_info else "Преподаватель"

        comment = (
            "Занятие состоится строго по расписанию в указанной аудитории. Я на месте."
            if mode == "std"
            else "Внимание! Занятие не отменено, а проводится в дистанционном формате (ссылка в ЛК)."
        )
        success, msg = db.apply_teacher_veto(lesson_id, teacher_name, comment)
        bot.answer_callback_query(call.id, msg, show_alert=True)

        lesson = db.get_lesson_details(lesson_id)
        if lesson:
            text, markup = render_lesson_card(lesson, session)
            _safe_edit(call, text, markup)
        return

    # 10. Снятие Вето преподавателем
    if data.startswith("veto_remove:"):
        lesson_id = int(data.split(":")[1])
        lesson_info = db.get_lesson_details(lesson_id)
        teacher_name = lesson_info["teacher"] if lesson_info else "Преподаватель"
        success, msg = db.remove_teacher_veto(lesson_id, teacher_name)
        bot.answer_callback_query(call.id, msg, show_alert=True)

        lesson = db.get_lesson_details(lesson_id)
        if lesson:
            text, markup = render_lesson_card(lesson, session)
            _safe_edit(call, text, markup)
        return

    # 11. Служебные пункты меню (Статистика, Справка, Сброс, Возврат)
    if data == "back:main":
        bot.answer_callback_query(call.id)
        _safe_edit(call, render_day_schedule_text(session), build_main_keyboard(session))
        return

    if data == "menu:stats":
        bot.answer_callback_query(call.id, "📊 Загрузка аналитики и логов...")
        text, markup = build_stats_and_logs_view()
        _safe_edit(call, text, markup)
        return

    if data == "menu:help":
        bot.answer_callback_query(call.id)
        help_lines = [
            "📖 <b>Инструкция по работе с прототипом CrowdSchedule</b>",
            "━━━━━━━━━━━━━━━━━━━━━━",
            "1️⃣ <b>Выбор дня и пары:</b> переключайте дни недели (Пн–Пт) и нажмите на нужную пару.",
            "",
            "2️⃣ <b>Проверка защиты от накрутки:</b> в карточке пары выберите причину отмены. Затем попробуйте проголосовать повторно тем же профилем — сработает <b>Антифрод-блокировка</b>.",
            "",
            "3️⃣ <b>Проверка алгоритма консенсуса (3 голоса):</b> переключитесь кнопками <code>👤 Студ.1</code> → <code>👤 Студ.2</code> → <code>👤 Студ.3</code> и проголосуйте каждым. На 3-м голосе статус пары автоматически станет 🔴 <b>ОТМЕНЕНО ПО КОНСЕНСУСУ</b>.",
            "",
            "4️⃣ <b>Проверка права Вето преподавателя:</b> нажмите кнопку <code>👨‍🏫 В режим Преподавателя</code> и нажмите «Подтвердить пару (Наложить ВЕТО)». Все голоса сбросятся, а пара получит статус 🔒."
        ]
        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton("⬅️ Назад к расписанию", callback_data="back:main"))
        _safe_edit(call, "\n".join(help_lines), markup)
        return

    if data == "menu:reset":
        db.reset_all_demo_data(session["virtual_profile"])
        bot.answer_callback_query(
            call.id,
            "🧹 Все голоса студентов и статусы Вето сброшены к исходному состоянию!",
            show_alert=True
        )
        _safe_edit(call, render_day_schedule_text(session), build_main_keyboard(session))
        return


def _safe_edit(call: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """Безопасное обновление сообщения без падения при совпадении контента."""
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=text,
            reply_markup=markup
        )
    except Exception as e:
        logger.debug(f"Skip message edit: {e}")


# ==============================================================================
# 5. ТОЧКА ВХОДА В ПРИЛОЖЕНИЕ
# ==============================================================================

if __name__ == "__main__":
    if BOT_TOKEN == "ВАШ_ТОКЕН_ОТ_BOTFATHER":
        print("=" * 72)
        print("[ВНИМАНИЕ] Вы не указали токен Telegram-бота!")
        print("Откройте файл crowd_schedule_bot.py и вставьте токен от @BotFather")
        print("в переменную BOT_TOKEN (строка 35), либо задайте переменную окружения.")
        print("=" * 72)
    logger.info("Запуск полинга Telegram-бота CrowdSchedule...")
    bot.infinity_polling(skip_pending=True)