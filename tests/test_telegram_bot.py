"""Telegram bot: media filter, allowlist, one-at-a-time queue. No network, no Whisper weights."""
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from whisperfast.cli import maybe_run_cli
from whisperfast.secrets_store import SECRET_SETTING_KEYS
from whisperfast.settings import load_app_settings, normalize_chat_ids
from whisperfast.telegram.client import TelegramApiError, TelegramClient, unwrap_result
from whisperfast.core.ipc_cmd import append_command, take_queued_commands
from whisperfast.core.queue_manager import QueueController
from whisperfast.telegram.gui_bridge import apply_telegram_command, maybe_deliver_telegram
from whisperfast.telegram.pipeline import PipelineError, run_pipeline
from whisperfast.telegram.worker import (
    IncomingMedia,
    accept_updates,
    decide_update,
    ensure_local_api,
    media_from_message,
    process_pending,
)


def _message(chat_id, message_id=1, **fields):
    return {"message_id": message_id, "chat": {"id": chat_id}, **fields}


def _update(message, update_id=1):
    return {"update_id": update_id, "message": message}


class TestMediaFilter(unittest.TestCase):
    def test_voice_video_and_media_document(self):
        voice = media_from_message(_message(5, voice={"file_id": "v1"}))
        self.assertEqual(voice.kind, "voice")
        self.assertEqual(voice.file_id, "v1")
        self.assertTrue(voice.filename.endswith(".ogg"))

        video = media_from_message(
            _message(5, message_id=2, video={"file_id": "vid", "file_name": "clip.mp4"})
        )
        self.assertEqual(video.kind, "video")
        self.assertEqual(video.filename, "clip.mp4")

        doc = media_from_message(
            _message(
                5,
                message_id=3,
                document={"file_id": "d1", "file_name": "talk.mkv", "mime_type": "video/x-matroska"},
            )
        )
        self.assertEqual(doc.kind, "document")
        self.assertEqual(doc.filename, "talk.mkv")

        audio_mime = media_from_message(
            _message(5, document={"file_id": "d2", "file_name": "note", "mime_type": "audio/ogg"})
        )
        self.assertIsNotNone(audio_mime)
        self.assertTrue(audio_mime.filename.endswith(".ogg"))

    def test_pdf_and_text_are_not_media(self):
        pdf = media_from_message(
            _message(5, document={"file_id": "p", "file_name": "notes.pdf", "mime_type": "application/pdf"})
        )
        self.assertIsNone(pdf)
        self.assertIsNone(media_from_message(_message(5, text="hello")))
        self.assertIsNone(media_from_message(_message(5, photo=[{"file_id": "ph"}])))

    def test_sticker_is_not_media(self):
        sticker = media_from_message(
            _message(5, sticker={"file_id": "s", "is_video": True, "mime_type": "video/webm"})
        )
        self.assertIsNone(sticker)
        both = media_from_message(
            _message(
                5,
                sticker={"file_id": "s", "is_video": True},
                document={"file_id": "d", "file_name": "sticker.webm", "mime_type": "video/webm"},
            )
        )
        self.assertIsNone(both)

    def test_gif_is_not_media(self):
        gif = media_from_message(
            _message(
                5,
                animation={"file_id": "g", "file_name": "animation.gif.mp4", "mime_type": "video/mp4"},
                document={"file_id": "g", "file_name": "animation.gif.mp4", "mime_type": "video/mp4"},
            )
        )
        self.assertIsNone(gif)
        named = media_from_message(
            _message(
                5,
                document={"file_id": "g2", "file_name": "loop.gif.mp4", "mime_type": "video/mp4"},
            )
        )
        self.assertIsNone(named)
        image = media_from_message(
            _message(5, document={"file_id": "g3", "file_name": "loop.gif", "mime_type": "image/gif"})
        )
        self.assertIsNone(image)


class TestAllowlist(unittest.TestCase):
    def test_empty_allowlist_answers_start_and_ignores_media(self):
        start = decide_update(_update(_message(42, text="/start")), [])
        self.assertIsNone(start.job)
        self.assertEqual(start.reply_chat_id, 42)
        self.assertIn("42", start.reply_text)

        mentioned = decide_update(_update(_message(7, text="/start@MyBot")), [])
        self.assertEqual(mentioned.reply_chat_id, 7)

        media = decide_update(_update(_message(42, voice={"file_id": "v"})), [])
        self.assertIsNone(media.job)
        self.assertIsNone(media.reply_text)
        self.assertIn("42", media.log)

    def test_foreign_chat_is_logged_and_not_queued(self):
        decision = decide_update(
            _update(_message(99, video={"file_id": "v", "file_name": "a.mp4"})),
            [42],
        )
        self.assertIsNone(decision.job)
        self.assertIsNone(decision.reply_text)
        self.assertIn("99", decision.log)

        plain = decide_update(_update(_message(99, text="hi")), [42])
        self.assertIn("99", plain.log)

    def test_allowed_chat_is_enqueued(self):
        decision = decide_update(
            _update(_message(-100, message_id=8, audio={"file_id": "a", "file_name": "call.mp3"})),
            [-100],
        )
        self.assertEqual(decision.job.chat_id, -100)
        self.assertEqual(decision.job.file_id, "a")
        self.assertIsNone(decision.log)

    def test_accept_updates_replies_in_the_same_chat(self):
        sent = []

        class Client:
            def send_message(self, chat_id, text, reply_to=None):
                sent.append((chat_id, text, reply_to))

        pending = []
        logs = []
        offset = accept_updates(
            [
                _update(_message(42, message_id=3, voice={"file_id": "v"}), update_id=10),
                _update(_message(7, text="nope"), update_id=11),
            ],
            [42],
            Client(),
            pending,
            log=logs.append,
        )
        self.assertEqual(offset, 12)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].chat_id, 42)
        self.assertEqual(sent[0][0], 42)
        self.assertEqual(sent[0][2], 3)
        self.assertTrue(any("7" in line for line in logs))
        from whisperfast.i18n import t

        self.assertIn(t("telegram_found", name=pending[0].filename, chat="42"), logs)

    def test_normalize_chat_ids_and_settings_round_trip(self):
        self.assertEqual(normalize_chat_ids(["-100", 5, 5, True, "x"]), [-100, 5])
        from whisperfast.settings import parse_chat_id_text

        self.assertEqual(parse_chat_id_text("15, -100\n15  8"), [15, -100, 8])
        self.assertIn("telegram_bot_token", SECRET_SETTING_KEYS)
        self.assertIn("telegram_api_hash", SECRET_SETTING_KEYS)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"telegram_allowed_chat_ids": ["15", 15], "telegram_api_id": 12345}, handle)
            with patch("whisperfast.settings.settings_path", return_value=path):
                data = load_app_settings()
            self.assertEqual(data["telegram_allowed_chat_ids"], [15])
            self.assertEqual(data["telegram_api_id"], "12345")
            self.assertEqual(data["telegram_api_base"], "http://127.0.0.1:8081")
            self.assertEqual(data["telegram_mode"], "bot")
            with patch("whisperfast.settings.settings_path", return_value=path):
                from whisperfast.settings import save_app_settings

                save_app_settings({"telegram_mode": "nope", "telegram_phone": "+100"})
                again = load_app_settings()
            self.assertEqual(again["telegram_mode"], "bot")
            self.assertEqual(again["telegram_phone"], "+100")


