from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config.config_schema import AppConfig
from src.gmail.processor import EmailMessage
from src.vendors.codex_planner import CodexPlanner, configured_preferences
from src.vendors.discovery import VendorLearner
from src.vendors.schema import Step


class CodexPlannerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig.model_validate({"drive": {"base_folder_id": "test"}})
        which = patch("src.vendors.codex_planner.shutil.which", return_value="C:/Program Files/Codex/codex.exe")
        self.which = which.start()
        self.addCleanup(which.stop)
        prefs = patch("src.vendors.codex_planner.configured_preferences", return_value={})
        prefs.start()
        self.addCleanup(prefs.stop)
        self.login = subprocess.CompletedProcess([], 0, stdout="", stderr="Logged in using ChatGPT\n")
        self.response = {"kind": "step", "payload": json.dumps({"action": "request", "value": "{url}"})}

    def run_cli(self, command, **kwargs):
        if command[-2:] == ["login", "status"]:
            return self.login
        self.command, self.options = command, kwargs
        self.schema_path = Path(command[command.index("--output-schema") + 1])
        self.assertFalse(json.loads(self.schema_path.read_text(encoding="utf-8"))["additionalProperties"])
        output = Path(command[command.index("--output-last-message") + 1])
        output.write_text(json.dumps(self.response), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="ignored CLI diagnostics", stderr="")

    @patch.dict(os.environ, {"OPENAI_API_KEY": "must-not-use", "CODEX_API_KEY": "must-not-use", "OPENAI_BASE_URL": "https://api.invalid"})
    def test_subscription_login_stdin_transport_and_isolated_exec(self):
        context = {"email": {"body": "receipt token=sensitive\nשלום"}}
        with patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli):
            planner = CodexPlanner(self.cfg)
            result = planner.next_step(context)
        self.assertEqual(result["step"]["value"], "{url}")
        self.assertNotIn("sensitive", " ".join(self.command))
        self.assertIn("שלום", self.options["input"])
        self.assertEqual(self.command[-1], "-")
        self.assertFalse(self.options["shell"])
        self.assertEqual(self.options["timeout"], 180)
        self.assertNotIn("--model", self.command)
        for option in ("--ignore-user-config", "--ephemeral", "read-only", 'forced_login_method="chatgpt"',
                       "features.shell_tool=false", "features.apps=false"):
            self.assertIn(option, self.command)
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
            self.assertNotIn(key, self.options["env"])
        self.assertFalse(self.schema_path.parent.exists(), "Temporary responses must be removed")

    def test_optional_model_override_and_separate_timeout(self):
        self.cfg.discovery.model = "chosen-codex-model"
        self.cfg.discovery.codex_timeout = 240
        self.cfg.discovery.timeout = 10
        with patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli):
            CodexPlanner(self.cfg).next_step({})
        self.assertEqual(self.command[self.command.index("--model") + 1], "chosen-codex-model")
        self.assertEqual(self.options["timeout"], 240)

    def test_inherits_effort_and_model_without_loading_user_tools(self):
        with patch("src.vendors.codex_planner.configured_preferences", return_value={"model": "configured-model", "model_reasoning_effort": "medium"}), \
             patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli):
            CodexPlanner(self.cfg).next_step({})
        self.assertIn('model_reasoning_effort="medium"', self.command)
        self.assertEqual(self.command[self.command.index("--model") + 1], "configured-model")
        self.assertIn("--ignore-user-config", self.command)

    def test_discovery_effort_override_and_safe_effective_logging(self):
        self.cfg.discovery.reasoning_effort = "high"
        with patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli), \
             self.assertLogs("src.vendors.codex_planner", level="INFO") as logs:
            CodexPlanner(self.cfg).next_step({"secret": "private-email"})
        self.assertIn('model_reasoning_effort="high"', self.command)
        self.assertIn("reasoning_effort=high", " ".join(logs.output))
        self.assertNotIn("private-email", " ".join(logs.output))

    def test_investigation_protocol_validates_fields(self):
        for kind, payload in [("inspect_script", {"url": "https://example.com/app.js", "query": "invoice"}),
                              ("approve_host", {"host": "cdn.example.com"}), ("observe", {})]:
            self.response = {"kind": kind, "payload": json.dumps(payload)}
            with patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli):
                self.assertEqual(CodexPlanner(self.cfg).next_step({}), {kind: payload})
        self.response = {"kind": "approve_host", "payload": '{"host":"example.com","code":"evil"}'}
        with patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli):
            with self.assertRaises(ValueError):
                CodexPlanner(self.cfg).next_step({})

    def test_preferences_read_active_profile_and_only_import_model_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "config.toml").write_text(
                'model="base"\nmodel_reasoning_effort="low"\nprofile="work"\n'
                '[profiles.work]\nmodel_reasoning_effort="medium"\n'
                'developer_instructions="must not import"\n', encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": directory}):
                self.assertEqual(configured_preferences(), {"model": "base", "model_reasoning_effort": "medium"})

    def test_missing_cli_has_actionable_error(self):
        self.which.return_value = None
        with self.assertRaisesRegex(RuntimeError, "codex_command"):
            CodexPlanner(self.cfg)

    def test_api_key_login_and_signed_out_status_are_rejected(self):
        for status in [subprocess.CompletedProcess([], 0, "", "Logged in using an API key"),
                       subprocess.CompletedProcess([], 1, "", "Not logged in")]:
            with self.subTest(status=status.stderr), patch("src.vendors.codex_planner.subprocess.run", return_value=status) as run:
                with self.assertRaisesRegex(RuntimeError, "signed in with ChatGPT"):
                    CodexPlanner(self.cfg)
                self.assertEqual(run.call_count, 1, "Never run discovery or fall back to API auth")

    def test_codex_stop_is_forwarded(self):
        self.response = {"kind": "stop", "payload": "MFA is required"}
        with patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli):
            self.assertEqual(CodexPlanner(self.cfg).next_step({}), {"stop": "MFA is required"})

    def test_malformed_or_executable_output_is_rejected(self):
        responses = [
            {"kind": "step", "payload": "not json"},
            {"kind": "step", "payload": json.dumps({"action": "evaluate", "value": "exec()"})},
            {"kind": "step", "payload": {}},
            {"kind": "other", "payload": "unknown"},
            {"kind": "stop", "payload": "stop", "extra": "unexpected"},
        ]
        for response in responses:
            self.response = response
            with self.subTest(response=response), patch("src.vendors.codex_planner.subprocess.run", side_effect=self.run_cli):
                with self.assertRaisesRegex(ValueError, "invalid discovery step"):
                    CodexPlanner(self.cfg).next_step({})
            self.assertFalse(self.schema_path.parent.exists())

    def test_timeout_does_not_expose_prompt_or_output(self):
        timeout = subprocess.TimeoutExpired("codex", 180, output="signed-url-secret")
        with patch("src.vendors.codex_planner.subprocess.run", side_effect=[self.login, timeout]):
            with self.assertRaisesRegex(RuntimeError, "timed out") as error:
                CodexPlanner(self.cfg).next_step({"secret": "private-email"})
        self.assertNotIn("signed-url-secret", str(error.exception))
        self.assertNotIn("private-email", str(error.exception))

    def test_failed_cli_and_missing_output_do_not_expose_diagnostics(self):
        for code in (1, 0):
            failure = subprocess.CompletedProcess([], code, "sensitive-email", "signed-url-secret")
            with self.subTest(code=code), patch("src.vendors.codex_planner.subprocess.run", side_effect=[self.login, failure]):
                with self.assertRaises((RuntimeError, ValueError)) as error:
                    CodexPlanner(self.cfg).next_step({})
            self.assertNotIn("sensitive-email", str(error.exception))
            self.assertNotIn("signed-url-secret", str(error.exception))

    def test_default_learner_uses_codex_planner(self):
        with patch("src.vendors.discovery.CodexPlanner") as planner:
            planner.return_value.next_step.return_value = {"stop": "No receipt link"}
            message = EmailMessage({"id": "synthetic", "payload": {
                "headers": [{"name": "From", "value": "billing@example.com"}]}})
            with self.assertRaisesRegex(ValueError, "no usable download"):
                VendorLearner(self.cfg, type("Registry", (), {"vendors": {}})()).learn(message, vendor_id="example", vendor_name="Example")
            planner.assert_called_once_with(self.cfg)


@unittest.skipUnless(os.environ.get("RUN_CODEX_TESTS") == "1", "Set RUN_CODEX_TESTS=1 for one live subscription-backed synthetic proposal")
class CodexSubscriptionSmokeTest(unittest.TestCase):
    def test_chatgpt_login_and_structured_proposal(self):
        cfg = AppConfig.model_validate({"drive": {"base_folder_id": "test"}})
        result = CodexPlanner(cfg).next_step({
            "task": "Determine whether discovery can proceed for this synthetic test email",
            "email": {"sender": "billing@example.invalid", "subject": "Synthetic test", "body": "No receipt or links are present."},
            "approved_hosts": [], "step_schema": Step.model_json_schema(),
            "successful_steps": [], "history": [], "observation": {"variables": {}},
        })
        self.assertIn("stop", result)
        self.assertTrue(result["stop"])


if __name__ == "__main__":
    unittest.main()
