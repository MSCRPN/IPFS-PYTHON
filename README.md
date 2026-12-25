# Упрощённое IPFS-хранилище на Python

Учебный проект: **мини-IPFS**, который хранит файлы и ищет их по содержимому (CID), а не по имени.
Файл режется на чанки, для каждого чанка считается SHA-256, манифест хранит упорядоченный
список CID чанков и имеет собственный CID. Две ноды реплицируют данные по HTTP, а новую
реплику находят автоматически.

Выполнены **оба дополнительных задания**:

1. чанки и манифесты хранятся в **PostgreSQL**;
2. ноды **сами обнаруживают** новую реплику через heartbeat-реестр и передают ей уже
   загруженные данные.

Стек: Python 3.12, FastAPI, PostgreSQL 16, Docker Compose. P2P-протокол не используется —
только HTTP.

## Архитектура

| Сервис | Адрес на хосте | Назначение |
|---|---|---|
| `node1` | <http://localhost:8081> | первая нода мини-IPFS |
| `node2` | <http://localhost:8082> | вторая нода мини-IPFS |
| `uploader` | <http://localhost:8083> | сам генерирует PNG и загружает его на `node1` |
| `node3` (профиль `extra`) | <http://localhost:8084> | третья реплика для демонстрации автообнаружения |
| `postgres` | снаружи не опубликован | общая БД; у каждой ноды свои строки (`node_id`) |

Внутри контейнеров все сервисы слушают порт `8080`. Swagger документация:

- нода 1 — <http://localhost:8081/docs>;
- нода 2 — <http://localhost:8082/docs>;
- uploader — <http://localhost:8083/docs>.

```text
                 PUT /files (multipart)
  uploader :8083 ───────────────────────▶ node1 :8081 ──── push блоков и манифеста ───▶ node2 :8082
                                              │                                            │
                                              └──────────── postgres: blocks, manifests ──┘
                                                                  nodes (реестр реплик)
```

После загрузки нода **сама отправляет** чанки и манифест всем известным соседям (push).
Если при скачивании нужного блока или манифеста нет локально, нода запрашивает его у
соседей, проверяет SHA-256 и сохраняет у себя (pull).

## Запуск

Требования: Docker Desktop (Docker Engine + Docker Compose v2). Для локального запуска
тестов — Python 3.12.

```bash
docker compose up -d --build
docker compose ps
```

Через несколько секунд все контейнеры станут `healthy`. Проверить состояние ноды:

```bash
curl http://localhost:8081/health
```

Остановить проект, **сохранив данные** в volume `pgdata`:

```bash
docker compose down
```

Удалить контейнеры **и все данные** (чанки, манифесты, реестр):

```bash
docker compose down -v
```

## Проверка вручную

Ниже примеры для `curl` (в Windows PowerShell используйте `curl.exe`).

### 1. Uploader сам генерирует картинку и загружает её

```bash
curl -X POST "http://localhost:8083/generate?seed=42"
```

В ответе будет `cid`, `filename`, `size`, а также `replication` — кому удалось отправить
реплику. Скачать файл с обеих нод и сравнить:

```bash
curl -o from_node1.png http://localhost:8081/files/<CID>
curl -o from_node2.png http://localhost:8082/files/<CID>
```

`<CID>` — значение поля `cid` из ответа. Файлы должны совпасть побайтно.

### 2. Загрузить свой файл и получить манифест

```bash
curl -X PUT -F "file=@README.md" http://localhost:8081/files
curl http://localhost:8081/manifests/<CID>
curl http://localhost:8081/blocks/<CID_ЧАНКА> -o block.bin
```

Ответ `PUT /files`:

```json
{
  "cid": "65ab8a...3873d7",
  "filename": "README.md",
  "size": 600000,
  "chunks": 3,
  "chunk_size": 262144,
  "replication": {"http://node2:8080": true}
}
```

### 3. Главный сценарий ТЗ: репликация после остановки ноды 1

```bash
curl -X PUT -F "file=@README.md" http://localhost:8081/files     # 1) загрузили на node1, получили CID
docker compose stop node1                                        # 2) остановили node1
curl -o copy.md http://localhost:8082/files/<CID>                # 3) скачали с node2
```

`copy.md` должен совпасть с исходным `README.md` (в PowerShell: `Get-FileHash copy.md`,
`Get-FileHash README.md`). Вернуть ноду 1:

```bash
docker compose start node1
```

### 4. Доп. задание №2: новая реплика обнаруживается сама

```bash
docker compose --profile extra up -d node3
curl http://localhost:8081/peers        # в списке появится http://node3:8080
curl http://localhost:8084/health       # у node3 уже есть манифесты/блоки, которые были загружены ранее
curl -o from_node3.png http://localhost:8084/files/<CID>
```

