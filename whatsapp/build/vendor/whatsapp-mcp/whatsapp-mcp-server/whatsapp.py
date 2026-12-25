import os
import platform
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from dataclasses import dataclass
from typing import Optional, List, Tuple
import requests
import json
import audio


def _err(msg: str) -> None:
    """Write diagnostics to stderr so they don't corrupt stdio MCP framing."""
    print(msg, file=sys.stderr, flush=True)


_legacy_store = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', 'whatsapp-bridge', 'store'
)
_store_dir = os.environ.get("WHATSAPP_MCP_STORE_DIR", _legacy_store)
MESSAGES_DB_PATH = os.path.join(_store_dir, "messages.db")

_bridge_port = os.environ.get("WHATSAPP_BRIDGE_PORT", "8080")
WHATSAPP_API_BASE_URL = f"http://127.0.0.1:{_bridge_port}/api"
WHATSAPP_BRIDGE_TOKEN = os.environ.get("WHATSAPP_BRIDGE_TOKEN", "").strip()

def _bridge_headers() -> dict:
    if not WHATSAPP_BRIDGE_TOKEN:
        return {}
    return {"X-WhatsApp-Bridge-Token": WHATSAPP_BRIDGE_TOKEN}

def _require_bridge_token() -> Optional[str]:
    if WHATSAPP_BRIDGE_TOKEN:
        return None
    return "WHATSAPP_BRIDGE_TOKEN is not configured; start the server through whatsapp/scripts/run-mcp.sh"

def _bridge_ready() -> Tuple[bool, str]:
    token_error = _require_bridge_token()
    if token_error:
        return False, token_error

    try:
        response = requests.get(f"{WHATSAPP_API_BASE_URL}/health", headers=_bridge_headers(), timeout=5)
        if response.status_code != 200:
            return False, f"WhatsApp bridge health check failed: HTTP {response.status_code} - {response.text}"
        result = response.json()
        if result.get("success") is True:
            return True, ""
        return False, "WhatsApp bridge health check failed"
    except requests.RequestException as e:
        return False, f"WhatsApp bridge health check failed: {str(e)}"
    except json.JSONDecodeError:
        return False, f"WhatsApp bridge health check returned invalid JSON: {response.text}"

def _never_paired(messages_conn: sqlite3.Connection) -> bool:
    """True when the bridge created its databases but no phone was ever linked.

    An index with chats stays readable after a logout, so only an empty one counts.
    """
    if messages_conn.execute("SELECT 1 FROM chats LIMIT 1").fetchone():
        return False
    device_db = os.path.join(os.path.dirname(MESSAGES_DB_PATH), "whatsapp.db")
    if not os.path.isfile(device_db):
        return False
    try:
        device_conn = sqlite3.connect(device_db)
        try:
            return device_conn.execute("SELECT 1 FROM whatsmeow_device LIMIT 1").fetchone() is None
        finally:
            device_conn.close()
    except sqlite3.Error:
        # Locked or not migrated yet: pairing state is unknown, so do not claim it.
        return False

def _connect_messages_db() -> sqlite3.Connection:
    """Open the message index, or say why there is none.

    sqlite3.connect() would create a missing file, and the read tools would then
    report "no results" on a machine that was never paired.
    """
    pairing_help = (
        "Run scripts/start-bridge.sh from the plugin directory in a visible terminal "
        "and scan the QR code."
    )
    if not os.path.isfile(MESSAGES_DB_PATH) or os.path.getsize(MESSAGES_DB_PATH) == 0:
        raise RuntimeError(
            f"No WhatsApp message index at {MESSAGES_DB_PATH}. The bridge has not been "
            f"paired or has not finished its first start. {pairing_help}"
        )
    conn = sqlite3.connect(MESSAGES_DB_PATH)
    try:
        never_paired = _never_paired(conn)
    except sqlite3.Error:
        conn.close()
        raise
    if never_paired:
        conn.close()
        raise RuntimeError(f"WhatsApp is not paired with a phone yet. {pairing_help}")
    return conn

def _canonical_media_path(media_path: str) -> Tuple[Optional[str], Optional[str]]:
    expanded_path = os.path.expanduser(media_path)
    if not os.path.isabs(expanded_path):
        return None, "Media path must be an absolute path to avoid sending an unintended local file"

    resolved_path = os.path.realpath(expanded_path)
    if not os.path.isfile(resolved_path):
        return None, f"Media file not found: {resolved_path}"
    return resolved_path, None

@dataclass
class Message:
    timestamp: datetime
    sender: str
    content: str
    is_from_me: bool
    chat_jid: str
    id: str
    chat_name: Optional[str] = None
    media_type: Optional[str] = None

