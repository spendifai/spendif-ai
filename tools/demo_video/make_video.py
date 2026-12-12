#!/usr/bin/env python3
"""Cut a raw recording into one of the three product videos, with subtitles
(documents/03_marketing/10_video_flussi.md, 3-5).

Each scene of the recording is squeezed into its slot, so the waits of the
import and of the model never reach the screen while the user's gestures
keep close to real speed. The first version has no voice (founder,
2026-12-12): the subtitles carry the story, so they are the storyboard's
voice lines, each on screen long enough to be read. They are burnt in, and
written as an .srt next to the video for YouTube's captions. No audio track.

Out: BASENAME.mp4 (H.264), BASENAME.webm (VP9), BASENAME.srt.

Usage: python make_video.py VIDEO REC_DIR LANG OUT_DIR BASENAME   (needs ffmpeg and Pillow)
VIDEO is A, B or C; REC_DIR holds raw.webm and scenes.json from record.py.
"""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Segment:
    """A piece of the recording and the seconds it gets in the video.

    Attributes:
        start: the scene mark (scenes.json) where the piece starts.
        end: the mark where it ends.
        seconds: its length in the video; a longer piece is sped up to fit,
            a shorter one holds its last frame.
    """
    start: str
    end: str
    seconds: float


@dataclass(frozen=True)
class Scene:
    """One line of the storyboard: one or more segments under one subtitle.

    Attributes:
        segments: the pieces of the recording, in order; a wait between two
            gestures is its own segment, so only the wait is sped up.
        text: the subtitle per language ("it", "en").
    """
    segments: tuple[Segment, ...]
    text: dict[str, str]

    @property
    def seconds(self) -> float:
        """The scene's length in the video."""
        return sum(s.seconds for s in self.segments)


def _scene(text_it: str, text_en: str, *segments: tuple[str, str, float]) -> Scene:
    """Shorthand for a scene of the tables below.

    Args:
        text_it: the Italian subtitle.
        text_en: the English subtitle.
        segments: (start mark, end mark, seconds) for each piece.
    """
    return Scene(tuple(Segment(*s) for s in segments), {"it": text_it, "en": text_en})


# The storyboard's voice lines, scene by scene (10_video_flussi.md, 3-5). The
# last line of each table is the common closing line, shown in the middle
# of the frame over the last image.
CLOSING = {"it": "I tuoi dati restano sul tuo computer.", "en": "Your data stays on your computer."}
CLOSING_SECONDS = 4.0

SCENES = {
    "A": [
        _scene("Ho in mano lo scontrino del supermercato. Ma la spesa c'è davvero?",
               "I've got the supermarket receipt in my hand. Is that purchase really there?",
               ("intro", "ask", 5.0)),
        _scene("Gli dico solo quando e quanto, come lo direi a voce.",
               "I just tell it when and how much, the way I'd say it.",
               ("ask", "found", 7.0)),
        _scene("La trova da solo sull'estratto conto. Sì, è quella.",
               "It finds it on the bank statement by itself. Yes, that's the one.",
               ("found", "checked", 7.0)),
        _scene("Il caffè di stamattina invece non c'è: l'ho pagato in contanti.",
               "This morning's coffee isn't there: I paid cash.",
               ("coffee", "what", 11.0)),
        _scene("Gli dico cos'era, e finisce nel conto dei contanti.",
               "I tell it what it was, and it goes into my cash account.",
               ("what", "what_sent", 2.5), ("what_sent", "what_reply", 1.5), ("what_reply", "cash_done", 5.0)),
        _scene("Ogni spesa al suo posto.",
               "Every expense where it belongs.",
               ("list", "end", 4.0)),
    ],
    "B": [
        _scene("Conto corrente e carta di credito: due banche, due file che non si parlano.",
               "Current account and credit card: two banks, two files that don't talk to each other.",
               ("intro", "stage", 5.0)),
        _scene("Li carico qui, tutti e due, e li importo insieme.",
               "I load them both in here, and import them together.",
               ("stage", "import", 8.0)),
        _scene("Li legge, capisce le colonne, mette tutto in ordine di data.",
               "It reads them, works out the columns, puts everything in date order.",
               ("import", "import_done", 6.0)),
        _scene("Dove va a finire ogni spesa? Lo dico una volta per negozio, e se lo ricorda.",
               "Where does each expense go? I say it once per shop, and it remembers.",
               ("expenses", "expenses_save", 10.0), ("expenses_save", "expenses_saved", 2.0)),
        # The storyboard says the app spots the card bill on its own; this
        # version does not pair it with the card, the user marks it once.
        _scene("L'addebito della carta sul conto non è una spesa in più: lo segno una volta, e non conta due volte.",
               "The card bill on my account isn't extra spending: I mark it once, and it never counts twice.",
               ("bill", "bill_save", 5.0), ("bill_save", "bill_saved", 1.5), ("transfers", "income", 4.0)),
        _scene("Lo stesso per i soldi che entrano.",
               "Same for the money coming in.",
               ("income", "report", 5.0)),
        _scene("Ed ecco il mese: da dove arrivano i soldi, e dove vanno.",
               "And there's my month: where the money comes from, and where it goes.",
               ("report", "end", 10.0)),
    ],
    "C": [
        _scene("Dove finiscono i miei soldi? Me lo chiedevo ogni mese.",
               "Where does my money go? I asked that every month.",
               ("intro", "language", 4.0)),
        _scene("Prima la lingua, e come scrivo date e importi.",
               "First the language, and how I write dates and amounts.",
               ("language", "owners", 5.0)),
        _scene("Poi chi intesta i conti.",
               "Then who the accounts belong to.",
               ("owners", "accounts", 4.0)),
        _scene("Gli dico che conti ho: il conto corrente, la carta.",
               "I tell it which accounts I have: my current account, my card.",
               ("accounts", "taxonomy", 9.0)),
        _scene("Le categorie sono già pronte; se voglio, le cambio dopo.",
               "The categories are ready; I can change them later if I want.",
               ("taxonomy", "prep", 4.5), ("prep", "summary", 1.5)),
        _scene("Un'occhiata al riepilogo, e sono pronto per il primo estratto.",
               "A look at the summary, and I'm ready for my first statement.",
               ("summary", "end", 9.0)),
    ],
}