`node3` **не имеет** переменной `IPFS_PEER`: она находит `node1`/`node2` только через
реестр в PostgreSQL. Уже загруженные файлы она получает после обнаружения, а новые
загрузки на `node1` реплицируются на неё сразу. Убрать третью ноду:

```bash
docker compose --profile extra stop node3
```

## API ноды

| Метод | Путь | Описание |
|---|---|---|
| `PUT` | `/files` | Загрузить файл (`multipart/form-data`, поле `file`): порезать на чанки, сохранить и разослать репликам. Возвращает `cid` манифеста |
| `GET` | `/files/{cid}` | Собрать файл из чанков и отдать; недостающее подтягивается у соседей |
| `GET` | `/manifests/{cid}` | Вернуть JSON-манифест |
| `GET` | `/blocks/{cid}` | Вернуть один блок (чанк); при отсутствии — запросить у соседей и сохранить |
| `PUT` | `/blocks/{cid}` | Принять блок от другой ноды (проверяет SHA-256) — служебный |
| `PUT` | `/manifests/{cid}` | Принять манифест от другой ноды — служебный |
| `GET` | `/peers` | Список известных живых соседей |
| `GET` | `/health` | Статус, соседи, счётчики блоков и манифестов |
| `GET` | `/docs`, `/openapi.json` | Swagger UI и OpenAPI-схема |

### API uploader

| Метод | Путь | Описание |
|---|---|---|
| `POST` | `/generate?seed=42&width=256&height=256` | Сгенерировать PNG (Pillow) и загрузить на `node1`. `seed`, `width`, `height` — необязательные |
| `GET` | `/health` | Проверка сервиса |
| `GET` | `/docs` | Swagger UI |

## Формат манифеста и CID

```json
{
  "version": 1,
  "chunk_size": 262144,
  "size": 600000,
  "chunks": [
    "4486667e...cdc189",
    "bfc8c5e1...5de555",
    "91e4e353...3193db"
  ]
}
```

- **CID блока** — SHA-256 содержимого чанка в hex (64 символа).
- **CID манифеста** — SHA-256 его канонического JSON: ключи отсортированы, пробелов нет,
  UTF-8. Поэтому одинаковый манифест всегда даёт один CID.
- Имя файла и MIME-тип в манифест **не входят** (хранятся отдельно в БД): одинаковые
  байты под разными именами дают один CID.
- Размер чанка по умолчанию 256 КиБ (`CHUNK_SIZE=262144`), последний чанк может быть короче.
  Пустой файл — это `size: 0` и пустой список `chunks`.
- При сборке файла проверяется: количество чанков, SHA-256 каждого чанка и итоговый размер.
  Любое несовпадение — ошибка, а не «тихо собранный мусор».

## Как работают репликация и обнаружение

1. **Push при загрузке.** После `PUT /files` нода сохраняет блоки и манифест в PostgreSQL под
   своим `node_id` и отправляет их всем известным соседям (`PUT /blocks/{cid}`,
   `PUT /manifests/{cid}`). Поэтому в сценарии ТЗ файл уже лежит на `node2`, когда `node1`
   останавливают.
2. **Pull при чтении.** Если блока или манифеста нет локально, `GET /blocks/{cid}`,
   `GET /manifests/{cid}` или `GET /files/{cid}` запрашивает их у соседей по очереди,
   проверяет SHA-256 (и CID манифеста), сохраняет копию у себя и только потом отдаёт.
   Удалённый чанк без проверки не принимается.
3. **Реестр реплик.** Таблица `nodes(node_id, url, last_seen)`. Каждая нода раз в 2 секунды
   обновляет `last_seen` (heartbeat). Соседи — это живые записи (heartbeat не старше 10 секунд)
   плюс адреса из `IPFS_PEER`. Выключенная нода через TTL перестаёт считаться живой.
4. **Новая реплика.** `node3` при старте просто регистрируется в реестре. `node1`/`node2`
   замечают нового соседа и **досылают ему все свои манифесты и блоки**; новые загрузки
   уходят на него сразу. Так работает доп. задание №2 — без `IPFS_PEER` и без ручной настройки.
5. **Хранение.** PostgreSQL, таблицы:
   - `blocks(node_id, cid, data BYTEA)` — чанки;
   - `manifests(node_id, cid, body JSONB, filename, content_type)` — манифесты и метаданные;
   - `nodes(node_id, url, last_seen)` — реестр реплик.

   У каждой ноды свои строки (`node_id`), поэтому один сервер БД обслуживает обе реплики.
   Данные лежат в volume `pgdata` и переживают `docker stop`, `docker restart` и
   `docker compose down` (но не `down -v`).

