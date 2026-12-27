"""PIL subtitle rendering (single source of truth for both MoviePy and FFmpeg backends)
and compact RGBA bottom-band ffconcat generation for single-overlay FFmpeg assembly.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

from core.infra.media.ffmpeg import check_cancelled, format_ffconcat_path
from core.shared import logger


def resolve_subtitle_font(
    preferred: Optional[str],
    preferred_ttc_index: int = 0,
    style: str = "classic",
) -> Tuple[Optional[str], int]:
    """Resolve subtitle font path and TTC index across macOS, Windows, and Linux."""
    preferred_text = (preferred or "").strip()
    if preferred_text and preferred_text.lower() != "auto":
        if os.path.exists(preferred_text):
            return preferred_text, int(preferred_ttc_index or 0)
        logger.warning("配置的字幕字体不存在，自动回退到系统字体: %s", preferred_text)

    editorial_fonts = [
        # macOS
        ("/System/Library/Fonts/Supplemental/Songti.ttc", 1),
        # Windows
        ("C:/Windows/Fonts/simsun.ttc", 0),
        ("C:/Windows/Fonts/simkai.ttf", 0),
        # Linux
        ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc", 0),
        ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc", 0),
        ("/usr/share/fonts/opentype/adobe-source-han-serif/SourceHanSerifSC-Bold.otf", 0),
    ]
    common_fonts = [
        # macOS
        ("/System/Library/Fonts/PingFang.ttc", 0),
        ("/System/Library/Fonts/STHeiti Light.ttc", 0),
        ("/System/Library/Fonts/Supplemental/Songti.ttc", 0),
        # Windows
        ("C:/Windows/Fonts/msyh.ttc", 0),
        ("C:/Windows/Fonts/simhei.ttf", 0),
        ("C:/Windows/Fonts/simsun.ttc", 0),
        # Linux
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0),
        ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
    ]

    candidates = editorial_fonts + common_fonts if str(style).lower() == "editorial" else common_fonts
    for font_path, ttc_index in candidates:
        if os.path.exists(font_path):
            return font_path, ttc_index

    return None, 0


def scale_subtitle_config_for_video(
    subtitle_config: Mapping[str, Any],
    video_width: int,
    video_height: int,
) -> Dict[str, Any]:
    """Scale subtitle visual metrics proportionally from the 1280x720 baseline."""
    scaled = dict(subtitle_config)
    width_scale = max(0.01, float(video_width) / 1280.0)
    height_scale = max(0.01, float(video_height) / 720.0)
    scale = max(0.75, min(2.0, min(width_scale, height_scale)))

    for key, minimum in (
        ("font_size", 18),
        ("stroke_width", 1),
        ("margin_bottom", 0),
        ("line_spacing", 0),
        ("letter_spacing", 0),
        ("background_horizontal_padding", 0),
        ("background_vertical_padding", 0),
        ("baseline_safe_padding", 2),
    ):
        if key in scaled:
            scaled[key] = max(minimum, int(round(float(scaled[key] or 0) * scale)))

    shadow_offset = scaled.get("shadow_offset")
    if isinstance(shadow_offset, (tuple, list)) and len(shadow_offset) == 2:
        scaled["shadow_offset"] = tuple(int(round(float(value) * scale)) for value in shadow_offset)
    return scaled


def create_text_image_pil(
    text: str,
    font_size: int,
    font_path: str,
    text_color: Any,
    stroke_color: Any,
    stroke_width: int,
    ttc_index: int = 0,
    letter_spacing: int = 0,
) -> Image.Image:
    """Render text to a transparent RGBA PIL image, preserving full descenders."""
    try:
        font = ImageFont.truetype(font_path, font_size, index=ttc_index)
        temp_img = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        temp_draw = ImageDraw.Draw(temp_img)
        letter_spacing = int(letter_spacing or 0)

        if letter_spacing <= 0 or len(text) <= 1:
            bbox = temp_draw.textbbox((0, 0), text, font=font, anchor="lt", stroke_width=stroke_width)
        else:
            cursor_x = 0.0
            bbox_list: Optional[List[float]] = None
            for idx, char in enumerate(text):
                char_bbox = temp_draw.textbbox(
                    (cursor_x, 0),
                    char,
                    font=font,
                    anchor="ls",
                    stroke_width=stroke_width,
                )
                if bbox_list is None:
                    bbox_list = list(char_bbox)
                else:
                    bbox_list[0] = min(bbox_list[0], char_bbox[0])
                    bbox_list[1] = min(bbox_list[1], char_bbox[1])
                    bbox_list[2] = max(bbox_list[2], char_bbox[2])
                    bbox_list[3] = max(bbox_list[3], char_bbox[3])

                cursor_x += temp_draw.textlength(char, font=font)
                if idx < len(text) - 1:
                    cursor_x += letter_spacing
            bbox = tuple(int(round(v)) for v in (bbox_list or [0, 0, 1, 1]))

        width = max(1, bbox[2] - bbox[0] + stroke_width * 2)
        height = max(1, bbox[3] - bbox[1] + stroke_width * 2)
        img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        draw_x = -bbox[0] + stroke_width
        draw_y = -bbox[1] + stroke_width
        fill = (255, 255, 255, 255) if text_color == "white" else text_color
        stroke = (0, 0, 0, 255) if stroke_color == "black" else stroke_color

        if letter_spacing <= 0 or len(text) <= 1:
            draw.text(
                (draw_x, draw_y),
                text,
                font=font,
                fill=fill,
                stroke_width=stroke_width,
                stroke_fill=stroke,
                anchor="lt",
            )
        else:
            cursor_x = float(draw_x)
            for idx, char in enumerate(text):
                draw.text(
                    (cursor_x, draw_y),
                    char,
                    font=font,
                    fill=fill,
                    stroke_width=stroke_width,
                    stroke_fill=stroke,
                    anchor="ls",
                )
                cursor_x += draw.textlength(char, font=font)
                if idx < len(text) - 1:
                    cursor_x += letter_spacing

        return img
    except Exception as exc:
        logger.warning(f"PIL 文字渲染失败: {exc}，将返回空图片")
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))


def create_editorial_subtitle_card(
    text: str,
    subtitle_config: Mapping[str, Any],
    font_path: str,
    ttc_index: int,
    video_width: int,
) -> Image.Image:
    """Render the editorial adaptive rounded-rectangle subtitle card."""
    preferred_size = int(subtitle_config.get("font_size", 66) or 66)
    minimum_size = max(32, int(round(preferred_size * 0.72)))
    letter_spacing = int(subtitle_config.get("letter_spacing", 0) or 0)
    horizontal_padding = max(24, int(round(preferred_size * 0.58)))
    top_padding = max(16, int(round(preferred_size * 0.34)))
    bottom_padding = max(16, int(round(preferred_size * 0.34)))
    max_card_width = max(240, int(video_width * 0.90))
    max_text_width = max(120, max_card_width - horizontal_padding * 2)

    text_image = None
    for size in range(preferred_size, minimum_size - 1, -2):
        candidate = create_text_image_pil(
            text=text,
            font_size=size,
            font_path=font_path,
            text_color=(246, 240, 226, 255),
            stroke_color=(35, 30, 28, 255),
            stroke_width=max(1, int(round(size / 64))),
            ttc_index=ttc_index,
            letter_spacing=letter_spacing,
        )
        text_image = candidate
        if candidate.width <= max_text_width:
            break

    if text_image is None:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))

    card_width = min(max_card_width, text_image.width + horizontal_padding * 2)
    card_height = text_image.height + top_padding + bottom_padding
    card = Image.new("RGBA", (card_width, card_height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(card)
    radius = max(12, int(round(preferred_size * 0.27)))
    border_width = max(1, int(round(preferred_size / 34)))
    draw.rounded_rectangle(
        (0, 0, card_width - 1, card_height - 1),
        radius=radius,
        fill=(13, 18, 25, 218),
        outline=(92, 86, 80, 190),
        width=border_width,
    )

    text_x = max(0, (card_width - text_image.width) // 2)
    text_y = top_padding
    card.alpha_composite(text_image, (text_x, text_y))
    return card


def render_subtitle_layers(
    display_text: str,
    subtitle_config: Mapping[str, Any],
    resolved_font: Optional[str],
    video_width: int,
    video_height: int,
) -> List[Tuple[Image.Image, int, int]]:
    """Render one subtitle line into positioned RGBA PIL layers [(img, x, y), ...]."""
    style = str(subtitle_config.get("style", "classic") or "classic").strip().lower()
    font_path = resolved_font or str(subtitle_config.get("font_family") or "")
    ttc_index = int(subtitle_config.get("ttc_index", 0) or 0)
    margin_bottom = int(subtitle_config.get("margin_bottom", 0) or 0)
    letter_spacing = int(subtitle_config.get("letter_spacing", 0) or 0)

    if style == "editorial":
        card = create_editorial_subtitle_card(
            text=display_text,
            subtitle_config=subtitle_config,
            font_path=font_path,
            ttc_index=ttc_index,
            video_width=video_width,
        )
        x = (video_width - card.width) // 2
        y = max(0, video_height - margin_bottom - card.height)
        return [(card, x, y)]

    layers: List[Tuple[Image.Image, int, int]] = []
    text_img = create_text_image_pil(
        text=display_text,
        font_size=int(subtitle_config["font_size"]),
        font_path=font_path,
        text_color=subtitle_config["color"],
        stroke_color=subtitle_config["stroke_color"],
        stroke_width=int(subtitle_config["stroke_width"]),
        ttc_index=ttc_index,
        letter_spacing=letter_spacing,
    )
    position = subtitle_config.get("position", ("center", "bottom"))
    anchor_x = position[0] if isinstance(position, (tuple, list)) and len(position) >= 1 else "center"
    anchor_y = position[1] if isinstance(position, (tuple, list)) and len(position) >= 2 else "bottom"

    bg_color = subtitle_config.get("background_color")
    bg_opacity = float(subtitle_config.get("background_opacity", 0) or 0)
    if bg_color and bg_opacity > 0.0:
        bg_h = int(
            subtitle_config["font_size"] * subtitle_config.get("max_lines", 2)
            + subtitle_config.get("line_spacing", 10)
            + subtitle_config.get("background_vertical_padding", 10)
        )
        bg_pad = int(subtitle_config.get("background_horizontal_padding", 20))
        bg_w = min(text_img.width + bg_pad, int(video_width * 0.9))
        y_bg = max(0, video_height - margin_bottom - bg_h)
        x_bg = (video_width - bg_w) // 2
        alpha = max(0, min(255, int(round(bg_opacity * 255))))
        if isinstance(bg_color, (tuple, list)) and len(bg_color) >= 3:
            bg_rgba = (int(bg_color[0]), int(bg_color[1]), int(bg_color[2]), alpha)
        else:
            bg_rgba = (0, 0, 0, alpha)
        layers.append((Image.new("RGBA", (bg_w, bg_h), bg_rgba), x_bg, y_bg))
        y_text = y_bg + (bg_h - text_img.height) // 2
    elif anchor_y == "bottom":
        baseline_pad = int(subtitle_config.get("baseline_safe_padding", 4))
        y_text = max(0, video_height - margin_bottom - text_img.height - baseline_pad)
    elif isinstance(anchor_y, (int, float)):
        y_text = int(anchor_y)
    else:
        y_text = (video_height - text_img.height) // 2

    if anchor_x == "center":
        x_text = (video_width - text_img.width) // 2
    elif isinstance(anchor_x, (int, float)):
        x_text = int(anchor_x)
    else:
        x_text = (video_width - text_img.width) // 2

    if subtitle_config.get("shadow_enabled", False):
        shadow_color = subtitle_config.get("shadow_color", "black")
        shadow_offset = subtitle_config.get("shadow_offset", (2, 2))
        shadow_img = create_text_image_pil(
            text=display_text,
            font_size=int(subtitle_config["font_size"]),
            font_path=font_path,
            text_color=shadow_color,
            stroke_color=shadow_color,
            stroke_width=int(subtitle_config["stroke_width"]),
            ttc_index=ttc_index,
            letter_spacing=letter_spacing,
        )
        layers.append((shadow_img, x_text + int(shadow_offset[0]), y_text + int(shadow_offset[1])))

    layers.append((text_img, x_text, y_text))
    return layers


def subtitle_style_fingerprint(
    subtitle_config: Mapping[str, Any],
    video_width: int,
    video_height: int,
) -> str:
    """Deterministic fingerprint of subtitle styling & resolved font for fast-remux checks."""
    style = str(subtitle_config.get("style", "classic") or "classic").strip().lower()
    font_path, ttc_index = resolve_subtitle_font(
        subtitle_config.get("font_family"),
        int(subtitle_config.get("ttc_index", 0) or 0),
        style,
    )
    scaled = scale_subtitle_config_for_video(subtitle_config, video_width, video_height)
    scaled["ttc_index"] = ttc_index
    scaled["resolved_font"] = font_path
    return hashlib.sha256(json.dumps(scaled, sort_keys=True, default=str).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SubtitleBandResult:
    concat_path: Path
    y_min: int
    band_height: int
    subtitle_count: int
    render_seconds: float
    png_total_bytes: int


def render_subtitle_band_concat(
    subtitles: Sequence[Any],
    *,
    width: int,
    height: int,
    fps: int,
    total_frames: int,
    subtitle_config: Mapping[str, Any],
    work_dir: Path,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[SubtitleBandResult]:
    """Render all subtitles into a compact uniform RGBA band + frame-exact ffconcat.

    Every entry writes an explicit ``option framerate <fps>`` so FFmpeg's image2
    demuxer never quantizes subtitle timestamps onto its 25fps default grid.
    """
    if not subtitles or total_frames <= 0:
        return None
    check_cancelled(cancel_event)
    t0 = time.perf_counter()

    style = str(subtitle_config.get("style", "classic") or "classic").strip().lower()
    resolved_font, resolved_ttc = resolve_subtitle_font(
        subtitle_config.get("font_family"),
        int(subtitle_config.get("ttc_index", 0) or 0),
        style,
    )
    scaled_cfg = scale_subtitle_config_for_video(subtitle_config, width, height)
    scaled_cfg["ttc_index"] = resolved_ttc

    rendered: List[Tuple[Any, List[Tuple[Image.Image, int, int]]]] = []
    y_min = height
    y_max = 0

    for item in subtitles:
        check_cancelled(cancel_event)
        layers = render_subtitle_layers(item.text, scaled_cfg, resolved_font, width, height)
        for img, _lx, ly in layers:
            y_min = min(y_min, max(0, ly))
            y_max = max(y_max, min(height, ly + img.height))
        rendered.append((item, layers))

    if y_max <= y_min:
        return None

    # Keep overlay offset and band height even for clean 4:2:0 chroma alignment.
    y_min = y_min - (y_min % 2)
    band_h = y_max - y_min
    if band_h % 2:
        band_h += 1
    if y_min + band_h > height:
        y_min = max(0, height - band_h)
        y_min = y_min - (y_min % 2)

    sub_dir = work_dir / "subs"
    sub_dir.mkdir(parents=True, exist_ok=True)
    empty_path = sub_dir / "empty.png"
    Image.new("RGBA", (width, band_h), (0, 0, 0, 0)).save(empty_path, compress_level=1)

    def _save_one(entry):
        check_cancelled(cancel_event)
        item, layers = entry
        band = Image.new("RGBA", (width, band_h), (0, 0, 0, 0))
        for img, lx, ly in layers:
            band.alpha_composite(img, (max(0, lx), max(0, ly - y_min)))
        out_path = sub_dir / f"sub_{item.index:04d}.png"
        band.save(out_path, compress_level=1)
        return item, out_path

    workers = min(8, os.cpu_count() or 4)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        saved = list(ex.map(_save_one, rendered))

    check_cancelled(cancel_event)
    lines = ["ffconcat version 1.0"]
    cursor_frame = 0
    last_file = empty_path.name

    for item, png_path in saved:
        sf = max(cursor_frame, int(item.start_frame))
        ef = min(total_frames, int(item.end_frame))
        if ef <= sf:
            continue
        if sf > cursor_frame:
            gap_dur = (sf - cursor_frame) / float(fps)
            lines.append(f"file {format_ffconcat_path(empty_path.name)}")
            lines.append(f"option framerate {fps}")
            lines.append(f"duration {gap_dur:.6f}")
            last_file = empty_path.name
        dur = (ef - sf) / float(fps)
        lines.append(f"file {format_ffconcat_path(png_path.name)}")
        lines.append(f"option framerate {fps}")
        lines.append(f"duration {dur:.6f}")
        last_file = png_path.name
        cursor_frame = ef

    if cursor_frame < total_frames:
        rem_dur = (total_frames - cursor_frame) / float(fps)
        lines.append(f"file {format_ffconcat_path(empty_path.name)}")
        lines.append(f"option framerate {fps}")
        lines.append(f"duration {rem_dur:.6f}")
        last_file = empty_path.name

    # Duplicate the last entry per FFmpeg concat demuxer spec so its duration holds.
    lines.append(f"file {format_ffconcat_path(last_file)}")
    lines.append(f"option framerate {fps}")

    concat_path = sub_dir / "subtitles.ffconcat"
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    png_bytes = sum(f.stat().st_size for f in sub_dir.glob("*.png"))
    return SubtitleBandResult(
        concat_path=concat_path,
        y_min=y_min,
        band_height=band_h,
        subtitle_count=len(saved),
        render_seconds=round(time.perf_counter() - t0, 3),
        png_total_bytes=png_bytes,
    )
