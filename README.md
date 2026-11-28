# 🌊 OmniSound Ultra v1.0

**OmniSound Ultra** — лёгкий и быстрый десктопный музыкальный плеер для Windows, объединяющий стриминг через прямой движок SoundCloud API v2 и локальную медиатеку в одном кастомизируемом интерфейсе. Без рекламы, без подписок, без цензуры и без обязательных аккаунтов.

![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows)
![Version](https://img.shields.io/badge/Release-v1.0-1DB954?style=flat-square)
![Stack](https://img.shields.io/badge/Stack-Python%20%7C%20FastAPI%20%7C%20Web%20Audio%20API-FF5500?style=flat-square)

---

## ⚡ Чем OmniSound Ultra лучше Spotify и YouTube Music

| Возможность | OmniSound Ultra | Spotify | YouTube Music |
| :--- | :---: | :---: | :---: |
| **Полностью бесплатно и без рекламы** | ✅ | ❌ (подписка) | ❌ (подписка) |
| **Не нужен аккаунт и привязка карт** | ✅ | ❌ | ❌ |
| **Режим 18+ без цензуры (андеграунд, ремиксы, бутлеги)** | ✅ | ⚠️ Режут треки | ⚠️ Блокировки / антибот |
| **Встроенные FX: Slowed + Reverb, Nightcore, Spatial** | ✅ | ❌ | ❌ |
| **10-полосный эквалайзер + подавление вокала (Sing)** | ✅ | ⚠️ Базовый | ❌ |
| **Тексты песен + гитарные аккорды/табы со схемами** | ✅ | ⚠️ Только текст | ⚠️ Только текст |
| **Видео-фоны (`.mp4`/`.webm`) и 4 стиля интерфейса** | ✅ | ❌ | ❌ |
| **Работа с VPN/прокси и напрямую в один клик** | ✅ | ❌ (гео-блок) | ❌ (гео-блок) |
| **Вся медиатека хранится локально у тебя на ПК (SQLite)** | ✅ | ❌ | ❌ |

---

## 🔥 Главные фишки

### 🎧 Движок и звук (Dual-Deck Web Audio API)
- **Мгновенный запуск треков:** прямой SoundCloud API v2 с Keep-Alive пулом, фоновой предзагрузкой следующего трека (Prefetch) и сборкой HLS-потоков в памяти для точной длительности и моментальной перемотки.
- **Плавный Crossfade (0–12 сек):** две независимые аудио-деки сводят треки без пауз.
- **10-полосный эквалайзер:** пресеты (`Flat`, `Bass Boost`, `Phonk/808`, `Rock/Metal`, `Vocal`) и ручная настройка каждой полосы.
- **Аудио-эффекты в реальном времени:** `Slowed + Reverb`, `Nightcore`, `Spatial Audio`, нормализация громкости и ползунок подавления вокала (`Apple Sing`).

### 🧭 Умная навигация и медиатека
- **Карточки артистов и релизов:** 5 популярных треков (+ раскрытие списка), блок «Тебе понравилось» по конкретному исполнителю, альбомы, EP/синглы и похожие артисты.
- **Моя волна:** бесконечный поток на базе твоих лайков, подписок и рекомендаций с аудио-реактивным визуализатором.
- **Универсальный импорт:** переноси треки и плейлисты по ссылкам из **SoundCloud** и **Spotify**, простым текстовым списком (`Исполнитель - Название`) или добавляй локальные `MP3 / FLAC / WAV`.
- **Локальная статистика (Wrapped):** подсчёт прослушиваний, топ треков, топ артистов и история прослушивания.

### 🎸 Для музыкантов и караоке
- **Синхронизированные тексты:** караоке-подсветка с перемоткой по клику на строчку (LRCLIB) и полноэкранный режим.
- **Вкладка «Аккорды / Табы»:** быстрый поиск на Songsterr, AmDm и Ultimate Guitar, свой редактор аккордов с автоматической отрисовкой аппликатур грифа (SVG), транспонированием (±½ тона) и автоскроллом.

### 🎨 Кастомизация под себя
- **4 встроенных стиля площадки:** Spotify, Apple Music, Яндекс Музыка и SoundCloud.
- **Живые фоны:** ставь на фон любое `.mp4` / `.webm` видео или картинку, регулируй размытие стекла (`blur`), яркость фона, плотность панелей и свой акцентный цвет.
- **Сезонный режим:** отключаемое новогоднее оформление (снег + гирлянда) и встроенный таймер сна.

---

## 📥 Установка (Windows)

### Вариант 1: Готовый установщик (рекомендуется)
1. Перейди во вкладку **[Releases](https://github.com/dhdudheudhejed-coder/OmniSound-Ultra-/releases)** и скачай `OmniSoundUltra_v1.0_Setup.exe`.
2. Запусти установщик — программа установится в `%LocalAppData%\OmniSoundUltra` и создаст аккуратный ярлык на рабочем столе без лишних файлов рядом.
3. Запусти **OmniSound Ultra** и пользуйся.

### Вариант 2: Запуск из исходников
Требуется **Python 3.10+**:

```bash
git clone [https://github.com/dhdudheudhejed-coder/OmniSound-Ultra-.git](https://github.com/dhdudheudhejed-coder/OmniSound-Ultra-.git)
cd OmniSound-Ultra-
pip install fastapi uvicorn httpx python-dotenv pydantic pywebview yt-dlp
python main.py
```

Для запуска в обычном браузере вместо встроенного окна:
```bash
python main.py --browser
```

---

## 🛠 Сборка собственного `.exe`

```bash
pip install pyinstaller pillow
python -m PyInstaller --clean --noconsole --onefile --icon=icon.ico --name "OmniSoundUltra_v1.0" --add-data "web;web" --collect-submodules uvicorn --collect-submodules anyio main.py
```

---

## ⌨️ Горячие клавиши

- `Space` — пауза / воспроизведение
- `←` / `→` — перемотка на 5 секунд назад / вперёд
- `Esc` — закрыть полноэкранный режим или модальное окно

---

## 🧱 Технологии
- **Backend:** Python, FastAPI, Uvicorn, HTTPX (async connection pool), SQLite, yt-dlp (fallback)
- **Frontend:** HTML5, Tailwind CSS, Lucide Icons, Web Audio API (Dual-Deck + Convolver + BiquadFilter EQ)
- **Desktop Wrapper & Packaging:** pywebview (Edge WebView2), PyInstaller, Inno Setup

---

**Автор:** [dhdudheudhejed-coder](https://github.com/dhdudheudhejed-coder)