@dataclass
class WhatsAppEvent:
    timestamp: datetime
    sender: str
    is_from_me: bool
    chat_jid: str
    id: str
    name: str
    description: Optional[str] = None
    chat_name: Optional[str] = None
    location_name: Optional[str] = None
    location_address: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    join_link: Optional[str] = None
    start_time: Optional[int] = None
    end_time: Optional[int] = None
    is_canceled: bool = False
    extra_guests_allowed: bool = False
    is_schedule_call: bool = False
    has_reminder: bool = False
    reminder_offset_sec: Optional[int] = None

@dataclass
class Chat:
    jid: str
    name: Optional[str]
    last_message_time: Optional[datetime]
    last_message: Optional[str] = None
    last_sender: Optional[str] = None
    last_is_from_me: Optional[bool] = None

    @property
    def is_group(self) -> bool:
        """Determine if chat is a group based on JID pattern."""
        return self.jid.endswith("@g.us")

@dataclass
class Contact:
    phone_number: str
    name: Optional[str]
    jid: str

@dataclass
class MessageContext:
    message: Message
    before: List[Message]
    after: List[Message]

def get_sender_name(sender_jid: str) -> str:
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        # First try matching by exact JID
        cursor.execute("""
            SELECT name
            FROM chats
            WHERE jid = ?
            LIMIT 1
        """, (sender_jid,))
        
        result = cursor.fetchone()
        
        # If no result, try looking for the number within JIDs
        if not result:
            # Extract the phone number part if it's a JID
            if '@' in sender_jid:
                phone_part = sender_jid.split('@')[0]
            else:
                phone_part = sender_jid
                
            cursor.execute("""
                SELECT name
                FROM chats
                WHERE jid LIKE ?
                LIMIT 1
            """, (f"%{phone_part}%",))
            
            result = cursor.fetchone()
        
        if result and result[0]:
            return result[0]
        else:
            return sender_jid
        
    except sqlite3.Error as e:
        _err(f"Database error while getting sender name: {e}")
        return sender_jid
    finally:
        if 'conn' in locals():
            conn.close()

def format_message(message: Message, show_chat_info: bool = True) -> None:
    """Print a single message with consistent formatting."""
    output = ""
    
    if show_chat_info and message.chat_name:
        output += f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] Chat: {message.chat_name} "
    else:
        output += f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] "
        
    content_prefix = ""
    if hasattr(message, 'media_type') and message.media_type:
        content_prefix = f"[{message.media_type} - Message ID: {message.id} - Chat JID: {message.chat_jid}] "
    
    try:
        sender_name = get_sender_name(message.sender) if not message.is_from_me else "Me"
        output += f"From: {sender_name}: {content_prefix}{message.content}\n"
    except Exception as e:
        _err(f"Error formatting message: {e}")
    return output

def format_messages_list(messages: List[Message], show_chat_info: bool = True) -> None:
    output = ""
    if not messages:
        output += "No messages to display."
        return output
    
    for message in messages:
        output += format_message(message, show_chat_info)
    return output

def _format_event_time(raw_time: Optional[int]) -> str:
    if not raw_time:
        return ""

    try:
        timestamp = raw_time / 1000 if raw_time > 10_000_000_000 else raw_time
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return str(raw_time)

def format_event(event: WhatsAppEvent, show_chat_info: bool = True) -> str:
    output = ""
    if show_chat_info and event.chat_name:
        output += f"[{event.timestamp:%Y-%m-%d %H:%M:%S}] Chat: {event.chat_name} "
    else:
        output += f"[{event.timestamp:%Y-%m-%d %H:%M:%S}] "

    sender_name = get_sender_name(event.sender) if not event.is_from_me else "Me"
    status = " canceled" if event.is_canceled else ""
    event_name = event.name or "(untitled event)"
    output += (
        f"From: {sender_name}: [event{status} - Message ID: {event.id} - "
        f"Chat JID: {event.chat_jid}] {event_name}"
    )

    details = []
    start_time = _format_event_time(event.start_time)
    end_time = _format_event_time(event.end_time)
    if start_time:
        details.append(f"start: {start_time}")
    if end_time:
        details.append(f"end: {end_time}")
    if event.description:
        details.append(f"description: {event.description}")
    if event.location_name or event.location_address:
        location = " / ".join(part for part in [event.location_name, event.location_address] if part)
        details.append(f"location: {location}")
    if event.latitude is not None and event.longitude is not None:
        details.append(f"coords: {event.latitude}, {event.longitude}")
    if event.join_link:
        details.append(f"join_link: {event.join_link}")
    if event.has_reminder:
        details.append(f"reminder_offset_sec: {event.reminder_offset_sec or 0}")
    if event.extra_guests_allowed:
        details.append("extra guests allowed")
    if event.is_schedule_call:
        details.append("scheduled call")

    if details:
        output += " | " + " | ".join(details)
    output += "\n"
    return output

