import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_VERSION = "5.199"
LP_VERSION = 3
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
EXAMPLE_PATH = BASE_DIR / "config.example.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "bot.log"

KEYWORD_HIT = "hit"
KEYWORD_MISS = "miss"


class VKError(Exception):
    def __init__(self, code, message):
        super().__init__(f"ВК вернул ошибку {code}: {message}")
        self.code = code
        self.message = message


def log(message):
    line = f"[{time.strftime('%d.%m.%Y %H:%M:%S')}] {message}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def normalize(text):
    text = (text or "").lower().replace("ё", "е")
    return re.sub(r"\s+", " ", text).strip()


def api(method, params, token, timeout=30):
    body = dict(params)
    body["access_token"] = token
    body["v"] = API_VERSION
    request = urllib.request.Request(
        f"https://api.vk.com/method/{method}",
        data=urllib.parse.urlencode(body).encode("utf-8"),
        headers={"User-Agent": "multitool-vk-autoreply/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise VKError(exc.code, f"HTTP {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise VKError("network", str(exc)) from exc
    if "error" in payload:
        error = payload["error"]
        raise VKError(error.get("error_code"), error.get("error_msg"))
    return payload.get("response")


def load_config():
    if not CONFIG_PATH.exists():
        print("Не найден config.json.")
        print(f"Скопируйте {EXAMPLE_PATH.name} в {CONFIG_PATH.name} и заполните поля.")
        print("Подробная инструкция — в README.md рядом со скриптом.")
        sys.exit(1)
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        print(f"config.json содержит ошибку JSON: {exc}")
        sys.exit(1)
    problems = []
    token = str(config.get("token", "")).strip()
    if not token or "..." in token or token.startswith("вставьте"):
        problems.append("token — нужен ключ доступа сообщества из «Работа с API»")
    group_id = config.get("group_id")
    if not isinstance(group_id, int) or group_id <= 0:
        problems.append("group_id — только цифры, без минуса и без адреса страницы")
    keywords = config.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    keywords = [normalize(item) for item in keywords if normalize(item)]
    if not keywords:
        problems.append("keywords — нужен хотя бы один вариант кодового слова")
    if not str(config.get("dm_message", "")).strip():
        problems.append("dm_message — текст личного сообщения")
    if problems:
        print("config.json заполнен не полностью:")
        for problem in problems:
            print(f"  - {problem}")
        sys.exit(1)
    config["token"] = token
    config["keywords"] = keywords
    config.setdefault("public_reply", "")
    config.setdefault("material_link", "")
    config.setdefault("max_dm_per_hour", 20)
    config.setdefault("wait", 25)
    config.setdefault("poll_comment_reply", True)
    return config


def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"ts": 0, "comments": [], "messages": [], "sent_at": []}


def save_state(state):
    state["comments"] = state["comments"][-500:]
    state["messages"] = state["messages"][-500:]
    state["sent_at"] = state["sent_at"][-500:]
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    temp_path.replace(STATE_PATH)


def keyword_hit(text, keywords):
    haystack = normalize(text)
    if not haystack:
        return None
    for keyword in keywords:
        if keyword in haystack:
            return keyword
    return None


def render(template, **values):
    result = template
    for key, value in values.items():
        result = result.replace("{" + key + "}", str(value))
    return result


def allowed_by_limit(state, limit):
    now = time.time()
    state["sent_at"] = [stamp for stamp in state["sent_at"] if now - stamp < 3600]
    return len(state["sent_at"]) < limit


def user_name(user_id, token):
    try:
        response = api("users.get", {"user_ids": user_id}, token)
        if response:
            return response[0].get("first_name") or ""
    except VKError:
        pass
    return ""


def send_material(user_id, config, state, token, keyword):
    if not allowed_by_limit(state, int(config["max_dm_per_hour"])):
        log("Лимит личных сообщений в час исчерпан, пропускаю пользователя "
            f"{user_id}")
        return False
    link = str(config.get("material_link", "")).strip()
    name = user_name(user_id, token)
    message = render(
        config["dm_message"],
        name=name or "друг",
        link=link,
        keyword=keyword,
    ).strip()
    if link and link not in message:
        message = f"{message}\n{link}"
    try:
        api(
            "messages.send",
            {
                "user_id": user_id,
                "message": message,
                "random_id": int(time.time() * 1000) % 2147483647,
            },
            token,
        )
    except VKError as exc:
        log(f"Личное сообщение пользователю {user_id} не ушло: {exc}")
        return False
    state["sent_at"].append(time.time())
    log(f"Материал отправлен в личку пользователю {user_id} "
        f"(слово: {keyword})")
    return True


def reply_in_thread(config, post_id, comment_id, text, token, group_id):
    if not config.get("poll_comment_reply", True) or not text:
        return
    try:
        api(
            "wall.createComment",
            {
                "owner_id": -group_id,
                "post_id": post_id,
                "reply_to_comment": comment_id,
                "from_group": 1,
                "message": text,
            },
            token,
        )
        log(f"Публичный ответ на комментарий {comment_id} отправлен")
    except VKError as exc:
        log(f"Публичный ответ на комментарий {comment_id} не ушёл: {exc}")


def handle_wall_reply(update, config, state, token, group_id):
    obj = update.get("object") or {}
    comment_id = obj.get("id")
    from_id = obj.get("from_id")
    post_id = obj.get("post_id")
    owner_id = obj.get("owner_id")
    text = obj.get("text", "")
    if comment_id is None or from_id is None or post_id is None:
        return
    if from_id <= 0 or from_id == group_id:
        return
    if owner_id is not None and owner_id != -group_id:
        return
    marker = f"c{comment_id}"
    if marker in state["comments"]:
        return
    keyword = keyword_hit(text, config["keywords"])
    if not keyword:
        return
    state["comments"].append(marker)
    save_state(state)
    log(f"Кодовое слово в комментарии {comment_id} от пользователя {from_id} "
        f"(пост {post_id})")
    delivered = send_material(from_id, config, state, token, keyword)
    if delivered:
        reply_in_thread(
            config,
            post_id,
            comment_id,
            config.get("public_reply", ""),
            token,
            group_id,
        )
    else:
        reply_in_thread(
            config,
            post_id,
            comment_id,
            config.get("public_fallback", ""),
            token,
            group_id,
        )


def handle_message(update, config, state, token, group_id):
    obj = update.get("object") or {}
    message = obj.get("message") or {}
    from_id = message.get("from_id")
    text = message.get("text", "")
    message_id = message.get("id")
    if not from_id or from_id <= 0 or from_id == group_id:
        return
    marker = f"m{message_id}"
    if marker in state["messages"]:
        return
    keyword = keyword_hit(text, config["keywords"])
    if not keyword:
        return
    state["messages"].append(marker)
    save_state(state)
    log(f"Кодовое слово в личке от пользователя {from_id} "
        f"(сообщение {message_id})")
    send_material(from_id, config, state, token, keyword)


class LongPoll:
    def __init__(self, group_id, token, wait):
        self.group_id = group_id
        self.token = token
        self.wait = wait
        self.server = None
        self.key = None
        self.ts = None

    def refresh(self, saved_ts=None):
        response = api(
            "groups.getLongPollServer", {"group_id": self.group_id}, self.token
        )
        self.server = response["server"]
        self.key = response["key"]
        self.ts = int(response["ts"])
        if saved_ts:
            self.ts = int(saved_ts)
        log(f"LongPoll подключён: {self.server}")

    def poll(self):
        if self.server is None:
            self.refresh()
        query = urllib.parse.urlencode(
            {
                "act": "a_check",
                "key": self.key,
                "ts": self.ts,
                "wait": self.wait,
                "mode": 2,
                "version": LP_VERSION,
            }
        )
        url = f"{self.server}?{query}"
        try:
            with urllib.request.urlopen(url, timeout=self.wait + 20) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(3)
            return []
        if "failed" in data:
            failed = data["failed"]
            log(f"LongPoll сообщил failed={failed}, переподключаюсь")
            if failed == 1 and "ts" in data:
                self.ts = int(data["ts"])
            else:
                time.sleep(2)
                self.refresh()
            return []
        self.ts = int(data["ts"])
        return data.get("updates", [])


def check(group_id, token):
    print("Проверяю ключ доступа и настройки сообщества...")
    try:
        groups = api("groups.getById", {"group_id": group_id}, token)
    except VKError as exc:
        print(f"Ключ не работает: {exc}")
        print("Проверьте, что скопирован ключ сообщества (не пользователя) "
              "и включены права «Управление сообществом» и "
              "«Сообщения сообщества».")
        return 1
    name = groups[0].get("name") if groups else "?"
    print(f"Сообщество найдено: {name}")
    try:
        settings = api(
            "groups.getLongPollSettings", {"group_id": group_id}, token
        )
    except VKError as exc:
        print(f"Не удалось прочитать настройки LongPoll: {exc}")
        print("Включите «LongPoll API» в разделе «Работа с API» сообщества.")
        return 1
    print(f"LongPoll API включён: {'да' if settings.get('is_enabled') else 'нет'}")
    print(f"Версия API: {settings.get('api_version')}")
    events = settings.get("events") or {}
    for event in ("wall_reply_new", "message_new"):
        state = "включено" if events.get(event) else "ВЫКЛЮЧЕНО"
        print(f"Событие {event}: {state}")
    if not settings.get("is_enabled") or not events.get("wall_reply_new"):
        print("Включите LongPoll API и событие «Новый комментарий к посту».")
        return 1
    print("Всё готово, можно запускать: python bot.py")
    return 0


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    config = load_config()
    group_id = int(config["group_id"])
    token = config["token"]
    if "--check" in sys.argv:
        return check(group_id, token)
    state = load_state()
    long_poll = LongPoll(group_id, token, int(config["wait"]))
    long_poll.refresh(state.get("ts") or None)
    log(f"Бот запущен. Кодовые слова: {', '.join(config['keywords'])}. "
        f"Остановить — Ctrl+C.")
    try:
        while True:
            updates = long_poll.poll()
            if not updates:
                state["ts"] = long_poll.ts
                continue
            for update in updates:
                try:
                    kind = update.get("type")
                    if kind == "wall_reply_new":
                        handle_wall_reply(update, config, state, token, group_id)
                    elif kind == "message_new":
                        handle_message(update, config, state, token, group_id)
                except VKError as exc:
                    log(f"Ошибка при обработке события: {exc}")
                except Exception as exc:
                    log(f"Неожиданная ошибка: {exc!r}")
            state["ts"] = long_poll.ts
            save_state(state)
    except KeyboardInterrupt:
        save_state(state)
        log("Остановлено вручную.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
