import asyncio
import json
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
                             "[demo] project|⎇ dev|AST6.3:H  ctx:12%  5h:83% 7d:96% resets:0")

    def test_delayed_render_never_reuses_previous_login_in_same_directory(self):
        old = Snapshot("codex", Path.cwd(), Path.cwd(), "AST", instance="first")
        with patch.multiple(codex, _pending=Future(), _pending_state=old,
                            _last_text="[first] project|AST", _last_state=old):
            self.assertEqual(codex.footer_text(replace(old, instance="second")), "[second] AST")

    def test_same_label_cannot_reuse_stale_account_limits(self):
        old = Snapshot("codex", Path.cwd(), Path.cwd(), "AST", instance="demo",
                       available_resets=8, limits=(Limit("5h", 64),))
        with patch.multiple(codex, _pending=Future(), _pending_state=old,
                            _last_text="[demo] project|AST  5h:36% resets:8", _last_state=old):
            for state in (replace(old, available_resets=None), replace(old, available_resets=0),
                          replace(old, limits=())):
                with self.subTest(state=state):
                    self.assertEqual(codex.footer_text(state), "[demo] AST")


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