def format_events_list(events: List[WhatsAppEvent], show_chat_info: bool = True) -> str:
    if not events:
        return (
            "No events to display. The bridge event index is empty or no indexed "
            "events matched; on macOS, use list_desktop_events while the WhatsApp "
            "Desktop group event drawer is open to read drawer-only events."
        )

    output = ""
    for event in events:
        output += format_event(event, show_chat_info)
    return output

def list_events(
    after: Optional[str] = None,
    before: Optional[str] = None,
    chat_jid: Optional[str] = None,
    query: Optional[str] = None,
    include_canceled: bool = True,
    limit: int = 20,
    page: int = 0
) -> List[WhatsAppEvent]:
    """Get native WhatsApp events captured by the bridge."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()

        query_parts = ["""
            SELECT events.timestamp, events.sender, chats.name, events.is_from_me, chats.jid,
                   events.id, events.name, events.description, events.location_name,
                   events.location_address, events.latitude, events.longitude, events.join_link,
                   events.start_time, events.end_time, events.is_canceled,
                   events.extra_guests_allowed, events.is_schedule_call, events.has_reminder,
                   events.reminder_offset_sec
            FROM events
            JOIN chats ON events.chat_jid = chats.jid
        """]
        where_clauses = []
        params = []

        if after:
            try:
                after = datetime.fromisoformat(after)
            except ValueError:
                raise ValueError(f"Invalid date format for 'after': {after}. Please use ISO-8601 format.")
            where_clauses.append("events.timestamp > ?")
            params.append(after)

        if before:
            try:
                before = datetime.fromisoformat(before)
            except ValueError:
                raise ValueError(f"Invalid date format for 'before': {before}. Please use ISO-8601 format.")
            where_clauses.append("events.timestamp < ?")
            params.append(before)

        if chat_jid:
            where_clauses.append("events.chat_jid = ?")
            params.append(chat_jid)

        if query:
            where_clauses.append("""
                (
                    LOWER(events.name) LIKE LOWER(?)
                    OR LOWER(events.description) LIKE LOWER(?)
                    OR LOWER(events.location_name) LIKE LOWER(?)
                    OR LOWER(events.location_address) LIKE LOWER(?)
                )
            """)
            params.extend([f"%{query}%"] * 4)

        if not include_canceled:
            where_clauses.append("events.is_canceled = 0")

        if where_clauses:
            query_parts.append("WHERE " + " AND ".join(where_clauses))

        offset = page * limit
        query_parts.append("ORDER BY events.start_time DESC, events.timestamp DESC")
        query_parts.append("LIMIT ? OFFSET ?")
        params.extend([limit, offset])

        cursor.execute(" ".join(query_parts), tuple(params))
        result = []
        for row in cursor.fetchall():
            result.append(WhatsAppEvent(
                timestamp=datetime.fromisoformat(row[0]),
                sender=row[1],
                chat_name=row[2],
                is_from_me=bool(row[3]),
                chat_jid=row[4],
                id=row[5],
                name=row[6] or "",
                description=row[7],
                location_name=row[8],
                location_address=row[9],
                latitude=row[10],
                longitude=row[11],
                join_link=row[12],
                start_time=row[13],
                end_time=row[14],
                is_canceled=bool(row[15]),
                extra_guests_allowed=bool(row[16]),
                is_schedule_call=bool(row[17]),
                has_reminder=bool(row[18]),
                reminder_offset_sec=row[19]
            ))

        return format_events_list(result, show_chat_info=True)

    except sqlite3.Error as e:
        if "no such table: events" in str(e):
            return (
                "No events to display. Restart the WhatsApp bridge with event "
                "support enabled, then wait for new events or history sync."
            )
        _err(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()

def _run_osascript(script: str, timeout: int = 8) -> Tuple[bool, str]:
    try:
        result = subprocess.run(
            ["osascript"],
            input=script,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return False, "osascript is not available on this system."
    except subprocess.TimeoutExpired:
        return False, "Timed out reading WhatsApp Desktop via macOS accessibility."

    output = (result.stdout or "").strip()
    error = (result.stderr or "").strip()
    if result.returncode != 0:
        return False, error or output or f"osascript exited with status {result.returncode}"
    return True, output

def _desktop_event_descriptions() -> Tuple[bool, List[str], str]:
    script = r'''
on appendLine(accum, valueText)
    if valueText is "" then return accum
    if accum is "" then
        return valueText
    else
        return accum & linefeed & valueText
    end if
end appendLine

tell application "System Events"
    if not (exists process "WhatsApp") then return "ERROR: WhatsApp Desktop is not running."
    tell process "WhatsApp"
        if (count of windows) is 0 then return "ERROR: WhatsApp Desktop has no open window."
        set roots to {}
        try
            set end of roots to sheet 1 of window 1
        end try
        try
            set end of roots to window 1
        end try

        set outText to ""
        repeat with rootItem in roots
            try
                repeat with itemRef in (entire contents of rootItem)
                    set candidate to ""
                    try
                        set candidate to description of itemRef as text
                    end try
                    if candidate does not contain "EventListCell" then
                        try
                            set candidate to value of itemRef as text
                        end try
                    end if
                    if candidate contains "EventListCell" then
                        set outText to my appendLine(outText, candidate)
                    end if
                end repeat
            end try
        end repeat
        return outText
    end tell
end tell
'''
    ok, output = _run_osascript(script)
    if not ok:
        return False, [], output
    if output.startswith("ERROR:"):
        return False, [], output
    rows = [line.strip() for line in output.splitlines() if line.strip()]
    return True, rows, ""

def _press_whatsapp_key(key_code: int) -> None:
    script = f'''
tell application "System Events"
    if exists process "WhatsApp" then
        tell process "WhatsApp"
            set frontmost to true
            key code {key_code}
        end tell
    end if
end tell
'''
    _run_osascript(script, timeout=3)

def _normalize_desktop_event_text(text: str) -> str:
    text = text.replace("\u200e", "")
    text = text.replace("\u202f", " ")
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r",?\s*ID:\s*EventListCell\b", "", text)
    return text.strip(" ,")

def _format_desktop_event_rows(rows: List[str], source_note: str) -> str:
    if not rows:
        return (
            "No WhatsApp Desktop event rows were visible. Open WhatsApp Desktop, open the target group, "
            "go to Group Info > Events, then run list_desktop_events again."
        )

    output = [source_note]
    for idx, row in enumerate(rows, start=1):
        output.append(f"{idx}. {_normalize_desktop_event_text(row)}")
    return "\n".join(output)

def list_desktop_events(
    query: Optional[str] = None,
    limit: int = 100,
    page: int = 0,
    scroll_pages: int = 12,
) -> str:
    """Read visible WhatsApp Desktop group event drawer rows via macOS accessibility."""
    if platform.system() != "Darwin":
        return "list_desktop_events is only available on macOS with WhatsApp Desktop."

    ok, initial_rows, error = _desktop_event_descriptions()
    if not ok:
        return error
    if not initial_rows:
        return _format_desktop_event_rows([], "")

    # Start near the top of the drawer, then page down collecting visible rows.
    for _ in range(max(1, min(scroll_pages, 30))):
        _press_whatsapp_key(116)  # Page Up

    seen = {}
    stable_rounds = 0
    last_count = 0
    for _ in range(max(1, min(scroll_pages, 30)) + 1):
        ok, rows, error = _desktop_event_descriptions()
        if not ok:
            return error
        for row in rows:
            normalized = _normalize_desktop_event_text(row)
            if normalized:
                seen.setdefault(normalized, row)

        if len(seen) == last_count:
            stable_rounds += 1
        else:
            stable_rounds = 0
            last_count = len(seen)
        if stable_rounds >= 2:
            break
        _press_whatsapp_key(121)  # Page Down

    rows = list(seen.values())
    if query:
        needle = query.casefold()
        rows = [row for row in rows if needle in _normalize_desktop_event_text(row).casefold()]

    offset = max(0, page) * max(1, limit)
    rows = rows[offset:offset + max(1, limit)]
    return _format_desktop_event_rows(
        rows,
        "WhatsApp Desktop event drawer rows. Source: currently visible Mac WhatsApp UI, not the bridge event index.",
    )

def backfill_events(chat_jid: str, count: int = 50) -> dict:
    """Request on-demand WhatsApp history sync for a chat so event cards can be indexed."""
    try:
        if not chat_jid:
            return {"success": False, "message": "chat_jid must be provided"}
        if count <= 0:
            count = 50
        if count > 200:
            count = 200

        ready, ready_message = _bridge_ready()
        if not ready:
            return {"success": False, "message": ready_message}

        response = requests.post(
            f"{WHATSAPP_API_BASE_URL}/events/backfill",
            json={"chat_jid": chat_jid, "count": count},
            headers=_bridge_headers(),
            timeout=30,
        )
        if response.status_code in (200, 500):
            return response.json()
        return {
            "success": False,
            "message": f"Error: HTTP {response.status_code} - {response.text}",
        }
    except requests.RequestException as e:
        return {"success": False, "message": f"Request error: {str(e)}"}
    except json.JSONDecodeError:
        return {"success": False, "message": f"Error parsing response: {response.text}"}
    except Exception as e:
        return {"success": False, "message": f"Unexpected error: {str(e)}"}

def list_messages(
    after: Optional[str] = None,
    before: Optional[str] = None,
    sender_phone_number: Optional[str] = None,
    chat_jid: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_context: bool = True,
    context_before: int = 1,
    context_after: int = 1
) -> List[Message]:
    """Get messages matching the specified criteria with optional context."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        # Build base query
        query_parts = ["""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content,
                   messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
        """]
        query_parts.append("JOIN chats ON messages.chat_jid = chats.jid")
        where_clauses = []
        params = []
        
        # Add filters
        if after:
            try:
                after = datetime.fromisoformat(after)
            except ValueError:
                raise ValueError(f"Invalid date format for 'after': {after}. Please use ISO-8601 format.")
            
            where_clauses.append("messages.timestamp > ?")
            params.append(after)

        if before:
            try:
                before = datetime.fromisoformat(before)
            except ValueError:
                raise ValueError(f"Invalid date format for 'before': {before}. Please use ISO-8601 format.")
            
            where_clauses.append("messages.timestamp < ?")
            params.append(before)

        if sender_phone_number:
            where_clauses.append("messages.sender = ?")
            params.append(sender_phone_number)
            
        if chat_jid:
            where_clauses.append("messages.chat_jid = ?")
            params.append(chat_jid)
            
        if query:
            where_clauses.append("LOWER(messages.content) LIKE LOWER(?)")
            params.append(f"%{query}%")
            
        if where_clauses:
            query_parts.append("WHERE " + " AND ".join(where_clauses))
            
        # Add pagination
        offset = page * limit
        query_parts.append("ORDER BY messages.timestamp DESC")
        query_parts.append("LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        
        cursor.execute(" ".join(query_parts), tuple(params))
        messages = cursor.fetchall()
        
        result = []
        for msg in messages:
            message = Message(
                timestamp=datetime.fromisoformat(msg[0]),
                sender=msg[1],
                chat_name=msg[2],
                content=msg[3],
                is_from_me=msg[4],
                chat_jid=msg[5],
                id=msg[6],
                media_type=msg[7]
            )
            result.append(message)
            
        if include_context and result:
            # Add context for each message
            messages_with_context = []
            seen = set()
            for msg in result:
                context = get_message_context(msg.id, context_before, context_after)
                # Neighbouring matches share context, so list each message once.
                for item in (*context.before, context.message, *context.after):
                    key = (item.chat_jid, item.id)
                    if key not in seen:
                        seen.add(key)
                        messages_with_context.append(item)
            
            return format_messages_list(messages_with_context, show_chat_info=True)
            
        # Format and display messages without context
        return format_messages_list(result, show_chat_info=True)    
        
    except sqlite3.Error as e:
        _err(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_message_context(
    message_id: str,
    before: int = 5,
    after: int = 5
) -> MessageContext:
    """Get context around a specific message."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        # Get the target message first
        cursor.execute("""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content,
                   messages.is_from_me, chats.jid, messages.id, messages.chat_jid,
                   messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.id = ?
        """, (message_id,))
        msg_data = cursor.fetchone()
        
        if not msg_data:
            raise ValueError(f"Message with ID {message_id} not found")
            
        target_message = Message(
            timestamp=datetime.fromisoformat(msg_data[0]),
            sender=msg_data[1],
            chat_name=msg_data[2],
            content=msg_data[3],
            is_from_me=msg_data[4],
            chat_jid=msg_data[5],
            id=msg_data[6],
            media_type=msg_data[8]
        )
        
        # Get messages before
        cursor.execute("""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content,
                   messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.chat_jid = ? AND messages.timestamp < ?
            ORDER BY messages.timestamp DESC
            LIMIT ?
        """, (msg_data[7], msg_data[0], before))
        
        before_messages = []
        for msg in cursor.fetchall():
            before_messages.append(Message(
                timestamp=datetime.fromisoformat(msg[0]),
                sender=msg[1],
                chat_name=msg[2],
                content=msg[3],
                is_from_me=msg[4],
                chat_jid=msg[5],
                id=msg[6],
                media_type=msg[7]
            ))
        
        # Get messages after
        cursor.execute("""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content,
                   messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.chat_jid = ? AND messages.timestamp > ?
            ORDER BY messages.timestamp ASC
            LIMIT ?
        """, (msg_data[7], msg_data[0], after))
        
        after_messages = []
        for msg in cursor.fetchall():
            after_messages.append(Message(
                timestamp=datetime.fromisoformat(msg[0]),
                sender=msg[1],
                chat_name=msg[2],
                content=msg[3],
                is_from_me=msg[4],
                chat_jid=msg[5],
                id=msg[6],
                media_type=msg[7]
            ))
        
        return MessageContext(
            message=target_message,
            before=before_messages,
            after=after_messages
        )
        
    except sqlite3.Error as e:
        _err(f"Database error: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()


def list_chats(
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_last_message: bool = True,
    sort_by: str = "last_active"
) -> List[Chat]:
    """Get chats matching the specified criteria."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        if include_last_message:
            last_message_columns = """
                messages.content as last_message,
                messages.sender as last_sender,
                messages.is_from_me as last_is_from_me
            """
        else:
            last_message_columns = """
                NULL as last_message,
                NULL as last_sender,
                NULL as last_is_from_me
            """

        query_parts = [f"""
            SELECT
                chats.jid,
                chats.name,
                chats.last_message_time,
                {last_message_columns}
            FROM chats
        """]

        if include_last_message:
            query_parts.append("""
                LEFT JOIN messages ON messages.id = (
                    SELECT latest.id
                    FROM messages AS latest
                    WHERE latest.chat_jid = chats.jid
                    ORDER BY latest.timestamp DESC, latest.id DESC
                    LIMIT 1
                )
            """)
            
        where_clauses = []
        params = []
        
        if query:
            where_clauses.append("(LOWER(chats.name) LIKE LOWER(?) OR chats.jid LIKE ?)")
            params.extend([f"%{query}%", f"%{query}%"])
            
        if where_clauses:
            query_parts.append("WHERE " + " AND ".join(where_clauses))
            
        # Add sorting
        order_by = "chats.last_message_time DESC" if sort_by == "last_active" else "chats.name"
        query_parts.append(f"ORDER BY {order_by}")
        
        # Add pagination
        offset = (page ) * limit
        query_parts.append("LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        
        cursor.execute(" ".join(query_parts), tuple(params))
        chats = cursor.fetchall()
        
        result = []
        for chat_data in chats:
            chat = Chat(
                jid=chat_data[0],
                name=chat_data[1],
                last_message_time=datetime.fromisoformat(chat_data[2]) if chat_data[2] else None,
                last_message=chat_data[3],
                last_sender=chat_data[4],
                last_is_from_me=chat_data[5]
            )
            result.append(chat)
            
        return result
        
    except sqlite3.Error as e:
        _err(f"Database error while listing chats: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()


def search_contacts(query: str) -> List[Contact]:
    """Search contacts by name or phone number."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        # Split query into characters to support partial matching
        search_pattern = '%' +query + '%'
        
        cursor.execute("""
            SELECT DISTINCT 
                jid,
                name
            FROM chats
            WHERE 
                (LOWER(name) LIKE LOWER(?) OR LOWER(jid) LIKE LOWER(?))
                AND jid NOT LIKE '%@g.us'
            ORDER BY name, jid
            LIMIT 50
        """, (search_pattern, search_pattern))
        
        contacts = cursor.fetchall()
        
        result = []
        for contact_data in contacts:
            contact = Contact(
                phone_number=contact_data[0].split('@')[0],
                name=contact_data[1],
                jid=contact_data[0]
            )
            result.append(contact)
            
        return result
        
    except sqlite3.Error as e:
        _err(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_contact_chats(jid: str, limit: int = 20, page: int = 0) -> List[Chat]:
    """Get all chats involving the contact.
    
    Args:
        jid: The contact's JID to search for
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
    """
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT DISTINCT
                c.jid,
                c.name,
                c.last_message_time,
                m.content as last_message,
                m.sender as last_sender,
                m.is_from_me as last_is_from_me
            FROM chats c
            JOIN messages m ON c.jid = m.chat_jid
            WHERE m.sender = ? OR c.jid = ?
            ORDER BY c.last_message_time DESC
            LIMIT ? OFFSET ?
        """, (jid, jid, limit, page * limit))
        
        chats = cursor.fetchall()
        
        result = []
        for chat_data in chats:
            chat = Chat(
                jid=chat_data[0],
                name=chat_data[1],
                last_message_time=datetime.fromisoformat(chat_data[2]) if chat_data[2] else None,
                last_message=chat_data[3],
                last_sender=chat_data[4],
                last_is_from_me=chat_data[5]
            )
            result.append(chat)
            
        return result
        
    except sqlite3.Error as e:
        _err(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_last_interaction(jid: str) -> str:
    """Get most recent message involving the contact."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT 
                m.timestamp,
                m.sender,
                c.name,
                m.content,
                m.is_from_me,
                c.jid,
                m.id,
                m.media_type
            FROM messages m
            JOIN chats c ON m.chat_jid = c.jid
            WHERE m.sender = ? OR c.jid = ?
            ORDER BY m.timestamp DESC
            LIMIT 1
        """, (jid, jid))
        
        msg_data = cursor.fetchone()
        
        if not msg_data:
            return None
            
        message = Message(
            timestamp=datetime.fromisoformat(msg_data[0]),
            sender=msg_data[1],
            chat_name=msg_data[2],
            content=msg_data[3],
            is_from_me=msg_data[4],
            chat_jid=msg_data[5],
            id=msg_data[6],
            media_type=msg_data[7]
        )
        
        return format_message(message)
        
    except sqlite3.Error as e:
        _err(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()


def get_chat(chat_jid: str, include_last_message: bool = True) -> Optional[Chat]:
    """Get chat metadata by JID."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        query = """
            SELECT 
                c.jid,
                c.name,
                c.last_message_time,
                m.content as last_message,
                m.sender as last_sender,
                m.is_from_me as last_is_from_me
            FROM chats c
        """
        
        if include_last_message:
            query += """
                LEFT JOIN messages m ON c.jid = m.chat_jid 
                AND c.last_message_time = m.timestamp
            """
            
        query += " WHERE c.jid = ?"
        
        cursor.execute(query, (chat_jid,))
        chat_data = cursor.fetchone()
        
        if not chat_data:
            return None
            
        return Chat(
            jid=chat_data[0],
            name=chat_data[1],
            last_message_time=datetime.fromisoformat(chat_data[2]) if chat_data[2] else None,
            last_message=chat_data[3],
            last_sender=chat_data[4],
            last_is_from_me=chat_data[5]
        )
        
    except sqlite3.Error as e:
        _err(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()


def get_direct_chat_by_contact(sender_phone_number: str) -> Optional[Chat]:
    """Get chat metadata by sender phone number."""
    try:
        conn = _connect_messages_db()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT 
                c.jid,
                c.name,
                c.last_message_time,
                m.content as last_message,
                m.sender as last_sender,
                m.is_from_me as last_is_from_me
            FROM chats c
            LEFT JOIN messages m ON c.jid = m.chat_jid 
                AND c.last_message_time = m.timestamp
            WHERE c.jid LIKE ? AND c.jid NOT LIKE '%@g.us'
            LIMIT 1
        """, (f"%{sender_phone_number}%",))
        
        chat_data = cursor.fetchone()
        
        if not chat_data:
            return None
            
        return Chat(
            jid=chat_data[0],
            name=chat_data[1],
            last_message_time=datetime.fromisoformat(chat_data[2]) if chat_data[2] else None,
            last_message=chat_data[3],
            last_sender=chat_data[4],
            last_is_from_me=chat_data[5]
        )
        
    except sqlite3.Error as e:
        _err(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()

def send_message(recipient: str, message: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"

        ready, ready_message = _bridge_ready()
        if not ready:
            return False, ready_message
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "message": message,
        }
        
        response = requests.post(url, json=payload, headers=_bridge_headers(), timeout=30)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_file(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        media_path, path_error = _canonical_media_path(media_path)
        if path_error:
            return False, path_error

        ready, ready_message = _bridge_ready()
        if not ready:
            return False, ready_message
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload, headers=_bridge_headers(), timeout=30)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_audio_message(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        media_path, path_error = _canonical_media_path(media_path)
        if path_error:
            return False, path_error

        if not media_path.endswith(".ogg"):
            try:
                media_path = audio.convert_to_opus_ogg_temp(media_path)
            except Exception as e:
                return False, f"Error converting file to opus ogg. You likely need to install ffmpeg: {str(e)}"

        ready, ready_message = _bridge_ready()
        if not ready:
            return False, ready_message
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload, headers=_bridge_headers(), timeout=30)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def add_group_participants(group_jid: str, participants: List[str]) -> Tuple[bool, str, List[dict]]:
    try:
        if not group_jid:
            return False, "Group JID must be provided", []

        if not group_jid.endswith("@g.us"):
            return False, "Group JID must end with @g.us", []

        cleaned_participants = [p.strip() for p in participants if p and p.strip()]
        if not cleaned_participants:
            return False, "At least one participant must be provided", []

        ready, ready_message = _bridge_ready()
        if not ready:
            return False, ready_message, []

        url = f"{WHATSAPP_API_BASE_URL}/groups/participants/add"
        payload = {
            "group_jid": group_jid,
            "participants": cleaned_participants,
        }

        response = requests.post(url, json=payload, headers=_bridge_headers(), timeout=30)
        if response.status_code in (200, 500):
            result = response.json()
            return (
                result.get("success", False),
                result.get("message", "Unknown response"),
                result.get("participants", []),
            )
        return False, f"Error: HTTP {response.status_code} - {response.text}", []

    except requests.RequestException as e:
        return False, f"Request error: {str(e)}", []
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}", []
    except Exception as e:
        return False, f"Unexpected error: {str(e)}", []

def get_group_invite_link(group_jid: str, reset: bool = False) -> Tuple[bool, str, Optional[str]]:
    try:
        if not group_jid:
            return False, "Group JID must be provided", None

        if not group_jid.endswith("@g.us"):
            return False, "Group JID must end with @g.us", None

        ready, ready_message = _bridge_ready()
        if not ready:
            return False, ready_message, None

        url = f"{WHATSAPP_API_BASE_URL}/groups/invite-link"
        payload = {
            "group_jid": group_jid,
            "reset": reset,
        }

        response = requests.post(url, json=payload, headers=_bridge_headers(), timeout=30)
        if response.status_code in (200, 500):
            result = response.json()
            return (
                result.get("success", False),
                result.get("message", "Unknown response"),
                result.get("invite_link"),
            )
        return False, f"Error: HTTP {response.status_code} - {response.text}", None

    except requests.RequestException as e:
        return False, f"Request error: {str(e)}", None
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}", None
    except Exception as e:
        return False, f"Unexpected error: {str(e)}", None

def create_group(name: str, participants: List[str]) -> Tuple[bool, str, Optional[str], List[dict]]:
    try:
        if not name:
            return False, "Group name must be provided", None, []

        cleaned_participants = [p.strip() for p in participants if p and p.strip()]
        if not cleaned_participants:
            return False, "At least one participant must be provided", None, []

        ready, ready_message = _bridge_ready()
        if not ready:
            return False, ready_message, None, []

        url = f"{WHATSAPP_API_BASE_URL}/groups/create"
        payload = {
            "name": name,
            "participants": cleaned_participants,
        }

        response = requests.post(url, json=payload, headers=_bridge_headers(), timeout=30)
        if response.status_code in (200, 500):
            result = response.json()
            return (
                result.get("success", False),
                result.get("message", "Unknown response"),
                result.get("group_jid"),
                result.get("participants", []),
            )
        return False, f"Error: HTTP {response.status_code} - {response.text}", None, []

    except requests.RequestException as e:
        return False, f"Request error: {str(e)}", None, []
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}", None, []
    except Exception as e:
        return False, f"Unexpected error: {str(e)}", None, []

def download_media(message_id: str, chat_jid: str) -> Optional[str]:
    """Download media from a message and return the local file path.
    
    Args:
        message_id: The ID of the message containing the media
        chat_jid: The JID of the chat containing the message
    
    Returns:
        The local file path if download was successful, None otherwise
    """
    try:
        ready, ready_message = _bridge_ready()
        if not ready:
            _err(ready_message)
            return None

        url = f"{WHATSAPP_API_BASE_URL}/download"
        payload = {
            "message_id": message_id,
            "chat_jid": chat_jid
        }
        
        response = requests.post(url, json=payload, headers=_bridge_headers(), timeout=30)
        
        if response.status_code == 200:
            result = response.json()
            if result.get("success", False):
                path = result.get("path")
                _err(f"Media downloaded successfully: {path}")
                return path
            else:
                _err(f"Download failed: {result.get('message', 'Unknown error')}")
                return None
        else:
            _err(f"Error: HTTP {response.status_code} - {response.text}")
            return None
            
    except requests.RequestException as e:
        _err(f"Request error: {str(e)}")
        return None
    except json.JSONDecodeError:
        _err(f"Error parsing response: {response.text}")
        return None
    except Exception as e:
        _err(f"Unexpected error: {str(e)}")
        return None
