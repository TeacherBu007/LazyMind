"""Verify the managed still-image fixture from proxy generation through publication."""
import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[1]))
import agent_e2e as runner


def png(color, size=512):
    stream = io.BytesIO()
    Image.new("RGB", (size, size), color).save(stream, "PNG")
    return stream.getvalue()


class ManagedImageTests(unittest.TestCase):
    def test_each_managed_agent_records_the_returned_png_in_the_parent(self):
        config = {"image": {"model": "fixture", "api": "openai-images", "api_key": "fixture-private-key"}}
        payload = {"data": [{"b64_json": base64.b64encode(png("white", 1024)).decode()}]}

        def helper(command, env, prompt, cwd, timeout):
            self.assertNotIn("fixture-private-key", env.values())
            child = subprocess.run([sys.executable, "-S", str(runner.SCRIPT), "provider-image", "--managed-models",
                "--image-output", "generated-base.png", "--image-prompt", "white cat"],
                cwd=cwd, env=env, timeout=timeout, capture_output=True)
            return {"exit_code": child.returncode}

        for agent in runner.AGENTS:
            with (self.subTest(agent=agent), tempfile.TemporaryDirectory() as tmp,
                  patch.object(runner.providers, "load", return_value=config),
                  patch.object(runner.providers, "request_json", return_value=payload) as generate,
                  patch.object(runner, "invoke_process", side_effect=helper)):
                root = Path(tmp)
                env = runner.clean_env(root, "http://localhost")
                env.update(LAZYMIND_CI_PROXY_CONFIG="fixture", LAZYMIND_CI_MANAGED_AGENT=agent)
                for mode in ("probe", "business"):
                    runner.write_json(root / "connection.json", {"mode": mode, "workflow_id": "image-workflow", "case": "meme"})
                    turn = runner.invoke([agent, "-"], env, "", root, 10)
                    if mode == "probe":
                        self.assertNotEqual(turn["exit_code"], 0)
                        self.assertNotIn("image_receipts", turn)
                        generate.assert_not_called()
                    else:
                        self.assertEqual(turn["exit_code"], 0)
                        digest = hashlib.sha256((root / "generated-base.png").read_bytes()).hexdigest()
                        self.assertEqual(turn["image_receipts"], [digest])
                        generate.assert_called_once()

    def finish(self, rows, turns):
        def call(name, **kwargs):
            if name == "workflow.state":
                return {"control": {"continuation": "completed"}, "projection": {"completed": True}}
            if name == "workflow.artifact.list":
                return {"artifacts": rows}
            self.assertEqual(name, "workflow.artifact.get")
            return {"artifact": next(row for row in rows if row["artifact_id"] == kwargs["artifact_id"])}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start = {"event": "tool_result", "tool": "workflow.start", "workflow_id": "image-workflow",
                     "session_id": "run", "revision_id": "rev"}
            (root / "mcp.jsonl").write_text(json.dumps(start) + "\n", encoding="utf-8")
            result = {"case": "meme", "workflow_id": "image-workflow", "revision_id": "rev",
                      "image_receipt_required": True, "turns": turns}
            runner.finish_run(SimpleNamespace(timeout=30, max_turns=6), result, root, SimpleNamespace(call=call), {})
            return result

    def test_exactly_one_receipt_and_one_matching_effective_file_per_slot(self):
        def artifact(slot, color):
            return {"artifact_id": slot, "slot": slot, "selected": True, "validity": "effective",
                    "value": {"filename": "image.png", "content_base64": base64.b64encode(png(color)).decode()}}

        base = artifact("generated_base_image", "white")
        final = artifact("generated_image_output", "white")
        digest = hashlib.sha256(png("white")).hexdigest()
        receipt = {"image_receipts": [digest]}
        result = self.finish([base, final, {**base, "validity": "stale"}, {**final, "selected": False}],
                             [{}, receipt, {}])
        self.assertEqual(result["status"], "passed", result.get("reason"))
        self.assertEqual([c["provider_sha256"] for c in result["artifact_checks"]], [digest, digest])
        for rows, turns in [([base, final], [{}]), ([base, final], [receipt, receipt]),
                            ([base, final], [{"image_receipts": [digest, digest]}]),
                            ([base], [receipt]), ([final], [receipt]),
                            ([artifact(base["slot"], "black"), final], [receipt]),
                            ([base, artifact(final["slot"], "blue")], [receipt])]:
            with self.subTest(slots=[r["slot"] for r in rows], turns=turns):
                result = self.finish(rows, turns)
                self.assertEqual(result["status"], "failed")
                self.assertFalse(result.get("business_artifacts_verified"))
        for extra in (base, final):
            with self.assertRaisesRegex(ValueError, "duplicate_published_static_image"):
                self.finish([base, final, {**extra, "artifact_id": "second"}], [receipt])