## Тесты

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

pytest -v                        # все тесты: 52 юнит + 3 интеграционных
pytest -m "not integration" -q   # только быстрые юнит-тесты, Docker не нужен
pytest -m integration -v         # только интеграционные
```

Если PowerShell не даёт запустить `Activate.ps1` (`PSSecurityException`), либо выполните
один раз `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, либо запускайте без активации:
`.venv\Scripts\python.exe -m pytest -v`.

**Юнит-тесты** (`tests/test_core.py`, 52 теста) — не требуют Docker:

- разбиение на чанки: размеры, пустой файл, точное кратное размеру чанка, последний короткий чанк;
- CID: совпадение с SHA-256, стабильность, изменение от одного байта, проверка формата;
- манифест: структура, канонический JSON, независимость CID от порядка ключей, валидация;
- сборка из манифеста: round-trip для разных размеров, обнаружение порчи чанка, перестановки,
  неверного количества и неверного размера;
- полный цикл в памяти: две «ноды» с одинаковым CID отдают одинаковые данные.

**Интеграционные тесты** (`tests/test_integration.py`, 3 теста) — сами поднимают
отдельный стек через `docker compose` (проект `ipfs-coursework-it`, порты **18081–18084**),
поэтому не конфликтуют с запущенным вручную стеком на 8081–8083. Нужен работающий Docker Desktop.

1. `test_uploader_generates_png_and_uploads_it` — uploader сам генерирует PNG, загружает, обе ноды отдают одинаковые байты;
2. `test_replication_survives_node1_stop_and_node2_restart` — **главный сценарий ТЗ**:
   загрузка на `node1` → `docker stop node1` → скачивание с `node2` → байты совпали →
   перезапуск `node2` → файл по-прежнему доступен (PostgreSQL пережил перезапуск);
3. `test_new_replica_is_discovered_and_receives_existing_data` — **доп. задание №2**:
   `node3` без `IPFS_PEER` сама находится, получает уже загруженные данные и новые загрузки.

При первом запуске тест собирает образ и поднимает контейнеры, поэтому идёт около 1,5 минут.
По окончании он удаляет только свой проект и свой volume. Если Docker не запущен,
интеграционные тесты пропускаются (`52 passed, 3 skipped`).
Если `pytest` пишет, что Docker недоступен, хотя `docker info` в терминале работает,
запустите тесты системным Python 3.12 (`py -3.12 -m pytest -v`).

Тесты запускались на Python 3.12.10, Docker Desktop 29.10.2, Docker Compose v5.8.1:
**55 passed**.

## Переменные окружения

| Переменная | Сервис | По умолчанию | Назначение |
|---|---|---|---|
| `DATABASE_URL` | node | `postgresql://ipfs:ipfs@postgres:5432/ipfs` | подключение к PostgreSQL |
| `NODE_ID` | node | `node1` | идентификатор реплики (изоляция строк в БД) |
| `NODE_URL` | node | `http://localhost:8080` | внутренний адрес ноды (для реестра и обмена) |
| `IPFS_PEER` | node | пусто | адрес(а) соседей через запятую; у `node3` не задан |
| `CHUNK_SIZE` | node | `262144` | размер чанка в байтах |
| `HEARTBEAT_INTERVAL` | node | `2` | как часто нода отмечается в реестре, сек |
| `PEER_TTL` | node | `10` | сколько секунд сосед считается живым после heartbeat |
| `NODE_URL` | uploader | `http://localhost:8081` | внутренний адрес ноды для загрузки |
| `NODE_PUBLIC_URL` | uploader | = `NODE_URL` | адрес ноды для ссылок в ответе |
| `NODE1_PORT`, `NODE2_PORT`, `NODE3_PORT`, `UPLOADER_PORT` | compose | 8081, 8082, 8084, 8083 | порты на хосте |

## Структура проекта

```text
ipfs-coursework/
├── docker-compose.yml        # postgres, node1, node2, node3 (профиль extra), uploader
├── Dockerfile                # общий образ для node и uploader
├── requirements.txt          # зависимости с точными версиями
├── pytest.ini                # маркер integration
├── README.md
├── ipfs_node/
│   ├── core.py               # чанкование, CID, манифест, сборка — без внешних зависимостей
│   ├── storage.py            # PostgreSQL: blocks, manifests, nodes (реестр)
│   └── main.py               # FastAPI: ручки, push/pull-репликация, heartbeat-обнаружение
├── uploader/
│   └── main.py               # генерация PNG (Pillow) и загрузка на ноду
└── tests/
    ├── test_core.py          # 52 юнит-теста
    └── test_integration.py   # 3 интеграционных сценария (Docker)
```