class TestQueue(unittest.TestCase):
    def test_jobs_are_handed_to_the_gui_one_at_a_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_a = os.path.join(tmp, "a.ogg")
            src_b = os.path.join(tmp, "b.mp4")
            open(src_a, "wb").close()
            open(src_b, "wb").close()
            active = {"n": 0, "max": 0}
            submitted = []
            messages = []

            class Client:
                def get_file_path(self, file_id):
                    return src_a if file_id == "a" else src_b

                def send_message(self, chat_id, text, reply_to=None):
                    messages.append((chat_id, text, reply_to))

            def submit(path, chat_id, message_id):
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
                submitted.append((os.path.basename(path), chat_id, message_id))
                active["n"] -= 1

            jobs = [
                IncomingMedia(1, 10, "a", "a.ogg", "voice"),
                IncomingMedia(2, 11, "b", "b.mp4", "video"),
            ]
            process_pending(
                jobs,
                client=Client(),
                settings={},
                submit=submit,
                gui_running=lambda: True,
                work_dir=tmp,
            )
            self.assertEqual(active["max"], 1)
            self.assertEqual(submitted, [("a.ogg", 1, 10), ("b.mp4", 2, 11)])
            self.assertEqual([item[0] for item in messages], [1, 2])
            self.assertEqual(messages[0][2], 10)

    def test_process_pending_logs_clickable_path(self):
        messages = []
        logged = []

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "clip.ogg")
            open(src, "wb").close()

            class Client:
                def get_file_path(self, file_id):
                    return src

                def send_message(self, chat_id, text, reply_to=None):
                    messages.append((chat_id, text, reply_to))

            process_pending(
                [IncomingMedia(3, 7, "c", "clip.ogg", "voice")],
                client=Client(),
                settings={},
                submit=lambda *args: None,
                gui_running=lambda: True,
                work_dir=tmp,
                log=lambda msg, tag=None: logged.append((msg, tag)),
            )
        self.assertTrue(any(tag == "link" for _msg, tag in logged))
        self.assertTrue(any(str(msg).endswith("clip.ogg") for msg, tag in logged if tag == "link"))

    def test_missing_gui_is_reported_in_the_same_chat(self):
        messages = []

        class Client:
            def get_file_path(self, file_id):
                raise AssertionError("should not download when the GUI is down")

            def send_message(self, chat_id, text, reply_to=None):
                messages.append((chat_id, text, reply_to))

        process_pending(
            [IncomingMedia(9, 4, "a", "a.ogg", "voice")],
            client=Client(),
            settings={},
            submit=lambda *args: None,
            gui_running=lambda: False,
        )
        self.assertEqual(messages[0][0], 9)
        self.assertEqual(messages[0][2], 4)
        self.assertTrue(messages[0][1])


class TestGuiHandoff(unittest.TestCase):
    def test_command_queue_keeps_both_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("whisperfast.core.ipc_cmd.cmd_queue_dir", return_value=tmp):
                append_command("telegram_file", path="a.ogg", chat_id=1, message_id=2)
                append_command("telegram_file", path="b.mp4", chat_id=3, message_id=4)
                queued = take_queued_commands()
                self.assertEqual(take_queued_commands(), [])
        self.assertEqual([item["path"] for item in queued], ["a.ogg", "b.mp4"])
        self.assertEqual(queued[1]["chat_id"], 3)

    def test_apply_adds_file_and_starts_the_gui_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "clip.mp3")
            open(media, "wb").close()
            started = []

            class Ctrl:
                def __init__(self):
                    self.queue = []
                    self.watch_pending_continue = False
                    self._is_processing = lambda: False
                    self._start_processing = lambda **kwargs: started.append(kwargs)

                def add_files(self, paths):
                    for path in paths:
                        self.queue.append({"path": os.path.abspath(path), "processed": False})
                    return len(paths), 0

                def save_to_file(self):
                    return None

            app = SimpleNamespace(queue_ctrl=Ctrl())
            apply_telegram_command(
                app,
                {"action": "telegram_file", "path": media, "chat_id": 15, "message_id": 8},
            )
            item = app.queue_ctrl.queue[0]
            self.assertEqual(item["telegram_chat_id"], 15)
            self.assertEqual(item["telegram_message_id"], 8)
            self.assertEqual(started, [{"mode": "only_new", "from_watch": True}])

    def test_queue_file_keeps_telegram_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "clip.mp3")
            queue_path = os.path.join(tmp, "request_queue.json")
            open(media, "wb").close()
            ctrl = QueueController(request_queue_file=queue_path)
            ctrl.queue.append(
                {
                    "path": media,
                    "note": "",
                    "start": "00:00:00",
                    "end_segment_1": "",
                    "end_segment_2": "",
                    "end": "00:00:01",
                    "processed": False,
                    "telegram_chat_id": 5,
                    "telegram_message_id": 9,
                }
            )
            ctrl.save_to_file()
            restored = QueueController(request_queue_file=queue_path)
            restored.load_from_file()
        self.assertEqual(restored.queue[0]["telegram_chat_id"], 5)
        self.assertEqual(restored.queue[0]["telegram_message_id"], 9)

    def test_deliver_sends_txt_while_ai_runs_then_ai_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "clip.mp3")
            txt = os.path.join(tmp, "clip.txt")
            md = os.path.join(tmp, "clip_note.md")
            open(media, "wb").close()
            with open(txt, "w", encoding="utf-8") as handle:
                handle.write("hello")
            with open(md, "w", encoding="utf-8") as handle:
                handle.write("edited")

            class Store:
                def get_file(self, file_id):
                    return {
                        "id": file_id,
                        "status": "done",
                        "source": media,
                        "outputs": [
                            {"role": "txt", "path": txt},
                            {"role": "srt", "path": os.path.join(tmp, "clip.srt")},
                            {"role": "ai", "path": md},
                        ],
                    }

            app = SimpleNamespace(
                queue_ctrl=SimpleNamespace(
                    queue=[
                        {
                            "path": media,
                            "telegram_chat_id": 42,
                            "telegram_message_id": 3,
                        }
                    ]
                ),
                log_panel=SimpleNamespace(_store=Store()),
                ai_jobs=SimpleNamespace(
                    _jobs={"j": {"status": "running", "txt_path": txt, "log_file_id": "f1"}}
                ),
            )
            sent = []
            maybe_deliver_telegram(
                app,
                file_id="f1",
                sender=lambda meta, files, error: sent.append(
                    [os.path.basename(f["path"]) for f in files]
                ),
            )
            self.assertEqual(sent, [["clip.txt"]])
            app.ai_jobs._jobs["j"]["status"] = "done"
            maybe_deliver_telegram(
                app,
                file_id="f1",
                sender=lambda meta, files, error: sent.append(
                    (meta, [os.path.basename(f["path"]) for f in files], error)
                ),
            )
            self.assertEqual(sent[1][0]["chat_id"], 42)
            self.assertEqual(sent[1][0]["message_id"], 3)
            self.assertEqual(sent[1][1], ["clip_note.md"])
            self.assertNotIn("clip.srt", sent[1][1])

    def test_disk_ai_sidecar_is_picked_for_telegram(self):
        from whisperfast.telegram.gui_bridge import (
            collect_unsent_telegram_files,
            merge_disk_ai_outputs,
        )

        with tempfile.TemporaryDirectory() as tmp:
            video = os.path.join(tmp, "talk.mp4")
            txt = os.path.join(tmp, "talk.txt")
            md = os.path.join(tmp, "talk_redactor.md")
            for path in (video, txt, md):
                open(path, "wb").close()
            outputs = merge_disk_ai_outputs(video, [{"role": "txt", "path": txt}])
            roles = {(o.get("role"), os.path.basename(o.get("path") or "")) for o in outputs}
            self.assertIn(("ai", "talk_redactor.md"), roles)
            app = SimpleNamespace(_telegram_sent_paths=set(), _telegram_deliver_lock=threading.Lock())
            first = collect_unsent_telegram_files(app, video, outputs, mark=True)
            self.assertEqual(
                [os.path.basename(x["path"]) for x in first],
                ["talk.txt", "talk_redactor.md"],
            )
            second = collect_unsent_telegram_files(app, video, outputs, mark=True)
            self.assertEqual(second, [])

    def test_video_audio_is_sent_and_a_later_clip_returns_to_the_chat(self):
        from whisperfast.telegram.gui_bridge import select_telegram_files
        from whisperfast.telegram.origin import lookup, remember

        with tempfile.TemporaryDirectory() as tmp:
            video = os.path.join(tmp, "clip.mp4")
            audio = os.path.join(tmp, "clip.mp3")
            txt = os.path.join(tmp, "clip.txt")
            full_mp3 = os.path.join(tmp, "clip_audio.mp3")
            clip_mp3 = os.path.join(tmp, "clip_00-01-00_00-02-00_audio.mp3")
            ai = os.path.join(tmp, "clip_note.md")
            for path in (video, audio, txt, full_mp3, clip_mp3, ai):
                open(path, "wb").close()
            outputs = [
                {"role": "txt", "path": txt},
                {"role": "mp3", "path": full_mp3},
                {"role": "mp3", "path": clip_mp3},
                {"role": "ai", "path": ai},
                {"role": "srt", "path": os.path.join(tmp, "clip.srt")},
            ]
            video_files = select_telegram_files(video, outputs)
            self.assertEqual(
                [os.path.basename(item["path"]) for item in video_files],
                ["clip.txt", "clip_audio.mp3", "clip_00-01-00_00-02-00_audio.mp3", "clip_note.md"],
            )
            from whisperfast.i18n import t

            self.assertEqual(video_files[2]["caption"], t("telegram_caption_clip"))
            audio_names = [os.path.basename(item["path"]) for item in select_telegram_files(audio, outputs)]
            self.assertIn("clip.txt", audio_names)
            self.assertNotIn("clip_audio.mp3", audio_names)
            self.assertIn("clip_00-01-00_00-02-00_audio.mp3", audio_names)

            origin = os.path.join(tmp, "origin.json")
            with patch("whisperfast.telegram.origin._FILE", origin):
                remember(video, 7, 8)
                self.assertEqual(lookup(video), {"chat_id": 7, "message_id": 8})
                remember(video, 7, 8, prompt_nums=[1, 3, 0, 3])
                self.assertEqual(
                    lookup(video),
                    {"chat_id": 7, "message_id": 8, "prompt_nums": [1, 3]},
                )


