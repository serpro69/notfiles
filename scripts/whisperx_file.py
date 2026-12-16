"""Transcribe local audio into timestamped speaker paragraphs on macOS."""

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from itertools import groupby
from pathlib import Path
from tempfile import NamedTemporaryFile


class SetupError(RuntimeError):
    """A shared prerequisite failed. Stop the batch."""


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="wxf", description=__doc__, allow_abbrev=False)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--language", help="Whisper code (e.g. en, no). Default: detect per file")
    parser.add_argument("--speakers", type=int, help="exact count (default: automatic)")
    parser.add_argument("--min-speakers", type=int)
    parser.add_argument("--max-speakers", type=int)
    parser.add_argument("--json", action="store_true", help="also export word-level JSON")
    parser.add_argument("--force", action="store_true", help="replace outputs, reuse cached stages")
    args = parser.parse_args(argv)
    counts = args.speakers, args.min_speakers, args.max_speakers
    if any(count is not None and count < 1 for count in counts):
        parser.error("speaker counts must be positive")
    if args.speakers and (args.min_speakers or args.max_speakers):
        parser.error("--speakers cannot be combined with a range")
    if args.min_speakers and args.max_speakers and args.min_speakers > args.max_speakers:
        parser.error("--min-speakers exceeds --max-speakers")
    if args.language is not None:
        from whisperx.utils import LANGUAGES

        if args.language not in LANGUAGES:
            parser.error("use a Whisper language code, e.g. en or no")
    return args