# Where the bottom of the subtitle box sits, per video: clear of what the
# viewer has to see (A: the chat field the answers are typed in; B: the bar
# with the flow's buttons).
SUBTITLE_BOTTOM = {"A": 930, "B": 955, "C": 1040}

FONT = "/System/Library/Fonts/HelveticaNeue.ttc"
FRAME = (1920, 1080)
MAX_TEXT_WIDTH = 1500       # px: wider lines wrap, so a subtitle stays clear of the frame's edges
FPS = 30


def _wrap(draw, text: str, font) -> list[str]:
    """Split *text* into lines no wider than MAX_TEXT_WIDTH, at spaces; two
    lines are balanced, so no single word hangs on the second one.

    Args:
        draw: the Pillow drawing context that measures the text.
        text: the subtitle.
        font: the Pillow font it is drawn with.
    """
    words = text.split()
    if draw.textlength(text, font=font) > MAX_TEXT_WIDTH:
        splits = [(" ".join(words[:i]), " ".join(words[i:])) for i in range(1, len(words))]
        fitting = [pair for pair in splits if max(draw.textlength(part, font=font) for part in pair) <= MAX_TEXT_WIDTH]
        if fitting:
            return list(min(fitting, key=lambda pair: abs(draw.textlength(pair[0], font=font) - draw.textlength(pair[1], font=font))))
    lines, line = [], ""
    for word in text.split():
        candidate = f"{line} {word}".strip()
        if line and draw.textlength(candidate, font=font) > MAX_TEXT_WIDTH:
            lines.append(line)
            line = word
        else:
            line = candidate
    return lines + [line]


