"""The Sound object and the Play sound animation.

Manim plays sounds with the scene's ``add_sound`` method: a sound starts at the scene's time when it is called and
plays to the end of its file. An object can't call it (it doesn't know its scene), so Sound only holds the file and
its volume, and whoever writes the scene calls ``add_sound``. Manimator does that for you: in the editor it plays the
file from when the Sound comes on screen, and its Python download writes::

    self.add_sound("Assets/Voice.mp3", gain=-6)

just before the step that brings the Sound in (or at the start, if it is on screen from the start). In your own code,
use ``Sound.play_in(scene)``, which does the same.
"""

from __future__ import annotations

from manim import Animation, VGroup


class Sound(VGroup):
    """A sound file in the scene. It draws nothing.

    file: the sound file's path (MP3, WAV, OGG or M4A), found as Manim finds sounds (its assets folder first).
    gain: its volume in decibels: 0 plays the file as it is, -6 is about half as loud, +6 about twice.
    """

    def __init__(self, file: str = "", gain: float = 0, **kwargs):
        super().__init__(**kwargs)
        self.file = str(file or "")
        self.gain = float(gain or 0)

    def play_in(self, scene, time_offset: float = 0):
        """Starts this sound in `scene` now (or `time_offset` seconds from now). Nothing happens without a file."""
        if self.file:
            scene.add_sound(self.file, time_offset=time_offset, gain=self.gain or None)
        return self


class PlaySound(Animation):
    """Brings a Sound into the scene. In Manimator, its sound starts with this step; in your own code, call
    ``sound.play_in(self)`` just before ``self.play(PlaySound(sound))``."""

    def __init__(self, mobject: Sound, **kwargs):
        kwargs.setdefault("run_time", 0.5)
        super().__init__(mobject, introducer=True, **kwargs)

    def interpolate_mobject(self, alpha: float) -> None:
        pass  # nothing to draw
