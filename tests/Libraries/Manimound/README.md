# manimound

Sound for Manim scenes. In [Manimator](https://manimator.app), add a **Sound** from the palette's Sound group and upload
an MP3, WAV, OGG or M4A file. It plays in the editor, in presentations and in the videos you render, and the Python
download plays it too.

## When it plays

A Sound draws nothing. It plays its file from when it comes on screen, to the end of the file (or of the scene):

- **On screen from the start:** it plays from the scene's start.
- **Brought in by a step:** it starts with that step. Use **Play sound**, or any animation that brings objects in.

Each time it comes back on screen, it plays again. Its blocks show on the timeline's audio row, under the steps.
**Volume (dB)** sets how loud it is: 0 plays the file as it is, -6 is about half as loud, +6 about twice.

## In code

Manim plays sounds with the scene's `add_sound`, which starts a sound at the moment it is called. Manimator's Python
download writes that line for you, with the files in `Assets/`:

```python
from manim import *
from manimound import PlaySound, Sound


class Intro(Scene):
    def construct(self):
        voice = Sound(file="Assets/Voice.mp3", gain=-6)
        title = Text("Hello")
        self.play(Write(title))
        self.add_sound("Assets/Voice.mp3", gain=-6)  # the voice starts here
        self.play(PlaySound(voice))
```

In your own code, `voice.play_in(self)` does the same as that `add_sound` line.