def subtitle_png(rec: Path, key: str, text: str, closing: bool = False, bottom: int = 1040) -> str:
    """The subtitle drawn as a transparent picture of the frame's size, laid
    over the video: ffmpeg builds without drawtext are common, a picture
    needs only the overlay filter.

    Args:
        rec: the recording folder, where the picture is written.
        key: a name for the file.
        text: the line to show, wrapped on two lines when too wide.
        closing: True for the closing line, bigger and in the middle of the
            frame; False for a subtitle at the bottom.
        bottom: the y, in px, of the bottom of the subtitle box.
    """
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(FONT, 64 if closing else 48)
    picture = Image.new("RGBA", FRAME, (0, 0, 0, 0))
    draw = ImageDraw.Draw(picture)
    lines = _wrap(draw, text, font)
    line_height = int(font.size * 1.3)
    widths = [draw.textlength(line, font=font) for line in lines]
    block_w, block_h = max(widths), line_height * len(lines)
    pad = 36 if closing else 24
    top = (FRAME[1] - block_h) // 2 if closing else bottom - pad // 2 - block_h
    left = (FRAME[0] - block_w) // 2
    draw.rounded_rectangle((left - pad, top - pad, left + block_w + pad, top + block_h + pad // 2), radius=12,
                           fill=(0, 0, 0, 190 if closing else 170))
    for i, line in enumerate(lines):
        draw.text(((FRAME[0] - widths[i]) // 2, top + i * line_height), line, font=font, fill="white")
    path = rec / f"sub_{key}.png"
    picture.save(path)
    return str(path)


def _timestamp(seconds: float) -> str:
    """An .srt timestamp, HH:MM:SS,mmm.

    Args:
        seconds: from the start of the video.
    """
    millis = round(seconds * 1000)
    hours, rest = divmod(millis, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_srt(path: Path, scenes: list[Scene], lang: str) -> None:
    """The subtitles as an .srt, with the same times as the burnt-in ones.

    Args:
        path: the file to write.
        scenes: the video's scenes, in order.
        lang: "it" or "en".
    """
    entries, clock = [], 0.0
    for scene in scenes:
        entries.append((clock, clock + scene.seconds, scene.text[lang]))
        clock += scene.seconds
    entries.append((clock, clock + CLOSING_SECONDS, CLOSING[lang]))
    blocks = [f"{i}\n{_timestamp(a)} --> {_timestamp(b)}\n{text}\n" for i, (a, b, text) in enumerate(entries, 1)]
    path.write_text("\n".join(blocks), encoding="utf-8")


def main() -> None:
    """Command line: one video, one language."""
    video, rec, lang, out_dir, basename = sys.argv[1], Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]), sys.argv[5]
    scenes = SCENES[video]
    marks = json.loads((rec / "scenes.json").read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    pictures = [subtitle_png(rec, f"{lang}_{i}", scene.text[lang], bottom=SUBTITLE_BOTTOM[video]) for i, scene in enumerate(scenes)]
    pictures.append(subtitle_png(rec, f"{lang}_closing", CLOSING[lang], closing=True))
    parts, labels, n = [], [], 0
    for i, scene in enumerate(scenes):
        pieces = []
        for segment in scene.segments:
            a, b = marks[segment.start], marks[segment.end]
            speed = max((b - a) / segment.seconds, 1.0)
            parts.append(f"[0:v]trim={a}:{b},setpts=(PTS-STARTPTS)/{speed:.4f},fps={FPS},"
                         f"tpad=stop_mode=clone:stop_duration={segment.seconds},trim=0:{segment.seconds},"
                         f"setpts=PTS-STARTPTS[p{n}]")
            pieces.append(f"[p{n}]")
            n += 1
        parts.append(f"{''.join(pieces)}concat=n={len(pieces)}:v=1:a=0[c{i}];[c{i}][{i + 1}:v]overlay=0:0[v{i}]")
        labels.append(f"[v{i}]")
    end = marks["end"]
    closing_input = len(scenes) + 1
    # The closing line sits on the last image held still, blurred and dimmed:
    # a calm backdrop whatever page the story ended on.
    parts.append(f"[0:v]trim={end - 0.2}:{end},setpts=PTS-STARTPTS,fps={FPS},tpad=stop_mode=clone:"
                 f"stop_duration={CLOSING_SECONDS},trim=0:{CLOSING_SECONDS},boxblur=18:2,eq=brightness=-0.18[sc];"
                 f"[sc][{closing_input}:v]overlay=0:0[vc]")
    labels.append("[vc]")
    graph = ";".join(parts) + f";{''.join(labels)}concat=n={len(labels)}:v=1:a=0,fps={FPS}[out]"
    inputs = ["-i", str(rec / "raw.webm")]
    for picture in pictures:
        inputs += ["-i", picture]
    for ext, codec in (("mp4", ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", "-preset", "slow", "-movflags", "+faststart"]),
                       ("webm", ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "34", "-row-mt", "1"])):
        out = out_dir / f"{basename}.{ext}"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", graph, "-map", "[out]", "-an",
                        *codec, str(out)], check=True)
        print(out)
    srt = out_dir / f"{basename}.srt"
    write_srt(srt, scenes, lang)
    print(srt)


if __name__ == "__main__":
    main()