def timestamp(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def paragraphs(segments: list[dict]) -> str:
    output = []
    speech = (seg for seg in segments if seg["text"].strip())
    for speaker, group in groupby(speech, key=lambda seg: seg.get("speaker") or "UNKNOWN"):
        parts = list(group)
        start = timestamp(parts[0]["start"])
        end = timestamp(parts[-1]["end"])
        text = " ".join(seg["text"].strip() for seg in parts)
        output.append(f"[{start} - {end}] {speaker}:\n{text}\n\n")
    return "".join(output)


def write_files(outputs: dict[Path, str], replace: bool) -> None:
    """Stage all contents first. Undo earlier publications if a later one fails."""
    with ExitStack() as files, ExitStack() as rollback:
        staged = {}
        for path, content in outputs.items():
            tmp = files.enter_context(NamedTemporaryFile(
                dir=path.parent, mode="w", encoding="utf-8", delete_on_close=False
            ))
            tmp.write(content)
            tmp.close()
            staged[path] = tmp.name

        # Serialize just the publication and rollback, never model inference.
        directory = os.open(next(iter(staged)).parent, os.O_RDONLY)
        files.callback(os.close, directory)
        fcntl.flock(directory, fcntl.LOCK_EX)
        if not replace:
            for path in staged:
                if os.path.lexists(path):
                    raise FileExistsError(f"Output appeared during processing: {path}")

        for path, temporary in staged.items():
            if replace and path == next(reversed(staged)):
                os.replace(temporary, path)
                continue
            if not replace or not os.path.lexists(path):
                # Reserve exclusively even on volumes without hard links.
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                rollback.callback(path.unlink, missing_ok=True)
                os.close(fd)
                os.replace(temporary, path)
            else:
                # Only a successful first replacement might need to be undone.
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Expected a regular output file: {path}")
                backup = files.enter_context(NamedTemporaryFile(
                    dir=path.parent, delete_on_close=False
                ))
                backup.close()
                shutil.copy2(path, backup.name)
                os.replace(temporary, path)
                rollback.callback(os.replace, backup.name, path)
        rollback.pop_all()


@contextmanager
def progress(stage: str) -> Iterator[Callable[[float], None]]:
    """Report stage progress without printing a line for every audio chunk."""
    start = last_update = time.monotonic()
    last_percent = 0
    print(f"{stage}   0%", file=sys.stderr, flush=True)

    def report(value: float) -> None:
        nonlocal last_update, last_percent
        now = time.monotonic()
        percent = int(value)
        # WhisperX can signal 100 before post-processing has finished.
        if percent >= 100 or percent < last_percent:
            return
        milestone = percent // 10 > last_percent // 10 or (percent == 99 and last_percent < 99)
        if not milestone and now - last_update < 30:
            return
        print(f"{stage} {percent:3d}%  {timestamp(now - start)}", file=sys.stderr, flush=True)
        last_update, last_percent = now, percent

    yield report
    print(f"{stage} 100%  {timestamp(time.monotonic() - start)}", file=sys.stderr, flush=True)


class Models:
    """Load models only on cache misses and reuse them across recordings."""

    def __init__(self) -> None:
        self.asr = None
        self.device = "mps"
        self.aligner = None
        self.diarizer = None
        self.speaker_device = "mps"

    def prepare_diarizer(self) -> None:
        if self.diarizer is not None:
            return
        try:
            import torch
            from huggingface_hub import get_token
            from whisperx.diarize import DiarizationPipeline

            if self.speaker_device == "mps" and not torch.backends.mps.is_available():
                self.speaker_device = "cpu"
            token = get_token()
            try:
                self.diarizer = DiarizationPipeline(token=token, device=self.speaker_device)
            except RuntimeError as exc:
                if self.speaker_device == "cpu":
                    raise
                self._fallback_diarizer(exc)
                self.diarizer = DiarizationPipeline(token=token, device="cpu")
        except Exception as exc:
            raise SetupError(
                "Cannot load pyannote/speaker-diarization-community-1. "
                "Check model access and HF_TOKEN or hf auth login. "
                f"{exc}"
            ) from exc

    def _fallback_diarizer(self, error: RuntimeError) -> None:
        print(f"Speaker identification on Metal failed ({error}). Retrying on CPU.", file=sys.stderr)
        self.speaker_device = "cpu"
        self.diarizer = None

    def identify_speakers(self, audio, args: argparse.Namespace):
        while True:
            self.prepare_diarizer()
            try:
                with progress(f"Identifying speakers ({self.speaker_device})") as report:
                    return self.diarizer(
                        audio, num_speakers=args.speakers, min_speakers=args.min_speakers,
                        max_speakers=args.max_speakers, progress_callback=report,
                    )
            except RuntimeError as exc:
                if self.speaker_device == "cpu":
                    raise
                self._fallback_diarizer(exc)

    def transcribe(self, audio, language: str | None) -> dict:
        import whisperx

        while True:
            try:
                with progress(f"Transcribing with large-v3 ({self.device})") as report:
                    if self.asr is None:
                        self.asr = whisperx.load_model(
                            "large-v3", device=self.device,
                            compute_type="float16" if self.device == "mps" else "float32",
                            language=language,
                        )
                    return self.asr.transcribe(
                        audio, batch_size=4, language=language, task="transcribe",
                        progress_callback=report,
                    )
            except Exception as exc:
                loading = self.asr is None
                self.asr = None  # discard per-file tokenizer state on failure
                if self.device == "mps" and isinstance(exc, (RuntimeError, ValueError)):
                    print(f"Metal failed ({exc}). Retrying on CPU.", file=sys.stderr)
                    self.device = "cpu"
                    continue
                if loading:
                    raise SetupError(f"Cannot load large-v3: {exc}") from exc
                raise

    def align(self, audio, result: dict, *, fixed_language: bool) -> dict:
        import whisperx
        from whisperx.alignment import DEFAULT_ALIGN_MODELS_HF, DEFAULT_ALIGN_MODELS_TORCH

        language = result["language"]
        if language not in DEFAULT_ALIGN_MODELS_HF and language not in DEFAULT_ALIGN_MODELS_TORCH:
            error = SetupError if fixed_language else ValueError
            raise error(f"No default word aligner for {language}. Check --language.")
        with progress(f"Aligning words ({language})") as report:
            if self.aligner is None or self.aligner[1]["language"] != language:
                self.aligner = None
                try:
                    self.aligner = whisperx.load_align_model(language_code=language, device="cpu")
                except Exception as exc:
                    error = SetupError if fixed_language else RuntimeError
                    raise error(f"Cannot load {language} alignment model: {exc}") from exc
            return whisperx.align(
                result["segments"], *self.aligner, audio, "cpu", progress_callback=report
            )


def cached_result(path: Path) -> dict | None:
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Damaged cache file {path}. Remove it to retry.") from exc


def save_stage(path: Path, result: dict) -> None:
    write_files({path: json.dumps(result, ensure_ascii=False, allow_nan=False)}, replace=True)


def process(path: Path, args: argparse.Namespace, models: Models) -> dict:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    root = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache")
    cache = root / "whisperx" / "large-v3-v1" / digest / (args.language or "auto")
    count = f"{args.speakers}-{args.min_speakers}-{args.max_speakers}"
    final = cache / f"diarized-{count}.json"
    result = cached_result(final)
    if result is not None:
        print("Reusing cached speaker transcript")
        return result

    if not shutil.which("ffmpeg"):
        raise SetupError("ffmpeg is required on PATH")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        import whisperx
    except ImportError as exc:
        raise SetupError(f"WhisperX installation incomplete: {exc}") from exc
    audio = whisperx.load_audio(str(path.absolute()))
    models.prepare_diarizer()  # verify gated access before a potentially long transcription
    aligned = cache / "aligned.json"
    result = cached_result(aligned)
    if result is None:
        raw = cache / "transcribed.json"
        result = cached_result(raw)
        if result is None:
            result = models.transcribe(audio, args.language)
            if not result["segments"]:
                raise ValueError("No speech detected")
            save_stage(raw, result)
        language = result["language"]
        result = models.align(audio, result, fixed_language=args.language is not None)
        result["language"] = language
        # JSON round-trips break shared references between words and word_segments.
        del result["word_segments"]
        save_stage(aligned, result)

    turns = models.identify_speakers(audio, args)
    result = whisperx.assign_word_speakers(turns, result)
    result["word_segments"] = [w for seg in result["segments"] for w in seg["words"]]
    save_stage(final, result)
    return result


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    started = time.monotonic()
    models = Models()
    completed = skipped = failed = 0
    destinations = set()
    for path in args.files:
        print(f"==> {path}", flush=True)
        try:
            if not path.is_file():
                raise ValueError("Expected an existing audio file")
            txt = path.with_suffix(".diarized.txt")
            data = path.with_suffix(".diarized.json")
            targets = [txt, data] if args.json else [txt]
            existing = next((p for p in targets if os.path.lexists(p)), None)
            if existing and not args.force:
                print(f"Skipping existing {existing} (use --force to overwrite)")
                skipped += 1
                continue
            for target in targets:
                if os.path.lexists(target) and (target.is_symlink() or not target.is_file()):
                    raise ValueError(f"Expected a regular output file: {target}")
            destination = txt.parent.resolve() / txt.name
            if destination in destinations:
                raise ValueError(f"Conflicting batch output: {txt}")
            destinations.add(destination)
            result = process(path, args, models)
            text = paragraphs(result["segments"])
            if not text:
                raise ValueError("No transcript text")
            outputs = {txt: text}
            if args.json:
                outputs[data] = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
            write_files(outputs, args.force)
            completed += 1
        except SetupError as exc:
            print(f"Batch stopped: {exc}", file=sys.stderr)
            failed += 1
            break
        except Exception as exc:
            print(f"Failed {path}: {exc}", file=sys.stderr)
            failed += 1
    elapsed = timedelta(seconds=int(time.monotonic() - started))
    print(f"Completed: {completed}  Skipped: {skipped}  Failed: {failed}  Time: {elapsed}")
    return int(failed > 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
