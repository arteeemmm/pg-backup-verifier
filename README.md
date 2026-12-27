# Проверка резервных копий PostgreSQL в Docker

Скрипт `check_backups.py` по очереди восстанавливает дампы `pg_dump -Fc` во временных контейнерах `postgres:18-alpine`, сверяет число заказов и сумму каждого заказа с эталоном, пишет отчёт и удаляет контейнер после каждой проверки.

Потребуются Docker и Python 3.10+ (сторонние пакеты не нужны).

## Запуск на готовых копиях

В `dumps/` лежат эталон (`reference.json`) и три тестовых дампа: исправный (`good.dump`), обрезанный (`broken.dump`) и с удалённой позицией в заказе №43 (`missing_item.dump`).

```bash
python3 check_backups.py
```

Для Podman добавьте `--runtime podman`. Для этого набора ожидается код возврата `1` — две копии специально повреждены. Результат сохраняется в [reports/report.md](reports/report.md).

## Подготовка трёх копий

```bash
docker run -d --name pg-demo -e POSTGRES_PASSWORD=demo_local postgres:18-alpine
docker exec -e PGPASSWORD=demo_local pg-demo pg_isready -h 127.0.0.1 -U postgres -d postgres
docker exec -e PGPASSWORD=demo_local pg-demo createdb -U postgres shop
docker cp sql/seed.sql pg-demo:/tmp/seed.sql
docker exec -e PGPASSWORD=demo_local pg-demo psql -U postgres -d shop -v ON_ERROR_STOP=1 -f /tmp/seed.sql

# Эталон
mkdir -p dumps
docker exec -e PGPASSWORD=demo_local pg-demo psql -U postgres -d shop -At -F ',' -v ON_ERROR_STOP=1 \
  -c "SELECT o.id, COALESCE(SUM(oi.unit_price * oi.quantity), 0)::numeric(12,2)::text FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id GROUP BY o.id ORDER BY o.id;" \
| python3 -c '
import json, sys
totals = dict(line.strip().split(",", 1) for line in sys.stdin if line.strip())
print(json.dumps({"order_count": len(totals), "order_totals": totals}, ensure_ascii=False, indent=2))
' > dumps/reference.json

# 1. Исправная копия
docker exec -e PGPASSWORD=demo_local pg-demo pg_dump -U postgres -d shop -Fc -f /tmp/good.dump
docker cp pg-demo:/tmp/good.dump dumps/good.dump

# 2. Обрезанная копия (первая половина файла)
python3 -c 'from pathlib import Path; d = Path("dumps/good.dump").read_bytes(); Path("dumps/broken.dump").write_bytes(d[:len(d)//2])'

# 3. Копия с удалённой позицией в заказе №43
docker exec -e PGPASSWORD=demo_local pg-demo psql -U postgres -d shop -v ON_ERROR_STOP=1 \
  -c "DELETE FROM order_items WHERE id = (SELECT id FROM order_items WHERE order_id = 43 ORDER BY id DESC LIMIT 1);"
docker exec -e PGPASSWORD=demo_local pg-demo pg_dump -U postgres -d shop -Fc -f /tmp/missing_item.dump
docker cp pg-demo:/tmp/missing_item.dump dumps/missing_item.dump

docker rm -fv pg-demo
```

Файлы копируются в контейнер через `docker cp`, поэтому не нужно пробрасывать порты и монтировать тома, и команды одинаково работают на macOS и Linux.

## Расчёт суммы заказа №43

По `sql/seed.sql` у каждого заказа `id` (от `1` до `100`) две позиции:
- `Товар A-043`: цена `100 + 43 × 10 = 530.00`, количество `1 + (43 % 3) = 2` → `1060.00`;
- `Товар B-043`: цена `50 + 43 × 5 = 265.00`, количество `2` → `530.00`.

Эталонная сумма заказа №43 — `1590.00`. В `missing_item.dump` позиция `Товар B-043` удалена: заказов по-прежнему `100`, но сумма заказа №43 равна `1060.00` (разница `-530.00`).
