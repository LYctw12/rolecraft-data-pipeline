"""Run with PYTHONPATH=src and python -m unittest discover -s tests."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rc_pipeline.exporters.release import build_release
from rc_pipeline.exporters.rolecraft_client import push_jsonl_to_rolecraft

from rolecraft_knowledge.policy import flagged


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.doc = dict(
            doc_uid="card",
            name="月光",
            source_kind="verified_companion",
            raw_stats={"companion_id": 42},
            card_type="single",
            genre_tags=["悬疑", "NSFW"],
            body="NSFW",
            quality_score=0.99,
        )
        self.chunk = dict(
            doc_uid="card",
            seq=1,
            category="occupation",
            categories=["occupation"],
            text="他表面冷淡，内心却渴望得到同伴认可。",
            meta={"worldbook_trigger": {"keys": ["NSFW"]}, "quality_score": 0.99},
        )

    def test_only_clean_chunks_and_grounded_enrichment(self):
        result = build_release(
            self.doc,
            [self.chunk, self.chunk | dict(seq=2, text="NＳＦＷ")],
            enrich=True,
        )
        self.assertFalse(flagged(result))
        self.assertTrue(result["meta"]["triage"]["needs_llm_review"])
        self.assertEqual(result["meta"]["triage"]["removed"], 1)
        self.assertEqual(result["meta"]["genre_tags"], ["悬疑"])
        self.assertEqual(result["chunks"][0]["meta"]["quality_score"], 0.75)
        self.assertEqual(
            {c["category"] for c in result["chunks"]},
            {"occupation", "motivation", "personality"},
        )
        for part in result["chunks"][1:]:
            self.assertIn(part["meta"]["evidence"], self.chunk["text"])
        with self.assertRaises(ValueError):
            build_release(self.doc, [self.chunk | dict(text="NSFW")])

    def test_update_and_replay(self):
        with (
            TemporaryDirectory() as temp,
            patch("rc_pipeline.exporters.rolecraft_client.RoleCraftClient") as fake,
        ):
            folder = Path(temp)
            a, b = folder / "docs", folder / "chunks"
            a.write_text(json.dumps(self.doc), "utf8")
            b.write_text(json.dumps(self.chunk), "utf8")
            client = fake.return_value
            client.base_url = "http://localhost"
            client.login.return_value = {"id": "a"}
            client.push_release.side_effect = [
                TimeoutError(),
                dict(id="doc", revision=1, status="pending"),
                dict(id="doc", revision=2, status="indexing"),
            ]

            def run():
                return push_jsonl_to_rolecraft(
                    [a],
                    b,
                    "http://localhost",
                    "a",
                    "fake",
                    folder / "state" / "progress.json",
                )

            self.assertEqual(run()["failed"], 1)
            self.assertEqual(run()["pending_review"], 1)
            client.login.return_value={"id":"another-account"}
            self.assertEqual(run()["skipped"], 1)
            b.write_text(json.dumps(self.chunk | dict(text="新的正文")), "utf8")
            self.assertEqual(run()["submitted"], 1)
            first, retry, changed = [
                x.args[0] for x in client.push_release.call_args_list
            ]
            self.assertEqual(first, retry)
            self.assertEqual(first["source_uid"], changed["source_uid"])
            self.assertEqual(changed["expected_revision"], 1)

    def test_png_and_json_same_card_and_limit(self):
        import base64
        import struct
        import zlib

        from rc_pipeline.parsers.png_charx_parser import load_card_file

        from rolecraft_knowledge.cards import decode_png

        def png(payload):
            body = b"ccv3\0\0" + zlib.compress(payload)
            return (
                b"\x89PNG\r\n\x1a\n"
                + struct.pack(">I", len(body))
                + b"zTXt"
                + body
                + struct.pack(">I", zlib.crc32(b"zTXt" + body))
            )

        data = json.dumps(
            {
                "spec": "chara_card_v3",
                "data": {"name": "灯塔", "description": "海边守夜"},
            }
        ).encode()
        with TemporaryDirectory() as temp:
            a, b = Path(temp) / "a.png", Path(temp) / "a.json"
            a.write_bytes(png(base64.b64encode(data)))
            b.write_bytes(data)
            self.assertEqual(load_card_file(a)[1], json.loads(data))
            self.assertEqual(load_card_file(a)[1], load_card_file(b)[1])
        with self.assertRaises(ValueError):
            decode_png(png(b"x" * 4_000_001))

    def test_extraction_rejects_fabricated_evidence(self):
        from rc_pipeline.exporters.release import infer_fields

        quote = self.chunk["text"]
        model_answer = [
            dict(
                category="relation",
                text="是玩家的青梅竹马，后来走散",
                confidence=0.99,
                evidence="完全不存在的原话引用",
            ),
            dict(category="personality", text=quote, evidence=quote, confidence=0.85),
        ]
        response = {"choices": [{"message": {"content": json.dumps(model_answer)}}]}
        with patch(
            "rc_pipeline.exporters.release.urllib.request.build_opener"
        ) as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(
                response
            ).encode()
            self.assertEqual(
                [c["category"] for c in infer_fields([self.chunk], "local-test")],
                ["personality"],
            )
