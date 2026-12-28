"""WebDriver BiDi bridge for live Chess.com control in Floorp / Firefox-based browsers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import itertools
import json
from typing import Any

import websockets

from .dom_scripts import (
    READ_STATE_JS,
    build_click_action_js,
    build_click_play_button_js,
    build_promotion_coords_js,
    build_select_time_control_js,
    build_square_coords_js,
)

StateCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


class BidiBridge:
    """Connects to an isolated Floorp / Firefox instance via localhost WebDriver BiDi WebSocket."""

    def __init__(
        self,
        port: int = 9222,
        host: str = "127.0.0.1",
        poll_interval_ms: int = 200,
        move_method: str = "click",
        click_delay_ms: int = 45,
        block_heavy_assets: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.poll_interval_ms = max(80, poll_interval_ms)
        self.move_method = move_method
        self.click_delay_ms = max(15, click_delay_ms)
        self.block_heavy_assets = block_heavy_assets
        self.backend_label = "BIDI"

        self._ws: Any = None
        self._id_gen = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._recv_task: asyncio.Task[None] | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._on_state: StateCallback | None = None
        self._connected = False
        self._context_id: str = ""
        self._target_url: str = ""

    @property
    def connected(self) -> bool:
        return self._connected and self._ws is not None and bool(self._context_id)

    async def connect(self, on_state: StateCallback | None = None) -> str:
        """Connect to the WebDriver BiDi `/session` WebSocket and start polling Chess.com state."""
        self._on_state = on_state
        ws_url = f"ws://{self.host}:{self.port}/session"
        self._ws = await websockets.connect(ws_url, max_size=4 * 1024 * 1024)
        self._connected = True
        self._recv_task = asyncio.create_task(self._recv_loop())

        await self._call("session.new", {"capabilities": {}})
        ctx_id, page_url = await self._select_context()
        self._context_id = ctx_id
        self._target_url = page_url
        self._poll_task = asyncio.create_task(self._poll_loop())
        return page_url

    async def _select_context(self) -> tuple[str, str]:
        res = await self._call("browsingContext.getTree", {})
        contexts = res.get("contexts") or []
        if not contexts:
            created = await self._call("browsingContext.create", {"type": "tab"})
            return str(created["context"]), "about:blank"
        for ctx in contexts:
            if "chess.com" in str(ctx.get("url", "")):
                return str(ctx["context"]), str(ctx.get("url", ""))
        first = contexts[0]
        return str(first["context"]), str(first.get("url", ""))

    async def disconnect(self) -> None:
        self._connected = False
        for task in (self._poll_task, self._recv_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._poll_task = None
        self._recv_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()

    async def _recv_loop(self) -> None:
        try:
            assert self._ws is not None
            async for raw in self._ws:
                msg = json.loads(raw)
                msg_id = msg.get("id")
                if msg_id is not None and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if not fut.done():
                        fut.set_result(msg)
        except Exception:
            self._connected = False

    async def _call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        if not self._ws:
            raise RuntimeError("BiDi WebSocket is not connected")
        cmd_id = next(self._id_gen)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[cmd_id] = fut
        payload = {"id": cmd_id, "method": method, "params": params or {}}
        try:
            await self._ws.send(json.dumps(payload))
            res = await asyncio.wait_for(fut, timeout=timeout)
        except Exception as exc:
            self._pending.pop(cmd_id, None)
            if "closed" in exc.__class__.__name__.lower() or "closed" in str(exc).lower():
                self._connected = False
            raise RuntimeError(f"Browser connection closed ({exc.__class__.__name__})") from exc
        if res.get("type") == "error":
            raise RuntimeError(str(res.get("message") or res.get("error") or res))
        return res.get("result", {})

    async def eval_js(self, expression: str) -> Any:
        # Wrap with JSON.stringify so complex DOM snapshots deserialize identically to CDP returnByValue
        wrapped = (
            "(() => { try { const __v = (" + expression.strip() + "); "
            "return __v === undefined ? null : JSON.stringify(__v); } "
            "catch (__e) { return null; } })()"
        )
        res = await self._call(
            "script.evaluate",
            {
                "expression": wrapped,
                "target": {"context": self._context_id},
                "awaitPromise": False,
                "resultOwnership": "none",
            },
        )
        if res.get("type") != "success":
            return None
        val = res.get("result") or {}
        if val.get("type") == "string":
            raw = val.get("value", "")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
        if val.get("type") in ("null", "undefined"):
            return None
        return val.get("value")

    async def read_state(self) -> dict[str, Any] | None:
        # Keep tracking the active Chess.com tab if the user opened a new tab in Floorp
        try:
            ctx_id, page_url = await self._select_context()
            self._context_id = ctx_id
            self._target_url = page_url
        except Exception:
            pass
        val = await self.eval_js(READ_STATE_JS)
        return val if isinstance(val, dict) else None

    async def _poll_loop(self) -> None:
        try:
            while self._connected:
                try:
                    state = await self.read_state()
                    if state and self._on_state is not None:
                        ret = self._on_state(state)
                        if asyncio.iscoroutine(ret):
                            await ret
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                await asyncio.sleep(self.poll_interval_ms / 1000.0)
        except asyncio.CancelledError:
            pass

    async def _mouse_click(self, x: int, y: int, button: int = 0) -> None:
        await self._call(
            "input.performActions",
            {
                "context": self._context_id,
                "actions": [
                    {
                        "type": "pointer",
                        "id": "mouse",
                        "parameters": {"pointerType": "mouse"},
                        "actions": [
                            {"type": "pointerMove", "x": int(x), "y": int(y), "origin": "viewport"},
                            {"type": "pointerDown", "button": button},
                            {"type": "pause", "duration": 20},
                            {"type": "pointerUp", "button": button},
                        ],
                    }
                ],
            },
        )

    async def _mouse_drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        await self._call(
            "input.performActions",
            {
                "context": self._context_id,
                "actions": [
                    {
                        "type": "pointer",
                        "id": "mouse",
                        "parameters": {"pointerType": "mouse"},
                        "actions": [
                            {"type": "pointerMove", "x": int(x1), "y": int(y1), "origin": "viewport"},
                            {"type": "pointerDown", "button": 0},
                            {"type": "pause", "duration": self.click_delay_ms},
                            {"type": "pointerMove", "x": int(x2), "y": int(y2), "origin": "viewport"},
                            {"type": "pause", "duration": 20},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ],
            },
        )

    async def send_move(self, from_sq: str, to_sq: str, promotion: str | None = None) -> tuple[bool, str]:
        """Dispatch genuine trusted browser pointer events to make a move on Chess.com."""
        coords = await self.eval_js(build_square_coords_js(from_sq, to_sq))
        if not isinstance(coords, dict) or not coords.get("ok"):
            return False, str((coords or {}).get("error") or "Unable to locate squares on Chess.com board")

        p1 = coords["from"]
        p2 = coords["to"]
        try:
            if self.move_method == "drag":
                await self._mouse_drag(p1["x"], p1["y"], p2["x"], p2["y"])
            else:
                await self._mouse_click(p1["x"], p1["y"])
                await asyncio.sleep(self.click_delay_ms / 1000.0)
                await self._mouse_click(p2["x"], p2["y"])
        except RuntimeError as exc:
            if "out of bounds" in str(exc).lower():
                return False, "Board square outside Floorp viewport — maximize Floorp or run :headless"
            raise

        if promotion:
            for _ in range(8):
                await asyncio.sleep(0.05)
                promo = await self.eval_js(build_promotion_coords_js(promotion))
                if isinstance(promo, dict) and promo.get("ok"):
                    await self._mouse_click(promo["x"], promo["y"])
                    break

        return True, f"Sent {from_sq}->{to_sq}" + (f"={promotion.upper()}" if promotion else "")

    async def cancel_premove(self) -> None:
        """Right-click the Chess.com board to clear any native browser premove highlight."""
        coords = await self.eval_js(build_square_coords_js("e4", "e4"))
        if isinstance(coords, dict) and coords.get("ok"):
            p = coords["from"]
            await self._mouse_click(p["x"], p["y"], button=2)

    async def navigate(self, url: str) -> None:
        await self._call(
            "browsingContext.navigate",
            {"context": self._context_id, "url": url, "wait": "interactive"},
            timeout=15.0,
        )

    async def trigger_action(self, action: str) -> tuple[bool, str]:
        res = await self.eval_js(build_click_action_js(action))
        if isinstance(res, dict) and res.get("ok"):
            return True, f"Action '{action}' triggered"
        return False, str((res or {}).get("error") or f"Action '{action}' failed")

    async def start_match(self, time_control: str = "") -> tuple[bool, str]:
        """Select a time control (if given) and click Play via genuine BiDi mouse events."""
        async def _safe_click(x: int, y: int) -> bool:
            try:
                await self._mouse_click(x, y)
                return True
            except RuntimeError as exc:
                if "out of bounds" in str(exc).lower():
                    return False
                raise

        async def _js_click_at(x: int, y: int) -> bool:
            res = await self.eval_js(
                f"(() => {{ const el = document.elementFromPoint({x}, {y}); "
                "if (el && el.click) { el.click(); return true; } return false; })()"
            )
            return bool(res)

        if time_control:
            res = await self.eval_js(build_select_time_control_js(time_control))
            if isinstance(res, dict) and res.get("action") == "open_selector" and "x" in res:
                tx, ty = int(res["x"]), int(res["y"])
                if not await _safe_click(tx, ty):
                    await _js_click_at(tx, ty)
                await asyncio.sleep(0.35)
                res = await self.eval_js(build_select_time_control_js(time_control))
            if isinstance(res, dict) and res.get("action") == "pick" and "x" in res:
                tx, ty = int(res["x"]), int(res["y"])
                if not await _safe_click(tx, ty):
                    await _js_click_at(tx, ty)
                await asyncio.sleep(0.25)

        play_res = await self.eval_js(build_click_play_button_js())
        if isinstance(play_res, dict) and play_res.get("alreadySearching"):
            return True, "Already searching for a Chess.com opponent..."
        if isinstance(play_res, dict) and play_res.get("ok") and "x" in play_res:
            px, py = int(play_res["x"]), int(play_res["y"])
            clicked = await _safe_click(px, py)
            if not clicked:
                clicked = await _js_click_at(px, py)
            if not clicked:
                return False, "Button is outside Floorp viewport — maximize Floorp or run :headless"
            await asyncio.sleep(0.25)
            label = time_control or "default"
            return True, f"Clicked '{play_res.get('clicked', 'play')}' ({label}) — waiting for match..."
        return False, str((play_res or {}).get("error") or "Open chess.com/play/online and click Play")
