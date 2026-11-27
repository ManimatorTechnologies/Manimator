"""Rings and badges, for Manimator's tests: two objects and two animations written in plain Manim."""

from manim import PI, Animation, Annulus, Rectangle, Text, VGroup


class Ring(VGroup):
    def __init__(self, radius=1.0, tint="#58C4DD", **kwargs):
        super().__init__(**kwargs)
        self.radius = radius
        self.add(Annulus(inner_radius=0.6 * radius, outer_radius=radius, color=tint, fill_opacity=1))


class Badge(VGroup):
    def __init__(self, word="Hi", **kwargs):
        super().__init__(**kwargs)
        text = Text(word)
        self.add(Rectangle(width=text.width + 0.4, height=text.height + 0.4), text)


class Pulse(Animation):
    def __init__(self, mobject, bounce=1.5, **kwargs):
        self.bounce = bounce
        super().__init__(mobject, introducer=True, **kwargs)

    def interpolate_mobject(self, alpha):
        t = self.rate_func(alpha) - 1
        self.mobject.become(self.starting_mobject)
        self.mobject.scale(max(1 + (self.bounce + 1) * t**3 + self.bounce * t**2, 0.001))


class Wobble(Animation):
    def interpolate_mobject(self, alpha):
        self.mobject.become(self.starting_mobject)
        self.mobject.rotate(0.2 * PI * (1 - alpha) * __import__("math").sin(alpha * 4 * PI))
