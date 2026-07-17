from manim import *


class SmokeRichScene(Scene):
    def construct(self):
        self.camera.background_color = "#0E1116"
        equation = MathTex(r"a^2+b^2=c^2", color=BLUE).to_edge(UP)
        t = ValueTracker(0.5)
        square = always_redraw(
            lambda: Square(side_length=t.get_value(), color=YELLOW).move_to(ORIGIN)
        )
        value = DecimalNumber(t.get_value(), color=GREEN).next_to(square, RIGHT)
        value.add_updater(lambda number: number.set_value(t.get_value()))
        self.play(Write(equation), Create(square), FadeIn(value), run_time=0.8)
        self.play(t.animate.set_value(2.0), run_time=1.0)
        self.play(Circumscribe(equation), run_time=0.6)
        self.wait(0.2)
