"""Setup must work with local endpoints and preserve profiles and credentials."""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from leopard_code.config import key_path, load, presets, save
from leopard_code.wizard import wizard
from test_progress import Reply


class SetupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "settings.toml"
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def run_setup(self, answers, replies, secret="test-only-key"):
        log = io.StringIO()
        with (redirect_stdout(log), patch("builtins.input", side_effect=answers),
              patch("sys.stdin.isatty", return_value=True),
              patch("getpass.getpass", return_value=secret),
              patch("urllib.request.build_opener") as factory):
            factory.return_value.open.side_effect = replies
            result = wizard(self.path)
            calls = factory.return_value.open.call_args_list
        self.assertNotIn(secret, log.getvalue())
        return result, calls

    def test_local_no_key_and_real_request_shape(self):
        answer = {"choices": [{"message": {"role": "assistant", "content": "OK"}}]}
        result, calls = self.run_setup(
            ["", "http://localhost:9999/v1/chat/completions", "", "2", "", ""],
            [Reply({"data": [{"id": "first"}, {"id": "second"}]}, False), Reply(answer, False)])
        cfg, name = result
        self.assertEqual(load(self.path), cfg)
        self.assertEqual(cfg.default, name)
        self.assertEqual(cfg.models[name].model, "second")
        self.assertEqual([c.args[0].full_url for c in calls],
                         ["http://localhost:9999/v1/models", "http://localhost:9999/v1/chat/completions"])
        self.assertNotIn("Authorization", calls[0].args[0].headers)
        self.assertNotIn(b'"tools"', calls[1].args[0].data)

    def test_missing_list_manual_id_and_environment_variable(self):
        before = presets()
        before.instructions = "keep"
        save(self.path, before)
        with patch.dict(os.environ, {"FIXTURE_KEY": "test-only-key"}):
            result, calls = self.run_setup(
                ["4", "", "3", "FIXTURE_KEY", "custom-model", "", "n", "n"], [OSError()])
            cfg, name = result
            self.assertEqual(name, "claude-2")
            self.assertEqual(cfg.instructions, before.instructions)
            self.assertEqual(cfg.default, before.default)
            self.assertEqual(cfg.models["claude"], before.models["claude"])
            self.assertEqual(calls[0].args[0].get_header("X-api-key"), "test-only-key")
            self.assertEqual(load(self.path).models[name].key(), "test-only-key")
        self.assertNotIn("test-only-key", self.path.read_text())

    def test_saved_key_is_private_and_cancel_removes_temporary_key(self):
        secret = "test-only-key"
        models = {"models": [{"name": "models/embedding", "supportedGenerationMethods": ["embedContent"]},
                             {"name": "models/generate", "supportedGenerationMethods": ["generateContent"]}]}
        result, calls = self.run_setup(["5", "", "2", "", "", "n"], [Reply(models, False)], secret)
        profile = load(self.path).models[result[1]]
        self.assertEqual(profile.model, "generate")
        self.assertEqual(calls[0].args[0].get_header("X-goog-api-key"), secret)
        self.assertEqual(profile.key(), secret)
        target = key_path(profile.key_id)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        before = self.path.read_bytes()
        self.assertNotIn(secret.encode(), before)
        cancelled, _ = self.run_setup(["3", "", "2", "/quit"], [Reply({"data": []}, False)])
        self.assertIsNone(cancelled)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_failed_probe_does_not_replace_settings_or_run_tools(self):
        save(self.path, presets())
        before = self.path.read_bytes()
        result, calls = self.run_setup(
            ["1", "", "1", "", "ollama", "y", "y", "y", "n", "n"],
            [Reply({"data": [{"id": "foo"}]}, False), OSError("unreachable")])
        self.assertIsNone(result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.path.read_bytes(), before)
