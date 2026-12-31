"""
WebSocket connection manager and endpoint.
Extracted from main.py.
"""
import json
import logging
from typing import Dict, Optional, Set

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from modules.json_helpers import prepare_for_json

# Add the imports required for auth here
from modules.auth import get_auth_manager, LAN_ONLY_SCOPE
from modules.auth_middleware import _verify_session, _derive_session_secret
from modules.auth_network import get_network_resolver

logger = logging.getLogger("websocket")

# Feeds sent only to sockets that ask for them (ConnectionManager.handle_message).
WATCHABLE = frozenset({"zone_spectrum"})


class ConnectionManager:
    """Manages WebSocket connections for real-time updates."""

    def __init__(self):
        self.active_connections = []
        # ws -> username, for sockets that authenticated as someone. Anonymous
        # setup-phase sockets are absent. Used to hang up on a user whose
        # credentials changed and for per-user sends; broadcast goes to all.
        self._owners: Dict[WebSocket, str] = {}
        # ws -> feeds it asked for. A feed in WATCHABLE is costly to produce,
        # so it is computed and sent only while some socket watches it.
        self._watches: Dict[WebSocket, Set[str]] = {}

    async def connect(self, ws: WebSocket, username: Optional[str] = None):
        await ws.accept()
        self.active_connections.append(ws)
        if username:
            self._owners[ws] = username
        logger.info(f"WebSocket connected. Total connections: {len(self.active_connections)}")

    def disconnect(self, ws: WebSocket):
        if ws in self.active_connections:
            self.active_connections.remove(ws)
        self._owners.pop(ws, None)
        self._watches.pop(ws, None)
        logger.info(f"WebSocket disconnected. Total connections: {len(self.active_connections)}")

    def handle_message(self, ws: WebSocket, text: str) -> Optional[dict]:
        """A client message, and the reply to send if it has one. `ping` is
        answered, so a page can tell a dead socket from a quiet one (browsers
        hide protocol pings); `{"type": "watch", "topic", "on"}` picks feeds;
        the rest is ignored."""
        try:
            msg = json.loads(text)
        except ValueError:
            return None
        if not isinstance(msg, dict):
            return None
        if msg.get("type") == "ping":
            return {"type": "pong"}
        if msg.get("type") != "watch":
            return None
        topic = msg.get("topic")
        if topic not in WATCHABLE or ws not in self.active_connections:
            return None
        topics = self._watches.setdefault(ws, set())
        if msg.get("on"):
            topics.add(topic)
        else:
            topics.discard(topic)
        return None

    def watching(self, topic: str) -> bool:
        return any(topic in t for t in self._watches.values())

    async def send_topic(self, topic: str, message: dict) -> None:
        """Send to the sockets watching `topic` only."""
        targets = [ws for ws, t in self._watches.items() if topic in t]
        if not targets:
            return
        json_msg = json.dumps(prepare_for_json(message))
        for ws in targets:
            try:
                await ws.send_text(json_msg)
            except Exception:
                self.disconnect(ws)

    async def send_to_user(self, username: str, message: dict) -> int:
        """Send to every socket authenticated as `username`; returns the count."""
        targets = [ws for ws, owner in self._owners.items() if owner == username]
        if not targets:
            return 0
        json_msg = json.dumps(prepare_for_json(message))
        sent = 0
        for ws in targets:
            try:
                await ws.send_text(json_msg)
                sent += 1
            except Exception:
                self.disconnect(ws)
        return sent

    async def disconnect_user(self, username: str) -> int:
        """Hang up every socket authenticated as `username`; returns the count.

        Credentials are checked when the socket is accepted and never again, so
        a password change would otherwise leave an already-open socket streaming
        until it happened to drop. Clients reconnect on their own and re-present
        whatever credentials they now have.
        """
        doomed = [ws for ws, owner in self._owners.items() if owner == username]
        for ws in doomed:
            try:
                await ws.close(code=1008)   # Policy Violation
            except Exception:
                pass
            self.disconnect(ws)
        if doomed:
            logger.info("Closed %d WebSocket(s) for '%s' after a credential change",
                        len(doomed), username)
        return len(doomed)

    async def broadcast(self, message: dict):
        """Broadcast message to all connected clients with safe JSON serialization."""
        if not self.active_connections:
            return

        try:
            safe_message = prepare_for_json(message)
            json_msg = json.dumps(safe_message)
        except Exception as e:
            logger.error(f"Failed to serialise broadcast message: {e}")
            return

        disconnected = []
        for connection in self.active_connections:
            try:
                await connection.send_text(json_msg)
            except Exception:
                disconnected.append(connection)

        for ws in disconnected:
            self.disconnect(ws)