class TestTelegramPromptAsk(unittest.TestCase):
    def test_parse_prompt_reply(self):
        from whisperfast.telegram.prompts_ask import parse_prompt_reply

        defaults = [1]
        all_nums = [1, 2, 3]
        self.assertEqual(parse_prompt_reply("", all_nums=all_nums, defaults=defaults), [1])
        self.assertEqual(parse_prompt_reply("0", all_nums=all_nums, defaults=defaults), [1, 2, 3])
        self.assertEqual(parse_prompt_reply("2, 3", all_nums=all_nums, defaults=defaults), [2, 3])
        self.assertEqual(parse_prompt_reply("2 1", all_nums=all_nums, defaults=defaults), [2, 1])
        self.assertEqual(parse_prompt_reply("nope", all_nums=all_nums, defaults=defaults), [1])

    def test_should_ask_prompts(self):
        from whisperfast.telegram.prompts_ask import should_ask_prompts

        self.assertTrue(
            should_ask_prompts(
                {"telegram_ask_prompts": True, "send_txt_to_ai": True},
                is_private=True,
            )
        )
        self.assertFalse(
            should_ask_prompts(
                {"telegram_ask_prompts": True, "send_txt_to_ai": True},
                is_private=False,
            )
        )
        self.assertFalse(
            should_ask_prompts(
                {"telegram_ask_prompts": False, "send_txt_to_ai": True},
                is_private=True,
            )
        )
        self.assertFalse(
            should_ask_prompts(
                {"telegram_ask_prompts": True, "send_txt_to_ai": False},
                is_private=True,
            )
        )

    def test_social_ask_needed_when_queue_and_ai_on(self):
        """Social links ask prompts only when they go to Whisper and AI ask is on."""
        from whisperfast.telegram.links import social_videos_go_to_queue
        from whisperfast.telegram.prompts_ask import should_ask_prompts

        settings = {
            "telegram_social_to_queue": True,
            "telegram_ask_prompts": True,
            "send_txt_to_ai": True,
        }
        self.assertTrue(social_videos_go_to_queue(settings))
        self.assertTrue(should_ask_prompts(settings, is_private=True))
        settings["telegram_social_to_queue"] = False
        self.assertFalse(social_videos_go_to_queue(settings))

    def test_social_no_reply_skips_ai(self):
        from whisperfast.telegram.prompts_ask import format_prompt_question, parse_prompt_reply

        with patch("whisperfast.telegram.prompts_ask.t", side_effect=lambda key, **kw: key):
            text = format_prompt_question(
                [(1, "redactor", "x")],
                defaults=[1],
                on_timeout="none",
            )
        self.assertIn("telegram_prompt_ask_no_ai", text)
        self.assertNotIn("telegram_prompt_ask_defaults", text)
        self.assertEqual(
            parse_prompt_reply("", all_nums=[1, 2], defaults=[]),
            [],
        )
        self.assertEqual(
            parse_prompt_reply("2", all_nums=[1, 2], defaults=[]),
            [2],
        )


class TestPipeline(unittest.TestCase):
    def test_transcribe_then_ai_without_dialog(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "clip.mp3")
            open(media, "wb").close()
            seen = {}

            class Model:
                def transcribe(self, path, **kwargs):
                    seen["kwargs"] = kwargs
                    seg = SimpleNamespace(start=0.0, end=1.2, text=" hello ", speaker="")
                    return iter([seg]), None

            def ai_runner(txt_path, **kwargs):
                seen["delay"] = kwargs.get("delay_s")
                seen["prompts"] = kwargs.get("prompts")
                md = os.path.splitext(txt_path)[0] + "_redactor.md"
                with open(md, "w", encoding="utf-8") as handle:
                    handle.write("edited")
                return [md]

            class Provider:
                def has_api_credentials(self, credentials):
                    return True

            with patch("whisperfast.telegram.pipeline.get_provider", return_value=Provider()):
                with patch(
                    "whisperfast.postprocess.cursor_postprocess.ensure_redactor_file",
                    return_value="",
                ):
                    with patch(
                        "whisperfast.postprocess.cursor_postprocess.parse_redactor_prompts",
                        return_value=[(1, "redactor", "body")],
                    ):
                        result = run_pipeline(
                            media,
                            {"ai_provider": "cursor", "ai_default_prompt_nums": [1], "lang_mode": "None"},
                            model_getter=lambda log, device, name: Model(),
                            ai_runner=ai_runner,
                        )
            self.assertTrue(result.txt_path.endswith("clip.txt"))
            with open(result.txt_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "hello")
            self.assertEqual(len(result.md_paths), 1)
            self.assertEqual(seen["delay"], 0)
            self.assertEqual(seen["kwargs"]["vad_filter"], True)
            self.assertIsNone(seen["kwargs"]["language"])

    def test_missing_api_key_skips_ai(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "clip.mp3")
            open(media, "wb").close()
            called = {"ai": False}

            class Model:
                def transcribe(self, path, **kwargs):
                    seg = SimpleNamespace(start=0.0, end=1.0, text="hi", speaker="")
                    return iter([seg]), None

            class Provider:
                def has_api_credentials(self, credentials):
                    return False

            def ai_runner(*args, **kwargs):
                called["ai"] = True
                return []

            with patch("whisperfast.telegram.pipeline.get_provider", return_value=Provider()):
                with self.assertRaises(PipelineError) as ctx:
                    run_pipeline(
                        media,
                        {"ai_provider": "cursor"},
                        model_getter=lambda log, device, name: Model(),
                        ai_runner=ai_runner,
                    )
            self.assertFalse(called["ai"])
            self.assertTrue(ctx.exception.txt_path.endswith(".txt"))


