"""`x-farm` commands: input and output only."""
import asyncio
import functools
import signal
import sys
from datetime import datetime, timedelta, timezone

import typer

from . import bootstrap
from .domain import LIKE, STUB_MARK, Decision, Outcome, batch_digest, is_expired, is_stub, review_refusal
from .domain import clean as _clean
from .ports import BrokenDecision, ConfigError

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Пачки реакций с подтверждением и свои посты по расписанию.")


def command(name: str):
    """Register a command with the shared exit codes: 1 failure, 2 wrong input or config."""
    def register(function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            try:
                function(*args, **kwargs)
            except typer.Exit:  # a RuntimeError subclass, keeps its own code
                raise
            except (ConfigError, ValueError) as exc:
                _fail(str(exc), 2)
            except Exception as exc:
                _fail(str(exc) or type(exc).__name__, 1)
        return app.command(name)(wrapper)
    return register


def _fail(message: str, code: int):
    typer.echo(f"Ошибка: {message}", err=True)
    raise typer.Exit(code)


def _quote(text: str) -> str:
    return "\n".join("     | " + _clean(line) for line in text.splitlines())


def _is_terminal() -> bool:
    return sys.stdin.isatty()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ttl(settings) -> timedelta:
    return timedelta(hours=settings.farm.approval_ttl_hours)


@command("check")
def check():
    """Проверить конфиги."""
    settings = bootstrap.load_settings()
    project = bootstrap.load_project(settings)
    typer.echo(f"Конфиги в порядке. Флоу: {', '.join(project.flows) or 'нет'}. "
               f"Постов в расписании: {len(project.posts)}.")


@command("run")
def run(flow: str):
    """Собрать пачку сейчас."""
    async def main():
        async with bootstrap.open_app(browser=True) as app:
            return await app.run_flow(flow)

    batch = asyncio.run(main())
    for note in batch.notes:
        typer.echo(f"Заметка: {_clean(note)}")
    typer.echo(f"Пачка {batch.id}: действий {len(batch.actions)}. Дальше: x-farm review {batch.id}")


@command("batches")
def batches():
    """Список пачек."""
    settings = bootstrap.load_settings()
    store = bootstrap.batch_store(settings)
    for batch in store.list():
        try:
            decision = store.decision(batch.id)
        except BrokenDecision as exc:
            state = str(exc)
        else:
            if decision:
                state = f"решено, подтверждено {len(decision.approved)}"
            elif not batch.actions:
                state = "пустая"
            elif is_expired(batch.created_at, _now(), _ttl(settings)):
                state = "устарела"
            else:
                state = "ждет подтверждения"
        typer.echo(f"{batch.id}  действий: {len(batch.actions)}  {state}")


def _show(batch):
    account = None
    for action in batch.actions:
        if action.account != account:
            account = action.account
            typer.echo(f"\n== Аккаунт {account} ==")
        typer.echo(f"\n{action.n}. {'лайк' if action.kind == LIKE else 'ответ'}  "
                   f"@{_clean(action.author)}  {_clean(action.url)}")
        typer.echo(_quote(action.post_text))
        typer.echo(f"   оценка {action.score:.2f}: {_clean(action.reason)}")
        if action.text:
            typer.echo("   текст ответа:")
            typer.echo(_quote(action.text))
    for note in batch.notes:
        typer.echo(f"\nЗаметка: {_clean(note)}")


def _ask_removed(numbers: set[int]) -> set[int]:
    while True:
        answer = input("\nНомера для вычеркивания через пробел (Enter - ничего): ")
        parts = answer.replace(",", " ").split()
        if all(part.isdecimal() and int(part) in numbers for part in parts):
            return {int(part) for part in parts}
        typer.echo("Есть неверный номер.")


@command("review")
def review(batch_id: str):
    """Посмотреть пачку, вычеркнуть лишнее и подтвердить ее один раз."""
    if not _is_terminal():
        _fail("review работает только из терминала.", 2)
    settings = bootstrap.load_settings()
    store = bootstrap.batch_store(settings)
    batch = store.get(batch_id)

    def refuse_if_closed():
        if refusal := review_refusal(batch, store.decision(batch_id) is not None, _now(), _ttl(settings)):
            _fail(f"Пачку {batch_id} нельзя подтвердить: {refusal}.", 2)

    refuse_if_closed()
    _show(batch)
    removed = _ask_removed({action.n for action in batch.actions})
    approved = [action for action in batch.actions if action.n not in removed]
    typer.echo("")
    for account in dict.fromkeys(action.account for action in batch.actions):
        kinds = [action.kind for action in approved if action.account == account]
        typer.echo(f"{account}: лайков {kinds.count(LIKE)}, ответов {len(kinds) - kinds.count(LIKE)}")
    if any(is_stub(action.text) for action in approved):
        typer.echo(f"Внимание: ответы {STUB_MARK} в X не отправятся, а подтвержденные лайки настоящие.")
    if input(f"Для подтверждения введите количество оставшихся действий ({len(approved)}): ").strip() \
            != str(len(approved)):
        typer.echo("Не подтверждено, ничего не сохранено.")
        raise typer.Exit(1)
    refuse_if_closed()  # the person may have answered long after the batch expired
    try:
        store.decide(Decision(batch.id, batch_digest(batch), tuple(action.n for action in approved), _now()))
    except FileExistsError:
        _fail("По этой пачке уже принято решение.", 2)
    typer.echo("Решение сохранено.")


def _with_app(action, *, browser: bool):
    async def main():
        async with bootstrap.open_app(browser=browser) as app:
            return await action(app)

    return asyncio.run(main())


def _status(app, busy: bool):
    rows = app.queue.report()
    for row in rows:
        unsure = busy and row.outcome == Outcome.UNKNOWN
        label = "выполняется или не подтверждено" if unsure else row.outcome.value
        source = f"пост {row.schedule_id}" if row.schedule_id else f"{row.batch_id} №{row.n}"
        typer.echo(f"{row.account}  {row.kind:5}  {label:8}  {source}  {_clean(row.url or row.text)}")
        if row.error and row.outcome != Outcome.DONE:
            typer.echo(f"    {_clean(row.error)}")
    if not rows:
        typer.echo("Очередь пуста.")
    for account in app.settings.handles:
        pause, unknown = app.queue.account_state(account)
        if pause:
            typer.echo(f"\n{account}: пауза ({pause}). Проверьте аккаунт, затем: x-farm resume {account}")
        for action in unknown:
            if busy:
                typer.echo(f"\n{account}: {action['kind']} выполняется или не подтверждено.")
            else:
                typer.echo(f"\n{account}: {action['kind']} с неизвестным исходом. Посмотрите в X, затем:\n"
                           f"  x-farm resolve {account} {action['action_id']} sent|not-sent")


@command("status")
def status():
    """Очередь, исходы и паузы."""
    def show(busy):
        async def action(app):
            _status(app, busy)
        return action

    try:
        _with_app(show(False), browser=False)
    except bootstrap.HomeBusy:
        async def main():
            async with bootstrap.open_app(browser=False, lock=False) as app:
                _status(app, True)

        typer.echo("Сейчас с очередью работает другой процесс.")
        asyncio.run(main())


def _tick_or_serve(forever: bool):
    async def action(app):
        bootstrap.load_project(app.settings)  # a wrong config refuses to start
        loop = asyncio.get_running_loop()
        for number in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(number, app.stop.set)
        service = app.service()
        await (service.serve() if forever else service.tick())
        return service.errors

    errors = _with_app(action, browser=True)
    if errors and not forever:
        raise typer.Exit(1)


@command("work")
def work():
    """Один проход: расписание, подтвержденное, очередь, наступившие флоу."""
    _tick_or_serve(False)


@command("serve")
def serve():
    """Работать постоянно."""
    _tick_or_serve(True)


def _report_tool(result: dict):
    if not result.get("ok"):
        _fail(_clean(str(result.get("error", {}).get("message", "инструмент не выполнен"))), 1)


@command("resolve")
def resolve(account: str, action_id: str, outcome: str):
    """Записать увиденный в X исход неизвестного действия: sent или not-sent."""
    if outcome not in ("sent", "not-sent"):
        _fail("Исход: sent или not-sent.", 2)
    _report_tool(_with_app(lambda app: app.resolve(account, action_id, outcome == "sent"), browser=False))
    typer.echo("Записано. Повторно ничего не отправляется.")


@command("resume")
def resume(account: str):
    """Снять паузу после ручной проверки: читает домашнюю страницу."""
    _report_tool(_with_app(lambda app: app.resume(account), browser=True))
    typer.echo(f"Пауза аккаунта {account} снята.")


@command("e2e")
def e2e(account: str = typer.Option(..., "--account"), live: bool = typer.Option(False, "--live")):
    """Пост, лайк, ответ себе и удаление на своем контенте. Только с --live."""
    if not live:
        typer.echo(f"План для {account}: опубликовать свой пост, лайкнуть его, ответить на него себе, "
                   "удалить ответ и пост. Ничего не открыто; для запуска добавьте --live.")
        return

    async def action(app):
        return await app.e2e(account, lambda line: typer.echo(_clean(line)))

    if not _with_app(action, browser=True):
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
