"""Offline contract tests. Never load a model or use the real transcript cache."""

import fcntl
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

from scripts import whisperx_file as wxf


class WhisperFileTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.input = root / "møte 12.01.m4a"
        self.input.write_bytes(b"audio")
        self.txt = root / "møte 12.01.diarized.txt"
        self.data = root / "møte 12.01.diarized.json"
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(root / "cache")))
        self.enterContext(patch.object(wxf.shutil, "which", return_value="ffmpeg"))
        self.api = SimpleNamespace(
            load_audio=Mock(return_value=b"waveform"),
            load_model=Mock(),
            assign_word_speakers=self.assign,
        )
        self.mps = Mock(return_value=False)
        self.diarize = Mock(return_value="SPEAKER_00")
        self.pipeline = Mock(return_value=self.diarize)
        self.enterContext(patch.dict(sys.modules, {
            "torch": SimpleNamespace(backends=SimpleNamespace(mps=SimpleNamespace(is_available=self.mps))),
            "huggingface_hub": SimpleNamespace(get_token=lambda: None),
            "whisperx": self.api,
            "whisperx.diarize": SimpleNamespace(DiarizationPipeline=self.pipeline),
            "whisperx.utils": SimpleNamespace(LANGUAGES={"en", "no"}),
        }))
        self.asr = self.api.load_model.return_value.transcribe
        self.asr.return_value = {"segments": [{"text": "Hei"}], "language": "no"}
        self.api.load_align_model = Mock(return_value=(object(), {"language": "no"}))
        self.enterContext(patch.dict(sys.modules, {
            "whisperx.alignment": SimpleNamespace(
                DEFAULT_ALIGN_MODELS_HF={"no": "norwegian"}, DEFAULT_ALIGN_MODELS_TORCH={"en": "english"}
            )
        }))
        self.api.align = self.align = Mock()
        self.align.side_effect = lambda *_, progress_callback: {
            "segments": [{"start": 1.9, "end": 3.5, "text": " Hei ", "words": [{"word": "Hei"}]}],
            "word_segments": [],
        }

    @staticmethod
    def assign(speaker, result):
        segment = result["segments"][0]
        segment["speaker"] = segment["words"][0]["speaker"] = speaker
        return result

    def invoke(self, *args):
        return wxf.main([str(self.input), *args])

    def test_paragraphs_match_cell_6b(self):
        self.assertEqual(wxf.paragraphs([
            dict(start=2.9, end=5, text=" Hei ", speaker="SPEAKER_00"),
            dict(text=" ", speaker="SPEAKER_01"),
            dict(start=8, end=14.8, text=" på deg! ", speaker="SPEAKER_00"),
            dict(start=3601, end=3605, text="Ja."),
            dict(start=3606, end=3607, text="Hæ?", speaker="SPEAKER_00"),
        ]), "[00:00:02 - 00:00:14] SPEAKER_00:\nHei på deg!\n\n"
            "[01:00:01 - 01:00:05] UNKNOWN:\nJa.\n\n"
            "[01:00:06 - 01:00:07] SPEAKER_00:\nHæ?\n\n")

    def test_invalid_arguments_stop_before_processing(self):
        for args in [
            ["--speakers", "0"], ["--min-speakers", "-1"], ["--language", "../no"],
            ["--min-speakers", "3", "--max-speakers", "2"],
            ["--speakers", "2", "--max-speakers", "3"],
        ]:
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.invoke(*args)
            self.assertEqual(error.exception.code, 2)
        self.api.load_audio.assert_not_called()

    def test_output_protection_and_force_reuses_final_result(self):
        self.data.write_text("manual")
        self.assertEqual(self.invoke("--json"), 0)
        self.assertFalse(self.txt.exists())
        self.api.load_audio.assert_not_called()
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.data.read_text(), "manual")
        self.txt.write_text("edited")
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.txt.read_text(), "edited")
        self.assertEqual(self.invoke("--json", "--force"), 0)
        self.assertEqual(self.txt.read_text(), "[00:00:01 - 00:00:03] SPEAKER_00:\nHei\n\n")
        self.assertEqual(json.loads(self.data.read_text())["language"], "no")
        self.api.load_audio.assert_called_once()

    def test_resume_after_failure_and_invalidate_only_affected_stages(self):
        self.diarize.side_effect = [RuntimeError("bad audio"), "A", "B", "C", "D"]
        self.assertEqual(self.invoke(), 1)
        self.assertFalse(self.txt.exists())
        self.assertEqual(self.invoke("--speakers", "2"), 0)
        self.assertEqual(self.invoke("--force", "--min-speakers", "1", "--max-speakers", "3",
                                     "--json"), 0)
        self.assertEqual(self.diarize.call_args_list, [
            call(b"waveform", num_speakers=None, min_speakers=None, max_speakers=None, progress_callback=ANY),
            call(b"waveform", num_speakers=2, min_speakers=None, max_speakers=None, progress_callback=ANY),
            call(b"waveform", num_speakers=None, min_speakers=1, max_speakers=3, progress_callback=ANY),
        ])
        self.assertEqual(json.loads(self.data.read_text())["word_segments"][0]["speaker"], "B")
        self.align.assert_called_once()
        self.asr.assert_called_once_with(
            b"waveform", batch_size=4, language=None, task="transcribe", progress_callback=ANY
        )
        self.assertEqual(self.invoke("--language", "no", "--force"), 0)
        self.assertEqual(self.asr.call_args.kwargs["language"], "no")
        self.input.write_bytes(b"other")
        self.assertEqual(self.invoke("--force"), 0)
        self.assertEqual(self.asr.call_count, 3)

    def test_resume_after_aligner_failure(self):
        self.api.load_align_model.side_effect = OSError("missing aligner")
        self.assertEqual(self.invoke("later.wav", "--language", "no"), 1)
        self.assertNotIn("later.wav", self.out.getvalue())
        self.assertIn("Aligning words (no)   0%", self.err.getvalue())
        self.assertNotIn("Aligning words (no) 100%", self.err.getvalue())
        self.api.load_align_model.side_effect = None
        self.assertEqual(self.invoke("--language", "no"), 0)
        self.asr.assert_called_once()

    def test_auto_language_aligner_failure_allows_next_language(self):
        other = self.input.with_name("other.wav")
        other.write_bytes(b"other")
        self.asr.side_effect = [self.asr.return_value, {"language": "en", "segments": [{}]}]
        self.api.load_align_model.side_effect = [OSError("no offline"), (object(), {"language": "en"})]
        self.assertEqual(self.invoke(str(other)), 1)
        self.assertIsNone(self.api.load_model.call_args.kwargs.get("language"))
        self.assertEqual([c.kwargs["language"] for c in self.asr.call_args_list], [None, None])
        self.assertFalse(self.txt.exists())
        self.assertTrue(other.with_suffix(".diarized.txt").exists())
        self.assertIn("Completed: 1  Skipped: 0  Failed: 1", self.out.getvalue())

    def test_export_failure_restores_previous_files_and_permits_retry(self):
        replace = os.replace

        def fail_json(src, dst):
            if dst == self.data:
                raise OSError("cannot publish JSON")
            replace(src, dst)

        with patch.object(os, "replace", side_effect=fail_json):
            self.assertEqual(self.invoke("--json"), 1)
            self.assertFalse(self.txt.exists())
            self.assertFalse(self.data.exists())
            self.txt.write_text("manual")
            self.assertEqual(self.invoke("--json", "--force"), 1)
            self.assertEqual(self.txt.read_text(), "manual")
        self.txt.unlink()
        with patch.object(os, "link", side_effect=OSError("hard links unsupported")):
            self.assertEqual(self.invoke("--json"), 0)
        self.assertTrue(self.txt.exists())
        self.assertTrue(self.data.exists())
        self.asr.assert_called_once()

    def test_publication_and_rollback_hold_directory_lock(self):
        fd = os.open(self.txt.parent, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        replace = os.replace
        publications = []

        def publish(src, dst):
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            publications.append(dst)
            if dst == self.data:
                raise OSError("cannot publish JSON")
            replace(src, dst)

        self.txt.write_text("original")
        with patch.object(os, "replace", side_effect=publish), self.assertRaises(OSError):
            wxf.write_files({self.txt: "new", self.data: "{}"}, replace=True)
        self.assertEqual(publications, [self.txt, self.data, self.txt])
        self.assertEqual(self.txt.read_text(), "original")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_shared_failure_aborts_batch(self):
        self.api.load_model.side_effect = OSError("missing model")
        self.assertEqual(self.invoke("additional.wav"), 1)
        self.assertIn("Transcribing with large-v3 (mps)   0%", self.err.getvalue())
        self.assertNotIn("Transcribing with large-v3 (mps) 100%", self.err.getvalue())
        self.assertNotIn("additional.wav", self.out.getvalue())
        self.assertIn("Batch stopped", self.err.getvalue())

    def test_file_failure_continues_and_counts_skips(self):
        self.assertEqual(self.invoke(), 0)
        other = self.input.with_name("other.wav")
        other.write_bytes(b"other")
        self.assertEqual(self.invoke("bad.wav", str(other)), 1)
        self.assertTrue(other.with_suffix(".diarized.txt").exists())
        self.assertIn("Completed: 1  Skipped: 1  Failed: 1", self.out.getvalue())

    def test_metal_failure_retries_full_model_on_cpu(self):
        self.asr.side_effect = [RuntimeError("MPS failure"), self.asr.return_value]
        self.assertEqual(self.invoke("--language", "no"), 0)
        self.assertIn("Retrying on CPU", self.err.getvalue())
        self.assertEqual(self.api.load_model.call_args_list, [
            call("large-v3", device="mps", compute_type="float16", language="no"),
            call("large-v3", device="cpu", compute_type="float32", language="no"),
        ])

    def test_progress_is_throttled_and_finishes_only_on_success(self):
        with patch.object(wxf.time, "monotonic", side_effect=[0, 1, 2, 33, 34, 35, 36, 37]):
            with wxf.progress("Stage") as report:
                for value in (1, 10, 11, 99, 99.8, 100):
                    report(value)
        self.assertEqual(self.err.getvalue().splitlines(), [
            "Stage   0%", "Stage  10%  00:00:02", "Stage  11%  00:00:33",
            "Stage  99%  00:00:34", "Stage 100%  00:00:37",
        ])

    def test_speaker_inference_on_metal_reports_progress_and_reuses_cache(self):
        self.mps.return_value = True

        def detect(audio, *, progress_callback, **counts):
            progress_callback(52.5)
            return "SPEAKER_01"

        self.diarize.side_effect = detect
        self.assertEqual(self.invoke(), 0)
        self.assertIn("Identifying speakers (mps)  52%", self.err.getvalue())
        self.assertIn("Identifying speakers (mps) 100%", self.err.getvalue())
        self.assertIn("SPEAKER_01", self.txt.read_text())
        self.assertEqual(self.invoke("--force"), 0)
        self.pipeline.assert_called_once_with(token=None, device="mps")
        self.diarize.assert_called_once()

    def test_speaker_model_load_falls_back_when_metal_fails(self):
        self.mps.return_value = True
        self.pipeline.side_effect = [RuntimeError("MPS unavailable"), self.diarize]
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.pipeline.call_args_list, [
            call(token=None, device="mps"), call(token=None, device="cpu"),
        ])
        self.assertIn("MPS unavailable", self.err.getvalue())
        self.assertIn("Identifying speakers (cpu) 100%", self.err.getvalue())

    def test_metal_diarization_retry_is_independent_and_stays_on_cpu(self):
        self.mps.return_value = True
        other = self.input.with_name("another.wav")
        other.write_bytes(b"another")
        self.diarize.side_effect = [NotImplementedError("unsupported op"), "A", "B"]
        self.assertEqual(self.invoke(str(other), "--speakers", "2"), 0)
        self.assertEqual(self.pipeline.call_args_list, [
            call(token=None, device="mps"), call(token=None, device="cpu"),
        ])
        self.assertEqual([c.kwargs["num_speakers"] for c in self.diarize.call_args_list], [2, 2, 2])
        self.assertEqual(self.asr.call_count, 2)
        self.assertEqual(self.align.call_count, 2)
        self.assertEqual(self.api.load_model.call_args.kwargs["device"], "mps")
        self.assertNotIn("Identifying speakers (mps) 100%", self.err.getvalue())
        self.assertEqual(self.err.getvalue().count("Identifying speakers (cpu) 100%"), 2)

    def test_speaker_access_failure_aborts_before_transcription(self):
        self.mps.return_value = True
        self.pipeline.side_effect = PermissionError("access denied")
        self.assertEqual(self.invoke("later.wav"), 1)
        self.pipeline.assert_called_once()
        self.asr.assert_not_called()
        self.assertIn("Batch stopped", self.err.getvalue())
        self.assertNotIn("later.wav", self.out.getvalue())