class TestClient(unittest.TestCase):
    def test_get_file_returns_local_path_and_send_message_posts_chat(self):
        calls = []

        def transport(url, params, timeout):
            calls.append((url, params))
            if url.endswith("/getFile"):
                return {"ok": True, "result": {"file_path": r"D:\bot-api\voice.ogg"}}
            if url.endswith("/sendMessage"):
                return {"ok": True, "result": {"message_id": 1}}
            return {"ok": False, "description": "nope"}

        client = TelegramClient("secret-token", api_base="http://127.0.0.1:8081", transport=transport)
        self.assertEqual(client.get_file_path("abc"), r"D:\bot-api\voice.ogg")
        client.send_message(15, "hi", reply_to=4)
        self.assertIn("/botsecret-token/getFile", calls[0][0])
        self.assertEqual(calls[1][1]["chat_id"], 15)
        self.assertEqual(calls[1][1]["reply_to_message_id"], 4)
        with self.assertRaises(TelegramApiError):
            unwrap_result({"ok": False, "description": "bad"})

    def test_send_path_uses_send_video_for_mp4(self):
        from whisperfast.telegram.send_media import bot_send_method

        self.assertEqual(bot_send_method(r"C:\clip.mp4"), "sendVideo")
        self.assertEqual(bot_send_method(r"C:\note.txt"), "sendDocument")
        self.assertEqual(bot_send_method(r"C:\track.mp3"), "sendAudio")

        uploads = []

        def upload(url, fields, path, timeout, file_field="document"):
            uploads.append((url, fields, path, file_field))
            return {"ok": True, "result": {"message_id": 9}}

        client = TelegramClient(
            "tok",
            api_base="http://127.0.0.1:8081",
            upload=upload,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            open(path, "wb").close()
            with patch("whisperfast.telegram.send_media.probe_video", return_value={"duration": 12.4, "width": 640, "height": 360}):
                client.send_path(7, path, caption="hi", reply_to=3)
        self.assertEqual(len(uploads), 1)
        url, fields, sent_path, file_field = uploads[0]
        self.assertTrue(url.endswith("/sendVideo"))
        self.assertEqual(file_field, "video")
        self.assertEqual(fields["chat_id"], 7)
        self.assertEqual(fields["caption"], "hi")
        self.assertEqual(fields["duration"], 12)
        self.assertEqual(fields["width"], 640)
        self.assertEqual(fields["height"], 360)
        self.assertEqual(fields["supports_streaming"], "true")
        self.assertEqual(sent_path, path)


class TestLocalServerAndCli(unittest.TestCase):
    def test_starts_local_server_when_port_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "telegram-bot-api.exe")
            open(exe, "wb").close()
            started = {}

            def popen(cmd, **kwargs):
                started["cmd"] = cmd
                return SimpleNamespace()

            settings = {
                "telegram_api_base": "http://127.0.0.1:8081",
                "telegram_bot_api_exe": exe,
                "telegram_api_id": "100",
                "telegram_api_hash": "hash",
                "telegram_work_dir": tmp,
            }
            with patch("whisperfast.telegram.worker.port_is_open", side_effect=[False, True]):
                with patch("whisperfast.telegram.worker.time.sleep"):
                    ensure_local_api(settings, log=lambda _msg: None, popen=popen, wait_s=5)
            cmd = started["cmd"]
            self.assertIn("--local", cmd)
            self.assertIn("--api-id=100", cmd)
            self.assertIn("--api-hash=hash", cmd)
            self.assertIn("--http-port=8081", cmd)

    def test_missing_exe_exits(self):
        settings = {
            "telegram_api_base": "http://127.0.0.1:8081",
            "telegram_bot_api_exe": "",
        }
        with patch("whisperfast.telegram.worker.port_is_open", return_value=False):
            with self.assertRaises(SystemExit) as ctx:
                ensure_local_api(settings, log=lambda _msg: None)
        self.assertIn("telegram-bot-api", str(ctx.exception))

    def test_cli_telegram_does_not_fall_through(self):
        with patch("whisperfast.telegram.worker.run_from_settings", return_value=0) as run:
            handled = maybe_run_cli(["main.py", "--telegram"])
        self.assertTrue(handled)
        run.assert_called_once()


class TestTelegramSettingsDialog(unittest.TestCase):
    def test_dialog_opens_with_saved_values(self):
        import tkinter as tk
        from types import SimpleNamespace

        from whisperfast.ui.dialogs import show_telegram_settings_dialog

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            raise unittest.SkipTest(f"no Tk display available: {exc}")
        root.withdraw()
        self.addCleanup(root.destroy)
        saved = []
        app = SimpleNamespace(
            root=root,
            telegram_bot_token=tk.StringVar(master=root, value="secret-token"),
            telegram_api_id=tk.StringVar(master=root, value="100"),
            telegram_api_hash=tk.StringVar(master=root, value="hash"),
            telegram_bot_api_exe=tk.StringVar(master=root, value=""),
            telegram_api_base=tk.StringVar(master=root, value="http://127.0.0.1:8081"),
            telegram_allowed_chat_ids_text=tk.StringVar(master=root, value="42, -100"),
            telegram_work_dir=tk.StringVar(master=root, value=""),
            telegram_mode=tk.StringVar(master=root, value="bot"),
            telegram_phone=tk.StringVar(master=root, value=""),
            _persist_settings=lambda: saved.append(True),
        )
        show_telegram_settings_dialog(app)
        tops = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
        self.assertEqual(len(tops), 1)
        self.assertEqual(tops[0].title(), "Telegram")
        tops[0].destroy()


