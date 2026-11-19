"""Helpers imported by generated Manim scenes: `from bytelearn_kit import *`."""

from __future__ import annotations

import json
import re

from manim import *
import numpy as np

PALETTE = {
    "bg": "#0E1116",
    "primary": "#58C4DD",
    "secondary": "#83C167",
    "accent": "#FFFF00",
    "danger": "#FC6255",
    "muted": "#888888",
}
CONTENT_TOP = 2.9
FRAME_MARGIN = 0.3


class TimedScene(MovingCameraScene):
    AUDIO_DURATION: float = 10.0

    def construct(self):
        self.camera.background_color = PALETTE["bg"]
        self.elapsed = 0.0
        self._finished = False
        self.build()
        self.finish()

    def build(self):
        raise NotImplementedError

    def beat(self, *animations, run_time=1.5, **kwargs):
        if not animations:
            self.pause(run_time)
            return
        self.play(*animations, run_time=run_time, **kwargs)
        self.elapsed += run_time

    def pause(self, seconds=0.5):
        wait_time = min(float(seconds), 1.5)
        if wait_time <= 0:
            return
        self.wait(wait_time)
        self.elapsed += wait_time

    def remaining(self) -> float:
        return max(0.0, float(self.AUDIO_DURATION) - float(getattr(self, "elapsed", 0.0)))

    def sustain(self, *animations, rate_func=linear, reserve=0.4):
        run_time = self.remaining() - reserve
        if run_time <= 0.5:
            return
        if animations:
            self.play(*animations, run_time=run_time, rate_func=rate_func)
        else:
            self._wait_chunked(run_time)
        self.elapsed += run_time

    def finish(self):
        if getattr(self, "_finished", False):
            return
        self._finished = True
        leftover = self.remaining()
        if leftover <= 0:
            return
        if leftover > 2.0:
            drift = leftover - 0.5
            half = drift / 2.0
            frame = self.camera.frame
            self.play(frame.animate.scale(1.04), run_time=half, rate_func=smooth)
            self.elapsed += half
            self.play(frame.animate.scale(1.0 / 1.04), run_time=half, rate_func=smooth)
            self.elapsed += half
        self._wait_chunked(self.remaining())

    def _wait_chunked(self, seconds: float) -> None:
        leftover = max(0.0, float(seconds))
        while leftover > 1.5:
            self.wait(1.5)
            self.elapsed += 1.5
            leftover -= 1.5
        if leftover > 0:
            self.wait(leftover)
            self.elapsed += leftover


def _truncate_words(text: str, max_words: int) -> str:
    return " ".join(str(text).split()[:max_words])


def heading(text, color=None, font_size=36) -> Text:
    color = PALETTE["accent"] if color is None else color
    mobject = Text(_truncate_words(text, 6), font_size=font_size, color=color)
    if mobject.width > 12.0:
        mobject.scale_to_fit_width(12.0)
    mobject.to_edge(UP, buff=0.35)
    return mobject


def label(text, target, direction=RIGHT, buff=0.2, font_size=26, color=None) -> Text:
    color = PALETTE["primary"] if color is None else color
    mobject = Text(_truncate_words(text, 4), font_size=font_size, color=color)
    mobject.next_to(target, direction, buff=buff)
    return fit_in_frame(mobject)


def fit_in_frame(mobject, margin=FRAME_MARGIN, top=None):
    frame_w = config.frame_width
    frame_h = config.frame_height
    left = -frame_w / 2 + margin
    right = frame_w / 2 - margin
    bottom = -frame_h / 2 + margin
    top_limit = frame_h / 2 - margin
    if top is not None:
        top_limit = min(top_limit, float(top))

    max_width = max(0.1, right - left)
    max_height = max(0.1, top_limit - bottom)
    if mobject.width > max_width or mobject.height > max_height:
        scale = min(max_width / max(mobject.width, 1e-6), max_height / max(mobject.height, 1e-6))
        if scale < 1:
            mobject.scale(scale)

    dx = 0.0
    dy = 0.0
    m_left = mobject.get_left()[0]
    m_right = mobject.get_right()[0]
    m_bottom = mobject.get_bottom()[1]
    m_top = mobject.get_top()[1]
    if m_left < left:
        dx = left - m_left
    elif m_right > right:
        dx = right - m_right
    if m_bottom < bottom:
        dy = bottom - m_bottom
    elif m_top > top_limit:
        dy = top_limit - m_top
    if dx or dy:
        mobject.shift(np.array([dx, dy, 0.0]))
    return mobject


def safe_tex(*tex_strings, font_size=40, color=None, **kwargs):
    color = WHITE if color is None else color
    try:
        return MathTex(*tex_strings, font_size=font_size, color=color, **kwargs)
    except Exception:
        joined = " ".join(str(part) for part in tex_strings)
        cleaned = re.sub(r"[\\{}]", "", joined)
        return Text(cleaned, font_size=font_size * 0.8, color=color)


def build_fallback_scene_code(
    scene_name: str,
    audio_duration: float,
    heading_text: str,
    equation: str | None = None,
    labels: list[str] | None = None,
) -> str:
    label_list = list(labels or [])[:3]
    heading_lit = json.dumps(heading_text)
    extra_blocks = []
    if equation:
        extra_blocks.append(
            f"        eq = safe_tex({json.dumps(equation)}, font_size=40, color=PALETTE['primary'])\n"
            "        eq.next_to(title, DOWN, buff=0.3)\n"
            "        fit_in_frame(eq, top=CONTENT_TOP)\n"
            "        self.beat(FadeIn(eq), run_time=0.8)"
        )
    targets = ("circle", "square", "triangle")
    directions = ("DOWN", "RIGHT", "UP")
    for index, label_text in enumerate(label_list):
        extra_blocks.append(
            f"        tag_{index} = label({json.dumps(label_text)}, {targets[index]}, "
            f"direction={directions[index]}, color=PALETTE['muted'])\n"
            f"        self.beat(FadeIn(tag_{index}), run_time=0.45)"
        )
    extras = ("\n" + "\n".join(extra_blocks) + "\n") if extra_blocks else "\n"

    return f"""from bytelearn_kit import *

class {scene_name}(TimedScene):
    AUDIO_DURATION = {float(audio_duration):.3f}

    def build(self):
        title = heading({heading_lit})
        plane = NumberPlane(x_range=[-6, 6, 1], y_range=[-3.0, 2.4, 1])
        plane.set_opacity(0.35)
        fit_in_frame(plane, top=CONTENT_TOP)

        circle = Circle(radius=1.1, color=PALETTE["primary"]).shift(LEFT * 2.3 + DOWN * 0.4)
        square = Square(side_length=1.5, color=PALETTE["secondary"]).shift(RIGHT * 2.3 + DOWN * 0.4)
        triangle = Triangle(color=PALETTE["accent"]).scale(0.85).move_to(DOWN * 0.4)
        fit_in_frame(VGroup(circle, square, triangle), top=CONTENT_TOP)

        self.beat(FadeIn(title), Create(plane), run_time=1.1)
        self.beat(Create(circle), Create(square), Create(triangle), run_time=1.2)
{extras}
        self.sustain(
            Rotate(circle, PI, rate_func=linear),
            square.animate.shift(UP * 0.2),
            triangle.animate.shift(LEFT * 0.15),
        )
"""
