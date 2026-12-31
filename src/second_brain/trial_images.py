"""Render the same approved trial rows at two widths for the independent visual reviewer."""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def render_mockups(trial: dict, folder: Path) -> tuple[Path, ...]:
    if trial.get("kind") not in {"screen", "concept"} or not trial.get("rows"):
        return ()
    fonts = [Path("C:/Windows/Fonts/segoeui.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
             Path("/System/Library/Fonts/Supplemental/Arial.ttf")]
    face = next((f for f in fonts if f.is_file()), None)
    if not face:
        return ()
    font = ImageFont.truetype(str(face), 16)
    title = ImageFont.truetype(str(face), 19)
    files = []
    for width in (375, 720):
        for variant in ("before", "after"):
            image = Image.new("RGB", (width, 1800), "#fffcf6")
            draw = ImageDraw.Draw(image)
            y = 20

            def label(value: str, *, heading: bool = False, muted: bool = False,
                      draw: ImageDraw.ImageDraw = draw, width: int = width) -> None:
                nonlocal y
                style = title if heading else font
                line = ""
                for word in value.split():
                    next_line = (line + " " + word).strip()
                    if line and draw.textlength(next_line, font=style) > width - 42:
                        draw.text((20, y), line, fill="#51645b" if muted else "#192c25", font=style)
                        line = ""
                        y += 27
                    line = (line + " " + word).strip()
                    while draw.textlength(line, font=style) > width - 42:
                        split = len(line) - 1
                        while split > 1 and draw.textlength(line[:split], font=style) > width - 42:
                            split -= 1
                        draw.text((20, y), line[:split], fill="#51645b" if muted else "#192c25", font=style)
                        line = line[split:]
                        y += 27
                draw.text((20, y), line, fill="#51645b" if muted else "#192c25", font=style)
                y += 27

            label(trial["scenario"], heading=True)
            for row in trial["rows"]:
                y += 14
                draw.line((20, y, width - 20, y), fill="#ccdbd1")
                y += 14
                label(row[variant])
                if variant == "after" and row.get("hint"):
                    label(row["hint"], muted=True)
            dest = folder / f"{width}-{variant}.jpg"
            image.crop((0, 0, width, y + 20)).save(dest, quality=94)
            files.append(dest)
    return tuple(files)