class TestAccountMode(unittest.TestCase):
    def test_private_chats_only(self):
        from whisperfast.telegram.account import accept_private_chat, media_filename, normalize_mode

        self.assertTrue(
            accept_private_chat(5, is_private=True, sender_is_bot=False, outgoing=False, self_id=1, allowlist=[])
        )
        self.assertTrue(
            accept_private_chat(1, is_private=True, sender_is_bot=False, outgoing=True, self_id=1, allowlist=[])
        )
        self.assertFalse(
            accept_private_chat(9, is_private=True, sender_is_bot=False, outgoing=True, self_id=1, allowlist=[])
        )
        self.assertTrue(
            accept_private_chat(
                9,
                is_private=True,
                sender_is_bot=False,
                outgoing=True,
                self_id=1,
                allowlist=[],
                self_names=["олексій", "@maria"],
                chat_names=["Олексій Коваль", "Олексій"],
            )
        )
        self.assertTrue(
            accept_private_chat(
                9,
                is_private=True,
                sender_is_bot=False,
                outgoing=True,
                self_id=1,
                allowlist=[],
                self_names=["Maria"],
                chat_names=["maria"],
            )
        )
        self.assertFalse(
            accept_private_chat(
                9,
                is_private=True,
                sender_is_bot=False,
                outgoing=True,
                self_id=1,
                allowlist=[],
                self_names=["Інший"],
                chat_names=["Олексій"],
            )
        )
        self.assertFalse(
            accept_private_chat(5, is_private=False, sender_is_bot=False, outgoing=False, self_id=1, allowlist=[])
        )
        self.assertTrue(
            accept_private_chat(
                5,
                is_private=False,
                is_group=True,
                sender_is_bot=False,
                outgoing=False,
                self_id=1,
                allowlist=[],
                self_names=["NPG Archive TG"],
                chat_names=["npg archive tg"],
            )
        )
        self.assertFalse(
            accept_private_chat(
                5,
                is_private=False,
                is_group=True,
                sender_is_bot=False,
                outgoing=False,
                self_id=1,
                allowlist=[],
                self_names=["Інша група"],
                chat_names=["NPG Archive TG"],
            )
        )
        self.assertFalse(
            accept_private_chat(5, is_private=True, sender_is_bot=True, outgoing=False, self_id=1, allowlist=[])
        )
        self.assertFalse(
            accept_private_chat(5, is_private=True, sender_is_bot=False, outgoing=False, self_id=1, allowlist=[9])
        )
        self.assertTrue(
            accept_private_chat(9, is_private=True, sender_is_bot=False, outgoing=False, self_id=1, allowlist=[9])
        )
        self.assertEqual(normalize_mode("Account"), "account")
        self.assertEqual(normalize_mode("group"), "bot")
        self.assertTrue(media_filename("clip.mp4", "video/mp4").endswith("clip.mp4"))
        self.assertTrue(media_filename("", "audio/ogg").endswith(".ogg"))
        self.assertIsNone(media_filename("note.txt", "text/plain"))
        self.assertIsNone(media_filename("animation.gif.mp4", "video/mp4"))
        self.assertIsNone(media_filename("loop.gif", "image/gif"))

    def test_contacts_only_filters_strangers(self):
        from whisperfast.telegram.account import accept_private_chat

        self.assertFalse(
            accept_private_chat(
                5,
                is_private=True,
                sender_is_bot=False,
                outgoing=False,
                self_id=1,
                allowlist=[],
                contacts_only=True,
                sender_is_contact=False,
            )
        )
        self.assertTrue(
            accept_private_chat(
                5,
                is_private=True,
                sender_is_bot=False,
                outgoing=False,
                self_id=1,
                allowlist=[],
                contacts_only=True,
                sender_is_contact=True,
            )
        )
        self.assertTrue(
            accept_private_chat(
                1,
                is_private=True,
                sender_is_bot=False,
                outgoing=True,
                self_id=1,
                allowlist=[],
                contacts_only=True,
                sender_is_contact=False,
            )
        )

    def test_sticker_is_not_downloaded(self):
        import asyncio

        from whisperfast.telegram.account import _handle_message, is_telegram_sticker

        self.assertTrue(is_telegram_sticker(SimpleNamespace(sticker=object())))
        self.assertFalse(is_telegram_sticker(SimpleNamespace(sticker=None)))
        event = SimpleNamespace(
            message=SimpleNamespace(
                sticker=object(),
                file=SimpleNamespace(name="sticker.webm", mime_type="video/webm"),
            ),
            chat_id=5,
            get_sender=Mock(),
            get_chat=Mock(),
        )
        submit = Mock()
        log = Mock()
        asyncio.run(_handle_message(None, event, {}, submit, lambda: True, 1, log))
        event.get_sender.assert_not_called()
        submit.assert_not_called()
        log.assert_not_called()

    def test_gif_is_not_downloaded(self):
        import asyncio

        from whisperfast.telegram.account import _handle_message, is_telegram_gif

        self.assertTrue(is_telegram_gif(SimpleNamespace(gif=object())))
        self.assertFalse(is_telegram_gif(SimpleNamespace(gif=None)))
        event = SimpleNamespace(
            message=SimpleNamespace(
                gif=object(),
                file=SimpleNamespace(name="animation.gif.mp4", mime_type="video/mp4"),
            ),
            chat_id=5,
            get_sender=Mock(),
            get_chat=Mock(),
        )
        submit = Mock()
        log = Mock()
        asyncio.run(_handle_message(None, event, {}, submit, lambda: True, 1, log))
        event.get_sender.assert_not_called()
        submit.assert_not_called()
        log.assert_not_called()

    def test_outbox_round_trip(self):
        from whisperfast.telegram.outbox import enqueue_outgoing, take_outgoing

        with tempfile.TemporaryDirectory() as tmp:
            with patch("whisperfast.telegram.outbox.outbox_dir", return_value=tmp):
                enqueue_outgoing(7, 8, text="hi", files=[{"path": "a.txt", "caption": "c"}])
                items = take_outgoing()
                self.assertEqual(take_outgoing(), [])
        self.assertEqual(items[0]["chat_id"], 7)
        self.assertEqual(items[0]["reply_to"], 8)
        self.assertEqual(items[0]["text"], "hi")
        self.assertEqual(items[0]["files"][0]["caption"], "c")

    def test_account_flush_drops_link_and_status_after_video(self):
        import asyncio
        from types import SimpleNamespace

        from whisperfast.telegram.account import _flush_outbox, reset_status_ledger_for_tests
        from whisperfast.telegram.outbox import enqueue_outgoing

        reset_status_ledger_for_tests()

        class Client:
            def __init__(self):
                self.sent = []
                self.deleted = []
                self._n = 40

            async def send_message(self, chat_id, text, reply_to=None):
                self._n += 1
                self.sent.append(("text", text, reply_to, self._n))
                return SimpleNamespace(id=self._n)

            async def send_file(self, chat_id, path, caption="", reply_to=None, **_extra):
                self.sent.append(("file", path, reply_to))
                return SimpleNamespace(id=1)

            async def delete_messages(self, chat_id, ids, revoke=True):
                self.deleted.append((chat_id, list(ids), revoke))

        client = Client()
        with tempfile.TemporaryDirectory() as tmp:
            video = os.path.join(tmp, "clip.mp4")
            with open(video, "wb") as handle:
                handle.write(b"x")
            with patch("whisperfast.telegram.outbox.outbox_dir", return_value=tmp):
                enqueue_outgoing(
                    7,
                    8,
                    text="Скачиваю",
                    kind="status",
                    source_message_id=8,
                    status_token=1,
                )
                enqueue_outgoing(
                    7,
                    None,
                    files=[{"path": video, "caption": ""}],
                    kind="video",
                    source_message_id=8,
                    status_token=1,
                    delete_source=True,
                )
                asyncio.run(_flush_outbox(client))
        files = [item for item in client.sent if item[0] == "file"]
        self.assertEqual(files[0][2], None)
        removed = [mid for _chat, ids, _revoke in client.deleted for mid in ids]
        self.assertIn(41, removed)
        self.assertIn(8, removed)

    def test_account_flush_keeps_the_link_when_download_fails(self):
        import asyncio
        from types import SimpleNamespace

        from whisperfast.i18n import t
        from whisperfast.telegram.account import _flush_outbox, reset_status_ledger_for_tests
        from whisperfast.telegram.outbox import enqueue_outgoing

        reset_status_ledger_for_tests()

        class Client:
            def __init__(self):
                self.sent = []
                self.deleted = []
                self._n = 40

            async def send_message(self, chat_id, text, reply_to=None):
                self._n += 1
                self.sent.append((text, reply_to, self._n))
                return SimpleNamespace(id=self._n)

            async def delete_messages(self, chat_id, ids, revoke=True):
                self.deleted.append(list(ids))

        client = Client()
        with tempfile.TemporaryDirectory() as tmp:
            with patch("whisperfast.telegram.outbox.outbox_dir", return_value=tmp):
                enqueue_outgoing(
                    7,
                    8,
                    text="Скачиваю",
                    kind="status",
                    source_message_id=8,
                    status_token=2,
                )
                enqueue_outgoing(
                    7,
                    8,
                    text=t("telegram_link_failed_short"),
                    kind="fail",
                    source_message_id=8,
                    status_token=2,
                )
                asyncio.run(_flush_outbox(client))
        self.assertEqual(client.sent[1][0], t("telegram_link_failed_short"))
        self.assertEqual(client.sent[1][1], 8)
        removed = [mid for ids in client.deleted for mid in ids]
        self.assertEqual(removed, [41])

    def test_run_from_settings_uses_the_account_listener(self):
        from whisperfast.telegram.worker import run_from_settings

        with patch("whisperfast.telegram.worker.load_app_settings", return_value={"telegram_mode": "account"}):
            with patch("whisperfast.telegram.account.run_account", return_value=0) as account:
                with patch("whisperfast.telegram.worker.run_bot") as bot:
                    self.assertEqual(run_from_settings(), 0)
        account.assert_called_once()
        bot.assert_not_called()

    def test_deliver_in_account_mode_uses_the_outbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "clip.mp3")
            txt = os.path.join(tmp, "clip.txt")
            open(media, "wb").close()
            with open(txt, "w", encoding="utf-8") as handle:
                handle.write("hello")

            class Store:
                def get_file(self, file_id):
                    return {
                        "id": file_id,
                        "status": "done",
                        "source": media,
                        "outputs": [{"role": "txt", "path": txt}],
                    }

            app = SimpleNamespace(
                queue_ctrl=SimpleNamespace(
                    queue=[{"path": media, "telegram_chat_id": 42, "telegram_message_id": 3}]
                ),
                log_panel=SimpleNamespace(_store=Store()),
                ai_jobs=SimpleNamespace(_jobs={}),
            )

            class Immediate:
                def __init__(self, target=None, daemon=None):
                    self._target = target

                def start(self):
                    self._target()

            with patch("whisperfast.telegram.gui_bridge.threading.Thread", Immediate):
                with patch(
                    "whisperfast.settings.load_app_settings",
                    return_value={"telegram_mode": "account"},
                ):
                    with patch("whisperfast.telegram.outbox.outbox_dir", return_value=tmp):
                        maybe_deliver_telegram(app, file_id="f1")
                        from whisperfast.telegram.outbox import take_outgoing

                        items = take_outgoing()
        self.assertEqual(items[0]["chat_id"], 42)
        self.assertEqual(items[0]["reply_to"], 3)
        self.assertEqual(os.path.basename(items[0]["files"][0]["path"]), "clip.txt")


class TestListenerKind(unittest.TestCase):
    def test_bot_needs_a_token_and_account_needs_a_session(self):
        from whisperfast.telegram.service import listener_kind

        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "no_session")
            with patch(
                "whisperfast.telegram.account.session_base_path",
                return_value=missing,
            ):
                self.assertIsNone(listener_kind({"telegram_mode": "bot"}))
                self.assertEqual(
                    listener_kind({"telegram_mode": "bot", "telegram_bot_token": "123:abc"}),
                    "bot",
                )
                self.assertIsNone(
                    listener_kind(
                        {
                            "telegram_mode": "account",
                            "telegram_api_id": "1",
                            "telegram_api_hash": "h",
                            "telegram_phone": "+380501111111",
                        }
                    )
                )


class TestInWindowListener(unittest.TestCase):
    def test_start_uses_this_window_and_stop_ends_it(self):
        import whisperfast.telegram.service as service

        seen = {}
        started = threading.Event()

        def fake_run(**kwargs):
            seen.update(kwargs)
            started.set()
            while not kwargs["stop"]():
                time.sleep(0.02)
            return 0

        with patch("whisperfast.telegram.worker.run_from_settings", fake_run):
            service.stop()
            self.assertTrue(service.start())
            self.assertFalse(service.start())
            self.assertTrue(started.wait(2))
            self.assertTrue(seen["gui_running"]())
            service.stop()
            deadline = time.time() + 2
            while service.is_running() and time.time() < deadline:
                time.sleep(0.02)
        self.assertFalse(service.is_running())

    def test_stop_writes_listener_stopped_to_the_log(self):
        import whisperfast.telegram.service as service
        from whisperfast.i18n import t

        lines = []

        def fake_run(**kwargs):
            while not kwargs["stop"]():
                time.sleep(0.02)
            return 0

        with patch("whisperfast.telegram.worker.run_from_settings", fake_run):
            service.stop()
            self.assertTrue(service.start(log=lines.append))
            service.stop()
            deadline = time.time() + 2
            while service.is_running() and time.time() < deadline:
                time.sleep(0.02)
        self.assertFalse(service.is_running())
        self.assertIn(t("telegram_listener_off"), lines)


