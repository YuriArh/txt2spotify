# txt2spotify

Переносит треки из текстового файла в аккаунт Spotify: создаёт плейлист и/или добавляет треки в «Любимые».

Только стандартная библиотека Python 3.8+. `pip install` не нужен. Авторизация — OAuth Authorization Code + PKCE, достаточно Client ID (Client Secret не используется).

## Что понадобится

1. [Приложение на Spotify for Developers](https://developer.spotify.com/dashboard).
2. В настройках приложения — Redirect URI:

   `http://127.0.0.1:8888/callback`

3. Ваш аккаунт добавлен в **User Management** этого приложения.
4. Для записи в библиотеку и плейлисты у владельца приложения нужен Spotify Premium.

Client ID передаётся флагом `--client-id` или переменной окружения `SPOTIFY_CLIENT_ID`.

## Формат файла

Один трек на строку, исполнитель и название через `-`, `–`, `—`, `|` или табуляцию:

```
The Prodigy - Breathe
Fontaines D.C. - Starburster
```

Скрипт сам убирает нумерацию в начале (`1. `, `01) `) и длительность в конце (`3:45`). Строки с `#` и пустые строки пропускаются. Пример — `example.txt`.

Если в файле сначала название, а потом исполнитель:

```
python txt2spotify.py tracks.txt --client-id XXX --order title-artist
```

## Запуск

```bash
# новый приватный плейлист (имя — как у файла, без расширения)
python txt2spotify.py tracks.txt --client-id XXX

# своё имя плейлиста, публичный
python txt2spotify.py tracks.txt --client-id XXX --playlist "Из Яндекса" --public

# в «Любимые треки» и в плейлист
python txt2spotify.py tracks.txt --client-id XXX --like

# только в «Любимые», без плейлиста
python txt2spotify.py tracks.txt --client-id XXX --like --no-playlist

# только поиск и отчёт, в аккаунт ничего не пишется
python txt2spotify.py tracks.txt --client-id XXX --dry-run
```

При первом запуске откроется браузер для входа в Spotify. Токен сохранится в `.spotify_token.json` и будет обновляться сам.

## Отчёты

Рядом с исходным файлом появятся:

| Файл | Содержимое |
| --- | --- |
| `<имя>_report.csv` | все строки: найдено / проверить / не найдено, артист и название в Spotify, оценка, URI |
| `<имя>_not_found.txt` | строки, которые не прошли порог совпадения |

Оценка `0.85` и выше помечается как точное совпадение, от `--min-score` (по умолчанию `0.70`) до `0.85` — как «проверить». Порог меняется флагом `--min-score`.

Повторный поиск тех же строк берётся из `.txt2spotify_cache.json`.

## Флаги

| Флаг | Назначение |
| --- | --- |
| `--client-id` | Client ID приложения (или `SPOTIFY_CLIENT_ID`) |
| `--redirect-uri` | должен совпадать с URI в приложении, по умолчанию `http://127.0.0.1:8888/callback` |
| `--playlist NAME` | имя нового плейлиста |
| `--public` | публичный плейлист |
| `--like` | добавить в «Любимые треки» |
| `--no-playlist` | не создавать плейлист (только вместе с `--like`) |
| `--order` | `artist-title` (по умолчанию) или `title-artist` |
| `--min-score` | порог совпадения от 0 до 1, по умолчанию `0.70` |
| `--keep-duplicates` | не убирать повторяющиеся треки |
| `--dry-run` | поиск и отчёт без записи в аккаунт |

## Что не коммитить

Токен, кэш поиска, ваши списки `*.txt` и отчёты прогонов в git не попадают (см. `.gitignore`). В репозитории остаются скрипт, этот README и `example.txt`.
