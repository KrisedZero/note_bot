# README — запуск Telegram-бота

Этот бот принимает:
- текст
- фото
- видео
- голосовые
- аудио
- файлы
- ссылки
- пересланные сообщения

Он сохраняет всё в папку `data`, делает экспорт для NotebookLM и умеет:
- `/file day`
- `/file week`
- `/file month`
- `/file export`
- `/keep`
- `/takedown`
- `/favorites`
- `/cleanup`

---

## 1) Что нужно установить

### Обязательно
- Python 3.11+  
- Git  
- FFmpeg  

### Желательно для полной функциональности
- `faster-whisper` — распознавание голоса и видео
- `easyocr` — OCR для картинок
- `PyMuPDF` или `pypdf` — чтение PDF
- `python-docx` — чтение DOCX
- `yt-dlp` — обработка YouTube-ссылок
- `ollama` — локальные краткие сводки, если включишь

---

## 2) Подготовка папки проекта

Распакуй проект, например сюда:

```text
D:\Downloads\tg_vault_bot
```

Внутри должен лежать файл бота, например:

```text
bot.py
```

Если у тебя файл называется иначе, проще переименовать его в `bot.py`.

---

## 3) Создай Telegram-бота

1. Открой Telegram
2. Найди `BotFather`
3. Напиши:

```text
/newbot
```

4. Придумай имя и username
5. Скопируй токен

---

## 4) Создай файл `.env`

В папке проекта создай файл `.env` и добавь туда:

```env
BOT_TOKEN=твой_токен_от_BotFather
LOCAL_TIMEZONE=Europe/Moscow

BASE_DIR=data
EXPORT_DIR=data/notebooklm
LOG_DIR=logs
TMP_DIR=tmp

MAX_AUTO_BYTES=100000000
MAX_AUTO_SECONDS=1200
KEEP_RAW_DAYS=14

ENABLE_OLLAMA=0
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=llama3.1:8b
OCR_LANGS=ru,en
WHISPER_MODEL=small
WHISPER_DEVICE=cpu
WHISPER_COMPUTE_TYPE=int8
```

Если не нужен локальный ИИ, оставь `ENABLE_OLLAMA=0`.

---

## 5) Установи зависимости

Открой PowerShell в папке проекта и выполни:

```powershell
python -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
pip install python-telegram-bot python-dotenv pillow yt-dlp faster-whisper easyocr pymupdf python-docx
```

Если `easyocr` или `faster-whisper` не нужны, можно их не ставить, но тогда часть функций не заработает.

---

## 6) Проверь FFmpeg

Проверь в PowerShell:

```powershell
ffmpeg -version
```

Если команда не находится, значит FFmpeg не установлен или не добавлен в PATH.

---

## 7) Запуск бота

В той же папке проекта:

```powershell
.venv\Scripts\activate
python bot.py
```

Если файл называется иначе, замени `bot.py` на своё имя.

Когда бот запустится, в консоли не должно быть ошибки про `BOT_TOKEN`.

---

## 8) Как бот хранит данные

После запуска бот создаёт папки:

```text
data/
  items/
  manifests/
  favorites/
  notebooklm/
  logs/
  tmp/
```

### Что где лежит
- `data/items/` — все сообщения и вложения
- `data/manifests/manifest.jsonl` — список всех записей
- `data/favorites/` — избранные
- `data/notebooklm/` — экспорт для NotebookLM
- `logs/` — логи
- `tmp/` — временные файлы

---

## 9) Команды бота

### Основные
- `/start`
- `/help`

### Экспорт
- `/file day current`
- `/file day 07.04.2026`
- `/file week current`
- `/file week 15.2026`
- `/file month current`
- `/file month 04.2026`
- `/file favorites`
- `/file export`

### Избранные
- `/keep` — ответом на сообщение добавить в избранные
- `/takedown` — ответом убрать из избранных
- `/favorites` — показать избранные

### Очистка
- `/cleanup` — вручную запустить очистку старых не-избранных записей

---

## 10) Как пользоваться `/keep`

1. Бот сохранил сообщение
2. Ответь на это сообщение командой:

```text
/keep
```

3. Сообщение попадёт в `favorites`

Чтобы снять:

```text
/takedown
```

тоже ответом на сообщение.

---

## 11) Что делает очистка

Бот сам удаляет старые не-избранные записи старше `KEEP_RAW_DAYS` дней.

Удаляется полностью:
- папка записи
- вложения
- служебные файлы

Остаётся:
- избранное
- экспорт
- manifest
- логи

Если хочешь проверить очистку быстрее, временно можно поставить в `.env`:

```env
KEEP_RAW_DAYS=0
```

После проверки верни обратно:

```env
KEEP_RAW_DAYS=14
```

---

## 12) Если что-то не работает

### Ошибка про токен
Проверь `.env` и строку:

```env
BOT_TOKEN=...
```

### Ошибка про FFmpeg
Установи FFmpeg и добавь в PATH.

### Ошибка про `faster-whisper`
Проверь, что пакет установлен:

```powershell
pip show faster-whisper
```

### Ошибка про OCR
Если картинки не распознаются, проверь:

```powershell
pip show easyocr
```

### Ошибка про PDF / DOCX
Проверь:

```powershell
pip show pymupdf
pip show python-docx
```

---

## 13) Быстрый тест

Отправь боту:
- обычный текст
- фото
- голосовое
- короткое видео
- ссылку на YouTube
- пересланный пост

После этого проверь:
- `data/notebooklm/`
- `data/items/`
- `data/favorites/`

---

## 14) Рекомендуемый способ запуска на Windows

Создай `start_bot.bat` в папке проекта:

```bat
@echo off
cd /d %~dp0
call .venv\Scripts\activate
python bot.py
pause
```

Потом запускай бота двойным кликом по `start_bot.bat`.

---

## 15) Если хочешь перенести на хостинг

Сохрани:
- `bot.py`
- `.env`
- `requirements.txt`

И на сервере запускай так же:

```bash
python bot.py
```

Для постоянной работы лучше использовать:
- Oracle Cloud Always Free
- GCP e2-micro Always Free
- FPS.ms
- JustRunMy.App

---

## 16) Минимальный `requirements.txt`

Если нужен файл зависимостей, используй:

```txt
python-telegram-bot
python-dotenv
pillow
yt-dlp
faster-whisper
easyocr
pymupdf
python-docx
```

---

## 17) Коротко

1. Установи Python, Git, FFmpeg  
2. Создай `.env`  
3. Поставь зависимости  
4. Запусти:

```powershell
python bot.py
```

---

Если хочешь, можно ещё сделать второй файл:
- `README_short.md` — совсем короткая версия
- `requirements.txt` — готовый список зависимостей
- `start_bot.bat` — запуск в один клик
