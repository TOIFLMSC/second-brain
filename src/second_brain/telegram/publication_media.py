"""Build a bounded, ordered evidence bundle for a single temporary Codex turn."""

import asyncio
import json
import math
import shutil
import subprocess
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from second_brain.analysis.local_process import local_environment
from second_brain.analysis.ocr import MAX_PIXELS
from second_brain.analysis.pdf import extract_pdf_pages
from second_brain.analysis.provider import ProviderUnavailable
from second_brain.analysis.redaction import redacted
from second_brain.telegram.topic_assets import SourceAsset

MAX_IMAGES = 20
MAX_AUDIO_SECONDS = 180
MAX_DOC_CHARS = 12000
DEMUXERS = "mov,matroska,webm,ogg,wav,mp3,aac,flac,gif"


@dataclass(frozen=True)
class Sample:
    message: int
    label: str
    path: Path | None = None
    text: str = ""


def tool(name: str, source: Path, *args: str, seek: float | None = None) -> bytes:
    executable = shutil.which(name)
    if not executable:
        raise ProviderUnavailable("Install FFmpeg and ffprobe for Telegram media")
    options = ["-v", "error", "-max_alloc", "67108864", "-protocol_whitelist", "file",
               "-format_whitelist", DEMUXERS, "-threads", "2"]
    if seek:
        options.extend(["-ss", str(seek)])
    return subprocess.run(
        [executable, *options, "-i", str(source), *args], env=local_environment(),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=15, check=True,
    ).stdout


def mask_parts(values: list[str]) -> list[str]:
    # A sensitive label and its value may straddle message or page boundaries.
    lines = redacted("\n".join(values))
    inline = redacted(" ".join(values))
    masked = "".join("~" if b == "~" else a for a, b in zip(lines, inline, strict=True))
    result = []
    offset = 0
    for value in values:
        result.append(masked[offset:offset + len(value)])
        offset += len(value) + 1
    return result


def prepare(assets: list[SourceAsset], folder: Path) -> tuple[list[Sample], list[dict]]:
    samples: list[Sample] = []
    coverage: list[dict] = []
    images, audio, chars = MAX_IMAGES, MAX_AUDIO_SECONDS, MAX_DOC_CHARS
    for index, item in enumerate(assets):
        key = item.message
        report: dict = {"message": key, "mime": item.mime, "limits": [], "samples": []}
        coverage.append(report)
        if item.reason:
            report["limits"].append(item.reason)
            continue
        count = len(samples)
        try:
            if item.mime in {"image/jpeg", "image/png", "image/webp"}:
                if images:
                    with Image.open(BytesIO(item.content), formats=["JPEG", "PNG", "WEBP"]) as image:
                        if image.width * image.height > MAX_PIXELS:
                            raise ValueError("Oversize image")
                        photo = ImageOps.exif_transpose(image)
                        photo.thumbnail((2048, 2048))
                        path = folder / f"{index}.jpg"
                        photo.convert("RGB").save(path, quality=92)
                        samples.append(Sample(key, "Фото", path))
                        images -= 1
                else:
                    report["limits"].append("Лимит изображений")
            elif item.mime in {"application/pdf", "text/plain"}:
                pages = (asyncio.run(extract_pdf_pages(item.content)) if item.mime == "application/pdf"
                         else [item.content[:MAX_DOC_CHARS * 4].decode("utf-8-sig", errors="replace")])
                if not pages:
                    raise ValueError("No text layer")
                for number, page in enumerate(mask_parts(pages), 1):
                    line = redacted(page.replace("\0", "").strip())
                    part = line[:chars]
                    if part:
                        samples.append(Sample(key, f"Текст документа, стр. {number}", text=part))
                        chars -= len(part)
                    if len(part) != len(line):
                        report["limits"].append("Текст документа сокращён")
                        break
                if item.mime == "application/pdf":
                    report["limits"].append("Только текстовый слой PDF")
            elif item.mime.startswith(("audio/", "video/")) or item.mime == "image/gif":
                source = folder / f"{index}.bin"
                source.write_bytes(item.content)
                info = json.loads(tool("ffprobe", source, "-show_entries",
                                       "format=duration:stream=codec_type,width,height", "-of", "json"))
                streams = info["streams"]
                seconds = float(info.get("format", {}).get("duration", 0))
                if not math.isfinite(seconds) or seconds < 0:
                    raise ValueError("Bad duration")
                report["seconds"] = round(seconds, 2) if seconds else None
                movie = not item.mime.startswith("audio/")
                if movie and any(s["codec_type"] == "video" for s in streams):
                    if any(s.get("width", 0)*s.get("height", 0) > MAX_PIXELS for s in streams):
                        raise ValueError("Oversize frame")
                    desired = min(12, max(2, math.ceil(seconds / 2))) if seconds else 1
                    slots = min(desired, max(1, images // (len(assets)-index))) if images else 0
                    report["limits"].append("Выборка кадров" if slots else "Лимит кадров")
                    for k in range(slots):
                        at = round(max(0.0, seconds - .25) * k / max(1, slots - 1), 3)
                        path = folder / f"{index}-{k}.jpg"
                        tool("ffmpeg", source, "-map", "0:v:0", "-frames:v", "1", "-an", "-vf",
                             "scale=w='min(1600,iw)':h='min(1600,ih)':force_original_aspect_ratio=decrease",
                             "-q:v", "2", str(path), seek=at)
                        if path.exists() and path.stat().st_size:
                            samples.append(Sample(key, f"Кадр ≈ {at:g} с", path))
                            images -= 1
                        else:
                            report["limits"].append(f"Нет кадра {at:g} с")
                if any(s["codec_type"] == "audio" for s in streams):
                    length = min(audio, math.ceil(seconds) if seconds else audio)
                    if not seconds or length < seconds:
                        report["limits"].append(f"Звук ограничен первыми {length} с")
                    if length:
                        path = folder / f"{index}.wav"
                        tool("ffmpeg", source, "-map", "0:a:0", "-vn", "-t", str(length),
                             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(path))
                        if path.stat().st_size > 80:
                            samples.append(Sample(key, f"Звук от начала, до {length} с", path))
                            audio -= length
                else:
                    report["audio"] = "Нет звуковой дорожки"
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, Image.DecompressionBombError):
            report["limits"].append("Не удалось декодировать вложение полностью")
        report["samples"] = [s.label for s in samples[count:]]
        if count == len(samples):
            report["limits"].append("Содержимое не разобрано")
    return samples, coverage
