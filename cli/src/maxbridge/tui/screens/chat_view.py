"""Экран чата — история + live сообщения + отправка."""

import asyncio
import logging
import time as _time

from rich.markup import escape
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Input, Label, OptionList, RichLog
from textual.widgets.option_list import Option

from maxbridge.auth.session import Session
from maxbridge.cache.entity_cache import _extract_user_name
from maxbridge.protocol.max_client import MaxClient
from maxbridge.tui.helpers import connect_and_login
from maxbridge.tui.styles import CYBERPUNK_CSS
from maxbridge.utils.constants import MAX_USER_IDS, Opcode
from maxbridge.utils.logger import redact_secrets

HISTORY_COUNT = 30
logger = logging.getLogger("maxbridge.tui.chat_view")


def _parse_user_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value or None
    if isinstance(value, str) and value.lstrip("+-").isdecimal():
        try:
            return int(value) or None
        except ValueError:
            pass
    return None


def _contact_names(contacts: list[dict]) -> dict[int, str]:
    names: dict[int, str] = {}
    for contact in contacts:
        user_id = _parse_user_id(contact.get("id")) or _parse_user_id(contact.get("userId"))
        name = _extract_user_name(contact) or contact.get("nick") or contact.get("username")
        if user_id is not None and isinstance(name, str) and name:
            names[user_id] = name
    return names


def _dialog_participant_ids(chat: dict) -> list[int]:
    return [
        user_id for participant in chat.get("participants") or {}
        if (user_id := _parse_user_id(participant)) is not None
    ]


async def _resolve_user_names(
    client: MaxClient, user_ids: set[int], names: dict[int, str],
) -> None:
    """Fill missing display names without failing the caller on an RPC error."""
    missing_ids = sorted(user_ids - names.keys())
    for start in range(0, len(missing_ids), MAX_USER_IDS):
        chunk = missing_ids[start:start + MAX_USER_IDS]
        try:
            response = await client.invoke_method(
                opcode=Opcode.RESOLVE_USERS, payload={"contactIds": chunk},
            )
        except Exception as exc:
            logger.debug("Failed to resolve MAX user names: %s", redact_secrets(exc))
            continue
        payload = response.get("payload") or {}
        names.update(_contact_names(payload.get("contacts") or payload.get("users") or []))


