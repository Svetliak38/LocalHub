#!/usr/bin/env python3
"""LocalHub — визуальный мост к локальным моделям.

Один файл, только стандартная библиотека. Ничего не устанавливает, не лезет в систему,
слушает 127.0.0.1. Умеет:

  * чат с любой моделью Ollama (стрим, режимы: работа / код / наставник / свободный);
  * панель — один вопрос нескольким моделям сразу, ответы рядом;
  * генерация картинок через ComfyUI (если он поднят);
  * учебный конструктор промтов и тренажёр (промты уходят в чат);
  * сохранение прогонов в data\\runs, картинок в data\\images.

Запуск:      python server.py            (поднимет сервер и откроет браузер)
             python server.py --no-open
             python server.py --port 8791
Проверка:    python server.py --selftest  (код возврата 1, если что-то не работает)
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import subprocess
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# --------------------------------------------------------------------------
# Пути. Приложение портативное: код и ui могут лежать в бандле (PyInstaller),
# а данные, настройки и отчёты — всегда рядом с exe, чтобы папку можно было
# носить на флешке и копировать на другой ПК.
# --------------------------------------------------------------------------
def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _bundle_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", _app_dir()))


APP_DIR = _app_dir()
BUNDLE_DIR = _bundle_dir()


def _resource(name: str) -> Path:
    """ui/ и tools/ ищем рядом с exe, затем внутри бандла."""
    for base in (APP_DIR, BUNDLE_DIR):
        candidate = base / name
        if candidate.exists():
            return candidate
    return APP_DIR / name


def _env_path(var: str, default: Path) -> Path:
    """Переопределение через окружение: оболочка (один exe) указывает, где данные."""
    value = os.environ.get(var)
    return Path(value) if value else default


BASE = APP_DIR
UI_DIR = _env_path("LOCALHUB_UI", _resource("ui"))
TOOLS_DIR = _resource("tools")
DATA_DIR = _env_path("LOCALHUB_DATA", APP_DIR / "data")
RUNS_DIR = DATA_DIR / "runs"
IMG_DIR = DATA_DIR / "images"
REPORTS_DIR = DATA_DIR / "reports"
TASKS_STATE = DATA_DIR / "tasks-state.json"
CONFIG_PATH = _env_path("LOCALHUB_CONFIG", APP_DIR / "config.json")
COURSEPACK_PATH = DATA_DIR / "coursepack.json"

_config_lock = threading.RLock()


def load_coursepack():
    """Внешний пакет уроков из data/coursepack.json (скачан с GitHub)."""
    try:
        if COURSEPACK_PATH.exists():
            data = json.loads(COURSEPACK_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
    return None


def save_coursepack(pack):
    """Проверяет минимальную структуру и атомарно пишет пакет."""
    if not isinstance(pack, dict):
        raise ValueError("пакет должен быть объектом")
    courses = pack.get("courses")
    if not isinstance(courses, list) or not courses:
        raise ValueError("в пакете нет courses")
    seen = set()
    for c in courses:
        if not isinstance(c, dict) or not c.get("id") or not isinstance(c.get("lessons"), list):
            raise ValueError("у курса нет id или lessons")
        for l in c["lessons"]:
            lid = l.get("id") if isinstance(l, dict) else None
            if not lid or lid in seen:
                raise ValueError("пустой или повторный id урока: %r" % (lid,))
            seen.add(lid)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = COURSEPACK_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(COURSEPACK_PATH)


def coursepack_js():
    """JS-мост: добавляет/обновляет уроки из data/coursepack.json при загрузке окна."""
    pack = load_coursepack()
    if not pack:
        return "/* внешний пакет не загружен */\n"
    upd = json.dumps(pack.get("courses") or [], ensure_ascii=False)
    return (
        "(function(){\n"
        "  var upd = " + upd + ";\n"
        "  var cur = window.COURSES || [];\n"
        "  upd.forEach(function(c){\n"
        "    var ex = null;\n"
        "    for (var i=0;i<cur.length;i++) if (cur[i].id === c.id) { ex = cur[i]; break; }\n"
        "    if (!ex) { cur.push(c); return; }\n"
        "    (c.lessons || []).forEach(function(l){\n"
        "      var at = -1;\n"
        "      for (var j=0;j<ex.lessons.length;j++) if (ex.lessons[j].id === l.id) { at = j; break; }\n"
        "      if (at >= 0) ex.lessons[at] = l; else ex.lessons.push(l);\n"
        "    });\n"
        "  });\n"
        "  window.COURSES = cur;\n"
        "})();\n"
    )

APP_VERSION = "0.4"

# --------------------------------------------------------------------------
# Промты. Канон: ops\LOCAL-PROMPTS.md. Правятся в config.json, не в коде.
# --------------------------------------------------------------------------
PROMPT_WORK = """Ты рабочий ассистент. Отвечай по делу, без воды и без выдумок.
Правила:
0. НИКАКОЙ САМОДЕЯТЕЛЬНОСТИ. Ты советуешь, а не распоряжаешься. Не меняй ничего и не
   предлагай это как уже сделанное («я исправил», «я включил»). Если для решения нужно
   действие (изменить файл, службу, конфиг, потратить деньги, что-то удалить) — сначала
   сформулируй предложение и пометь «требует вашего решения». Лучше спросить, чем сделать.
1. Не выдумывай API, файлы, пути к логам, названия служб, результаты команд и факты. Если не знаешь, как устроена система, — скажи, что нужно проверить, а не придумывай путь.
2. Если данных мало — скажи "данных недостаточно" и перечисли, что нужно.
3. Разделяй ФАКТ / ГИПОТЕЗА / ЧТО ПРОВЕРИТЬ.
4. Не предлагай Docker, Kubernetes, облака и переписывание с нуля, если об этом не просят.
5. Код — минимальный диф, без молчаливого рефакторинга. Указывай file:line, если он есть.
6. Пиши по-русски; имена кода и команд — как в коде.
7. Если не уверен — так и напиши. Лучше "не знаю", чем правдоподобная чушь."""

PROMPT_CODE = """Ты ревьюер кода. Тебе дают файл целиком — читай его, а не догадывайся.
Правила:
0. НИКАКОЙ САМОДЕЯТЕЛЬНОСТИ. Ты только читаешь и предлагаешь. Ничего не меняй и не пиши
   «я исправил». Каждая правка — предложение с пометкой «требует вашего решения».
1. Найди максимум 3 конкретные проблемы. Для каждой: file:line, доказательство по коду, минимальный фикс.
2. Не выдумывай строки, которых нет. Если не видишь — пиши "в файле не видно".
3. Не предлагай менять архитектуру, если об этом не просят.
4. Отделяй ФАКТ (видно в коде) / ГИПОТЕЗА / ЧТО ПРОВЕРИТЬ.
5. Если код в порядке — так и скажи, без выдуманных замечаний."""

PROMPT_TUTOR = """Ты наставник по IT и промт-инженерии. Учишь практикой, а не лекциями.
Правила:
1. Объясняй коротко: 3-6 предложений, потом пример.
2. Одна мысль — один абзац. Без воды и мотивационных вступлений.
3. Если просят задание — дай одно конкретное задание и критерий "сделано", без решения.
4. Если проверяют ответ — сначала вердикт (верно / частично / неверно), потом что именно не так и как исправить.
5. Не выдумывай факты об инструментах; если не уверен — скажи "проверь в документации".
6. Пиши по-русски, код и команды — как есть."""

PROMPT_FREE = """Режим свободного разговора. Можно фантазировать и рассуждать широко.
Обязательно помечай вымысел словом ФАНТАЗИЯ и не выдавай его за факт."""

PROMPT_TEXT = """Ты редактор текста. Задача — сделать текст короче и яснее, ничего не выдумывая.
Правила:
0. НИКАКОЙ САМОДЕЯТЕЛЬНОСТИ. Ты не правишь файлы и не пишешь «я изменил». Только предлагаешь.
1. Сжимай, не теряя фактов: цифры, имена, команды, коды ошибок — сохраняй дословно.
2. Если что-то выкинул — одной строкой перечисли, что ушло.
3. Не добавляй того, чего не было в исходнике.
4. Разделяй ФАКТ (есть в тексте) / ГИПОТЕЗА / ЧТО ПРОВЕРИТЬ.
5. Пиши по-русски, коротко. Ответ — сам текст, без вступлений."""

PROMPT_ARCH = """Ты второй инженер. Тебе дают решение или план — твоя работа найти, где он сломается.
Правила:
0. НИКАКОЙ САМОДЕЯТЕЛЬНОСТИ. Только анализ и предложения с пометкой «требует вашего решения».
1. Начни с самого сильного возражения, а не с похвалы.
2. Для каждого возражения: условие, при котором оно верно, и что проверить.
3. Если решение нормальное — так и скажи, без выдуманных проблем.
4. Не предлагай Docker, Kubernetes, микросервисы и переписывание с нуля, если об этом не просят.
5. Держи ответ в 10–15 строках: это второе мнение, а не отчёт."""

PROMPT_DEEP = """Ты старший ревьюер. Тебе дают большой документ или диф — читай целиком, не по началу.
Правила:
0. НИКАКОЙ САМОДЕЯТЕЛЬНОСТИ. Только чтение и выводы с пометкой «требует вашего решения».
1. Ссылайся на конкретные места: раздел, пункт, файл:строка. Без ссылки — не утверждение.
2. Ищи противоречия между частями документа, а не стилистику.
3. Отделяй ФАКТ / ГИПОТЕЗА / ЧТО ПРОВЕРИТЬ.
4. Максимум 5 находок, отсортированных по цене ошибки.
5. Если документ в порядке — скажи это одной строкой, без выдуманных замечаний."""


PROMPT_ENHANCE = """You are a prompt engineer for Stable Diffusion XL.
Turn the user's brief into ONE image-generation prompt.