class TestVideoLinks(unittest.TestCase):
    def test_extracts_youtube_instagram_and_facebook_only(self):
        from whisperfast.telegram.links import extract_video_urls

        text = (
            "see https://youtu.be/abc123 and https://www.instagram.com/reel/XYZ/ "
            "https://fb.watch/qq and https://example.com/youtube.com/no"
        )
        urls = extract_video_urls(text)
        self.assertEqual(urls[0], "https://youtu.be/abc123")
        self.assertIn("https://www.instagram.com/reel/XYZ/", urls)
        self.assertIn("https://fb.watch/qq", urls)
        self.assertEqual(len(urls), 3)

    def test_facebook_stories_rejected_with_clear_error(self):
        from whisperfast.telegram.links import (
            download_video,
            is_facebook_stories_url,
            _friendly_download_error,
        )

        story = (
            "https://www.facebook.com/stories/122094155667116717/"
            "UzpfSVNDOjEwODM1NTA4MjExMDA2NzI=/?view_single=1"
        )
        share = "https://www.facebook.com/share/r/1bqRVZukqn/"
        self.assertTrue(is_facebook_stories_url(story))
        self.assertFalse(is_facebook_stories_url(share))
        with self.assertRaises(RuntimeError) as raised:
            download_video(story, tempfile.mkdtemp())
        self.assertIn("Stories", str(raised.exception))
        auth_msg = _friendly_download_error(
            share,
            "ERROR: This video is only available for registered users. Use --cookies",
        )
        self.assertIn("cookies", auth_msg.lower())

    def test_any_facebook_download_error_opens_fdownloader(self):
        from whisperfast.telegram.links import download_video

        share = "https://www.facebook.com/share/r/1DeQTXKByW/"
        saved = ""
        lines = []

        def fail_yt_dlp(_cmd, _dest, _started):
            return "", "ERROR: [facebook] 3045270975643635: Cannot parse data"

        def via_site(url, dest_dir):
            nonlocal saved
            self.assertEqual(url, share)
            saved = os.path.join(dest_dir, "clip.mp4")
            return saved

        with tempfile.TemporaryDirectory() as tmp:
            with patch("whisperfast.telegram.links._run_yt_dlp", fail_yt_dlp):
                with patch("whisperfast.telegram.fdownloader.save_via_fdownloader", via_site):
                    path = download_video(share, tmp, log=lines.append)
        self.assertEqual(path, saved)
        self.assertTrue(any("fdownloader.net" in line for line in lines))

    def test_youtube_failure_does_not_open_fdownloader(self):
        from whisperfast.telegram.links import download_video

        def fail_yt_dlp(_cmd, _dest, _started):
            return "", "ERROR: video unavailable"

        with tempfile.TemporaryDirectory() as tmp:
            with patch("whisperfast.telegram.links._run_yt_dlp", fail_yt_dlp):
                with patch("whisperfast.telegram.fdownloader.save_via_fdownloader") as site:
                    with self.assertRaises(RuntimeError):
                        download_video("https://youtu.be/abc123", tmp)
        site.assert_not_called()

    def test_youtube_bot_check_retries_browser_cookies(self):
        from whisperfast.telegram.links import download_video

        calls = []

        def fake_yt_dlp(cmd, dest, _started):
            calls.append(list(cmd))
            if "--cookies-from-browser" in cmd and "chrome" in cmd:
                path = os.path.join(dest, "clip.mp4")
                with open(path, "wb") as handle:
                    handle.write(b"v")
                return path, ""
            return "", (
                "ERROR: Sign in to confirm you're not a bot. "
                "Use --cookies-from-browser or --cookies"
            )

        with tempfile.TemporaryDirectory() as tmp:
            with patch("whisperfast.telegram.links._run_yt_dlp", fake_yt_dlp):
                path = download_video("https://youtube.com/shorts/RSHH2sOeuWs", tmp)
        self.assertTrue(path.endswith("clip.mp4"))
        self.assertNotIn("--cookies-from-browser", calls[0])
        self.assertIn("--cookies-from-browser", calls[1])
        self.assertIn("chrome", calls[1])

    def test_youtube_cookies_file_is_passed_to_yt_dlp(self):
        from whisperfast.telegram.links import download_video, _friendly_download_error

        calls = []

        def fail_yt_dlp(cmd, _dest, _started):
            calls.append(list(cmd))
            return "", "ERROR: video unavailable"

        with tempfile.TemporaryDirectory() as tmp:
            cookies = os.path.join(tmp, "cookies.txt")
            with open(cookies, "w", encoding="utf-8") as handle:
                handle.write("# Netscape HTTP Cookie File\n")
            with patch("whisperfast.telegram.links._cookies_file", return_value=cookies):
                with patch("whisperfast.telegram.links._deno_executable", return_value=r"C:\deno\deno.exe"):
                    with patch("whisperfast.telegram.links._run_yt_dlp", fail_yt_dlp):
                        with self.assertRaises(RuntimeError):
                            download_video("https://youtu.be/abc123", tmp)
            with open(cookies, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "# Netscape HTTP Cookie File\n")
        self.assertEqual(len(calls), 1)
        self.assertIn("--cookies", calls[0])
        passed = calls[0][calls[0].index("--cookies") + 1]
        self.assertNotEqual(os.path.normcase(passed), os.path.normcase(cookies))
        self.assertFalse(os.path.exists(passed))
        self.assertIn("youtube:player_client=web", calls[0])
        self.assertTrue(any(str(arg).startswith("deno:") for arg in calls[0]))
        bot = _friendly_download_error(
            "https://youtube.com/shorts/RSHH2sOeuWs",
            "ERROR: Sign in to confirm you're not a bot. Use --cookies-from-browser",
        )
        self.assertIn("downloads/youtube/cookies.txt", bot)

    def test_newest_media_file_is_the_downloaded_video(self):
        from whisperfast.telegram.links import newest_media_file

        with tempfile.TemporaryDirectory() as tmp:
            thumb = os.path.join(tmp, "cover.jpg")
            video = os.path.join(tmp, "clip.mp4")
            with open(thumb, "wb") as handle:
                handle.write(b"j")
            with open(video, "wb") as handle:
                handle.write(b"v")
            self.assertEqual(os.path.normcase(newest_media_file(tmp)), os.path.normcase(video))

    def test_failed_download_does_not_claim_an_older_video(self):
        from whisperfast.telegram.links import _run_yt_dlp

        class Proc:
            def communicate(self, timeout=None):
                return "", "ERROR: Video unavailable"

        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "old.mp4")
            with open(old, "wb") as handle:
                handle.write(b"old")
            with patch("whisperfast.telegram.links.subprocess.Popen", return_value=Proc()):
                path, output = _run_yt_dlp(["yt-dlp", "https://youtu.be/vso"], tmp, time.time())
        self.assertEqual(path, "")
        self.assertIn("unavailable", output)

    def test_social_video_stays_out_of_the_queue_unless_enabled(self):
        from whisperfast.telegram.links import (
            consume_own_upload,
            mark_own_upload,
            social_videos_go_to_queue,
        )

        self.assertFalse(social_videos_go_to_queue({}))
        self.assertFalse(social_videos_go_to_queue({"telegram_social_to_queue": False}))
        self.assertTrue(social_videos_go_to_queue({"telegram_social_to_queue": True}))
        mark_own_upload(5, r"C:\in\clip.mp4")
        self.assertTrue(consume_own_upload(5, "clip.mp4"))
        self.assertFalse(consume_own_upload(5, "clip.mp4"))

    def test_learn_mode_asks_until_the_chat_is_listed(self):
        from whisperfast.telegram.learn import chat_is_automatic, learn_enabled, material_label

        settings = {"telegram_learn_mode": True, "telegram_self_chat_names": ["Архів"], "telegram_allowed_chat_ids": []}
        self.assertTrue(learn_enabled(settings))
        self.assertFalse(learn_enabled({}))
        self.assertTrue(chat_is_automatic(1, ["Архів"], settings))
        self.assertFalse(chat_is_automatic(2, ["Інший"], settings))
        from whisperfast.telegram.learn import chat_is_ignored

        refused = {"telegram_ignored_chat_names": ["ЧАТ БЕРЕГ"], "telegram_ignored_chat_ids": [9]}
        self.assertTrue(chat_is_ignored(3, ["чат берег"], refused))
        self.assertTrue(chat_is_ignored(9, ["інша назва"], refused))
        self.assertFalse(chat_is_ignored(4, ["Інший"], refused))
        import os
        import tempfile
        from whisperfast.telegram import learn as learn_mod

        folder = tempfile.mkdtemp()
        previous = learn_mod._FILE
        learn_mod._FILE = os.path.join(folder, "learn.json")
        try:
            learn_mod.remember_learn_chat("never", "ЧАТ БЕРЕГ", 9)
            learn_mod.remember_learn_chat("ask", "ЧАТ БЕРЕГ", 9)
            self.assertTrue(learn_mod.chat_always_asks(9, ["інше"]))
            self.assertFalse(learn_mod.chat_is_ignored(9, ["ЧАТ БЕРЕГ"], {}))
            learn_mod.remember_learn_chat("always", "ЧАТ БЕРЕГ", 9)
            self.assertTrue(learn_mod.chat_is_automatic(9, ["інше"], {}))
            self.assertFalse(learn_mod.chat_always_asks(9, ["ЧАТ БЕРЕГ"]))
        finally:
            learn_mod._FILE = previous
        from whisperfast.telegram.learn import intake_allows, normalize_intake

        self.assertEqual(normalize_intake("nope"), "all")
        self.assertTrue(intake_allows({"telegram_intake": "all"}, media=True))
        self.assertTrue(intake_allows({"telegram_intake": "media"}, media=True))
        self.assertFalse(intake_allows({"telegram_intake": "media"}, links=True))
        self.assertTrue(intake_allows({"telegram_intake": "links"}, links=True))
        self.assertFalse(intake_allows({"telegram_intake": "links"}, media=True, links=True))
        self.assertEqual(material_label("clip.mp4"), "clip.mp4")
        self.assertEqual(
            material_label("", ["https://www.facebook.com/reel/XYZ"]),
            "XYZ (Facebook)",
        )

    def test_downloaded_video_is_logged_as_a_file_link(self):
        from whisperfast.telegram.worker import _ingest_bot_links

        video = r"C:\in\clip.mp4"
        logged = []

        def log(msg, tag=None):
            logged.append((msg, tag))

        message = {
            "text": "https://youtube.com/shorts/cz8hpRokpE5",
            "chat": {"id": 7},
            "message_id": 3,
        }
        client = Mock()
        with patch("whisperfast.telegram.seen.classify", return_value=("ready", None)), patch(
            "whisperfast.telegram.links.claim_link", return_value=("new", video, None)
        ), patch("whisperfast.settings.load_app_settings", return_value={}), patch(
            "whisperfast.telegram.links.mark_own_upload"
        ), patch("whisperfast.telegram.links.remember_link"):
            _ingest_bot_links(message, {"telegram_work_dir": "."}, client, None, log)
        self.assertIn((video, "link"), logged)
        client.send_path.assert_called_once()
        self.assertIsNone(client.send_path.call_args.kwargs.get("reply_to"))
        client.delete_message.assert_called_once_with(7, 3)

    def test_failed_link_stays_and_status_message_is_removed(self):
        from whisperfast.i18n import t
        from whisperfast.telegram.worker import _ingest_bot_links

        message = {
            "text": "https://youtube.com/shorts/cz8hpRokpE5",
            "chat": {"id": 7},
            "message_id": 3,
        }
        client = Mock()
        client.send_message.return_value = {"message_id": 55}
        with patch("whisperfast.telegram.seen.classify", return_value=("download", None)), patch(
            "whisperfast.telegram.links.claim_link", side_effect=RuntimeError("SECRET-DETAIL")
        ), patch("whisperfast.telegram.links.remember_link"), patch(
            "whisperfast.telegram.links.report_link_failure"
        ):
            _ingest_bot_links(message, {"telegram_work_dir": "."}, client, None, lambda *_a, **_k: None)
        texts = [call.args[1] for call in client.send_message.call_args_list]
        self.assertIn(t("telegram_link_downloading"), texts)
        self.assertIn(t("telegram_link_failed_short"), texts)
        self.assertNotIn("SECRET-DETAIL", " ".join(texts))
        fail = [
            call
            for call in client.send_message.call_args_list
            if call.args[1] == t("telegram_link_failed_short")
        ][0]
        self.assertEqual(fail.kwargs.get("reply_to"), 3)
        deleted = [call.args[1] for call in client.delete_message.call_args_list]
        self.assertEqual(deleted, [55])
        client.send_path.assert_not_called()

    def test_source_url_in_a_log_line_is_its_own_link(self):
        from whisperfast.ui.log_panel import url_spans

        line = "Завантажую відео: https://youtube.com/shorts/cz8hpRokpE5?si=1utjR08a55-J2mRg\n"
        spans = url_spans(line)
        self.assertEqual(len(spans), 1)
        start, end = spans[0]
        self.assertEqual(line[start:end], "https://youtube.com/shorts/cz8hpRokpE5?si=1utjR08a55-J2mRg")

    def test_quality_caps_height_and_best_is_the_default(self):
        from whisperfast.telegram.links import download_format, normalize_social_quality

        self.assertEqual(normalize_social_quality(""), "best")
        self.assertEqual(normalize_social_quality("720p"), "720")
        self.assertEqual(normalize_social_quality("nope"), "best")
        self.assertEqual(download_format("best"), "bv*+ba/b")
        self.assertEqual(download_format("720"), "bv*[height<=720]+ba/b[height<=720]")
        self.assertEqual(download_format("360"), "bv*[height<=360]+ba/b[height<=360]")

    def test_same_video_link_is_not_downloaded_again(self):
        from whisperfast.telegram import links, seen

        video_id = "dQw4w9WgXcQ"
        with tempfile.TemporaryDirectory() as tmp:
            inbox = os.path.join(tmp, "inbox")
            previous = os.path.join(inbox, "100_1", video_id + ".mp4")
            os.makedirs(os.path.dirname(previous))
            with open(previous, "wb") as handle:
                handle.write(b"x" * 20000)
            store = os.path.join(tmp, "seen.json")
            saved_links = os.path.join(tmp, "links.json")
            with patch.object(seen, "_FILE", store), patch.object(links, "_LINKS_FILE", saved_links):
                seen.note_download("url:https://youtu.be/" + video_id + "?si=abc", previous)
                with patch.object(links, "download_video") as download:
                    action, path, _known = links.claim_link(
                        "https://www.youtube.com/watch?v=" + video_id + "&t=12",
                        os.path.join(inbox, "100_2"),
                        log=lambda *_a, **_k: None,
                    )
                download.assert_not_called()
                self.assertEqual(action, "enqueue")
                self.assertEqual(os.path.normcase(path), os.path.normcase(previous))
                self.assertFalse(
                    links.link_will_download(
                        "https://youtube.com/shorts/" + video_id + "?si=1",
                        [inbox],
                    )
                )

    def test_video_already_on_disk_is_reused_without_a_saved_url(self):
        from whisperfast.telegram import links, seen

        video_id = "dQw4w9WgXcQ"
        with tempfile.TemporaryDirectory() as tmp:
            inbox = os.path.join(tmp, "inbox")
            previous = os.path.join(inbox, "100_1", video_id + ".mp4")
            os.makedirs(os.path.dirname(previous))
            with open(previous, "wb") as handle:
                handle.write(b"x" * 20000)
            store = os.path.join(tmp, "seen.json")
            with patch.object(seen, "_FILE", store), patch.object(links, "_LINKS_FILE", os.path.join(tmp, "links.json")):
                with patch.object(links, "download_video") as download:
                    action, path, _known = links.claim_link(
                        "https://youtu.be/" + video_id,
                        os.path.join(inbox, "200_9"),
                    )
                download.assert_not_called()
            self.assertEqual(action, "enqueue")
            self.assertEqual(os.path.normcase(path), os.path.normcase(previous))

    def test_a_different_video_is_still_downloaded(self):
        from whisperfast.telegram import links, seen

        with tempfile.TemporaryDirectory() as tmp:
            inbox = os.path.join(tmp, "inbox")
            previous = os.path.join(inbox, "100_1", "dQw4w9WgXcQ.mp4")
            os.makedirs(os.path.dirname(previous))
            with open(previous, "wb") as handle:
                handle.write(b"x" * 20000)
            fresh = os.path.join(inbox, "300_1", "abcdefghijk.mp4")
            store = os.path.join(tmp, "seen.json")
            with patch.object(seen, "_FILE", store), patch.object(links, "_LINKS_FILE", os.path.join(tmp, "links.json")):
                with patch.object(links, "download_video", return_value=fresh) as download:
                    action, path, _known = links.claim_link(
                        "https://youtu.be/abcdefghijk",
                        os.path.join(inbox, "300_1"),
                    )
                download.assert_called_once()
            self.assertEqual(action, "new")
            self.assertEqual(path, fresh)

    def test_link_aliases_are_one_video(self):
        from whisperfast.telegram.links import social_video_key

        youtube = social_video_key("https://youtu.be/dQw4w9WgXcQ?si=abc")
        self.assertEqual(youtube, social_video_key("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=30"))
        self.assertEqual(youtube, social_video_key("https://youtube.com/shorts/dQw4w9WgXcQ"))
        self.assertNotEqual(youtube, social_video_key("https://youtu.be/abcdefghijk"))
        reel = social_video_key("https://www.instagram.com/reel/AbC12345/?igsh=foo")
        self.assertEqual(reel, social_video_key("https://instagram.com/reel/AbC12345"))
        share = social_video_key("https://www.facebook.com/share/r/1DeQTXKByW/")
        self.assertEqual(share, social_video_key("https://facebook.com/share/r/1DeQTXKByW/?mibextid=abc"))

    def test_every_received_link_is_kept(self):
        from whisperfast.telegram import links

        with tempfile.TemporaryDirectory() as tmp:
            store = os.path.join(tmp, "links.json")
            with patch.object(links, "_LINKS_FILE", store):
                links.remember_link("https://youtu.be/abc")
                links.remember_link("https://youtu.be/abc", os.path.join(tmp, "clip.mp4"))
                links.remember_link("https://youtu.be/second")
                with open(store, encoding="utf-8") as handle:
                    rows = json.load(handle)
        self.assertEqual([row["url"] for row in rows], ["https://youtu.be/abc", "https://youtu.be/second"])
        self.assertTrue(rows[0]["path"].endswith("clip.mp4"))

    def test_downloaded_file_is_logged_as_clickable_path(self):
        from whisperfast.telegram.links import log_downloaded_file

        logged = []

        def log(msg, tag=None):
            logged.append((msg, tag))

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bandicam.mka")
            open(path, "wb").close()
            log_downloaded_file(log, path)
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][1], "link")
        self.assertEqual(os.path.normcase(logged[0][0]), os.path.normcase(os.path.abspath(path)))


