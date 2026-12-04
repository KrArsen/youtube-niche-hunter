# YouTube Niche Hunter — от Arkent

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-green.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Stdlib%20Only-brightgreen.svg)](#архитектура-и-конвейер)

> [English version (README.md)](README.md)

**YouTube Niche Hunter** — лёгкий open-source скилл для Claude Code под брендом **Arkent**. Он находит небольшие, быстро выстреливающие YouTube-каналы и повторяемые форматы контента, которые потенциально можно автоматизировать с помощью AI, кода или переиспользуемых пайплайнов — используя официальный YouTube Data API v3 и только стандартную библиотеку Python.

Без веб-приложения, без баз данных, без сторонних `pip`-зависимостей, без скрапинга и телеметрии.

---

## Возможности

- **Поиск скрытых AI- и код-каналов (v0.2.0)**: отдельный режим `/youtube-niche ai` ищет по реальным сюжетным архетипам (POV, 3D-анатомия, AI-истории с животными, тёмная история, процедурная физика), считает структурный отпечаток конвейера в Python (`title_template_score`, кучность длительности, плотность загрузок), отсекает кино-нарезки и влоги (`--exclude-clips-vlogs`), умеет раскручивать кластер похожих каналов от 1 найденного (`expand <channel>`) и скачивать превью только для Топ-5 за **0 квоты API** (`--fetch-thumbnails`).
- **Строгие детерминированные фильтры**: подписчики (включая свой диапазон), просмотры, возраст канала, дата публикации, количество видео, язык контента и breakout-метрики проверяются в Python до передачи в LLM. Строгие лимиты никогда не ослабляются молча, а скрытые подписчики никогда не приравниваются к нулю.
- **Отделение повторяемых форматов от случайных залетов**: недавние загрузки проверяются только у сильнейших кандидатов, чтобы различать повторяемый формат, единичный вирусный выброс (`single_viral_outlier`), ранний прорыв и крупный устоявшийся канал.
- **Прозрачный Opportunity Score (0–100)**: разделяет детерминированную часть (0–65: breakout 30, свежие результаты 20, повторяемость 15) и качественную оценку автоматизации LLM (0–35: потенциал автоматизации 25, низкая сложность производства 10) с честными метками уверенности.
- **Экономия токенов и API-квоты**: пакетные запросы по 50 ID за 1 юнит квоты, дедупликация каналов, локальный кэш и **перефильтрация сессии за 0 юнитов API** при уточняющих запросах.
- **Независимый Python-движок**: скрипт `youtube-niche/scripts/discover.py` работает автономно и может использоваться другими LLM-агентами или напрямую из терминала.
- **Русский язык по умолчанию**: при вызове `/youtube-niche` интерфейс работает на русском и автоматически подстраивается под язык пользователя.

---

## Установка

### Способ 1: Быстрая установка через Claude Code (для новичков)

Откройте Claude Code и напишите:

> **«Install the YouTube Niche Hunter skill from this GitHub repository: `https://github.com/KrArsen/youtube-niche-hunter`»**
> *(или: «Установи скилл YouTube Niche Hunter из этого GitHub-репозитория: `https://github.com/KrArsen/youtube-niche-hunter`»)*

Агент должен выполнить безопасную установку без прав администратора, без запуска непроверенных удалённых скриптов и без перезаписи чужих файлов:

1. **Скачать репозиторий** (например, через `git clone`).
2. **Проверить инструкции и код** (`youtube-niche/SKILL.md` и `youtube-niche/scripts/*.py`) перед запуском.
3. **Скопировать папки скиллов** (`youtube-niche/`, `youtube-code/`, `youtube-aivideo/`) в личную директорию скиллов Claude Code:
   - macOS / Linux: `~/.claude/skills/`
   - Windows: `%USERPROFILE%\.claude\skills\`
   *(Сразу появятся 3 слэш-команды: `/youtube-niche`, `/youtube-code` и `/youtube-aivideo`. Либо скопируйте в `<ваш-проект>/.claude/skills/` для одного проекта.)*
4. **Проверить наличие Python 3.10+** (`python3 --version` или `python --version`).
5. **Проверить настройку `YOUTUBE_API_KEY`** (не выводя сам ключ) и при необходимости показать инструкцию по получению ключа.
6. **Проверить установку** командой:
   ```bash
   python3 ~/.claude/skills/youtube-niche/scripts/discover.py check-setup
   ```
7. **Показать пользователю**, как вызывать `/youtube-niche`.

### Способ 2: Ручная установка

#### macOS / Linux
```bash
git clone https://github.com/KrArsen/youtube-niche-hunter.git youtube-niche-hunter
mkdir -p ~/.claude/skills
cp -R youtube-niche-hunter/youtube-niche youtube-niche-hunter/youtube-code youtube-niche-hunter/youtube-aivideo ~/.claude/skills/
python3 ~/.claude/skills/youtube-niche/scripts/discover.py check-setup
```

#### Windows (PowerShell)
```powershell
git clone https://github.com/KrArsen/youtube-niche-hunter.git youtube-niche-hunter
New-Item -ItemType Directory -Force "$env:USERPROFILE\.claude\skills" | Out-Null
Copy-Item -Recurse -Force .\youtube-niche-hunter\youtube-niche, .\youtube-niche-hunter\youtube-code, .\youtube-niche-hunter\youtube-aivideo "$env:USERPROFILE\.claude\skills\"
python "$env:USERPROFILE\.claude\skills\youtube-niche\scripts\discover.py" check-setup
```

---

## Настройка YouTube Data API v3

Скилл использует официальный бесплатный **YouTube Data API v3** (базовая дневная квота: **10 000 юнитов/день**).

1. Откройте [Google Cloud Console](https://console.cloud.google.com/) и создайте или выберите проект.
2. Перейдите в **APIs & Services → Library**, найдите **YouTube Data API v3** и нажмите **Enable**.
3. Перейдите в **APIs & Services → Credentials → Create Credentials → API key**.
4. *(Рекомендуется)* Ограничьте ключ только сервисом **YouTube Data API v3**.
5. Сохраните ключ в переменную окружения `YOUTUBE_API_KEY` (никогда не коммитьте ключи в Git):

```bash
# macOS / Linux (добавьте в ~/.zshrc или ~/.bashrc)
export YOUTUBE_API_KEY="ВАШ_API_КЛЮЧ"
```

```powershell
# Windows PowerShell (текущая сессия)
$env:YOUTUBE_API_KEY = "ВАШ_API_КЛЮЧ"

# Windows (постоянно для текущего пользователя)
setx YOUTUBE_API_KEY "ВАШ_API_КЛЮЧ"
```

Либо сохраните ключ вне репозитория в локальном файле конфигурации:
- macOS / Linux: `~/.config/youtube-niche-hunter/config.json`
- Windows: `%USERPROFILE%\.config\youtube-niche-hunter\config.json` (или `%APPDATA%\youtube-niche-hunter\config.json`)

```json
{
  "youtube_api_key": "ВАШ_API_КЛЮЧ"
}
```

Проверка настройки (с опциональной проверкой ключа за 1 юнит квоты):
```bash
python3 ~/.claude/skills/youtube-niche/scripts/discover.py check-setup --verify-api
```

*Если API-ключ отсутствует*: скилл покажет шаги получения ключа и, при желании пользователя, может выполнить ограниченный веб-поиск (если у LLM есть инструмент поиска), с явным предупреждением, что статистика будет неполной и неверифицированной.

---

## Примеры использования

### В Claude Code

```text
/youtube-niche                                    # Интерактивный мастер (с выбором: Код / Remotion / AI-видео)
/youtube-code                                     # Отдельная слэш-команда: 100% код (Remotion / Manim / Canvas)
/youtube-aivideo                                  # Отдельная слэш-команда: AI-видеогенерация (Veo / Kling / Sora)
/youtube-niche remotion --max-subs 20000          # Кинетические Shorts в стиле What If Verse / IFOLOGY
/youtube-niche code --max-subs 10000              # Процедурная физика, графики, Manim, квизы
/youtube-niche aivideo --max-subs 10000           # AI-гаджеты, умные дома для питомцев, 3D-анатомия, POV
/youtube-niche hybrid --max-subs 20000            # Гибрид: Remotion/FFmpeg + AI-визуал и озвучка
/youtube-niche analyze https://youtube.com/@handle
/youtube-niche expand https://youtube.com/@handle
/youtube-niche shorts --max-subs 5000 --min-views 1000000
```

Работают и запросы на естественном языке (лишние вопросы при этом пропускаются):

> «Найди YouTube Shorts каналы до 5 000 подписчиков, которые недавно набрали больше миллиона просмотров.»

Уточняющие запросы после поиска переиспользуют собранный пул локально (**0 юнитов API**):

- *«Теперь ищи каналы до 1000 подписчиков.»*
- *«Оставь только 3D-анимации.»*
- *«Увеличь минимальные просмотры до миллиона.»*
- *«Покажи только каналы, созданные за последние три месяца.»*
- *«Найди еще 10 похожих каналов.»* (догружает новые ротационные запросы и объединяет пул)

### Автономный запуск Python CLI

```bash
# Быстрый автоматический поиск Shorts (<= 5 000 подписчиков, >= 1M просмотров)
python youtube-niche/scripts/discover.py shorts --max-subs 5000 --min-views 1000000

# Поиск в конкретной нише с диапазоном подписчиков и языком
python youtube-niche/scripts/discover.py niche "physics simulation" --format shorts --min-subs 500 --max-subs 10000 --language en --depth standard --results 10

# Анализ конкретного канала (~3 юнита квоты)
python youtube-niche/scripts/discover.py analyze "https://www.youtube.com/@handle" --save-snapshot

# Перефильтрация прошлой сессии за 0 юнитов API
python youtube-niche/scripts/discover.py refilter --max-subs 1000 --channel-age-days 90

# Догрузка новых каналов по следующему блоку запросов
python youtube-niche/scripts/discover.py shorts --max-subs 5000 --extend-session --results 15
```

---

## Архитектура и конвейер

```text
youtube-niche-hunter/
├── README.md
├── README.ru.md
├── LICENSE
├── .gitignore
├── youtube-niche/
│   ├── SKILL.md                      # Компактные инструкции скилла для Claude Code
│   ├── scripts/
│   │   ├── discover.py               # Автономный CLI и 11-шаговый конвейер поиска
│   │   ├── youtube_api.py            # Клиент YouTube Data API v3 (stdlib) + контроль квот
│   │   ├── filters.py                # Строгие фильтры, округление подписчиков, язык и длительность
│   │   ├── scoring.py                # Breakout-метрики, детектор выбросов, скоринг 0–65
│   │   └── storage.py                # Локальный TTL-кэш, кэш сессии, опциональные снапшоты
│   └── references/
│       ├── discovery_queries.json    # 14 категорий + исследовательские запросы без привязки к AI
│       ├── filter_presets.json       # Пресеты доп. фильтров (подгружаются по запросу)
│       └── analysis_rules.md         # Рубрика анализа автоматизации и шаблон отчёта
└── tests/
    ├── fixtures/                     # Мок-ответы YouTube Data API v3
    ├── test_filters.py
    ├── test_scoring.py
    ├── test_api_and_cache.py
    └── test_discover_pipeline.py
```

---

## Расход квоты YouTube Data API

Официальная стоимость методов: `search.list` = **100 юнитов**, `videos.list` = **1 юнит**, `channels.list` = **1 юнит**, `playlistItems.list` = **1 юнит** (неуспешный запрос также стоит 1 юнит; базовый дневной лимит — **10 000 юнитов/день**, при этом для `search.list` в новых проектах действует базовый лимит 100 вызовов/день).

| Режим / глубина | Запросов `search.list` | Типичный расход квоты | Доля дневного лимита |
|---|---:|---:|---:|
| `quick` (по умолчанию) | ~5 | ~520–560 юнитов | ~5,5% |
| `standard` | ~15 | ~1 550–1 650 юнитов | ~16% |
| `deep` | ~30 | ~3 100–3 300 юнитов | ~32% |
| `analyze` (один канал) | 0 | **~3 юнита** | ~0,03% |
| `refilter` (уточнение фильтров) | 0 | **0 юнитов** | 0% |

Локальный TTL-кэш (6 часов) избавляет от повторных затрат квоты при итерации фильтров.

---

## Запуск тестов

Все автотесты работают на встроенном модуле `unittest` с локальными JSON-фикстурами (API-ключ и интернет не требуются):

```bash
python -m unittest discover -s tests -v
```

*(Мок-тесты проверяют фильтры, скоринг, кэш, квоты и обработку ошибок, но не заменяют живую проверку с реальным `YOUTUBE_API_KEY`.)*

---

## Известные ограничения

- **Определение Shorts**: в YouTube Data API v3 нет встроенного поля `isShort`. Shorts определяются по длительности `<= 180 сек` (с учётом лимита Shorts до 3 минут) и маркеру `#shorts` без проверки соотношения сторон; короткие горизонтальные клипы до 3 минут могут попадать в выборку.
- **Округлённые и скрытые подписчики**: YouTube округляет публичное `subscriberCount` вниз до 3 значащих цифр (например, `5 000` соответствует `5 000–5 009`). Скрытые подписчики (`hiddenSubscriberCount: true`) никогда не считаются нулём и исключаются при активном лимите подписчиков.
- **Количество видео канала**: `statistics.videoCount` включает публичные Shorts и длинные видео, но не учитывает скрытые и приватные ролики.
- **Средние просмотры в день ≠ текущая скорость набора**: `avg_views_per_day_since_pub` — это среднее за всё время с даты публикации, а не скорость прямо сейчас. Для замера реальной динамики используйте `--save-snapshot` между двумя запусками.
- **Возраст канала и смена ниши**: старый канал мог недавно сменить формат; движок помечает длинные паузы между загрузками как возможный пивот, но не выгружает всю многолетнюю историю канала.
- **Язык контента vs география**: язык видео (`defaultAudioLanguage` / `defaultLanguage` / эвристика письменности) отделён от страны канала (`country`); демография аудитории и доход (RPM) никогда не выдумываются.
- **Анализ автоматизации по метаданным**: если кадры и аудио ролика не просматривались напрямую, выводы об AI/код-автоматизации являются качественными гипотезами со сниженной уверенностью (`Средняя` или `Низкая`) и не доказывают метод производства автора.
- **Конкуренция и скоринг**: Opportunity Score (0–100) — это исследовательская эвристика, а не вероятность успеха или гарантия монетизации. Малое число найденных каналов в рамках квотного лимита не означает низкую конкуренцию на рынке.

---

## Лицензия

MIT License © 2026 **Arkent**. Подробнее в [LICENSE](LICENSE).
