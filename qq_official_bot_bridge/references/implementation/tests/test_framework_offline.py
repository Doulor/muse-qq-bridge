#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline tests for the framework additions: personal-only routing,
config hot reload, the actions runner and the admin API.

Same style as test_bridge_offline.py: stub API, fabricated events, a
scratch QQ_BRIDGE_HOME.  Run with the bridge venv:

    .venv/bin/python tests/test_framework_offline.py
"""
import asyncio
import json
import os
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

SCRATCH = Path(tempfile.mkdtemp(prefix="qqbridge-fw-test-"))
os.environ["QQ_BRIDGE_HOME"] = str(SCRATCH)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import daemon  # noqa: E402
from admin import AdminFacade, AdminServer  # noqa: E402
from qqbot_agent_sdk import InboundEvent  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))


class StubAPI:
    def __init__(self):
        self.sent = []
        self.typing = []
        self.requests = []

    async def post_c2c_message(self, user_id, msg, **kw):
        self.sent.append({"route": "c2c", "target": user_id, "content": msg.content,
                          "msg_id": msg.msg_id, "msg_seq": msg.msg_seq})
        return {"id": "sent"}

    async def post_group_message(self, group_id, msg, **kw):
        self.sent.append({"route": "group", "target": group_id, "content": msg.content})
        return {"id": "sent"}

    async def post_guild_message(self, channel_id, msg, **kw):
        self.sent.append({"route": "guild", "target": channel_id, "content": msg.content})
        return {"id": "sent"}

    async def send_text(self, chat_type, chat_id, content, **kw):
        self.sent.append({"route": f"text:{chat_type}", "target": chat_id,
                          "content": content, "msg_id": kw.get("reply_to")})
        return {"id": "sent"}

    async def send_typing(self, chat_id, msg_id, **kw):
        self.typing.append((chat_id, msg_id))

    async def request(self, method, path, body=None, **kw):
        self.requests.append((method, path))
        return {"ok": True, "path": path}

    async def acknowledge_interaction(self, interaction_id, code=0, **kw):
        self.sent.append({"route": "ack", "target": interaction_id})


def make_bridge(cfg_overrides=None):
    cfg = dict(daemon.DEFAULT_CONFIG)
    cfg.update({
        "allow_openids": ["OWNER1"],
        "reply_window_seconds": 300,
        "max_replies_per_message": 4,
        "proactive_retries": 1,
        "proactive_retry_delay_seconds": 0,
        "typing": True,
    })
    if cfg_overrides:
        cfg.update(cfg_overrides)
    api = StubAPI()
    bridge = daemon.Bridge("1234567890", api, cfg, http_client=None)
    return bridge, api


def fresh_dirs():
    for d in (daemon.INBOX, daemon.OUTBOX, daemon.PROACTIVE, daemon.DONE,
              daemon.STATE, daemon.EVENTS, daemon.ACTIONS):
        d.mkdir(parents=True, exist_ok=True)
        for p in d.glob("*"):
            if p.is_file():
                p.unlink()


def fake_event(msg_id="M1", sender="GUEST1", content="hi there", scope="c2c",
               chat_id=None, event_type="C2C_MESSAGE_CREATE"):
    return InboundEvent(
        event_type=event_type, chat_id=chat_id or sender, user_id=sender,
        chat_scope=scope, content=content, message_id=msg_id,
        timestamp="", message_type=0, attachments=[], msg_elements=None, raw={},
    )


def patch_parser(bridge, event):
    bridge.parser = type("P", (), {"parse": staticmethod(lambda et, raw: event)})()


async def t_personal_routing():
    fresh_dirs()
    bridge, api = make_bridge()
    patch_parser(bridge, fake_event(msg_id="M2", sender="OWNER1", chat_id="OWNER1"))
    await bridge.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    rec_file = daemon.INBOX / "M2.json"
    check("personal: owner lands in inbox", rec_file.exists())
    if rec_file.exists():
        rec = json.loads(rec_file.read_text())
        check("personal: record tier is owner", rec.get("tier") == "owner")
    patch_parser(bridge, fake_event(sender="STRANGER1"))
    await bridge.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    check("personal: stranger dropped, no record anywhere",
          not (daemon.INBOX / "M1.json").exists()
          and not (daemon.DONE / "M1.json").exists())
    bridge2, _ = make_bridge({"block_openids": ["OWNER1"]})
    patch_parser(bridge2, fake_event(msg_id="M3", sender="OWNER1", chat_id="OWNER1"))
    await bridge2.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    check("personal: blocklisted sender dropped even if allowlisted",
          not (daemon.INBOX / "M3.json").exists())


async def t_quick_commands():
    fresh_dirs()
    bridge, api = make_bridge()
    patch_parser(bridge, fake_event(msg_id="Q1", sender="OWNER1", chat_id="OWNER1",
                                    content="ping"))
    await bridge.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    rec = json.loads((daemon.INBOX / "Q1.json").read_text())
    check("quick: ping record marked quick_command", rec.get("quick_command") is True)
    out = daemon.OUTBOX / "Q1.json"
    check("quick: daemon wrote the pong reply itself", out.exists()
          and "pong" in out.read_text())
    await bridge._handle_outbox_file(out)
    check("quick: pong sent through the pipeline",
          any("pong" in str(s.get("content")) for s in api.sent)
          and len(list(daemon.DONE.glob("Q1.SENT"))) == 1)
    patch_parser(bridge, fake_event(msg_id="Q2", sender="OWNER1", chat_id="OWNER1",
                                    content="状态"))
    await bridge.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    check("quick: 状态 answered by daemon",
          (daemon.OUTBOX / "Q2.json").exists()
          and "桥状态" in (daemon.OUTBOX / "Q2.json").read_text())
    bridge_named, _ = make_bridge({"agent_name": "小助手"})
    help_text = bridge_named._quick_command_reply("帮助")
    default_help = bridge._quick_command_reply("帮助")
    check("quick: help uses configured agent_name, no hardcoded name",
          help_text is not None and "小助手" in help_text
          and "Muse" not in help_text
          and default_help is not None and "Muse" in default_help)
    patch_parser(bridge, fake_event(msg_id="Q3", sender="OWNER1", chat_id="OWNER1",
                                    content="状态怎么样"))
    await bridge.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    check("quick: non-exact text still goes to the agent",
          (daemon.INBOX / "Q3.json").exists()
          and not (daemon.OUTBOX / "Q3.json").exists())


class FakeDownloader:
    async def download_image(self, url, content_type, original_name=""):
        return "/cache/img_test.png"

    async def download_document(self, url, original_name=""):
        return "/cache/doc_test.bin"


def make_attachment(filename="pic.png", content_type="image/png",
                    url="https://cdn.example/pic.png", size=1024):
    from types import SimpleNamespace
    return SimpleNamespace(filename=filename, content_type=content_type,
                           resolved_url=url, size=size, width=10, height=10,
                           voice_wav_url="")


async def t_predownload():
    fresh_dirs()
    bridge, api = make_bridge()
    bridge.downloader = FakeDownloader()
    ev = fake_event(msg_id="P1", sender="OWNER1", chat_id="OWNER1", content="")
    ev.attachments = [make_attachment()]
    patch_parser(bridge, ev)
    await bridge.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    await asyncio.sleep(0.2)
    rec = json.loads((daemon.INBOX / "P1.json").read_text())
    check("predownload: local_path patched into the record",
          rec["attachments"][0].get("local_path") == "/cache/img_test.png")
    bridge2, _ = make_bridge({"predownload_max_bytes": 10})
    bridge2.downloader = FakeDownloader()
    ev2 = fake_event(msg_id="P2", sender="OWNER1", chat_id="OWNER1", content="")
    ev2.attachments = [make_attachment(size=99999)]
    patch_parser(bridge2, ev2)
    await bridge2.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    await asyncio.sleep(0.2)
    rec2 = json.loads((daemon.INBOX / "P2.json").read_text())
    check("predownload: oversize attachment skipped",
          "local_path" not in rec2["attachments"][0])

    class SlowDownloader:
        async def download_image(self, url, content_type, original_name=""):
            await asyncio.sleep(30)
            return "/cache/never.png"

        async def download_document(self, url, original_name=""):
            await asyncio.sleep(30)
            return "/cache/never.bin"

    bridge3, _ = make_bridge({"predownload_timeout_seconds": 1})
    bridge3.downloader = SlowDownloader()
    ev3 = fake_event(msg_id="P3", sender="OWNER1", chat_id="OWNER1", content="")
    ev3.attachments = [make_attachment()]
    patch_parser(bridge3, ev3)
    await bridge3.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    await asyncio.sleep(1.6)
    rec3 = json.loads((daemon.INBOX / "P3.json").read_text())
    check("predownload: slow CDN times out, no local_path, no hang",
          "local_path" not in rec3["attachments"][0])


async def t_owner_reply_flow():
    fresh_dirs()
    bridge, api = make_bridge()
    patch_parser(bridge, fake_event(msg_id="G1", sender="OWNER1", chat_id="OWNER1",
                                    content="hello bot"))
    await bridge.on_message_event("C2C_MESSAGE_CREATE", {"author": {}})
    (daemon.OUTBOX / "G1.json").write_text(
        json.dumps({"replies": ["hi human", "second part"]}), encoding="utf-8")
    await bridge._handle_outbox_file(daemon.OUTBOX / "G1.json")
    markers = list(daemon.DONE.glob("G1.SENT"))
    check("owner reply: archived SENT", len(markers) == 1)
    check("owner reply: both parts sent",
          len([s for s in api.sent if s["route"] == "c2c"]) == 2)
    check("owner reply: record archived to done",
          not (daemon.INBOX / "G1.json").exists()
          and (daemon.DONE / "G1.json").exists())


def t_sanitize_config():
    cfg, errors = daemon.sanitize_config({"proactive_retries": 5, "typing": False})
    check("sanitize: valid patch merges", not errors
          and cfg["proactive_retries"] == 5 and cfg["typing"] is False)
    _, errors = daemon.sanitize_config({"access_mode": "public"})
    check("sanitize: removed guest-era key rejected as unknown", bool(errors))
    _, errors = daemon.sanitize_config({"nope_key": 1})
    check("sanitize: unknown key rejected", bool(errors))
    _, errors = daemon.sanitize_config({"allow_openids": "notalist"})
    check("sanitize: bad list rejected", bool(errors))


async def t_reload_config():
    fresh_dirs()
    bridge, _ = make_bridge()
    cfg_path = daemon.CONFIG_FILE
    new_cfg = dict(bridge.cfg)
    new_cfg["proactive_retries"] = 7
    cfg_path.write_text(json.dumps(new_cfg), encoding="utf-8")
    # force a different mtime than the one captured at Bridge init
    os.utime(cfg_path, (1_900_000_000, 1_900_000_000))
    changed = bridge.reload_config()
    check("reload: changed config swapped in", changed and bridge.cfg["proactive_retries"] == 7)
    bad = dict(bridge.cfg)
    bad["typing"] = "yes"
    cfg_path.write_text(json.dumps(bad), encoding="utf-8")
    os.utime(cfg_path, (1_900_000_100, 1_900_000_100))
    changed2 = bridge.reload_config()
    check("reload: invalid config rejected, old kept",
          not changed2 and bridge.cfg["typing"] is True)
    cfg_path.unlink()


async def t_actions():
    fresh_dirs()
    bridge, api = make_bridge()
    (daemon.ACTIONS / "a1.json").write_text(
        json.dumps({"action": "get_bot_info", "args": {}}), encoding="utf-8")
    await bridge._handle_action_file(daemon.ACTIONS / "a1.json")
    result_file = daemon.DONE / "a1.result.json"
    check("actions: result written", result_file.exists())
    if result_file.exists():
        result = json.loads(result_file.read_text())
        check("actions: get_bot_info ok via qqapi",
              result.get("ok") is True and ("GET", "/users/@me") in api.requests)
    check("actions: file consumed", not (daemon.ACTIONS / "a1.json").exists())
    (daemon.ACTIONS / "a2.json").write_text(
        json.dumps({"action": "rm_rf_everything", "args": {}}), encoding="utf-8")
    await bridge._handle_action_file(daemon.ACTIONS / "a2.json")
    result2 = json.loads((daemon.DONE / "a2.result.json").read_text())
    check("actions: unknown action refused", result2.get("ok") is False)


def t_admin_http():
    calls = {"push": [], "put": []}

    def put_config(patch):
        merged, errors = daemon.sanitize_config(patch, dict(daemon.DEFAULT_CONFIG))
        if errors:
            return False, "; ".join(errors)
        calls["put"].append(patch)
        return True, "saved"

    def queue_push(payload):
        calls["push"].append(payload)
        return True, "queued"

    facade = AdminFacade(
        status=lambda: {"pid": 1},
        get_config=lambda: dict(daemon.DEFAULT_CONFIG),
        put_config=put_config,
        events_tail=lambda n: [],
        queue_push=queue_push,
    )
    server = AdminServer(18799, "test-token", facade)
    server.start()
    try:
        def call(method, path, body=None, token=None):
            req = urllib.request.Request(
                f"http://127.0.0.1:18799{path}", method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json",
                         **({"X-Admin-Token": token} if token else {})})
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        code, _ = call("GET", "/api/status")
        check("admin: no token -> 401", code == 401)
        code, body = call("GET", "/api/status", token="test-token")
        check("admin: status ok with token", code == 200 and body.get("pid") == 1)
        code, _ = call("PUT", "/api/config", {"proactive_retries": 9}, token="test-token")
        check("admin: valid config put ok", code == 200 and calls["put"])
        code, _ = call("PUT", "/api/config", {"evil_key": 1}, token="test-token")
        check("admin: unknown key -> 400", code == 400)
        code, _ = call("POST", "/api/push",
                       {"scene": "c2c", "target": "X", "content": "hi"}, token="test-token")
        check("admin: push accepted", code == 200 and calls["push"])
    finally:
        server.stop()


async def t_actions_v32():
    fresh_dirs()
    bridge, api = make_bridge()
    cases = [
        ("m1", "get_menu", {}, ("GET", "/v2/menu")),
        ("m2", "list_panels", {"scope": "c2c"},
         ("GET", "/v2/panels?scope=c2c&page=1&page_size=20")),
        ("m3", "set_group_member_mutes",
         {"group_openid": "G1", "members": [{"op": "add", "member_openid": "U1",
                                             "mute_expire_at": 1899999999}]},
         ("POST", "/v2/groups/G1/restrict_chat_setting")),
        ("m4", "upload_prepare_c2c", {"openid": "U9", "body": {"file_size": 10}},
         ("POST", "/v2/users/U9/files/upload_prepare")),
        ("m5", "get_group_bot_state", {"group_openid": "G2"},
         ("GET", "/v2/groups/G2/bot_state")),
        ("m6", "demand_guild_api_permission",
         {"guild_id": "GD1", "path": "/guilds/{guild_id}/members", "method": "GET"},
         ("POST", "/guilds/GD1/api_permission/demand")),
        ("m7", "list_join_strategies", {}, ("GET", "/v2/groups/join_approval_strategy")),
    ]
    for name, action, args, expect in cases:
        f = daemon.ACTIONS / f"{name}.json"
        f.write_text(json.dumps({"action": action, "args": args}), encoding="utf-8")
        await bridge._handle_action_file(f)
        result = json.loads((daemon.DONE / f"{name}.result.json").read_text())
        check(f"v32 actions: {action} -> {expect[0]} {expect[1]}",
              result.get("ok") is True and expect in api.requests)


class FakeWS:
    def __init__(self):
        self.stopped = False
        self.started = []
        self.stop_raises = False

    async def async_stop(self):
        self.stopped = True
        if self.stop_raises:
            raise RuntimeError("stop boom")

    def start(self, url, loop):
        self.started.append(url)


class FakeGatewayAPI:
    def __init__(self, url="wss://example.invalid/ws"):
        self.url = url
        self.raise_on_url = False

    async def get_gateway_url(self):
        if self.raise_on_url:
            raise RuntimeError("no gateway")
        return self.url


async def t_gateway_recovery():
    fresh_dirs()
    # Decision rule (pure): down time, initial-connect guard, cooldown.
    base = dict(healthy=False, ever_ready=True, down_since=100.0, now=300.0,
                threshold=120.0, last_restart=0.0, backoff=60.0)
    check("recovery: down past threshold + cooldown -> restart",
          daemon.should_restart_gateway(**base) is True)
    check("recovery: down under threshold -> no restart",
          daemon.should_restart_gateway(**{**base, "now": 200.0}) is False)
    check("recovery: healthy -> no restart",
          daemon.should_restart_gateway(**{**base, "healthy": True}) is False)
    check("recovery: never ready -> no restart (initial connect)",
          daemon.should_restart_gateway(**{**base, "ever_ready": False}) is False)
    check("recovery: cooldown not passed -> no restart",
          daemon.should_restart_gateway(
              **{**base, "last_restart": 280.0, "backoff": 60.0}) is False)
    check("recovery: no down_since -> no restart",
          daemon.should_restart_gateway(**{**base, "down_since": None}) is False)

    # restart_gateway_client with fake WS + API.
    loop = asyncio.get_running_loop()
    ws = FakeWS()
    api = FakeGatewayAPI()
    ok = await daemon.restart_gateway_client(ws, api, loop)
    check("recovery: restart stops old client and starts fresh",
          ok is True and ws.stopped and ws.started == ["wss://example.invalid/ws"])
    ws2 = FakeWS()
    api2 = FakeGatewayAPI()
    api2.raise_on_url = True
    ok2 = await daemon.restart_gateway_client(ws2, api2, loop)
    check("recovery: gateway URL failure -> False, no start",
          ok2 is False and ws2.stopped and ws2.started == [])
    ws3 = FakeWS()
    ws3.stop_raises = True
    api3 = FakeGatewayAPI()
    ok3 = await daemon.restart_gateway_client(ws3, api3, loop)
    check("recovery: async_stop failure does not block restart",
          ok3 is True and ws3.started == ["wss://example.invalid/ws"])

    # Bridge gateway state transitions + heartbeat payload.
    bridge, _ = make_bridge()
    check("recovery: gateway starts never-ready",
          bridge.gateway_down_since is None and bridge.ever_ready is False)
    bridge.on_ready(SimpleNamespace(
        user=SimpleNamespace(id="BOT1", user_openid="OPEN1")))
    check("recovery: on_ready marks ever_ready and captures ids",
          bridge.ever_ready is True and bridge.gateway_down_since is None
          and "BOT1" in bridge.bot_openids)
    payload = bridge.heartbeat_payload()
    check("recovery: heartbeat reports gateway up",
          payload["gateway_ready"] is True and payload["gateway_down_s"] == 0)
    bridge.on_disconnected()
    check("recovery: on_disconnected clears ids and stamps down_since",
          not bridge.bot_openids and bridge.gateway_down_since is not None)
    payload = bridge.heartbeat_payload()
    check("recovery: heartbeat reports gateway down",
          payload["gateway_ready"] is False and payload["gateway_down_s"] >= 0)
    bridge.on_ready(SimpleNamespace(
        user=SimpleNamespace(id="BOT1", user_openid="OPEN1")))
    check("recovery: second on_ready restores gateway",
          bridge.ever_ready is True and "BOT1" in bridge.bot_openids)

    # Admin POST /api/restart-gateway.
    calls = {"restart": []}

    def restart_gateway():
        calls["restart"].append(True)
        return True, "requested"

    facade = AdminFacade(
        status=lambda: {"pid": 1},
        get_config=lambda: dict(daemon.DEFAULT_CONFIG),
        put_config=lambda p: (True, "saved"),
        events_tail=lambda n: [],
        queue_push=lambda p: (True, "queued"),
        restart_gateway=restart_gateway,
    )
    server = AdminServer(18798, "test-token", facade)
    server.start()
    try:
        def call(method, path, body=None, token="test-token"):
            req = urllib.request.Request(
                f"http://127.0.0.1:18798{path}", method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json",
                         **({"X-Admin-Token": token} if token else {})})
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        code, body = call("POST", "/api/restart-gateway", {})
        check("admin: restart-gateway accepted",
              code == 200 and body.get("ok") is True and calls["restart"])
        code, _ = call("POST", "/api/restart-gateway", {}, token=None)
        check("admin: restart-gateway needs token", code == 401)
    finally:
        server.stop()

    # Same route without the callable configured -> 503.
    facade2 = AdminFacade(
        status=lambda: {"pid": 1},
        get_config=lambda: dict(daemon.DEFAULT_CONFIG),
        put_config=lambda p: (True, "saved"),
        events_tail=lambda n: [],
        queue_push=lambda p: (True, "queued"),
    )
    server2 = AdminServer(18797, "test-token", facade2)
    server2.start()
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:18797/api/restart-gateway", method="POST",
            data=b"{}", headers={"Content-Type": "application/json",
                                 "X-Admin-Token": "test-token"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                code = resp.status
        except urllib.error.HTTPError as e:
            code = e.code
        check("admin: restart-gateway unconfigured -> 503", code == 503)
    finally:
        server2.stop()


async def main():
    await t_personal_routing()
    await t_quick_commands()
    await t_predownload()
    await t_owner_reply_flow()
    t_sanitize_config()
    await t_reload_config()
    await t_actions()
    await t_actions_v32()
    t_admin_http()
    await t_gateway_recovery()
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
