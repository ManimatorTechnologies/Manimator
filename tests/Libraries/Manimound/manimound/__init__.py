"""manimound: sound for Manim scenes.

    from manimound import Sound, PlaySound

A Sound is an object that draws nothing and holds a sound file. In Manimator it plays from when the object comes on
screen: at the scene's start, or at the step that brings it in (Play sound, or any animation that brings objects in).
Manimator's Python download writes the matching ``self.add_sound(...)`` line, so the video Manim makes sounds the same.
"""

from .sound import PlaySound, Sound

__all__ = ["PlaySound", "Sound"]