class ConfirmLeaveScreen(ModalScreen[bool]):
    """Подтверждение отписки от канала/чата."""

    CSS = CYBERPUNK_CSS + """
    #leave-box {
        width: 50; height: 10; border: heavy #ff0000;
        background: #1a0a0a; padding: 1 2; margin: 5 10;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "Отмена")]

    def __init__(self, chat_name: str) -> None:
        super().__init__()
        self._chat_name = chat_name

    def compose(self) -> ComposeResult:
        with Vertical(id="leave-box"):
            yield Label(Text.from_markup(
                f"[bold red]⚠️ Отписаться от '{escape(self._chat_name)}'?[/bold red]\n\n"
                "  [dim]Вы перестанете получать сообщения.[/dim]"))
            yield OptionList(
                Option("[red]🚪 Да, отписаться[/red]", id="yes"),
                Option("[green]✋ Нет, остаться[/green]", id="no"),
                id="leave-options",
            )

    @on(OptionList.OptionSelected, "#leave-options")
    def _on_confirm(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id == "yes")

    def action_cancel(self) -> None:
        self.dismiss(False)


class ChatViewScreen(Screen):
    CSS = CYBERPUNK_CSS + """
    #chat-actions {
        height: auto; max-height: 3; border: none;
        background: #0a0a12; padding: 0;
    }
    """
    BINDINGS = [Binding("escape", "go_back", "Назад")]

    def __init__(self, session: Session, chat_id: int, aid: str) -> None:
        super().__init__()
        self._session = session
        self._chat_id = chat_id
        self._aid = aid
        self._client: MaxClient | None = None
        self._names: dict[int, str] = {}
        self._my_id: int = 0
        self._chat_name: str = ""
        self._can_write: bool = False
        self._send_tasks: set[asyncio.Task[None]] = set()

    def compose(self) -> ComposeResult:
        yield Label(f"  💬 ЧАТ {self._chat_id}", id="chat-header-label")
        yield RichLog(id="chat-log", wrap=True, markup=True)
        yield OptionList(
            Option("[red]🚪 Отписаться от канала[/red]", id="leave"),
            id="chat-actions",
        )
        yield Input(
            placeholder="✏️ Сообщение... Enter=отправить, ESC=назад",
            id="chat-input")

    def on_mount(self) -> None:
        # Скрываем поле ввода до определения прав
        self.query_one("#chat-input", Input).display = False
        self._load()

    def action_go_back(self) -> None:
        self.app.pop_screen()

    @on(OptionList.OptionSelected, "#chat-actions")
    def _on_action(self, event: OptionList.OptionSelected) -> None:
        if event.option_id == "leave":
            name = self._chat_name or str(self._chat_id)
            self.app.push_screen(
                ConfirmLeaveScreen(name), self._on_leave_result)
        elif event.option_id == "rejoin":
            self._do_rejoin()

    def _on_leave_result(self, confirmed: bool) -> None:
        if confirmed:
            self._do_leave()

    @work(thread=False)
    async def _do_leave(self) -> None:
        if not self._client:
            self._write_error("Нет подключения")
            return
        try:
            await self._client.invoke_method(
                opcode=Opcode.LEAVE_CHAT,
                payload={"chatId": self._chat_id, "subscribe": False})
            self._write_msg_system(
                f"✅ Вы отписались от «{self._chat_name or self._chat_id}»")
            self._set_unsubscribed()
        except Exception as e:
            logger.exception(
                "Failed to leave MAX chat for account '%s'", self._aid
            )
            self._write_error(f"❌ Ошибка отписки: {e}")

    @work(thread=False)
    async def _do_rejoin(self) -> None:
        if not self._client:
            self._write_error("Нет подключения")
            return
        try:
            await self._client.invoke_method(
                opcode=Opcode.JOIN_CHANNEL,
                payload={"chatId": self._chat_id})
            self._write_msg_system(
                f"✅ Вы подписались на «{self._chat_name or self._chat_id}»")
            self._set_subscribed()
        except Exception as e:
            logger.exception(
                "Failed to rejoin MAX chat for account '%s'", self._aid
            )
            self._write_error(f"❌ Ошибка подписки: {e}")

    def _set_unsubscribed(self) -> None:
        """Переключить UI в режим «отписан»."""
        self._can_write = False
        self.query_one("#chat-input", Input).display = False
        ol = self.query_one("#chat-actions", OptionList)
        ol.clear_options()
        ol.add_option(Option(
            "[bold green]📥 Подписаться снова[/bold green]", id="rejoin"))

    def _set_subscribed(self) -> None:
        """Переключить UI обратно в режим «подписан»."""
        ol = self.query_one("#chat-actions", OptionList)
        ol.clear_options()
        ol.add_option(Option(
            "[red]🚪 Отписаться от канала[/red]", id="leave"))

    async def on_unmount(self) -> None:
        if self._send_tasks:
            for task in self._send_tasks:
                task.cancel()
            await asyncio.gather(*self._send_tasks, return_exceptions=True)
        await self._safe_disconnect()

    async def _safe_disconnect(self) -> None:
        client = self._client
        self._client = None
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass

    @on(Input.Submitted, "#chat-input")
    def _on_send(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        event.input.value = ""
        if not self._can_write:
            return
        if not self._client:
            self._write_error("⏳ Подключение, подождите...")
            return
        # Запускаем в том же asyncio loop где живёт WebSocket
        task = asyncio.create_task(self._do_send_async(text))
        self._send_tasks.add(task)
        task.add_done_callback(self._send_tasks.discard)

    async def _do_send_async(self, text: str) -> None:
        payload = {"chatId": self._chat_id, "message": {"text": text}}
        try:
            resp = await self._client.invoke_method(
                opcode=Opcode.SEND_MESSAGE, payload=payload, timeout=10)
            rp = resp.get("payload") or {}
            if rp.get("error"):
                safe_error = redact_secrets(
                    rp.get("localizedMessage")
                    or rp.get("message")
                    or str(rp["error"])
                )
                logger.error(
                    "MAX send response error for account '%s': %s",
                    self._aid,
                    safe_error,
                )
                self._write_error(safe_error)
            else:
                self._write_msg(
                    {"sender": self._my_id, "text": text, "attaches": []})
        except Exception as e:
            logger.exception(
                "Failed to send a MAX message for account '%s'", self._aid
            )
            self._write_error(f"❌ Не отправлено: {e}")

    async def _reconnect(self) -> None:
        await self._safe_disconnect()
        self._client, _ = await connect_and_login(
            self._session, config=getattr(self.app, "_config", None),
        )
        self._attach_live_listener()

    def _attach_live_listener(self) -> None:
        chat_id = self._chat_id
        names = self._names
        screen = self

        async def on_pkt(cli, pkt):
            p = pkt.get("payload") or {}
            if pkt.get("opcode") == 128 and p.get("chatId") == chat_id:
                msg = p.get("message", {})
                sid = msg.get("sender")
                if isinstance(sid, int) and sid not in names:
                    try:
                        ur = await cli.invoke_method(
                            opcode=Opcode.RESOLVE_USERS,
                            payload={"contactIds": [sid]})
                        for c in (ur.get("payload") or {}).get("contacts", []):
                            names[c.get("id") or c.get("userId")] = (
                                _extract_user_name(c) or str(sid))
                    except Exception:
                        names[sid] = str(sid)
                screen._write_msg(msg)

        if self._client:
            self._client.set_packet_callback(on_pkt)

    def _write_msg(self, msg: dict) -> None:
        try:
            log = self.query_one("#chat-log", RichLog)
            sid = msg.get("sender")
            name = escape(self._names.get(sid, str(sid)))
            text = escape(str(msg.get("text") or ""))
            att = msg.get("attaches", [])
            att_s = f" [dim]📎({len(att)})[/dim]" if att else ""
            is_me = sid == self._my_id
            color = "green" if is_me else "magenta"
            log.write(
                f"[bold {color}]{name}[/bold {color}] [dim]»[/dim] {text}{att_s}")
            log.scroll_end(animate=False)
        except Exception:
            pass

    def _write_error(self, text: str) -> None:
        try:
            log = self.query_one("#chat-log", RichLog)
            log.write(f"[bold red]  ✖ {escape(redact_secrets(text))}[/bold red]")
            log.scroll_end(animate=False)
        except Exception:
            pass

    def _write_msg_system(self, text: str) -> None:
        try:
            log = self.query_one("#chat-log", RichLog)
            log.write(f"[bold yellow]  ℹ️ {escape(text)}[/bold yellow]")
            log.scroll_end(animate=False)
        except Exception:
            pass

    @work(thread=False)
    async def _load(self) -> None:
        log = self.query_one("#chat-log", RichLog)
        header = self.query_one("#chat-header-label", Label)
        try:
            self._client, login_resp = await connect_and_login(
                self._session, config=getattr(self.app, "_config", None),
            )
            lp = login_resp.get("payload") or {}
            profile_contact = (lp.get("profile") or {}).get("contact") or {}
            self._my_id = _parse_user_id(profile_contact.get("id")) or 0
            self._names.update(_contact_names(lp.get("contacts") or []))

            # Инфо о чате
            cr = await self._client.invoke_method(
                opcode=Opcode.RESOLVE_CHAT,
                payload={"chatIds": [self._chat_id]})
            chats = (cr.get("payload") or {}).get("chats", [])
            name, ctype = "", ""
            peer_id = None
            if chats:
                chat = chats[0]
                name = chat.get("title") or chat.get("name")
                ctype = chat.get("type", "")
                if not name and ctype == "DIALOG":
                    participants = _dialog_participant_ids(chat)
                    peer_id = next((pid for pid in participants if pid != self._my_id), None)
                    if peer_id is not None:
                        await _resolve_user_names(self._client, {peer_id}, self._names)
                        name = self._names.get(peer_id)
                    elif participants:
                        name = "Избранное"
            name = name or "DM"
            self._chat_name = name
            is_channel = ctype == "CHANNEL"
            self._can_write = not is_channel
            if self._can_write:
                inp = self.query_one("#chat-input", Input)
                inp.display = True
                inp.focus()
            # Кнопка отписки только для CHAT (для каналов не работает через WS)
            if is_channel:
                ol = self.query_one("#chat-actions", OptionList)
                ol.clear_options()
            header.update(Text(
                f"  💬 {name} ({ctype}) [id:{self._chat_id}]  │  ESC=назад"))

            # История
            now_ms = int(_time.time() * 1000)
            hr = await self._client.invoke_method(
                opcode=Opcode.GET_HISTORY,
                payload={"chatId": self._chat_id, "from": now_ms,
                         "forward": 0, "backward": HISTORY_COUNT,
                         "getMessages": True})
            messages = (hr.get("payload") or {}).get("messages", [])

            # Резолв отправителей
            sender_ids = {
                message["sender"] for message in messages
                if type(message.get("sender")) is int and message["sender"] != peer_id
            }
            await _resolve_user_names(self._client, sender_ids, self._names)

            for msg in messages:
                self._write_msg(msg)
            log.scroll_end(animate=False)
            self._attach_live_listener()
        except Exception as e:
            logger.exception(
                "Failed to open MAX chat for account '%s'", self._aid
            )
            log.write(
                "[bold red]  ❌ Ошибка подключения: "
                f"{escape(redact_secrets(e))}[/bold red]"
            )
            log.write("[dim]  Нажмите ESC и откройте чат заново[/dim]")
