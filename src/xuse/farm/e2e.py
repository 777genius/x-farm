"""Post, like, reply to self and delete, on the account's own content only."""
from .ports import AccountStopped, OwnContent, UnknownOutcome


def _recovery(account: str, exc: UnknownOutcome) -> str:
    return (f"{exc} Посмотрите в X, затем: x-farm resolve {account} {exc.action_id} sent|not-sent")


async def run_e2e(own: OwnContent, account: str, text: str, mark: str, say) -> bool:
    """True when every action succeeded and nothing is left behind."""
    own.check_ready(account)
    created = []  # (url, text), in the order of creation
    ok, stopped = False, False
    try:
        try:
            body = f"{text} {mark}"
            post = await own.post(account, body)
            created.append((post, body))
            say(f"Пост: {post}")
            await own.like(account, post)
            say("Лайк поставлен.")
            answer = f"{text} (reply) {mark}"
            reply = await own.reply(account, post, answer)
            created.append((reply, answer))
            say(f"Ответ: {reply}")
            ok = True
        except AccountStopped as exc:
            stopped = True
            say(f"Аккаунт остановлен: {exc}. Ничего не удаляется.")
        except UnknownOutcome as exc:
            say(_recovery(account, exc))
        except Exception as exc:
            say(f"Сбой: {exc}")
        for url, body in reversed(created[:]) if not stopped else ():
            try:
                await own.delete(account, url, body)
            except AccountStopped as exc:
                say(f"Аккаунт остановлен: {exc}")
                break
            except UnknownOutcome as exc:
                say(_recovery(account, exc))
            except Exception as exc:
                say(f"Не удалено ({exc}): {url}")
            else:
                created.remove((url, body))
                say(f"Удалено: {url}")
    finally:
        if created:
            say("Осталось в X, удалите вручную:\n" + "\n".join(url for url, _ in created))
        await own.release(account)
    return ok and not created