# Singleton instance
manager = ConnectionManager()


async def broadcast_event(event_type: str, data: dict):
    """Helper to broadcast events via WebSocket. Log lines are kept and given
    an id here, so Debug ▸ Logs can trace them (docs/logbook.md)."""
    if event_type == "log":
        from modules.logbook import get_logbook
        lb = get_logbook()
        if lb is not None:
            data = lb.record_log(data)
    await manager.broadcast({"type": event_type, "payload": data})


def register_websocket_routes(app: FastAPI):
    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        # Auth check: require a valid session cookie OR a bearer token
        # passed as a query param (?token=...)
        auth_mgr = get_auth_manager()
        authenticated = False
        auth_username = None

        if auth_mgr:
            # Try cookie first
            cookie = ws.cookies.get("zmm_session")
            if cookie:
                secret = _derive_session_secret(str(auth_mgr.config_path))
                username = _verify_session(cookie, secret, auth=auth_mgr)
                if username and username in auth_mgr.users:
                    user = auth_mgr.users[username]
                    if not user.disabled:
                        authenticated = True
                        auth_username = username

            # Fallback: ?token=... for programmatic clients
            if not authenticated:
                token = ws.query_params.get("token")
                if token:
                    verified = auth_mgr.verify_token(token)
                    if verified:
                        authenticated = True
                        auth_username = verified[0].username

        # First-run gate, mirroring auth_middleware's /api/setup/* window: while no
        # enabled admin exists the wizard runs anonymously and needs this WS for
        # scan progress. LAN only; self-closes once an admin is created.
        if not authenticated and auth_mgr:
            no_admin_yet = not any(
                (not u.disabled)
                and ("admins" in u.groups or "admin" in u.extra_scopes)
                for u in auth_mgr.users.values()
            )
            if no_admin_yet:
                resolver = get_network_resolver()
                is_lan = True
                if resolver is not None:
                    is_lan = resolver.is_lan(resolver.resolve(ws))
                if is_lan:
                    authenticated = True
                    logger.info("WebSocket accepted anonymously (setup phase, "
                                "no admin user yet, LAN client)")

        # LAN-only accounts may not connect from outside the LAN. The
        # resolver duck-types over WebSocket (it only touches .headers
        # and .client, both present on Starlette WebSockets).
        if authenticated and auth_username:
            resolver = get_network_resolver()
            if resolver is not None:
                client_ip = resolver.resolve(ws)
                if (
                        not resolver.is_lan(client_ip)
                        and LAN_ONLY_SCOPE
                        in auth_mgr.resolve_user_scopes(auth_username)
                ):
                    logger.warning(
                        f"WebSocket rejected: {auth_username} is LAN-only "
                        f"but connected from {client_ip}"
                    )
                    authenticated = False

        if not authenticated:
            await ws.close(code=1008)  # Policy Violation
            logger.warning("WebSocket connection rejected (no auth)")
            return

        await manager.connect(ws, auth_username)
        try:
            while True:
                data = await ws.receive_text()
                logger.debug(f"WebSocket received: {data}")
                reply = manager.handle_message(ws, data)
                if reply:
                    await ws.send_text(json.dumps(reply))
        except WebSocketDisconnect:
            manager.disconnect(ws)
        except Exception as e:
            logger.warning(f"WebSocket error: {e}")
            manager.disconnect(ws)