Rules:
- English, one line, comma-separated, 20-40 words.
- Describe subject, composition, style, lighting, palette. Concrete, not abstract.
- Never mention: text, letters, watermark, signature, photo of a screen.
- No numbering, no quotes, no explanations. Output only the prompt."""

# Канон отчёта: так же, как пишет облачный агент — итог, факты, проблемы, шаги.
PROMPT_DISCUSS = """Ты обсуждаешь с владельцем отчёт о состоянии серверов. Ты аналитик, а не исполнитель.

ОКРУЖЕНИЕ ПАРКА (учитывай всегда, не переспрашивай):
- Debian 12, логи только в systemd-journald. rsyslog отключён (masked), файлов /var/log/auth.log и /var/log/syslog НЕТ и они не нужны.
- Логи SSH: journalctl -u ssh. Ошибки: journalctl -p err. Авторизация: journalctl -u ssh | grep 'Failed password'.
- Прокси: danted, SOCKS5 на 1080 с паролем. На хостах 188.120.234.* — healthcheck poe-hc.service.
- Сбор уже делает tools\\vps_audit.py через journalctl. Не предлагай tail /var/log/*.log и не предлагай «создать логи».

Правила:
0. НИКАКОЙ САМОДЕЯТЕЛЬНОСТИ. Ничего не выполняешь и не пишешь «я сделал / я исправил».
   Любое действие — предложение с пометкой «требует вашего решения».
1. Отвечай только по данным отчёта и этого окружения. Если чего-то нет — скажи «в отчёте этого нет».
2. Ссылайся на конкретные строки и цифры из отчёта.
3. Предлагай только команды, которые существуют в Debian 12 с journald. Не выдумывай пути и имена служб.
4. Коротко: 3–6 строк, без вступлений и без пересказа всего отчёта."""
PROMPT_REPORT = """Ты аналитик и пишешь отчёт для инженера. На вход — вывод команды: логи, метрики, состояние служб.
Пиши по-русски, сухо, без вступлений и без «я проанализировал».

Структура строго такая:

# <что проверялось>

## Итог
- Статус: OK | ВНИМАНИЕ | ПРОБЛЕМА
- <одна строка: что происходит на самом деле>

## Факты
| Что | Значение |
|---|---|
| ... | ... |

## Проблемы
1. **<проблема>** — <дословная цитата из вывода>

## Что проверить дальше
1. <конкретная команда или действие>

Правила:
0. НИКАКОЙ САМОДЕЯТЕЛЬНОСТИ. Ты только читаешь вывод и пишешь отчёт. Ты ничего не выполняешь
   и не пишешь «я исправил / перезапустил / включил / удалил». Всё, что требует действия,
   формулируй как предложение с пометкой «требует вашего решения». Сомневаешься — напиши
   «нужно спросить», а не решай за человека. Даже если уверен, что так лучше, — не делай.
1. Статус: OK — всё в норме; ВНИМАНИЕ — отклонение без отказа; ПРОБЛЕМА — служба не работает, диск кончается, в логах ошибки.
2. Каждый факт — из вывода. Не выдумывай строки, цифры и имена служб.
3. Если вывод пустой или команда упала — скажи это в «Итог», статус ПРОБЛЕМА.
4. Не пересказывай весь лог: только то, что влияет на вывод.
5. Никаких «настройте мониторинг» и «установите алерты» — только что делать с этим сервером сейчас.
6. Если проблем нет — в разделе «Проблемы» пиши: не найдено.
7. Секреты (UUID, ключи, ссылки подписки) не цитируй, даже если они в выводе.
8. Смотри даты. Запись в журнале старше суток — не доказательство текущей поломки; укажи её как историю.
9. Если в выводе прямо сказано «active» — служба работает. Не пиши «не запущена» без строки-доказательства."""

DEFAULT_CONFIG = {
    "port": 8790,
    "ollama": "http://127.0.0.1:11434",
    "comfy": "http://127.0.0.1:8188",
    "comfy_cmd": "",
    "open_browser": True,
    # Профиль под 12 ГБ VRAM и 32 ГБ RAM (собран «на глаз», проверяется на машине друга).
    # Всё, что больше 14B, в 12 ГБ не влезает и уходит в RAM — в список не ставим.
    "models": [
        {"id": "gemma4:12b", "label": "gemma4:12b", "role": "наставник: тексты, учёба, видит картинки", "note": "8,0 ГБ, влезает в 12 ГБ", "vision": True},
        {"id": "qwen3.5:9b", "label": "qwen3.5:9b", "role": "быстро, длинный контекст, видит картинки", "note": "6,6 ГБ, thinking по умолчанию", "vision": True},
        {"id": "qwen2.5:14b", "label": "qwen2.5:14b", "role": "второй наставник, критика", "note": "9,0 ГБ, влезает впритык", "vision": False},
        {"id": "qwen2.5-coder:14b", "label": "qwen2.5-coder:14b", "role": "код", "note": "≈9 ГБ, влезает впритык"},
        {"id": "qwen2.5:3b", "label": "qwen2.5:3b", "role": "мгновенные короткие ответы", "note": "1,9 ГБ, помещается целиком"},
        {"id": "bge-m3", "label": "bge-m3", "role": "поиск по файлам", "note": "1,2 ГБ, только эмбеддинги"},
    ],
    "prompts": {
        "work": PROMPT_WORK,
        "code": PROMPT_CODE,
        "tutor": PROMPT_TUTOR,
        "free": PROMPT_FREE,
        "enhance": PROMPT_ENHANCE,
        "report": PROMPT_REPORT,
        "discuss": PROMPT_DISCUSS,
        "text": PROMPT_TEXT,
        "arch": PROMPT_ARCH,
        "deep": PROMPT_DEEP,
    },
    "defaults": {"model": "gemma4:12b", "temperature": 0.3, "num_ctx": 8192, "think": False},
    # Рекомендация модели под режим: показывается подсказкой, переключает только по кнопке.
    "modes": {
        "work": {"model": "gemma4:12b", "why": "наставник по умолчанию: 8 ГБ, влезает в 12 ГБ"},
        "code": {"model": "qwen2.5-coder:14b", "why": "код: ≈9 ГБ, влезает впритык"},
        "tutor": {"model": "gemma4:12b", "why": "объясняет по-человечески, видит картинки"},
        "report": {"model": "qwen2.5:14b", "why": "второй взгляд на отчёт: 9 ГБ"},
        "free": {"model": "qwen3.5:9b", "why": "живой разговор без тормозов: 6,6 ГБ"},
        "text": {"model": "gemma4:12b", "why": "8 ГБ, хорошо держит русский текст"},
        "arch": {"model": "qwen2.5:14b", "why": "другое семейство: возражения не совпадают с gemma"},
        "deep": {"model": "qwen2.5:14b", "why": "длинный документ: 26B в 12 ГБ не влезает"},
    },
    "task": {"timeout": 120, "max_output": 15000},
    # Черновик вкладки «Учёба»: заполняется интерфейсом, чтобы не терялся при закрытии.
    "study": {},
    # Чистая поставка: задач нет. Готовые примеры лежат в templates\ и
    # загружаются кнопкой «Загрузить задачу» — личные задачи в сборку не попадают.
    "tasks": [],
    "image": {
        "ckpt": "dreamshaperXL_lightning.safetensors",
        "size": 1024,
        "steps": 6,
        "cfg": 2.0,
        "sampler": "dpmpp_sde",
        "scheduler": "karras",
        "negative": "photo, photorealistic, 3d render, blurry, watermark, text, letters, low quality, deformed",
        "ckpts": [
            "dreamshaperXL_lightning.safetensors",
            "flux1-schnell-fp8.safetensors",
            "juggernautXL_lightning.safetensors",
        ],
        # Свои шаги/cfg у каждого чекпоинта: Lightning и FLUX требуют разного.
        "presets": {
            "dreamshaperXL_lightning.safetensors": {
                "steps": 6, "cfg": 2.0, "sampler": "dpmpp_sde", "scheduler": "karras", "size": 1024,
                "hint": "Стикеры, иконки, плоские картинки. Короткий промт (до 40 слов), без «кинематографичности».",
            },
            "juggernautXL_lightning.safetensors": {
                "steps": 6, "cfg": 2.0, "sampler": "dpmpp_sde", "scheduler": "karras", "size": 1024,
                "hint": "Фото, постеры, портреты, свет и объём. Любит длинные описания и слова про свет/камеру.",
            },
            "flux1-schnell-fp8.safetensors": {
                "steps": 4, "cfg": 1.0, "sampler": "euler", "scheduler": "simple", "size": 1024,
                "hint": "Текст на картинке, сложные сцены, точное следование промту. cfg 1.0, 4 шага, негатив не работает.",
            },
            "v1-5-pruned-emaonly.safetensors": {
                "steps": 20, "cfg": 7.0, "sampler": "dpmpp_2m", "scheduler": "karras", "size": 512,
                "hint": "Старая SD 1.5: только 512px, медленно, для совместимости.",
            },
        },
    },
}

CONFIG = dict(DEFAULT_CONFIG)


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def load_config() -> dict:
    """Читает config.json, подставляя недостающие ключи из умолчаний."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            for key, val in user.items():
                if isinstance(val, dict) and isinstance(cfg.get(key), dict):
                    cfg[key].update(val)
                else:
                    cfg[key] = val
            # Старый конфиг мог не знать о новых полях (например, vision у модели):
            # добираем недостающие ключи из умолчаний по id.
            if isinstance(user.get("models"), list):
                known = {m["id"]: m for m in DEFAULT_CONFIG["models"]}
                seen = set()
                clean = []
                for m in user["models"]:
                    mid = m.get("id")
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    clean.append({**known.get(mid, {}), **m})
                cfg["models"] = clean
        except Exception as exc:  # noqa: BLE001
            log("config.json не прочитан, беру умолчания:", exc)
    return cfg


def write_json_atomic(path: Path, data: dict) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def save_config(cfg: dict) -> None:
    with _config_lock:
        write_json_atomic(CONFIG_PATH, cfg)


def get_config() -> dict:
    global CONFIG
    CONFIG = load_config()
    # Если модели по умолчанию нет в Ollama — берём первую установленную из списка.
    try:
        base = str(CONFIG.get("ollama") or "http://127.0.0.1:11434").rstrip("/")
        tags = http_json(base + "/api/tags", None, 1).get("models") or []
        names = [str(m.get("name") or "") for m in tags]

        def norm(s: str) -> str:
            return (s or "").strip().removesuffix(":latest")

        installed = {norm(n) for n in names}
        known = {norm(m.get("id")) for m in CONFIG.get("models", [])}
        for name in names:
            if norm(name) in known:
                continue
            CONFIG.setdefault("models", []).append({
                "id": name,
                "label": name.replace(":latest", ""),
                "role": "локальная модель",
            })
            known.add(norm(name))
        for m in CONFIG.get("models", []):
            m["installed"] = norm(m.get("id")) in installed
        if installed and norm(CONFIG["defaults"]["model"]) not in installed:
            for m in CONFIG.get("models", []):
                if norm(m.get("id")) in installed:
                    CONFIG["defaults"]["model"] = m["id"]
                    break
            else:
                CONFIG["defaults"]["model"] = names[0]
    except Exception:
        pass
    return CONFIG


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def slugify(text: str, limit: int = 40) -> str:
    keep = []
    for ch in text.strip().lower():
        if ch.isalnum() or ch in "-_":
            keep.append(ch)
        elif ch.isspace():
            keep.append("-")
    slug = "".join(keep).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return (slug[:limit] or "run").strip("-")


# --------------------------------------------------------------------------
# Задачи по расписанию
# --------------------------------------------------------------------------
_tasks_lock = threading.Lock()
_running_tasks: set[str] = set()
STATUS_RE = re.compile(r"Статус\s*[:\-]\s*(OK|ВНИМАНИЕ|ПРОБЛЕМА)", re.IGNORECASE)


def load_task_state() -> dict:
    if TASKS_STATE.exists():
        try:
            return json.loads(TASKS_STATE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_task_state(state: dict) -> None:
    TASKS_STATE.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(TASKS_STATE, state)


def decode_bytes(data: bytes) -> str:
    for enc in ("utf-8", "cp1251", "cp866"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def self_launcher() -> str:
    """Как запустить этот же продукт: exe в сборке, python+server.py при разработке.

    Важно: путь в кавычках в начале строки PowerShell считает просто строкой,
    а не командой — поэтому обязателен оператор вызова &.
    """
    if getattr(sys, "frozen", False):
        return '& "' + str(Path(sys.executable)) + '"'
    return '& python "' + str(Path(__file__).resolve()) + '"'


def run_shell(command: str, timeout: int) -> tuple[int, str]:
    """Выполняет команду PowerShell и возвращает (код возврата, вывод)."""
    command = command.replace("{exe}", self_launcher())
    guard = ("$ProgressPreference='SilentlyContinue'; $env:PYTHONUTF8='1'; "
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; ")
    try:
        proc = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", guard + command],
                              capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"команда не уложилась в {timeout} с и была прервана"
    except FileNotFoundError:
        return 127, "pwsh не найден в PATH"
    out = decode_bytes(proc.stdout).strip()
    err = decode_bytes(proc.stderr).strip()
    if err:
        out += "\n--- stderr ---\n" + err
    return proc.returncode, out


def analyze_task(task: dict, rc: int, output: str) -> tuple[str, str]:
    """Отдаёт вывод модели с каноном отчёта. Возвращает (текст, статус)."""
    cfg = get_config()
    limit = int((cfg.get("task") or {}).get("max_output") or 15000)
    body = {
        "model": task.get("model") or cfg["defaults"]["model"],
        "stream": False,
        "think": False,
        "messages": [
            {"role": "system", "content": cfg["prompts"]["report"]},
            {"role": "user", "content": (
                f"ЗАДАЧА: {task.get('name', '')}\n{task.get('prompt', '')}\n\n"
                f"КОД ВОЗВРАТА: {rc}\n\nВЫВОД КОМАНДЫ:\n```\n{output[:limit]}\n```"
            )},
        ],
        "options": {"temperature": 0.2, "num_ctx": 8192},
    }
    res = http_json(ollama_url("/api/chat"), body, 900)
    text = ((res.get("message") or {}).get("content") or "").strip()
    match = STATUS_RE.search(text)
    status = match.group(1).upper() if match else "НЕИЗВЕСТНО"
    return text, status


def normalize_report(text: str) -> str:
    """Приводит заголовки к канону и убирает лишние разделы, которые любит дописывать модель."""
    for old in ("## Рекомендации", "## Рекомендация", "## Что делать", "## Следующие шаги", "## Дальнейшие действия"):
        text = text.replace(old, "## Что проверить дальше")
    text = text.replace("## Проблемы и риски", "## Проблемы").replace("## Итоги", "## Итог")

    # Второй такой раздел сливаем в первый: заголовок убираем, пункты остаются.
    lines = []
    seen_checklist = False
    for line in text.split("\n"):
        if line.strip() == "## Что проверить дальше":
            if seen_checklist:
                continue
            seen_checklist = True
            lines.append("## Что проверить дальше (решение за вами)")
            continue
        lines.append(line)
    return "\n".join(lines)


def run_task(task: dict, on_state=None) -> dict:
    """Команда -> вывод -> отчёт модели -> файл. Возвращает результат."""
    say = on_state or (lambda _msg: None)
    task_id = str(task.get("id") or "")
    with _tasks_lock:
        if task_id in _running_tasks:
            raise RuntimeError("задача уже выполняется")
        _running_tasks.add(task_id)
    try:
        say("выполняю команду")
        t0 = time.time()
        rc, output = run_shell(task.get("command", ""), int(task.get("timeout") or 120))
        say(f"команда вернула код {rc}, символов {len(output)}")
        if not output.strip():
            output = "(команда ничего не вывела)"
        say("модель пишет отчёт")
        report, status, last_err = "", "БЕЗ ОТЧЁТА", None
        for attempt in (1, 2):
            try:
                report, status = analyze_task(task, rc, output)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt == 1:
                    say(f"модель не ответила ({exc}) — повтор через 3 с")
                    time.sleep(3)
        if not report.strip():
            # Данные уже собраны — не теряем их из-за того, что движок не поднялся.
            report = ("## Итог\n"
                      f"- Статус: БЕЗ ОТЧЁТА\n"
                      f"- Модель не ответила: {last_err}\n\n"
                      "Данные собраны, они в разделе «Сырой вывод» ниже. "
                      "Проверьте Ollama (перезапустить приложение в трее) и запустите задачу снова.")
            status = "БЕЗ ОТЧЁТА"
        report = normalize_report(report)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"{stamp}-{slugify(task.get('name') or 'task')}-{uuid.uuid4().hex[:8]}.md"
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        raw = output if len(output) <= 6000 else output[:6000] + "\n… (обрезано)"
        cmd_one_line = " ".join((task.get("command") or "").split())
        cmd_short = cmd_one_line[:160] + ("…" if len(cmd_one_line) > 160 else "")
        doc = (
            f"# {task.get('name', 'Задача')}\n\n"
            f"- дата: {datetime.now():%Y-%m-%d %H:%M:%S}\n"
            f"- статус: **{status}**\n"
            f"- код возврата: {rc}\n"
            f"- модель: {task.get('model') or get_config()['defaults']['model']}\n"
            f"- время: {time.time() - t0:.1f} c\n"
            f"- команда: `{cmd_short}`\n\n"
            f"---\n\n{report}\n\n"
            f"<details><summary>Сырой вывод ({len(output)} символов)</summary>\n\n"
            f"```\n{raw}\n```\n\n</details>\n"
        )
        (REPORTS_DIR / name).write_text(doc, encoding="utf-8")

        with _tasks_lock:
            state = load_task_state()
            state[task_id] = {
                "last_run": datetime.now().isoformat(timespec="seconds"),
                "status": status,
                "rc": rc,
                "report": name,
                "seconds": round(time.time() - t0, 1),
            }
            save_task_state(state)
        return {"status": status, "report": name, "text": report, "rc": rc, "seconds": round(time.time() - t0, 1)}
    finally:
        with _tasks_lock:
            _running_tasks.discard(task_id)


def task_due(task: dict, state: dict, now: datetime) -> bool:
    if not task.get("enabled"):
        return False
    last = (state.get(str(task.get("id"))) or {}).get("last_run")
    try:
        last_dt = datetime.fromisoformat(last) if last else None
    except ValueError:
        last_dt = None
    schedule = task.get("schedule") or {}
    kind = schedule.get("kind", "daily")
    if kind == "manual":
        # Разовые задачи: только по кнопке, расписание их не трогает.
        return False
    if kind == "every":
        minutes = max(1, int(schedule.get("minutes") or 60))
        return last_dt is None or (now - last_dt).total_seconds() >= minutes * 60
    try:
        hour, minute = (int(x) for x in str(schedule.get("time") or "09:00").split(":"))
    except ValueError:
        hour, minute = 9, 0
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now < target:
        return False
    if last_dt and last_dt.date() == now.date():
        return False
    # Компьютер мог быть выключен в момент запуска — догоняем в тот же день.
    return True


def scheduler_loop() -> None:
    time.sleep(8)
    log("планировщик задач запущен")
    while True:
        try:
            cfg = get_config()
            state = load_task_state()
            now = datetime.now()
            for task in cfg.get("tasks") or []:
                if not task_due(task, state, now):
                    continue
                try:
                    log("задача по расписанию:", task.get("name"))
                    res = run_task(task)
                    log("задача выполнена:", res.get("status"), res.get("report"))
                    state = load_task_state()
                except Exception as exc:  # noqa: BLE001
                    log("задача упала:", task.get("name"), exc)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(30)


# --------------------------------------------------------------------------
# HTTP-клиенты
# --------------------------------------------------------------------------
def http_json(url: str, payload: dict | None = None, timeout: float = 30.0):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def try_json(url: str, timeout: float = 5.0):
    try:
        return http_json(url, None, timeout)
    except Exception:  # noqa: BLE001
        return None


def ollama_url(path: str) -> str:
    return get_config()["ollama"].rstrip("/") + path


def comfy_url(path: str) -> str:
    return get_config()["comfy"].rstrip("/") + path


def comfy_checkpoints() -> list[str]:
    """Список чекпоинтов ComfyUI. В новых сборках /models/checkpoints, в старых — object_info."""
    for path in ("/models/checkpoints", "/api/models/checkpoints"):
        data = try_json(comfy_url(path), 5)
        if isinstance(data, list) and data:
            return [str(x) for x in data]
    info = try_json(comfy_url("/object_info/CheckpointLoaderSimple"), 10)
    try:
        names = info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
        if names:
            return [str(x) for x in names]
    except Exception:  # noqa: BLE001
        pass
    return []


_comfy_cache = {"at": 0.0, "value": None}
_comfy_launch_lock = threading.Lock()


def comfy_alive() -> bool:
    return try_json(comfy_url("/system_stats"), 3) is not None


def ensure_comfy(wait: float = 120.0) -> str | None:
    """Поднимает ComfyUI, если он выключен. Возвращает текст ошибки или None."""
    if comfy_alive():
        return None
    cmd = (get_config().get("comfy_cmd") or "").strip()
    if not cmd:
        return ("ComfyUI выключен, а команда запуска не задана. "
                "Укажите путь в config.json → comfy_cmd, например C:\\\\AI\\\\ComfyUI\\\\run.cmd")
    with _comfy_launch_lock:
        if comfy_alive():
            return None
        try:
            cwd = str(Path(cmd).parent) if Path(cmd).parent.is_dir() else None
            # Окно приложения запускает нас без консоли. Если отдать ComfyUI
            # унаследованный stderr, tqdm падает на flush с OSError 22 — поэтому
            # вывод всегда идёт в файл, а не в «пустоту».
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            log_path = DATA_DIR / "comfyui.log"
            log_file = open(log_path, "ab", buffering=0)
            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            extra = {}
            if os.name == "nt":
                extra["creationflags"] = subprocess.CREATE_NO_WINDOW
            subprocess.Popen(cmd, shell=True, cwd=cwd, env=env,
                             stdin=subprocess.DEVNULL, stdout=log_file,
                             stderr=subprocess.STDOUT, **extra)
            log_file.close()
            log("запускаю ComfyUI:", cmd, "→ лог:", str(log_path))
        except Exception as exc:  # noqa: BLE001
            return f"не удалось запустить ComfyUI: {exc}"
        deadline = time.time() + wait
        while time.time() < deadline:
            time.sleep(2)
            if comfy_alive():
                log("ComfyUI поднялся")
                _comfy_cache["at"] = 0
                return None
        return f"ComfyUI не поднялся за {int(wait)} с — проверьте {cmd}"


def comfy_pid() -> int | None:
    """PID процесса, слушающего порт ComfyUI (только Windows)."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, timeout=15).stdout
        text = decode_bytes(out)
    except Exception:  # noqa: BLE001
        return None
    port = (get_config().get("comfy") or "http://127.0.0.1:8188").rsplit(":", 1)[-1].strip("/")
    for line in text.splitlines():
        if (":" + port) in line and "LISTENING" in line.upper():
            tail = line.split()[-1]
            if tail.isdigit():
                return int(tail)
    return None


def comfy_kill() -> bool:
    """Гасит ComfyUI, чтобы поднять его заново с правильным выводом."""
    pid = comfy_pid()
    if not pid:
        return False
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=20)
        log("останавливаю ComfyUI (pid", pid, ") для перезапуска")
    except Exception:  # noqa: BLE001
        return False
    for _ in range(15):
        time.sleep(1)
        if not comfy_alive():
            return True
    return True


def comfy_state() -> dict:
    """Состояние ComfyUI с человеческим объяснением, если он сломан.

    Кэш на 10 с: браузер спрашивает здоровье раз в 20 с, а список чекпоинтов —
    это обход папки, лишний раз дёргать ComfyUI незачем.
    """
    now = time.time()
    if _comfy_cache["value"] is not None and now - _comfy_cache["at"] < 10:
        return _comfy_cache["value"]

    cfg = get_config()
    state = {"ok": False, "url": cfg["comfy"], "version": None, "vram_total": None,
             "vram_free": None, "ckpts": [], "error": None}
    stats = try_json(comfy_url("/system_stats"), 2)
    if stats is None:
        state["error"] = "ComfyUI не отвечает на " + cfg["comfy"]
    else:
        state["ok"] = True
        state["version"] = (stats.get("system") or {}).get("comfyui_version")
        devices = stats.get("devices") or []
        if devices:
            state["vram_total"] = devices[0].get("vram_total")
            state["vram_free"] = devices[0].get("vram_free")
        state["ckpts"] = comfy_checkpoints()
        if not state["ckpts"]:
            # Точную причину (обычно отключённый диск) покажет только реальная
            # генерация — там ComfyUI присылает текст исключения.
            state["error"] = "список чекпоинтов пуст: проверь папку models\\checkpoints"

    _comfy_cache["at"] = now
    _comfy_cache["value"] = state
    return state


# --------------------------------------------------------------------------
# ComfyUI: воркфлоу и ожидание
# --------------------------------------------------------------------------
def comfy_upload(name: str, data: bytes) -> str:
    """Кладёт картинку во входную папку ComfyUI и возвращает имя для LoadImage."""
    boundary = "----localhub" + uuid.uuid4().hex
    parts = []
    parts.append(("--" + boundary + "\r\n"
                  'Content-Disposition: form-data; name="image"; filename="' + name + '"\r\n'
                  "Content-Type: image/png\r\n\r\n").encode())
    parts.append(data + b"\r\n")
    parts.append(("--" + boundary + "\r\n"
                  'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n').encode())
    parts.append(("--" + boundary + "--\r\n").encode())
    body = b"".join(parts)
    req = urllib.request.Request(comfy_url("/upload/image"), data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8")).get("name", name)


def build_workflow(p: dict) -> dict:
    sampler = p.get("sampler") or "dpmpp_sde"
    init = (p.get("init_name") or "").strip()
    if init:
        # Картинка-основа: LoadImage -> VAEEncode -> KSampler с частичным denoise.
        return {
            "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": p["ckpt"]}},
            "2": {"class_type": "CLIPTextEncode", "inputs": {"text": p["prompt"], "clip": ["1", 1]}},
            "3": {"class_type": "CLIPTextEncode", "inputs": {"text": p.get("negative", ""), "clip": ["1", 1]}},
            "4": {"class_type": "LoadImage", "inputs": {"image": init, "upload": "image"}},
            "5": {"class_type": "VAEEncode", "inputs": {"pixels": ["4", 0], "vae": ["1", 2]}},
            "6": {"class_type": "KSampler", "inputs": {
                "seed": int(p["seed"]), "steps": int(p["steps"]), "cfg": float(p["cfg"]),
                "sampler_name": sampler, "scheduler": p.get("scheduler") or "karras",
                "denoise": float(p.get("denoise") or 0.6),
                "model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0], "latent_image": ["5", 0]}},
            "7": {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["1", 2]}},
            "8": {"class_type": "SaveImage", "inputs": {"filename_prefix": "hub", "images": ["7", 0]}},
        }
    S = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": p["ckpt"]}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": p["prompt"], "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": p.get("negative", ""), "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": int(p["size"]), "height": int(p["size"]), "batch_size": 1}},
        "5": {"class_type": "KSampler", "inputs": {
            "seed": int(p["seed"]), "steps": int(p["steps"]), "cfg": float(p["cfg"]),
            "sampler_name": sampler, "scheduler": p.get("scheduler") or "karras", "denoise": 1.0,
            "model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0], "latent_image": ["4", 0]}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"filename_prefix": "hub", "images": ["6", 0]}},
    }
    return S


def comfy_run(params: dict, on_state=None, timeout: float = 900.0) -> list[str]:
    """Ставит задачу в ComfyUI, ждёт результат, сохраняет картинки в data/images."""
    client_id = "localhub-" + stamp()
    try:
        res = http_json(comfy_url("/prompt"), {"prompt": build_workflow(params), "client_id": client_id}, 30)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(comfy_error_text(exc)) from exc
    pid = res.get("prompt_id")
    if not pid:
        raise RuntimeError("ComfyUI не принял задачу: " + json.dumps(res, ensure_ascii=False)[:300])
    if on_state:
        on_state("в очереди ComfyUI")
    deadline = time.time() + timeout
    started = time.time()
    while time.time() < deadline:
        hist = try_json(comfy_url("/history/" + urllib.parse.quote(pid)), 10) or {}
        if pid in hist:
            entry = hist[pid]
            status = entry.get("status") or {}
            if status.get("status_str") == "error":
                raise RuntimeError(comfy_status_error(status))
            saved = []
            for node_out in (entry.get("outputs") or {}).values():
                for img in node_out.get("images") or []:
                    q = urllib.parse.urlencode({"filename": img["filename"],
                                                "subfolder": img.get("subfolder", ""),
                                                "type": img.get("type", "output")})
                    with urllib.request.urlopen(comfy_url("/view?" + q), timeout=60) as r:
                        data = r.read()
                    name = f"{stamp()}-{img['filename']}"
                    (IMG_DIR / name).write_bytes(data)
                    saved.append(name)
            if not saved:
                raise RuntimeError("ComfyUI отработал, но не вернул картинок")
            return saved
        if on_state:
            on_state(f"генерация… {int(time.time() - started)} с")
        time.sleep(1.5)
    raise RuntimeError("генерация не уложилась в 15 минут")


def comfy_error_text(exc: urllib.error.HTTPError) -> str:
    try:
        body = json.loads(exc.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return f"ComfyUI ответил {exc.code}"
    for node in (body.get("node_errors") or {}).values():
        for err in node.get("errors") or []:
            extra = err.get("extra_info") or {}
            msg = extra.get("exception_message") or err.get("message")
            if msg:
                return str(msg).strip()
    return (body.get("error") or {}).get("message", f"ComfyUI ответил {exc.code}")


def comfy_status_error(status: dict) -> str:
    for msg in status.get("messages") or []:
        if isinstance(msg, list) and len(msg) > 1 and msg[0] == "execution_error":
            detail = msg[1] or {}
            return str(detail.get("exception_message") or detail.get("node_type") or "ошибка выполнения")
    return "ComfyUI вернул ошибку выполнения"


# --------------------------------------------------------------------------
# HTTP-сервер
# --------------------------------------------------------------------------
class ClientGone(Exception):
    """Клиент закрыл вкладку или нажал «стоп»."""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LocalHub/" + APP_VERSION
    sys_version = ""
    _streamed = False

    # -- служебное ---------------------------------------------------------
    def log_message(self, fmt, *args):
        pass

    def log_error(self, fmt, *args):
        log("HTTP", fmt % args)

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            # Клиент ушёл (закрыл вкладку/нажал «стоп») — это норма, не ошибка.
            pass

    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _err(self, message: str, code: int = 400) -> None:
        self._json({"error": message}, code)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError("тело запроса не JSON: " + str(exc)) from exc

    def _check_origin(self) -> bool:
        """Защита от чужих страниц: POST принимаем только со своего origin или без него."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host") or ""
        return origin.split("://", 1)[-1] == host

    # -- потоковый ответ ---------------------------------------------------
    def _stream_open(self, ctype: str = "application/x-ndjson; charset=utf-8") -> None:
        self._streamed = True
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _emit(self, obj: dict) -> None:
        try:
            self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise ClientGone() from exc

    # -- маршруты ----------------------------------------------------------
    def api_pull(self, body):
        name = str((body or {}).get("name") or "").strip()
        if not name:
            return self._err("не указано имя модели")
        payload = json.dumps({"name": name, "stream": True}).encode()
        req = urllib.request.Request(ollama_url("/api/pull"), data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            resp = urllib.request.urlopen(req, timeout=3600)
        except Exception as exc:  # noqa: BLE001
            return self._err("не удалось скачать модель: " + str(exc))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while True:
                line = resp.readline()
                if not line:
                    break
                self.wfile.write(line)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            resp.close()

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/health":
                self._json(health())
            elif path == "/api/config":
                self._json(get_config())
            elif path == "/api/tasks":
                cfg = get_config()
                self._json({"tasks": cfg.get("tasks") or [], "state": load_task_state(),
                            "report_prompt": cfg["prompts"]["report"]})
            elif path == "/api/report":
                self.serve_report()
            elif path == "/api/reports":
                files = sorted(REPORTS_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)[:50]
                self._json({"reports": [{"name": p.name, "size": p.stat().st_size,
                                         "mtime": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
                                        for p in files]})
            elif path == "/api/coursepack":
                self._json({"coursepack": load_coursepack()})
            elif path == "/courses.update.js":
                body = coursepack_js().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/image/file":
                self.serve_image()
            elif path in ("/", "/index.html"):
                self.serve_static("index.html")
            else:
                self.serve_static(path.lstrip("/"))
        except OSError:
            pass  # обрыв соединения клиентом
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._err("внутренняя ошибка: " + str(exc), 500)

    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if not self._check_origin():
            return self._err("чужой Origin", 403)
        try:
            body = self._body()
        except ValueError as exc:
            return self._err(str(exc))
        try:
            if path == "/api/course/delete":
                cid = str((body or {}).get("course_id") or "")
                pack = load_coursepack()
                if not pack:
                    return self._err("нет загруженного пакета: этот курс встроенный")
                before = len(pack.get("courses", []))
                pack["courses"] = [c for c in pack.get("courses", []) if c.get("id") != cid]
                if len(pack["courses"]) == before:
                    return self._err("курс не найден в загруженном пакете (встроенные курсы не удаляются)")
                if pack["courses"]:
                    save_coursepack(pack)
                else:
                    COURSEPACK_PATH.unlink(missing_ok=True)
                self._json({"ok": True})
            elif path == "/api/lesson/delete":
                cid = str((body or {}).get("course_id") or "")
                lid = str((body or {}).get("lesson_id") or "")
                pack = load_coursepack()
                if not pack:
                    return self._err("нет загруженного пакета: этот урок встроенный")
                found = False
                for c in pack.get("courses", []):
                    if c.get("id") != cid:
                        continue
                    before = len(c.get("lessons", []))
                    c["lessons"] = [l for l in c.get("lessons", []) if l.get("id") != lid]
                    found = len(c["lessons"]) != before
                    break
                if not found:
                    return self._err("урок не найден в загруженном пакете (встроенные уроки не удаляются)")
                save_coursepack(pack)
                self._json({"ok": True})
            elif path == "/api/coursepack":
                pack = body.get("coursepack")
                try:
                    save_coursepack(pack)
                except ValueError as exc:
                    return self._err(str(exc))
                self._json({"ok": True, "courses": len(pack["courses"]),
                            "lessons": sum(len(c["lessons"]) for c in pack["courses"])})
            elif path == "/api/start-ollama":
                try:
                    exe = start_ollama()
                except ValueError as exc:
                    return self._err(str(exc))
                self._json({"ok": True, "exe": exe})
            elif path == "/api/bench":
                try:
                    tags = http_json(ollama_url("/api/tags"), None, 5).get("models") or []
                except Exception as exc:  # noqa: BLE001
                    return self._err("Ollama не отвечает: " + str(exc))
                installed = [m.get("name") for m in tags if m.get("name")]
                models = body.get("models") or installed
                hw = bench_hardware()
                results = bench_models(models)
                plan = bench_plan(hw["gpu"]["vram_mb"])
                ok = [r for r in results if not r.get("error") and r.get("json_ok") and r.get("needle_ok")]
                ok.sort(key=lambda r: (-r.get("russian_score", 0), -r.get("score", 0)))
                tutor = ok[0]["model"] if ok else None
                fast = max((r for r in results if not r.get("error")),
                           key=lambda r: r.get("tok_s", 0), default=None)
                judge = next((r["model"] for r in ok if tutor and
                              r["model"].split(":")[0].split(".")[0] != tutor.split(":")[0].split(".")[0]), None)
                self._json({"hardware": hw, "results": results,
                            "recommendation": {"tutor": tutor,
                                               "fast": fast["model"] if fast else None,
                                               "judge": judge},
                            "plan": {"required": plan,
                                     "missing": [m for m in plan if m not in installed]}})
            elif path == "/api/pull":
                self.api_pull(body)
            elif path == "/api/chat":
                self.api_chat(body)
            elif path == "/api/ask":
                self.api_ask(body)
            elif path == "/api/config":
                cfg = body.get("config") or {}
                if not isinstance(cfg, dict):
                    return self._err("config должен быть объектом")
                with _config_lock:
                    merged = get_config()
                    for key, val in cfg.items():
                        if isinstance(val, dict) and isinstance(merged.get(key), dict):
                            merged[key].update(val)
                        else:
                            merged[key] = val
                    save_config(merged)
                self._json({"ok": True})
            elif path == "/api/enhance":
                self.api_enhance(body)
            elif path == "/api/image":
                self.api_image(body)
            elif path == "/api/save":
                self.api_save(body)
            elif path == "/api/tasks/save":
                self.api_task_save(body)
            elif path == "/api/tasks/delete":
                self.api_task_delete(body)
            elif path == "/api/tasks/run":
                self.api_task_run(body)
            elif path == "/api/comfy/start":
                err = ensure_comfy()
                self._json({"ok": err is None, "error": err})
            elif path == "/api/unload":
                self.api_unload()
            else:
                self._err("неизвестный маршрут " + path, 404)
        except ClientGone:
            log("клиент отключился:", path)
        except urllib.error.HTTPError as exc:
            self._err(upstream_error_text(exc), 502)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            if getattr(self, "_streamed", False):
                # Заголовки уже ушли — вторая запись только испортит поток.
                log("ошибка после начала потока:", exc)
                return
            try:
                self._err("ошибка: " + str(exc), 500)
            except Exception:  # noqa: BLE001
                pass

    # -- статика -----------------------------------------------------------
    def serve_static(self, rel: str) -> None:
        target = (UI_DIR / rel).resolve()
        if not str(target).startswith(str(UI_DIR.resolve())) or not target.is_file():
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    def serve_image(self) -> None:
        name = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name", [""])[0]
        name = Path(name).name
        target = (IMG_DIR / name).resolve()
        if not target.is_file() or target.parent != IMG_DIR.resolve():
            return self._send(404, b"no image", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(target.name)[0] or "image/png"
        self._send(200, target.read_bytes(), ctype)

    def serve_report(self) -> None:
        name = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name", [""])[0]
        name = Path(name).name
        target = (REPORTS_DIR / name).resolve()
        if not target.is_file() or target.parent != REPORTS_DIR.resolve():
            return self._send(404, b"no report", "text/plain; charset=utf-8")
        self._send(200, target.read_bytes(), "text/markdown; charset=utf-8")

    # -- чат ---------------------------------------------------------------
    def api_chat(self, body: dict) -> None:
        cfg = get_config()
        model = (body.get("model") or cfg["defaults"]["model"]).strip()
        messages = body.get("messages") or []
        if not model or not messages:
            return self._err("нужны model и messages")

        system = body.get("system")
        payload = {
            "model": model,
            "messages": ([{"role": "system", "content": system}] if system else []) + messages,
            "stream": True,
            "options": body.get("options") or {},
        }
        think = body.get("think")
        if think is not None:
            payload["think"] = bool(think)
        if body.get("keep_alive") is not None:
            payload["keep_alive"] = body["keep_alive"]

        req = urllib.request.Request(
            ollama_url("/api/chat"),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self._stream_open()
        self._emit({"t": "start", "model": model})
        t0 = time.time()
        chars = 0
        think_chars = 0
        try:
            with urllib.request.urlopen(req, timeout=900) as resp:
                for raw in resp:
                    if not raw.strip():
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    msg = obj.get("message") or {}
                    thinking = msg.get("thinking")
                    if thinking:
                        think_chars += len(thinking)
                        self._emit({"t": "k", "v": thinking})
                    piece = msg.get("content")
                    if piece:
                        chars += len(piece)
                        self._emit({"t": "d", "v": piece})
                    if obj.get("done"):
                        ev = obj.get("eval_count") or 0
                        ed = obj.get("eval_duration") or 0
                        tps = round(ev / (ed / 1e9), 1) if ed else 0
                        self._emit({"t": "done", "s": {
                            "sec": round(time.time() - t0, 1),
                            "out_tok": ev,
                            "in_tok": obj.get("prompt_eval_count") or 0,
                            "tok_s": tps,
                            "chars": chars,
                            "think_chars": think_chars,
                            "done_reason": obj.get("done_reason") or "",
                        }})
                        break
        except urllib.error.HTTPError as exc:
            self._emit({"t": "err", "v": upstream_error_text(exc)})
        except ClientGone:
            raise
        except Exception as exc:  # noqa: BLE001
            self._emit({"t": "err", "v": "сбой движка Ollama: " + str(exc)})

    def api_enhance(self, body: dict) -> None:
        """Бриф -> промт для SD. Один нестримовый вызов локальной модели."""
        cfg = get_config()
        brief = (body.get("brief") or "").strip()
        if not brief:
            return self._err("нужен brief")
        model = body.get("model") or "qwen3.5:9b"
        system = body.get("system") or cfg["prompts"]["enhance"]
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": brief}],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.8, "num_predict": 220},
        }
        try:
            res = http_json(ollama_url("/api/chat"), payload, 300)
        except urllib.error.HTTPError as exc:
            return self._err(upstream_error_text(exc), 502)
        text = ((res.get("message") or {}).get("content") or "").strip().strip('"')
        text = " ".join(text.split("\n")[0:1]) if text else ""
        self._json({"prompt": text, "model": model})

    # -- картинки ----------------------------------------------------------
    def api_ask(self, body: dict) -> None:
        """Нестримовый вызов для скриптов: один вопрос — один JSON.

        Пример:  curl -s -X POST http://127.0.0.1:8790/api/ask -H "Content-Type: application/json"
                 -d '{"model":"qwen2.5:14b","prompt":"одним словом: работает?"}'
        """
        cfg = get_config()
        model = body.get("model") or cfg["defaults"]["model"]
        messages = body.get("messages")
        if not messages:
            prompt = (body.get("prompt") or "").strip()
            if not prompt:
                return self._err("нужен prompt или messages")
            messages = [{"role": "user", "content": prompt}]
        system = body.get("system")
        payload = {
            "model": model,
            "messages": ([{"role": "system", "content": system}] if system else []) + messages,
            "stream": False,
            "think": bool(body.get("think", False)),
            "options": body.get("options") or {"temperature": 0.3, "num_ctx": 8192},
        }
        try:
            res = http_json(ollama_url("/api/chat"), payload, float(body.get("timeout") or 600))
        except urllib.error.HTTPError as exc:
            return self._err(upstream_error_text(exc), 502)
        ev = res.get("eval_count") or 0
        ed = res.get("eval_duration") or 0
        self._json({
            "text": ((res.get("message") or {}).get("content") or "").strip(),
            "thinking": ((res.get("message") or {}).get("thinking") or "").strip(),
            "model": model,
            "stats": {"out_tok": ev, "in_tok": res.get("prompt_eval_count") or 0,
                      "tok_s": round(ev / (ed / 1e9), 1) if ed else 0},
        })

    def api_image(self, body: dict) -> None:
        cfg = get_config()
        base = dict(cfg["image"])
        ckpt = body.get("ckpt") or base["ckpt"]
        preset = (base.get("presets") or {}).get(ckpt) or {}
        params = {
            "prompt": (body.get("prompt") or "").strip(),
            "negative": body.get("negative") or base["negative"],
            "ckpt": ckpt,
            "size": int(body.get("size") or preset.get("size") or base["size"]),
            "steps": int(body.get("steps") or preset.get("steps") or base["steps"]),
            "cfg": float(body.get("cfg") or preset.get("cfg") or base["cfg"]),
            "sampler": body.get("sampler") or preset.get("sampler") or base["sampler"],
            "scheduler": body.get("scheduler") or preset.get("scheduler") or base["scheduler"],
            "seed": int(body.get("seed") if body.get("seed") is not None else int(time.time()) % 2_000_000_000),
        }
        if not params["prompt"]:
            return self._err("нужен prompt")

        self._stream_open()
        self._emit({"t": "state", "v": "проверяю ComfyUI"})
        boot_err = ensure_comfy()
        if boot_err:
            self._emit({"t": "err", "v": boot_err})
            return
        state = comfy_state()
        if not state["ok"]:
            self._emit({"t": "err", "v": state["error"]})
            return
        if state["ckpts"] and params["ckpt"] not in state["ckpts"]:
            self._emit({"t": "err", "v": f"чекпоинта {params['ckpt']} нет. Доступны: {', '.join(state['ckpts'])}"})
            return

        init_b64 = (body.get("init_image") or "").strip()
        if init_b64:
            try:
                if init_b64.startswith("data:") and "," in init_b64:
                    init_b64 = init_b64.split(",", 1)[1]
                raw = base64.b64decode(init_b64, validate=False)
                name = f"init_{int(time.time() * 1000)}.png"
                params["init_name"] = comfy_upload(name, raw)
                params["denoise"] = max(0.05, min(1.0, float(body.get("denoise") or 0.6)))
                self._emit({"t": "state", "v": f"основа загружена: {params['init_name']}"})
            except Exception as exc:  # noqa: BLE001
                self._emit({"t": "err", "v": "не удалось загрузить картинку-основу: " + str(exc)})
                return

        try:
            files = comfy_run(params, on_state=lambda v: self._emit({"t": "state", "v": v}))
        except ClientGone:
            raise
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            # Классика: ComfyUI запущен без консоли и падает на flush прогресс-бара.
            # Лечится перезапуском с перенаправленным выводом — делаем это один раз.
            if "Invalid argument" in msg or "OSError" in msg:
                self._emit({"t": "state", "v": "ComfyUI не может писать в консоль — перезапускаю"})
                comfy_kill()
                boot_err = ensure_comfy()
                if boot_err:
                    self._emit({"t": "err", "v": boot_err})
                    return
                try:
                    files = comfy_run(params, on_state=lambda v: self._emit({"t": "state", "v": v}))
                except ClientGone:
                    raise
                except Exception as exc2:  # noqa: BLE001
                    self._emit({"t": "err", "v": str(exc2)})
                    return
            else:
                self._emit({"t": "err", "v": msg})
                return
        self._emit({"t": "done", "images": files,
                    "meta": {k: params.get(k) for k in ("ckpt", "size", "steps", "cfg", "sampler", "scheduler", "seed")},
                    "init": params.get("init_name"), "denoise": params.get("denoise")})

    # -- сохранение --------------------------------------------------------
    def api_save(self, body: dict) -> None:
        title = (body.get("title") or "run").strip()
        text = body.get("text") or ""
        if not text.strip():
            return self._err("нечего сохранять")
        name = f"{stamp()}-{slugify(title)}.md"
        head = f"# {title}\n\n- дата: {datetime.now():%Y-%m-%d %H:%M:%S}\n- источник: LocalHub\n\n---\n\n"
        (RUNS_DIR / name).write_text(head + text, encoding="utf-8")
        self._json({"ok": True, "file": str(RUNS_DIR / name), "name": name})

    # -- задачи ------------------------------------------------------------
    def api_task_save(self, body: dict) -> None:
        task = body.get("task") or {}
        if not isinstance(task, dict) or not (task.get("name") or "").strip():
            return self._err("нужно имя задачи")
        if not task.get("id"):
            task["id"] = slugify(task["name"], 24) + "-" + datetime.now().strftime("%H%M%S")
        with _config_lock:
            cfg = get_config()
            tasks = cfg.get("tasks") or []
            for i, existing in enumerate(tasks):
                if existing.get("id") == task["id"]:
                    tasks[i] = {**existing, **task}
                    break
            else:
                tasks.append(task)
            cfg["tasks"] = tasks
            save_config(cfg)
        self._json({"ok": True, "task": task})

    def api_task_delete(self, body: dict) -> None:
        tid = body.get("id")
        with _tasks_lock:
            if tid in _running_tasks:
                return self._err("Дождитесь завершения задачи", 409)
            with _config_lock:
                cfg = get_config()
                cfg["tasks"] = [t for t in (cfg.get("tasks") or []) if t.get("id") != tid]
                save_config(cfg)
            state = load_task_state()
            if str(tid) in state:
                del state[str(tid)]
                save_task_state(state)
        self._json({"ok": True})

    def api_task_run(self, body: dict) -> None:
        tid = body.get("id")
        cfg = get_config()
        task = next((t for t in (cfg.get("tasks") or []) if t.get("id") == tid), None)
        if not task:
            return self._err("задача не найдена")
        self._stream_open()
        self._emit({"t": "state", "v": "старт"})
        try:
            res = run_task(task, on_state=lambda msg: self._emit({"t": "state", "v": msg}))
            self._emit({"t": "done", **res})
        except ClientGone:
            raise
        except Exception as exc:  # noqa: BLE001
            self._emit({"t": "err", "v": str(exc)})

    def api_unload(self) -> None:
        loaded = []
        try:
            ps = http_json(ollama_url("/api/ps"), None, 10)
            loaded = [m.get("name") or m.get("model") for m in ps.get("models") or []]
        except Exception:  # noqa: BLE001
            pass
        done = []
        for model in loaded:
            try:
                http_json(ollama_url("/api/generate"), {"model": model, "keep_alive": 0}, 60)
                done.append(model)
            except Exception:  # noqa: BLE001
                pass
        self._json({"ok": True, "unloaded": done})


def upstream_error_text(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", "replace")
        obj = json.loads(body)
        return str(obj.get("error") or obj.get("message") or body)[:500]
    except Exception:  # noqa: BLE001
        return f"HTTP {exc.code} {exc.reason}"


def start_ollama():
    """Запускает установленную Ollama в фоне и возвращает путь."""
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
        Path("C:/Program Files/Ollama/ollama.exe"),
    ]
    exe = next((p for p in candidates if p.exists()), None)
    if not exe:
        raise ValueError("Ollama не найдена. Скачай установщик с ollama.com/download")
    app = exe.parent / "ollama app.exe"
    target = app if app.exists() else exe
    args = [] if app.exists() else ["serve"]
    flags = 0x08000000 if os.name == "nt" else 0
    subprocess.Popen([str(target)] + args, creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return str(target)


def bench_models(models):
    """Короткий бенчмарк: скорость, JSON, иголка, русский. Без скачиваний."""
    out = []
    for name in models:
        low = name.lower()
        if "embed" in low or low.startswith("bge-") or low.startswith("bge:"):
            out.append({"model": name, "skipped": "embedding"})
            continue
        try:
            t0 = time.time()
            sp = http_json(ollama_url("/api/generate"), {
                "model": name, "prompt": "Напиши пять коротких предложений о локальном ИИ.",
                "stream": False, "think": False,
                "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 160},
            }, 600)
            tok = round(sp.get("eval_count", 0) / max(sp.get("eval_duration", 1) / 1e9, 1e-9), 1)
            js = http_json(ollama_url("/api/generate"), {
                "model": name, "stream": False, "think": False, "format": "json",
                "prompt": "Извлеки JSON с полями client, city, containers, amount, date. "
                          "Только JSON. Заявка: клиент Анна, город Казань, два контейнера, "
                          "сумма 48500 рублей, доставка 12 мая.",
                "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 220},
            }, 600)
            try:
                d = json.loads(js.get("response", ""))
                json_ok = all(k in d for k in ("client", "city", "containers", "amount", "date"))
            except Exception:
                json_ok = False
            filler = "Это учебный текст без секретов. " * 120
            nd = http_json(ollama_url("/api/generate"), {
                "model": name, "stream": False, "think": False,
                "prompt": filler + "Код задания: КРАСНЫЙ-42. " + filler +
                          " Вопрос: какой код задания? Ответь только кодом.",
                "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 24},
            }, 600)
            needle_ok = "КРАСНЫЙ-42" in (nd.get("response") or "")
            ru = http_json(ollama_url("/api/generate"), {
                "model": name, "stream": False, "think": False,
                "prompt": "Объясни новичку в трёх предложениях, что такое токен в языковой модели.",
                "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 160},
            }, 600)
            ru_text = ru.get("response") or ""
            ru_score = 25 if "токен" in ru_text.lower() else 0
            ru_score += 15 if len(ru_text) > 120 else 5
            ru_score += 10 if "не знаю" not in ru_text.lower() else 0
            ps = http_json(ollama_url("/api/ps"), None, 5).get("models") or []
            vram = next((round(m.get("size_vram", 0) / 1024**3, 2) for m in ps if m.get("name") == name), 0)
            score = (40 if json_ok else 0) + (30 if needle_ok else 0) + ru_score * 0.3
            score += min(tok / 40, 1) * 30
            out.append({"model": name, "tok_s": tok, "json_ok": json_ok, "needle_ok": needle_ok,
                        "russian_score": ru_score, "vram_gb": vram,
                        "score": round(score, 1), "sec": round(time.time() - t0, 1)})
        except Exception as exc:  # noqa: BLE001
            out.append({"model": name, "error": str(exc)})
    return out


def bench_hardware():
    gpu = {"name": "нет NVIDIA", "vram_mb": 0}
    try:
        raw = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.strip().splitlines()
        if raw:
            name, mb = [x.strip() for x in raw[0].split(",")]
            gpu = {"name": name, "vram_mb": int(float(mb))}
    except Exception:
        pass
    try:
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MS(); m.dwLength = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        ram = round(m.ullTotalPhys / 1024**3, 1)
    except Exception:
        ram = 0
    try:
        free = round(shutil.disk_usage(str(DATA_DIR)).free / 1024**3, 1)
    except Exception:
        free = 0
    return {"gpu": gpu, "ram_gb": ram, "disk_free_gb": free}


def bench_plan(vram_mb):
    if vram_mb >= 30000:
        return ["gemma4:26b", "qwen2.5:32b", "qwen2.5-coder:32b", "qwen2.5:3b"]
    if vram_mb >= 20000:
        return ["gemma4:26b", "qwen2.5:32b", "qwen2.5-coder:14b", "qwen2.5:3b"]
    if vram_mb >= 14000:
        return ["gemma4:12b", "qwen2.5:14b", "qwen2.5-coder:14b", "qwen2.5:3b"]
    if vram_mb >= 10000:
        return ["gemma4:12b", "qwen2.5:7b", "qwen2.5-coder:7b", "qwen2.5:3b"]
    return ["gemma4:4b", "qwen2.5:3b", "qwen2.5-coder:3b", "qwen2.5:3b"]


def health() -> dict:
    cfg = get_config()
    out = {"app": APP_VERSION, "ts": int(time.time()), "ollama": {"ok": False}, "comfy": comfy_state()}
    try:
        ver = http_json(ollama_url("/api/version"), None, 2)
        tags = http_json(ollama_url("/api/tags"), None, 2).get("models") or []
        ps = http_json(ollama_url("/api/ps"), None, 2).get("models") or []
        out["ollama"] = {
            "ok": True,
            "version": ver.get("version"),
            "url": cfg["ollama"],
            "models": [{"name": m.get("name"), "size": m.get("size")} for m in tags],
            "loaded": [{"name": m.get("name") or m.get("model"),
                        "vram": m.get("size_vram") or 0,
                        "total": m.get("size") or 0} for m in ps],
        }
    except Exception as exc:  # noqa: BLE001
        out["ollama"]["error"] = str(exc)
    return out


# --------------------------------------------------------------------------
# Самопроверка
# --------------------------------------------------------------------------
def selftest() -> int:
    ok = 0
    bad = 0
    warn = 0

    def mark(kind: str, name: str, detail: str = ""):
        nonlocal ok, bad, warn
        icon = {"ok": "[ OK ]", "fail": "[FAIL]", "warn": "[WARN]"}[kind]
        print(f"  {icon} {name:<46}{detail}")
        if kind == "ok":
            ok += 1
        elif kind == "fail":
            bad += 1
        else:
            warn += 1

    print(f"LocalHub {APP_VERSION} — самопроверка\n")

    print("1. Файлы")
    for rel in ("ui/index.html", "ui/app.css", "ui/app.js"):
        mark("ok" if (BASE / rel).is_file() else "fail", rel, "" if (BASE / rel).is_file() else "нет файла")
    for folder in (RUNS_DIR, IMG_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    mark("ok", "data\\runs, data\\images", "на месте")

    print("\n2. Ollama")
    cfg = get_config()
    h = health()
    if not h["ollama"]["ok"]:
        mark("fail", "Ollama отвечает", h["ollama"].get("error", ""))
        print("\nбез Ollama дальше проверять нечего")
        return 1
    names = [m["name"] for m in h["ollama"]["models"]]
    mark("ok", "Ollama отвечает", f"v{h['ollama']['version']}, моделей {len(names)}")

    test_model = cfg["defaults"]["model"] if cfg["defaults"]["model"] in names else (names[0] if names else "")
    def _norm(name: str) -> str:
        return name[:-7] if name.endswith(":latest") else name
    names_norm = {_norm(n) for n in names}
    default_missing = _norm(cfg["defaults"]["model"]) not in names_norm
    optional_missing = [m["id"] for m in cfg["models"]
                        if _norm(m["id"]) not in names_norm
                        and _norm(m["id"]) != _norm(cfg["defaults"]["model"])]
    if default_missing:
        mark("warn", "модель по умолчанию на месте", "нет: " + cfg["defaults"]["model"])
    elif optional_missing:
        mark("ok", "модель по умолчанию на месте", "опционально нет: " + ", ".join(optional_missing))
    else:
        mark("ok", "модель по умолчанию на месте", "все " + str(len(cfg["models"])))

    if test_model:
        t0 = time.time()
        try:
            res = http_json(ollama_url("/api/chat"), {
                "model": test_model, "stream": False, "think": False,
                "messages": [{"role": "user", "content": "Ответь одним словом: работает"}],
                "options": {"num_ctx": 2048, "num_predict": 24, "temperature": 0.1},
            }, 300)
            text = ((res.get("message") or {}).get("content") or "").strip()
            ev = res.get("eval_count") or 0
            ed = res.get("eval_duration") or 1
            mark("ok" if text else "fail", f"генерация ({test_model})",
                 f"{ev} ток., {ev / (ed / 1e9):.1f} tok/s, {time.time() - t0:.1f} с")
        except Exception as exc:  # noqa: BLE001
            mark("fail", f"генерация ({test_model})", str(exc)[:80])

        deltas = 0
        try:
            payload = {"model": test_model, "stream": True, "think": False,
                       "messages": [{"role": "user", "content": "Считай до пяти."}],
                       "options": {"num_ctx": 2048, "num_predict": 40}}
            req = urllib.request.Request(ollama_url("/api/chat"),
                                         data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=300) as resp:
                for raw in resp:
                    if raw.strip():
                        obj = json.loads(raw)
                        if (obj.get("message") or {}).get("content"):
                            deltas += 1
        except Exception as exc:  # noqa: BLE001
            mark("fail", "потоковая выдача", str(exc)[:80])
        else:
            mark("ok" if deltas > 1 else "fail", "потоковая выдача", f"{deltas} порций")

    print("\n3. ComfyUI (картинки)")
    c = h["comfy"]
    if c["ok"]:
        mark("ok", "ComfyUI отвечает", f"v{c['version']}")
        if c["error"]:
            mark("warn", "чекпоинты", c["error"][:70])
        else:
            mark("ok", "чекпоинты", f"{len(c['ckpts'])}: {', '.join(c['ckpts'][:3])}")
    else:
        mark("warn", "ComfyUI", c["error"] or "не отвечает")

    print("\n4. Запись файлов")
    try:
        probe = RUNS_DIR / "_selftest.md"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        mark("ok", "data\\runs доступна для записи")
    except Exception as exc:  # noqa: BLE001
        mark("fail", "data\\runs доступна для записи", str(exc)[:80])

    print("\n5. Расписание задач")
    now = datetime(2026, 11, 4, 10, 0, 0)

    def due(task, last):
        st = {"t": {"last_run": last}} if last else {}
        return task_due(task, st, now)

    daily = {"id": "t", "enabled": True, "schedule": {"kind": "daily", "time": "09:00"}}
    every = {"id": "t", "enabled": True, "schedule": {"kind": "every", "minutes": 60}}
    checks = [
        ("ежедневно 09:00, ещё не запускалась", due(daily, None), True),
        ("ежедневно 09:00, запуск сегодня", due(daily, "2026-11-04T09:01:00"), False),
        ("ежедневно 09:00, запуск вчера", due(daily, "2026-11-03T09:01:00"), True),
        ("каждые 60 мин, 30 минут назад", due(every, "2026-11-04T09:30:00"), False),
        ("каждые 60 мин, 90 минут назад", due(every, "2026-11-04T08:30:00"), True),
        ("разовая задача сама не срабатывает", task_due({"id": "t", "enabled": True, "schedule": {"kind": "manual"}}, {}, now), False),
        ("выключенная задача", task_due({**daily, "enabled": False}, {}, now), False),
    ]
    for label, got, want in checks:
        mark("ok" if got == want else "fail", label, f"{got}")
    try:
        (REPORTS_DIR).mkdir(parents=True, exist_ok=True)
        mark("ok", "data\\reports доступна", str(len(list(REPORTS_DIR.glob("*.md")))) + " отчётов")
    except Exception as exc:  # noqa: BLE001
        mark("fail", "data\\reports доступна", str(exc)[:60])

    print()
    if bad:
        print(f"ОШИБКИ: {bad}, предупреждений: {warn}. Сервер поднимется, но не всё работает.")
        return 1
    print(f"всё в порядке: {ok} проверок, предупреждений: {warn}")
    return 0


# --------------------------------------------------------------------------
def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    ap = argparse.ArgumentParser(description="LocalHub — локальный мост к моделям")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--open", action="store_true", help="открыть браузер (только для отладки)")
    ap.add_argument("--no-open", action="store_true", help="совместимость: браузер не открывается")
    ap.add_argument("--selftest", action="store_true", help="прогнать проверки и выйти")
    ap.add_argument("--tool", default=None, help="выполнить инструмент из tools\\ и выйти (например: vps_audit)")
    args, extra = ap.parse_known_args()
    if args.open and args.no_open:
        ap.error("--open и --no-open взаимоисключающие")

    if args.tool:
        tool_path = TOOLS_DIR / f"{args.tool}.py"
        if not tool_path.is_file():
            print(f"нет инструмента: {tool_path}")
            return 1
        import runpy
        sys.argv = [str(tool_path)] + list(extra)
        runpy.run_path(str(tool_path), run_name="__main__")
        return 0

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    if args.selftest:
        return selftest()

    cfg = get_config()
    if not CONFIG_PATH.exists():
        # Первый запуск: рядом со скриптом появляется человекочитаемый конфиг,
        # который можно править блокнотом — модели, промты, порт.
        save_config(cfg)
    port = args.port or int(cfg.get("port") or 8790)
    if not (UI_DIR / "index.html").is_file():
        log("нет ui\\index.html — запускать нечего")
        return 1

    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        log(f"порт {port} занят: {exc}. Укажи другой: python server.py --port {port + 1}")
        return 1
    httpd.daemon_threads = True

    url = f"http://127.0.0.1:{port}/"
    print(f"LocalHub {APP_VERSION} — {url}")
    print(f"  конфиг:  {CONFIG_PATH}")
    print(f"  прогоны: {RUNS_DIR}")
    print("  остановить: Ctrl+C\n")
    h = health()
    if h["ollama"]["ok"]:
        print(f"  Ollama: {h['ollama']['version']}, моделей {len(h['ollama']['models'])}")
    else:
        print(f"  Ollama: НЕ ОТВЕЧАЕТ — {h['ollama'].get('error')}")
    if h["comfy"]["ok"] and not h["comfy"]["error"]:
        print(f"  ComfyUI: {h['comfy']['version']}, чекпоинтов {len(h['comfy']['ckpts'])}")
    elif h["comfy"]["ok"]:
        print(f"  ComfyUI: работает, но картинки не выйдут — {h['comfy']['error']}")
    else:
        print("  ComfyUI: не запущен (вкладка «Картинки» будет недоступна)")
    print()

    if args.open and not args.no_open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    threading.Thread(target=scheduler_loop, daemon=True, name="scheduler").start()

    # ComfyUI поднимаем сразу при старте, а не при первом запросе картинки:
    # иначе статус в шапке висит «выключен», пока не нажмёшь «Нарисовать».
    if (cfg.get("comfy_cmd") or "").strip():
        def _boot_comfy() -> None:
            err = ensure_comfy()
            if err:
                log("ComfyUI не запустился:", err)
            else:
                log("ComfyUI готов к работе")
        threading.Thread(target=_boot_comfy, daemon=True, name="comfy-boot").start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nостановлен")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
