import asyncio
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import codex
import reset_credits as credits
from core import Limit, Snapshot
from reset_credits import Account


class FooterTests(unittest.TestCase):
    def test_label_preserves_project_branch_model_context_limits_and_zero_resets(self):
        state = {
            "thread": {
                "workspace": {"cwd": "/sample/project"},
                "model": {"id": "gpt-6.3-astra", "reasoning_level": "high"},
                "usage": {"context": {"used_percentage": 12}},
            },
            "account": {"rate_limits": [{
                "primary_limit": {"window_minutes": 300, "used_percent": 17},
                "secondary_limit": {"window_minutes": 10080, "used_percent": 4},
            }]},
        }
        with patch.object(codex, "current_account", return_value=Account("demo", 0)), \
                patch("core._arc_mount", return_value=None), patch("core._branch", return_value="dev"), \
                patch("core.open", side_effect=FileNotFoundError, create=True):
            self.assertEqual(codex.render(codex.snapshot(state)),
                             "@demo|project|⎇dev|AST6.3:H|ctx:12%|5h:83%|7d:96%|res:0")

    def test_project_and_branch_keep_both_ends_in_sixteen_columns(self):
        cwd = Path("/sample/0123456789abcdef")
        state = Snapshot("codex", cwd, cwd, "AST", available_resets=3)
        with patch("core._arc_mount", return_value=None), \
                patch("core._branch", return_value="feature/long-branch-1234567"):
            self.assertEqual(codex.render(state), "0123456789abcdef|⎇feature/…1234567|AST|res:3")
            self.assertEqual(codex.render(replace(state, cwd=Path("/abcde世界xyz1234567"))),
                             "abcde世…1234567|⎇feature/…1234567|AST|res:3")

    def test_arc_compares_full_names_before_shortening(self):
        mount = Path("/arc/feature/abcdefgh-shared-1234567")
        state = Snapshot("claude", mount / "demo", mount, "OPS")
        with patch("core._arc_mount", return_value=mount), patch("core._arc_branch") as branch:
            branch.return_value = mount.name
            self.assertEqual(codex.render(state), "demo@⎇abcdefgh…1234567|OPS")
            branch.return_value = "abcdefgh-other-1234567"
            self.assertEqual(codex.render(state), "demo@abcdefgh…1234567|⎇abcdefgh…1234567|OPS")

    def test_delayed_render_never_reuses_previous_login_in_same_directory(self):
        old = Snapshot("codex", Path.cwd(), Path.cwd(), "AST", instance="first")
        with patch.multiple(codex, _pending=Future(), _pending_state=old,
                            _last_text="@first|project|AST", _last_state=old):
            self.assertEqual(codex.footer_text(replace(old, instance="second")), "@second|AST")

    def test_same_label_cannot_reuse_stale_account_limits(self):
        old = Snapshot("codex", Path.cwd(), Path.cwd(), "AST", instance="demo",
                       available_resets=8, limits=(Limit("5h", 64),))
        with patch.multiple(codex, _pending=Future(), _pending_state=old,
                            _last_text="@demo|project|AST|5h:36%|res:8", _last_state=old):
            for state in (replace(old, available_resets=None), replace(old, available_resets=0),
                          replace(old, limits=())):
                with self.subTest(state=state):
                    self.assertEqual(codex.footer_text(state), "@demo|AST")

    def test_running_provider_adopts_edits_and_survives_bad_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("codex.py", "core.py", "layout.py", "snapshot.py", "reset_credits.py"):
                shutil.copy(Path(__file__).with_name(name), root)
            state = {"thread": {"workspace": {"cwd": str(root)}, "model": {"id": "demo"},
                                "usage": {"context": {"used_percentage": 12}}}}
            request = {"jsonrpc": "2.0", "method": "resources/read", "params": {
                "uri": codex.URI, "_meta": {"com.openai/codex-statusline-state": state}}}
            # No real account or VCS commands in this fixture.
            env = dict(os.environ, CODEX_HOME=str(root / ".codex2"), PATH="")
            layout = root / "layout.py"
            layout.write_text("def render(s): return s.model\n")
            with subprocess.Popen([sys.executable, "-B", "-u", "codex.py"], cwd=root, env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
                def expect(number, expected):
                    # The provider can serve the previous frame while its worker finishes.
                    deadline = time.monotonic() + 2
                    while True:
                        print(json.dumps(dict(request, id=number)), file=process.stdin, flush=True)
                        ready, _, _ = select.select([process.stdout], [], [], 2)
                        self.assertTrue(ready, "No reply from the running provider")
                        reply = json.loads(process.stdout.readline())
                        text = json.loads(reply["result"]["contents"][0]["text"])
                        if text == expected or time.monotonic() >= deadline:
                            self.assertEqual(text, expected)
                            return

                expect(1, "demo")
                layout.write_text("from core import context as render\n")
                expect(2, "ctx:12%")
                core = root / "core.py"
                core.write_text(core.read_text().replace("ctx:", "pct:"))
                expect(3, "pct:12%")
                for i, broken in enumerate(("render =", "def render(s): return 1/0"), 4):
                    layout.write_text(broken)
                    expect(i, "pct:12%")
                layout.write_text("from core import Snapshot\n"
                                  "def render(s): return s.instance if isinstance(s, Snapshot) else ''\n")
                expect(6, "codex2")
                # A later snapshot can break an otherwise valid user segment.
                # The emergency response must not depend on the broken edits.
                core.write_text(core.read_text() + "\ndef brief(s): return 1/0\n")
                layout.write_text("def render(s):\n"
                                  "    if s.context_used is not None:\n"
                                  "        return 'ok' if s.model == 'demo' else 1/0\n")
                expect(7, "ok")
                state["thread"]["model"]["id"] = "changed"
                expect(8, "@codex2|changed")
                del state["thread"]["usage"]
                state["thread"]["model"]["id"] = "missing"
                expect(9, "@codex2|missing")
                layout.write_text("def render(s): return s.model\n")
                expect(10, "missing")


class AccountTests(unittest.TestCase):
    def read(self, account, credits_result, profile="codex"):
        process = Mock(returncode=0)
        process.stdin.drain = AsyncMock()
        process.wait = AsyncMock()
        process.stdout.readline = AsyncMock(side_effect=[
            b'{"id":1,"result":{}}',
            json.dumps(dict(id=3, result=credits_result)).encode(),
            json.dumps(dict(id=2, result=dict(account=account))).encode(),
        ])
        with patch("asyncio.create_subprocess_exec", return_value=process):
            return asyncio.run(credits._read_account(profile))

    def test_only_local_part_survives_unavailable_limits(self):
        address = "@".join(("demo+work", "invalid"))
        self.assertEqual(self.read({"email": address}, None), Account("demo+work"))

    def test_absent_or_invalid_email_keeps_profile_and_available_count(self):
        limits = {"rateLimitResetCredits": {"availableCount": 2}}
        for profile in ("codex", "codex2"):
            for email in (None, "", "broken", "@", "a@@b", "a\n@b", 7):
                with self.subTest(profile=profile, email=email):
                    self.assertEqual(self.read({"email": email}, limits, profile), Account(profile, 2))

    def test_login_change_discards_inflight_result_and_old_credits(self):
        home = Path("/home/demo/.codex2")
        stale = Future()
        with patch.multiple(credits, _pending=stale, _account=Account("old", 3),
                            _source=(home, 1, 1), _refresh_at=0), \
                patch.object(credits, "_login_source", return_value=(home, 2, 2)), \
                patch("threading.Thread") as worker:
            self.assertEqual(credits.current_account(), Account("codex2"))
            stale.set_result(Account("old", 2))
            self.assertEqual(credits.current_account(), Account("codex2"))
            worker.call_args.kwargs["args"][1].set_result(Account("new", 1))
            self.assertEqual(credits.current_account(), Account("new", 1))