class TestSameTelegramFile(unittest.TestCase):
    def test_forward_is_not_downloaded_again(self):
        from whisperfast.telegram import seen

        with tempfile.TemporaryDirectory() as tmp:
            video = os.path.join(tmp, "clip.mp4")
            transcript = os.path.join(tmp, "clip.txt")
            note = os.path.join(tmp, "clip_note.md")
            for path in (video, transcript, note):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("x")
            store = os.path.join(tmp, "seen.json")
            queue = os.path.join(tmp, "queue.json")
            with patch.object(seen, "_FILE", store), patch.object(seen, "_QUEUE", queue):
                self.assertEqual(seen.classify("doc:5")[0], "download")
                seen.note_download("doc:5", video, 10)
                self.assertEqual(seen.classify("doc:5")[0], "enqueue")
                with open(queue, "w", encoding="utf-8") as handle:
                    json.dump([{"path": video, "processed": False}], handle)
                self.assertEqual(seen.classify("doc:5")[0], "wait")
                seen.note_outputs(video, [
                    {"path": transcript, "caption": "txt", "role": "txt"},
                    {"path": note, "caption": "AI", "role": "ai"},
                ])
                action, row = seen.classify("doc:5")
                self.assertEqual(action, "send")
                self.assertTrue(row["ai"])


