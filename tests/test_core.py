"""Runnable checks for the logic that must not silently break."""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.ai.extraction import extract_knowledge
from app.ai.openai_compatible import parse_completion, parse_payload
from app.ai.prompts import ABSTENTION
from app.audio.text import make_versions
from app.dataset.builder import _record, _split
from app.knowledge.service import ask_clarification
from app.models import ExperienceStatus
from app.messaging.bale import BaleMessenger
from app.messaging.base import MessageKind
from app.rag import answerer
from app.rag.retriever import Hit, rrf
from app.security import detect_pii, redact_pii
from app.worker.queue import make_job_id
from app.worker import queue as job_queue


class FakeLLM:
    def __init__(self, *responses):
        self.responses = list(responses)

    def chat(self, system, user, *, json_mode=False):
        return self.responses.pop(0)


class CoreTests(unittest.TestCase):
    def test_raw_text_is_never_modified_and_final_is_private(self):
        raw = "قیمت ملک ۱۲۰۰۰۰۰۰ تومان است. شماره من 09123456789 میباشد."
        original = raw
        corrected, final = make_versions(raw)
        self.assertEqual(raw, original)
        self.assertIn("12000000", corrected)
        self.assertNotIn("09123456789", final)
        self.assertIn("[اطلاعات شخصی]", final)

    def test_pii_detection(self):
        self.assertTrue(detect_pii("تماس بگیرید 09123456789"))
        self.assertTrue(detect_pii("شماره تماس ۰۹۱۲ ۳۴۵ ۶۷۸۹"))
        self.assertTrue(detect_pii("شماره تماس ٠٩١٢-٣٤٥-٦٧٨٩"))
        self.assertTrue(detect_pii("IR123456789012345678901234"))
        self.assertFalse(detect_pii("قیمت ملک چهار میلیارد تومان است"))
        self.assertEqual(redact_pii(None), "")

    def test_extraction_drops_ungrounded_points(self):
        payload = {
            "title": "مذاکره با مالک", "key_points": [
                {"text": "نکته واقعی", "quote": "ابتدا نیاز مالک را بررسی میکنم"},
                {"text": "نکته جعلی", "quote": "هیچ چیزی در متن نیست"},
            ],
            "methods": "ابتدا نیاز مالک را بررسی میکنم",
            "needs_clarification": False,
        }
        result = extract_knowledge(FakeLLM(json.dumps(payload)), "ابتدا نیاز مالک را بررسی میکنم", [])
        self.assertEqual([p.text for p in result.key_points], ["نکته واقعی"])

    def test_extraction_retries_bad_json(self):
        good = json.dumps({"title": "test", "key_points": []})
        result = extract_knowledge(FakeLLM("not json", "```" + good + "```"), "source text", [])
        self.assertEqual(result.title, "test")

    def test_rrf_fuses_rankings(self):
        scores = rrf([[("a", 1), ("b", 0.8)], [("b", 0.9), ("c", 0.5)]])
        self.assertGreater(scores["b"], scores["a"])
        self.assertGreater(scores["b"], scores["c"])

    def test_rrf_does_not_double_vote_for_duplicate_chunks(self):
        scores = rrf([[("exp-a", 1.0), ("exp-a", 0.9), ("exp-b", 0.8)]])
        self.assertEqual(scores["exp-a"], 1 / 61)
        self.assertEqual(len(scores), 2)

    def test_dataset_splits_never_overlap(self):
        ids = [f"exp-{i}" for i in range(500)]
        self.assertEqual(len({_split(i) for i in ids}), 3)
        self.assertTrue(all(_split(i) in {"train", "validation", "test"} for i in ids))

    def test_proxy_completion_tolerates_trailing_done_marker(self):
        body = json.dumps({"choices": [{"message": {"content": "پاسخ"}}]}) + "\n\ndata: [DONE]"
        self.assertEqual(parse_completion(body), "پاسخ")

    def test_proxy_payload_keeps_token_usage_despite_done_marker(self):
        body = json.dumps({
            "id": "req-1",
            "model": "Iag4a/Gemma-4-26B-A4B-it",
            "choices": [{"message": {"content": "پاسخ"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }) + "\n\ndata: [DONE]"
        payload = parse_payload(body)
        self.assertEqual(payload["usage"]["total_tokens"], 18)
        self.assertEqual(payload["model"], "Iag4a/Gemma-4-26B-A4B-it")
        self.assertEqual(parse_completion(body), "پاسخ")

    def test_bot_texts_fit_one_message_and_use_one_marker(self):
        from app.bot import texts
        for name in ("WELCOME", "HELP", "PRIVACY", "NO_EXPERIENCES", "CHAT_ERROR"):
            text = getattr(texts, name)
            self.assertTrue(text.strip())
            self.assertLessEqual(len(text), 4096, name)
        # card() must not render "• 🆔" for items that already start with an icon
        self.assertIn("🆔 شناسهٔ پردازش", texts.queued("job-1"))
        self.assertNotIn("• 🆔", texts.queued("job-1"))
        self.assertIn("• کل تجربه‌های ثبت‌شده: 3", texts.stats(3, 1))

    def test_bale_update_parsing(self):
        settings = type("S", (), {"bale_token": "x", "bale_api_base": "", "bale_poll_interval": 1.0})()
        bot = BaleMessenger(settings)
        voice = bot.parse_update({"update_id": 1, "message": {
            "message_id": 5, "from": {"id": 42, "first_name": "علی"},
            "voice": {"file_id": "fid", "file_unique_id": "uid"},
        }})
        self.assertEqual(voice.kind, MessageKind.voice)
        self.assertIsNone(voice.file_size)  # documented Voice has no size
        text = bot.parse_update({"update_id": 2, "message": {
            "message_id": 6, "from": {"id": 42}, "text": "سلام"}})
        self.assertEqual(text.text, "سلام")

    def test_job_ids_are_rq_safe(self):
        self.assertEqual(make_job_id("analyze", "1f2e3d4c-aaaa-bbbb-cccc-1234567890ab"),
                         "analyze-1f2e3d4c-aaaa-bbbb-cccc-1234567890ab")
        self.assertEqual(make_job_id("transcribe", "12"), "transcribe-12")
        self.assertRegex(make_job_id("analyze", "a:b/c d"), r"^[A-Za-z0-9_-]+$")

    def test_answer_lists_only_citations_it_used(self):
        first = uuid.uuid5(uuid.NAMESPACE_DNS, "first")
        second = uuid.uuid5(uuid.NAMESPACE_DNS, "second")
        hits = [
            Hit(SimpleNamespace(id=first, title="الف", summary="یک"), 0.9, "e1"),
            Hit(SimpleNamespace(id=second, title="ب", summary="دو"), 0.8, "e2"),
        ]
        cited = answerer.short_id(first)

        class OnlyFirst:
            def chat(self, _system, _user, **_kwargs):
                return f"نکته [DSH-{cited}] و یک ارجاع نامعتبر [DSH-deadbeef]"

        original = answerer.retrieve
        answerer.retrieve = lambda *args, **kwargs: hits
        try:
            answer, sources = answerer.answer_question(None, OnlyFirst(), None, "سؤال")
        finally:
            answerer.retrieve = original
        self.assertEqual(sources, [cited])
        self.assertNotEqual(answerer.short_id(first), answerer.short_id(second))
        self.assertNotIn("deadbeef", answer)

    def test_answer_prompt_uses_retrieved_chunk_and_records_trace(self):
        exp_id = uuid.uuid5(uuid.NAMESPACE_DNS, "trace-source")
        hit = Hit(
            SimpleNamespace(id=exp_id, title="عنوان آزمایشی", summary="خلاصهٔ نامرتبط"),
            0.04, "متن دقیق قطعهٔ بازیابی‌شده",
            chunk_id="chunk-1", vector_score=0.82, text_score=0.5, trigram_score=0.3,
        )

        class CitingLLM:
            settings = SimpleNamespace(openai_model="test-llm")

            def __init__(self):
                self.prompt = ""

            def chat(self, _system, user, **_kwargs):
                self.prompt = user
                return f"پاسخ مستند [DSH-{answerer.short_id(exp_id)}]"

        model = CitingLLM()
        original = answerer.retrieve
        answerer.retrieve = lambda *args, **kwargs: [hit]
        trace = {}
        try:
            answer, sources = answerer.answer_question(
                None, model, None, "سؤال آزمایشی", history="زمینه قبلی", trace=trace
            )
        finally:
            answerer.retrieve = original
        self.assertIn("متن دقیق قطعهٔ بازیابی‌شده", model.prompt)
        self.assertNotIn("خلاصهٔ نامرتبط", model.prompt)
        self.assertEqual(trace["status"], "answered")
        self.assertEqual(trace["retrieval_count"], 1)
        self.assertEqual(trace["retrieved"][0]["chunk_id"], "chunk-1")
        self.assertEqual(sources, [answerer.short_id(exp_id)])
        self.assertIn("متن دقیق قطعهٔ بازیابی‌شده", trace["context_text"])
        self.assertTrue(answer.startswith("پاسخ مستند"))

    def test_uncited_model_answer_is_replaced_with_abstention(self):
        exp_id = uuid.uuid5(uuid.NAMESPACE_DNS, "uncited-source")
        hit = Hit(SimpleNamespace(id=exp_id, title="عنوان", summary="خلاصه"), 0.03, "شاهد")

        class Uncited:
            def chat(self, *_args, **_kwargs):
                return "پاسخ بدون استناد"

        original = answerer.retrieve
        answerer.retrieve = lambda *args, **kwargs: [hit]
        trace = {}
        try:
            answer, sources = answerer.answer_question(None, Uncited(), None, "سؤال", trace=trace)
        finally:
            answerer.retrieve = original
        self.assertEqual(answer, ABSTENTION)
        self.assertEqual(sources, [])
        self.assertEqual(trace["status"], "uncited")

    def test_offline_answer_scenarios_use_evidence_or_abstain(self):
        first_id = uuid.uuid5(uuid.NAMESPACE_DNS, "scenario-first")
        second_id = uuid.uuid5(uuid.NAMESPACE_DNS, "scenario-second")
        hits = [
            Hit(SimpleNamespace(id=first_id, title="ودیعه", summary=""), 0.04,
                "در قرارداد آزمایشی، مبلغ ودیعه هنگام تحویل کلید پرداخت می‌شود.", "c1"),
            Hit(SimpleNamespace(id=second_id, title="تحویل کلید", summary=""), 0.03,
                "تحویل کلید پس از ثبت رسید دریافت ودیعه انجام می‌شود.", "c2"),
        ]

        class ContextLLM:
            def __init__(self):
                self.calls = 0

            def chat(self, _system, user, **_kwargs):
                self.calls += 1
                citation_ids = re.findall(r"\[DSH-([0-9a-f]{12})\]", user)
                if "ترکیبی" in user:
                    return "ابتدا ودیعه ثبت می‌شود و سپس کلید تحویل می‌گردد " + " ".join(
                        f"[DSH-{sid}]" for sid in citation_ids
                    )
                return f"ودیعه هنگام تحویل کلید پرداخت می‌شود [DSH-{citation_ids[0]}]"

        model = ContextLLM()
        original = answerer.retrieve

        def scenario_retrieve(_db, _embedder, question, _settings=None, diagnostics=None):
            if diagnostics is not None:
                diagnostics.update({"embedding_ms": 0.1, "retrieval_ms": 0.2,
                                    "candidate_chunks": 2, "candidate_experiences": 2,
                                    "returned_experiences": 2})
            if "نامرتبط" in question:
                return []
            if "ترکیبی" in question:
                return hits
            return hits[:1]

        answerer.retrieve = scenario_retrieve
        try:
            direct, direct_sources = answerer.answer_question(None, model, None, "مبلغ ودیعه چه زمانی پرداخت می‌شود؟")
            conceptual, conceptual_sources = answerer.answer_question(None, model, None, "ترتیب منطقی تسویه و تحویل چیست؟")
            combined, combined_sources = answerer.answer_question(None, model, None, "یک پاسخ ترکیبی درباره ودیعه و تحویل کلید بده")
            no_evidence, no_sources = answerer.answer_question(None, model, None, "سؤال نامرتبط درباره آب‌وهوا")
        finally:
            answerer.retrieve = original

        self.assertIn(answerer.short_id(first_id), direct_sources)
        self.assertIn(answerer.short_id(first_id), conceptual_sources)
        self.assertIn(answerer.short_id(first_id), combined_sources)
        self.assertIn(answerer.short_id(second_id), combined_sources)
        self.assertEqual(no_evidence, ABSTENTION)
        self.assertEqual(no_sources, [])
        self.assertEqual(model.calls, 3)
        self.assertIn(f"[DSH-{answerer.short_id(first_id)}]", direct)
        self.assertIn("ابتدا ودیعه", combined)

    def test_dataset_pii_gate_covers_title_topic_and_tags(self):
        exp = SimpleNamespace(
            id=uuid.uuid4(), title="معامله با 09123456789", topic="", summary="دانش امن",
            key_points=[], methods=[], conditions=[], exceptions=[], risks=[], limitations=[],
            structured={"evidence_type": "تجربه شخصی"}, tags=["ملک"],
        )
        item, pii_scan_text = _record(exp)
        self.assertTrue(detect_pii(pii_scan_text))
        self.assertNotIn("09123456789", item["instruction"])

    def test_reindexing_empty_approved_knowledge_removes_stale_chunks(self):
        from app.knowledge import service
        from app.models import ExperienceStatus

        class FakeQuery:
            deleted = False

            def filter(self, *_args):
                return self

            def delete(self, **_kwargs):
                self.deleted = True

        class FakeDB:
            def __init__(self):
                self.query_object = FakeQuery()
                self.committed = False

            def query(self, _model):
                return self.query_object

            def commit(self):
                self.committed = True

        db = FakeDB()
        exp = SimpleNamespace(
            id=uuid.uuid4(), expert_id=uuid.uuid4(), status=ExperienceStatus.approved,
            title="", summary="", key_points=[], methods=[], conditions=[],
            exceptions=[], risks=[], structured={},
        )
        with patch("app.security.has_consent", return_value=True):
            count = service.index_experience(db, exp, None)
        self.assertEqual(count, 0)
        self.assertTrue(db.query_object.deleted)
        self.assertTrue(db.committed)

    def test_safe_error_masks_credentials(self):
        from app.security import safe_error
        with patch.dict(os.environ, {"OPENAI_API_KEY": "super-secret-test-key"}):
            message = safe_error("request failed Authorization: Bearer super-secret-test-key")
        self.assertNotIn("super-secret-test-key", message)

    def test_enqueue_failure_is_recoverable_on_next_attempt(self):
        class FakeDB:
            def __init__(self):
                self.rows = {}

            def get(self, _model, key):
                return self.rows.get(key)

            def add(self, row):
                self.rows[row.id] = row

            def commit(self):
                pass

            def rollback(self):
                pass

        class MissingQueue:
            def fetch_job(self, _job_id):
                return None

            def enqueue(self, *_args, **_kwargs):
                raise ConnectionError("redis unavailable")

        class WorkingQueue:
            def __init__(self):
                self.enqueued = False

            def fetch_job(self, _job_id):
                return None

            def enqueue(self, *_args, **kwargs):
                self.enqueued = True
                self.kwargs = kwargs

        db = FakeDB()
        job_id = job_queue.make_job_id("analyze", "media-1")
        with patch.object(job_queue, "get_queue", return_value=MissingQueue()):
            with self.assertRaises(ConnectionError):
                job_queue.enqueue(db, "analyze", "media-1", lambda: None)
        self.assertEqual(db.rows[job_id].status, "enqueue_failed")

        working = WorkingQueue()
        with patch.object(job_queue, "get_queue", return_value=working):
            self.assertEqual(job_queue.enqueue(db, "analyze", "media-1", lambda: None), job_id)
        self.assertTrue(working.enqueued)
        self.assertEqual(db.rows[job_id].status, "queued")
        self.assertEqual(working.kwargs["job_timeout"], 900)
        self.assertEqual(working.kwargs["retry"].max, 3)
        self.assertEqual(working.kwargs["retry"].intervals, [30, 120, 600])

    def test_duplicate_audio_delivery_repairs_failed_enqueue(self):
        from app.bot import handlers

        expert_id = uuid.uuid4()
        media = SimpleNamespace(id=uuid.uuid4(), expert_id=expert_id)
        payload = b"audio bytes"

        class FakeDB:
            def execute(self, _query):
                return SimpleNamespace(scalar_one_or_none=lambda: media)

        class FakeMessenger:
            def __init__(self):
                self.sent = []

            def download_file(self, _file_id):
                return payload, ".ogg"

            def send_text(self, _chat_id, text, _keyboard=None):
                self.sent.append(text)

        messenger = FakeMessenger()
        msg = SimpleNamespace(
            sender_id="bale-user", file_size=len(payload), file_id="file-1",
            kind=MessageKind.voice, mime_type="audio/ogg", message_id="message-1",
            duration_sec=1,
        )
        user = SimpleNamespace(id=expert_id, bale_user_id="bale-user")
        with (
            patch.object(handlers, "has_consent", return_value=True),
            patch.object(handlers, "enqueue", return_value="transcribe-job") as enqueue,
            patch.object(handlers, "clear_state"),
        ):
            handlers._ingest_audio(
                FakeDB(), msg, user, messenger,
                SimpleNamespace(max_audio_mb=20),
            )

        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.args[1:3], ("transcribe", str(media.id)))
        self.assertEqual(enqueue.call_args.kwargs["queue_name"], "audio")
        self.assertIn("transcribe-job", messenger.sent[0])

    def test_clarification_sequence_counts_rows_without_len_on_scalars(self):
        """A ScalarResult has no __len__; len() on it killed every analyze job that
        needed a follow-up question, so the expert only ever saw 'analysis failed'."""

        class ScalarResultLike:
            def __len__(self):
                raise TypeError("object of type 'ScalarResult' has no len()")

        class FakeSession:
            def __init__(self, existing: int):
                self.existing = existing
                self.added = []

            def execute(self, *_args, **_kwargs):
                return SimpleNamespace(scalars=lambda: ScalarResultLike())

            def scalar(self, *_args, **_kwargs):
                return self.existing

            def add(self, obj):
                self.added.append(obj)

            def commit(self):
                pass

        exp = SimpleNamespace(id=uuid.uuid4(), needs_clarification=False, status=None)
        db = FakeSession(2)
        item = ask_clarification(db, exp, "ودیعه را چه زمانی می‌گیرید؟")
        self.assertEqual(item.seq, 3)
        self.assertEqual([c.question for c in db.added], ["ودیعه را چه زمانی می‌گیرید؟"])
        self.assertTrue(exp.needs_clarification)
        self.assertEqual(exp.status, ExperienceStatus.needs_clarification)

    def test_no_evidence_is_never_answered_by_model(self):
        class Exploding:
            def chat(self, *_args, **_kwargs):
                raise AssertionError("model must not be called without evidence")

        original = answerer.retrieve
        answerer.retrieve = lambda *args, **kwargs: []
        try:
            answer, sources = answerer.answer_question(None, Exploding(), None, "سؤال")
        finally:
            answerer.retrieve = original
        self.assertEqual(answer, ABSTENTION)
        self.assertEqual(sources, [])


class LoggingTests(unittest.TestCase):
    def test_file_logging_writes_rotating_json_without_secrets(self):
        import logging
        import tempfile
        from app.observability import configure_logging, log_event

        root = logging.getLogger()
        previous_dir = os.environ.get("LOG_DIR")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["LOG_DIR"] = tmp
            try:
                configure_logging("test")
                log_event(logging.getLogger("test.file"), "test.event",
                          user_id="u1", prompt="secret-value")
                for handler in root.handlers:
                    if getattr(handler, "_ivan_file_handler", False):
                        handler.flush()
                rows = [json.loads(line) for line in
                        (Path(tmp) / "test.log").read_text(encoding="utf-8").splitlines()]
            finally:
                for handler in list(root.handlers):
                    if getattr(handler, "_ivan_file_handler", False):
                        root.removeHandler(handler)
                        handler.close()
                if previous_dir is None:
                    os.environ.pop("LOG_DIR", None)
                else:
                    os.environ["LOG_DIR"] = previous_dir
        self.assertEqual(rows[-1]["event"], "test.event")
        self.assertEqual(rows[-1]["user_id"], "u1")
        self.assertEqual(rows[-1]["prompt"], "[omitted]")


if __name__ == "__main__":
    unittest.main()
