#!/usr/bin/env python3
"""Verify PostgreSQL custom-format backups in isolated temporary containers."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

DEFAULT_IMAGE = "postgres:18-alpine"
DEFAULT_REFERENCE = Path("dumps/reference.json")
DEFAULT_DUMPS_DIR = Path("dumps")
RESTORE_DB = "restore_db"

STATUS_LABELS = {
    "OK": "УСПЕШНО",
    "RESTORE_ERROR": "ОШИБКА ВОССТАНОВЛЕНИЯ",
    "DATA_MISMATCH": "РАСХОЖДЕНИЕ ДАННЫХ",
    "RUNTIME_ERROR": "СБОЙ СРЕДЫ",
    "ERROR": "ОШИБКА",
}


def load_reference(path: Path) -> tuple[int, dict[int, Decimal]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    totals = {
        int(order_id): Decimal(str(amount))
        for order_id, amount in data["order_totals"].items()
    }
    return int(data["order_count"]), totals


def compare_snapshot(
    expected_count: int,
    expected_totals: dict[int, Decimal],
    actual_count: int,
    actual_totals: dict[int, Decimal],
) -> dict:
    missing_orders = sorted(set(expected_totals) - set(actual_totals))
    extra_orders = sorted(set(actual_totals) - set(expected_totals))
    sum_mismatches = []

    for order_id in sorted(set(expected_totals) & set(actual_totals)):
        expected = expected_totals[order_id].quantize(Decimal("0.01"))
        actual = actual_totals[order_id].quantize(Decimal("0.01"))
        if actual != expected:
            sum_mismatches.append(
                {
                    "order_id": order_id,
                    "expected": str(expected),
                    "actual": str(actual),
                    "diff": str(actual - expected),
                }
            )

    count_ok = actual_count == expected_count
    ok = count_ok and not missing_orders and not extra_orders and not sum_mismatches
    return {
        "ok": ok,
        "expected_order_count": expected_count,
        "actual_order_count": actual_count,
        "count_ok": count_ok,
        "missing_orders": missing_orders,
        "extra_orders": extra_orders,
        "sum_mismatches": sum_mismatches,
    }


def run_cmd(
    cmd: list[str],
    *,
    check: bool = True,
    timeout: int = 120,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def container_exec(
    runtime: str,
    container: str,
    password: str,
    *args: str,
    check: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    cmd = [runtime, "exec", "-e", "PGPASSWORD", container, *args]
    env = {**os.environ, "PGPASSWORD": password}
    return run_cmd(cmd, check=check, timeout=timeout, env=env)


def wait_for_postgres(
    runtime: str, container: str, password: str, timeout_sec: int
) -> None:
    deadline = time.monotonic() + timeout_sec
    last_error = ""
    while time.monotonic() < deadline:
        proc = container_exec(
            runtime,
            container,
            password,
            "pg_isready",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-d",
            "postgres",
            check=False,
            timeout=15,
        )
        if proc.returncode == 0:
            return
        last_error = (proc.stderr or proc.stdout).strip()
        time.sleep(0.5)
    raise RuntimeError(f"PostgreSQL не запустился за {timeout_sec} с: {last_error}")


def query_snapshot(
    runtime: str, container: str, password: str
) -> tuple[int, dict[int, Decimal]]:
    count_proc = container_exec(
        runtime,
        container,
        password,
        "psql",
        "-U",
        "postgres",
        "-d",
        RESTORE_DB,
        "-At",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        "SELECT count(*) FROM orders;",
    )
    sql = (
        "SELECT o.id, COALESCE(SUM(oi.unit_price * oi.quantity), 0)::numeric(12,2)"
        "::text FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id "
        "GROUP BY o.id ORDER BY o.id;"
    )
    totals_proc = container_exec(
        runtime,
        container,
        password,
        "psql",
        "-U",
        "postgres",
        "-d",
        RESTORE_DB,
        "-At",
        "-F",
        ",",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        sql,
    )
    actual_totals = {}
    for line in totals_proc.stdout.splitlines():
        if line := line.strip():
            order_id_str, amount_str = line.split(",", 1)
            actual_totals[int(order_id_str)] = Decimal(amount_str)
    return int(count_proc.stdout.strip()), actual_totals


def format_mismatch(comparison: dict) -> str:
    expected_count = comparison["expected_order_count"]
    actual_count = comparison["actual_order_count"]
    if comparison["count_ok"]:
        parts = [f"число заказов совпадает ({actual_count})"]
    else:
        parts = [
            f"неверное число заказов: ожидалось {expected_count}, "
            f"фактически {actual_count}"
        ]
    if comparison["missing_orders"]:
        parts.append(f"отсутствуют заказы: {comparison['missing_orders']}")
    if comparison["extra_orders"]:
        parts.append(f"лишние заказы: {comparison['extra_orders']}")
    if comparison["sum_mismatches"]:
        items = [
            f"заказ №{m['order_id']} (ожидалось {m['expected']}, "
            f"фактически {m['actual']}, разница {m['diff']})"
            for m in comparison["sum_mismatches"]
        ]
        parts.append("расхождения по суммам: " + "; ".join(items))
    return "; ".join(parts) + "."


def verify_dump(
    dump_path: Path,
    expected_count: int,
    expected_totals: dict[int, Decimal],
    *,
    runtime: str,
    image: str,
    timeout_sec: int,
) -> dict:
    started = time.monotonic()
    result: dict = {
        "dump": str(dump_path),
        "file_name": dump_path.name,
        "size_bytes": dump_path.stat().st_size if dump_path.exists() else 0,
        "container": None,
        "status": "ERROR",
        "details": "",
        "comparison": None,
        "duration_sec": 0.0,
        "container_removed": False,
    }
    if not dump_path.is_file():
        result["details"] = f"Файл дампа не найден: {dump_path}"
        return result

    container = f"pg-verify-{uuid.uuid4().hex[:8]}"
    # Ephemeral password stays in env (not argv); no ports are published.
    password = secrets.token_hex(12)
    container_attempted = False
    result["container"] = container

    try:
        container_attempted = True
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                container,
                "-e",
                "POSTGRES_PASSWORD",
                image,
            ],
            timeout=180,
            env={**os.environ, "POSTGRES_PASSWORD": password},
        )
        # Copy instead of bind-mounting to avoid macOS/Linux path and SELinux issues.
        run_cmd([runtime, "cp", str(dump_path), f"{container}:/tmp/backup.dump"])
        wait_for_postgres(runtime, container, password, timeout_sec)
        container_exec(
            runtime, container, password, "createdb", "-U", "postgres", RESTORE_DB
        )

        restore_proc = container_exec(
            runtime,
            container,
            password,
            "pg_restore",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "-U",
            "postgres",
            "-d",
            RESTORE_DB,
            "/tmp/backup.dump",
            check=False,
            timeout=timeout_sec,
        )
        if restore_proc.returncode != 0:
            error_text = (restore_proc.stderr or restore_proc.stdout).strip()
            result["status"] = "RESTORE_ERROR"
            result["details"] = error_text or (
                f"pg_restore завершился с кодом {restore_proc.returncode}"
            )
            return result

        actual_count, actual_totals = query_snapshot(runtime, container, password)
        comparison = compare_snapshot(
            expected_count, expected_totals, actual_count, actual_totals
        )
        result["comparison"] = comparison
        if comparison["ok"]:
            result["status"] = "OK"
            result["details"] = (
                f"заказов: {actual_count} из {expected_count}, "
                "все суммы совпадают с эталоном."
            )
        else:
            result["status"] = "DATA_MISMATCH"
            result["details"] = format_mismatch(comparison)
    except subprocess.CalledProcessError as exc:
        result["status"] = "RUNTIME_ERROR"
        result["details"] = (exc.stderr or exc.stdout or str(exc)).strip()
    except Exception as exc:  # noqa: BLE001 - report failure without skipping cleanup
        result["status"] = "RUNTIME_ERROR"
        result["details"] = str(exc)
    finally:
        if container_attempted:
            try:
                rm_proc = run_cmd(
                    [runtime, "rm", "-fv", container], check=False, timeout=30
                )
                result["container_removed"] = rm_proc.returncode == 0
            except subprocess.TimeoutExpired:
                result["container_removed"] = False
        result["duration_sec"] = round(time.monotonic() - started, 2)

    return result


def render_markdown_report(
    results: list[dict],
    *,
    reference_path: Path,
    image: str,
    runtime: str,
    generated_at: str,
) -> str:
    lines = [
        "# Отчёт о проверке резервных копий PostgreSQL",
        "",
        f"- Дата запуска (UTC): `{generated_at}`",
        f"- Среда запуска: `{runtime}`",
        f"- Образ PostgreSQL: `{image}`",
        f"- Эталон: `{reference_path}`",
        "",
        "## Сводка проверок",
        "",
        "| Файл дампа | Размер (байт) | Статус | Время (с) | Контейнер удалён |",
        "|---|---:|---|---:|---|",
    ]
    def _removed_label(row: dict) -> str:
        if row["container"] is None:
            return "—"
        return "да" if row["container_removed"] else "нет"

    lines.extend(
        f"| `{r['file_name']}` | {r['size_bytes']} | "
        f"{STATUS_LABELS.get(r['status'], r['status'])} (`{r['status']}`) | "
        f"{r['duration_sec']:.2f} | {_removed_label(r)} |"
        for r in results
    )
    lines.extend(["", "## Подробности", ""])
    for r in results:
        label = STATUS_LABELS.get(r["status"], r["status"])
        if r["container"] is None:
            container_line = "- Временный контейнер: не запускался"
        else:
            container_line = (
                f"- Временный контейнер: `{r['container']}` "
                f"(удалён: {_removed_label(r)})"
            )
        lines.extend(
            [
                f"### `{r['file_name']}` — {label}",
                "",
                container_line,
                f"- Результат: {r['details']}",
            ]
        )
        comp = r.get("comparison")
        if comp:
            lines.append(
                f"- Количество заказов: фактически `{comp['actual_order_count']}`, "
                f"эталон `{comp['expected_order_count']}`"
            )
            if comp["sum_mismatches"]:
                lines.extend(
                    [
                        "",
                        "| № заказа | Ожидаемая сумма | Фактическая сумма | Разница |",
                        "|---:|---:|---:|---:|",
                        *(
                            f"| {m['order_id']} | {m['expected']} | "
                            f"{m['actual']} | {m['diff']} |"
                            for m in comp["sum_mismatches"]
                        ),
                    ]
                )
        lines.append("")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Проверка резервных копий PostgreSQL во временных контейнерах"
    )
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE)
    parser.add_argument("--dumps", type=Path, nargs="*", default=None)
    parser.add_argument("--image", default=os.environ.get("PG_IMAGE", DEFAULT_IMAGE))
    parser.add_argument(
        "--runtime", default=os.environ.get("CONTAINER_RUNTIME", "docker")
    )
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--report", type=Path, default=Path("reports/report.md"))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if shutil.which(args.runtime) is None:
        print(f"Ошибка: не найдена команда '{args.runtime}' в PATH.", file=sys.stderr)
        return 2
    if not args.reference.is_file():
        print(f"Ошибка: эталон не найден: {args.reference}", file=sys.stderr)
        return 2

    dumps = args.dumps or sorted(DEFAULT_DUMPS_DIR.glob("*.dump"))
    if not dumps:
        print("Ошибка: не найдены файлы дампов для проверки.", file=sys.stderr)
        return 2

    expected_count, expected_totals = load_reference(args.reference)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    results = []

    print(f"Проверка дампов ({len(dumps)}) через {args.runtime} ({args.image}):\n")
    for dump_path in dumps:
        res = verify_dump(
            dump_path,
            expected_count,
            expected_totals,
            runtime=args.runtime,
            image=args.image,
            timeout_sec=args.timeout,
        )
        results.append(res)
        label = STATUS_LABELS.get(res["status"], res["status"])
        if res["container"] is None:
            removed_text = "не запускался"
        else:
            removed_text = "да" if res["container_removed"] else "нет"
        print(
            f"[{label}] {res['file_name']} "
            f"({res['duration_sec']:.2f} с, контейнер удалён: {removed_text})"
        )
        print(f"  {res['details']}\n")

    md_text = render_markdown_report(
        results,
        reference_path=args.reference,
        image=args.image,
        runtime=args.runtime,
        generated_at=generated_at,
    )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(md_text, encoding="utf-8")

    print(f"Отчёт сохранён: {args.report}")
    return 0 if all(r["status"] == "OK" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