class TestLearnBatch(unittest.TestCase):
    def test_one_chat_burst_asks_once(self):
        import time

        from whisperfast.telegram.learn import batch_material, schedule_learn_batch, take_batch_snapshot

        self.assertEqual(batch_material(["a.mp3"]), "a.mp3")
        packed = batch_material(["a.mp3", "b.mp4"])
        self.assertIn("a.mp3", packed)
        self.assertIn("b.mp4", packed)
        self.assertIn("2", packed)

        asked = []

        def flush(batch):
            items = take_batch_snapshot(batch)
            asked.append([item["material"] for item in items])

        schedule_learn_batch(88001, {"material": "a.mp3"}, flush, silence=0.2, cap=1)
        schedule_learn_batch(88001, {"material": "b.mp4"}, flush, silence=0.2, cap=1)
        time.sleep(0.6)
        schedule_learn_batch(88001, {"material": "c.mp3"}, flush, silence=0.2, cap=1)
        time.sleep(0.6)
        self.assertEqual(asked, [["a.mp3", "b.mp4"], ["c.mp3"]])

    def test_other_chat_is_a_separate_pack(self):
        import time

        from whisperfast.telegram.learn import schedule_learn_batch, take_batch_snapshot

        asked = []

        def flush(batch):
            asked.append((batch["chat_id"], [item["material"] for item in take_batch_snapshot(batch)]))

        schedule_learn_batch(88002, {"material": "one.mp3"}, flush, silence=0.15, cap=1)
        schedule_learn_batch(88003, {"material": "two.mp3"}, flush, silence=0.15, cap=1)
        time.sleep(0.5)
        self.assertEqual(sorted(asked), [(88002, ["one.mp3"]), (88003, ["two.mp3"])])


class TestLearnQuestionReopen(unittest.TestCase):
    def test_log_line_asks_again_after_answer(self):
        from whisperfast.ui.gui import WhisperGUI

        opened = []
        app = SimpleNamespace(
            root=SimpleNamespace(after=lambda _delay, fn: fn(), grab_current=lambda: object()),
            _add_telegram_auto_chat=Mock(),
            _add_telegram_ignored_chat=Mock(),
            _drop_telegram_ignored_chat=Mock(),
        )
        app.log_action = lambda _msg, callback, **_kw: setattr(app, "callback", callback)
        settled = []
        replayed = []

        def show_prompt(_app, _chat, _material, finish, outgoing=False):
            opened.append(finish)

        with patch("whisperfast.ui.gui.ui_dialogs.show_telegram_learn_prompt", show_prompt), patch(
            "whisperfast.telegram.learn.remember_learn_chat"
        ):
            WhisperGUI.ask_telegram_learn(
                app, "Riogo", "clip.mp3", settled.append, 5, replay=lambda: replayed.append(1),
            )
            app.callback()
            self.assertEqual(len(opened), 1)
            opened[0]("no")
            self.assertEqual(settled, ["no"])
            app.callback()
            self.assertEqual(len(opened), 2)
            opened[1]("once")
            self.assertEqual(replayed, [1])
            app.callback()
            opened[2]("always")
            self.assertEqual(replayed, [1])
            self.assertEqual(settled, ["no"])

    def test_unanswered_skip_does_not_take_the_file(self):
        from whisperfast.ui.gui import WhisperGUI

        opened = []
        app = SimpleNamespace(
            root=SimpleNamespace(after=lambda _delay, fn: fn(), grab_current=lambda: object()),
            _add_telegram_auto_chat=Mock(),
            _add_telegram_ignored_chat=Mock(),
            _drop_telegram_ignored_chat=Mock(),
        )
        app.log_action = lambda _msg, callback, **_kw: setattr(app, "callback", callback)
        settled = []

        def show_prompt(_app, _chat, _material, finish, outgoing=False):
            opened.append(finish)

        with patch("whisperfast.ui.gui.ui_dialogs.show_telegram_learn_prompt", show_prompt), patch(
            "whisperfast.telegram.learn.remember_learn_chat"
        ):
            WhisperGUI.ask_telegram_learn(app, "Riogo", "clip.mp3", settled.append, 5)
            app.callback()
            opened[0]("skip")
        self.assertEqual(settled, ["skip"])
        app._add_telegram_ignored_chat.assert_not_called()
        app._add_telegram_auto_chat.assert_not_called()


if __name__ == "__main__":
    unittest.main()
