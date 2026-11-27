"""Manim for code that runs in Manimator: the same names as `from manim import *`, made by the browser engine.

Each Manim object here wraps the engine's object (`_js`). Calls, attributes and self.play go to the engine
(code/PyBridge.js gives them as the `_manimator` module); numbers and points come back as numpy arrays.
Customizations are Python libraries written in plain Manim (server/kits.py), imported by their own names; the visual
editor builds their classes through _library_classes.
"""

import importlib.abc
import importlib.machinery
import inspect
import sys
import traceback

import numpy as np
from pyodide.ffi import JsProxy, create_proxy, to_js

import _manimator as _bridge

_wrappers = {}  # engine object id -> its Python object (so `is` and Python attributes keep working)
_proxies = []  # Python callables the engine holds, freed after the run
_last_error = None
_scene_names = []  # the scenes the last script run defines, in order
SCRIPT = "scene.py"


# ---------------------------------------------------------------------------------------------- crossing over

def _js(v):
    """A Python value as the engine takes it."""
    if isinstance(v, (_Wrap, _Animate)):
        return v._js
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, np.generic):
        return v.item()
    if isinstance(v, np.ndarray):
        return to_js(v.tolist())
    if isinstance(v, (list, tuple, set, frozenset, range, type({}.keys()), type({}.values())))             or inspect.isgenerator(v):
        out = _bridge.array()
        for x in v:
            out.push(_js(x))
        return out
    if isinstance(v, dict):
        out = _bridge.object()
        for k, x in v.items():
            _bridge.set(out, _key(k), _js(x))
        return out
    if isinstance(v, JsProxy):
        return v
    if isinstance(v, type) and issubclass(v, (Mobject, Animation)):
        return _engine_class(v)
    if callable(v):
        return _callback(v)
    raise TypeError(f"Manimator can't pass a {type(v).__name__} to Manim")


def _kw(kwargs):
    return _js(kwargs)


def _key(k):
    """A dictionary key as the engine keeps it: an edge (u, v) of a graph is "u<NUL>v", as in the engine's Graph."""
    if isinstance(k, tuple) and len(k) == 2:
        return f"{_py_key(k[0])}\0{_py_key(k[1])}"
    return str(_py_key(k))


def _py_key(k):
    return k.item() if isinstance(k, np.generic) else k


def _unkey(k):
    """An engine key as Python's: "u<NUL>v" is the edge (u, v); numbers written as text become numbers again."""
    def one(text):
        try:
            return int(text)
        except (TypeError, ValueError):
            return text
    if isinstance(k, str) and "\0" in k:
        return tuple(one(x) for x in k.split("\0", 1))
    return k


def _py(v):
    """An engine value as Python sees it."""
    if not isinstance(v, JsProxy):
        return v
    kind = _bridge.kind(v)
    if kind in ("mobject", "animation"):
        return _wrap(v)
    if kind == "numbers":
        return np.array(_bridge.numbers(v).to_py(), dtype=float)
    if kind == "array":
        return [_py(x) for x in v]
    if kind == "map":  # a Graph's vertices and edges
        return {_unkey(_py(k)): _py(x) for k, x in _bridge.entries(v)}
    if kind == "dict":  # a plain object: settings, an edge's config...
        return {_unkey(str(k)): _py(x) for k, x in _bridge.entries(v)}
    if kind == "other" and not callable(v) and _bridge.has(v, "constructor"):
        return _Thing(v)
    return v


def _takes_dt(fn):
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return None
    return len(params) >= 2


def _callback(fn):
    def call(*args):
        return _js(fn(*[_py(a) for a in args]))
    proxy = create_proxy(call)
    _proxies.append(proxy)
    return _bridge.fn(proxy, _takes_dt(fn))


def _wrap(js):
    key = _bridge.id(js)
    found = _wrappers.get(key)
    if found is not None:
        return found
    name = _bridge.className(js)
    cls = _CLASSES.get(name, Animation if _bridge.kind(js) == "animation" else Mobject)
    obj = cls.__new__(cls)
    _adopt(obj, js)
    return obj


def _adopt(obj, js):
    object.__setattr__(obj, "_js", js)
    key = _bridge.id(js)
    _wrappers[key] = obj
    if "_name" not in type(obj).__dict__:  # a Python class: copies the engine makes find their original (_owner)
        _bridge.set(js, "__pyOrigin", key)


def _engine_name(cls):
    for c in cls.__mro__:
        if "_name" in c.__dict__:
            return c.__dict__["_name"]
    raise TypeError(f"{cls.__name__} isn't a Manim class")


# ---------------------------------------------------------------------------------------------- objects

class _Wrap:
    """An engine object: its methods and attributes, called the way Python calls them."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        js = object.__getattribute__(self, "_js")
        kind = _bridge.attrKind(js, name)
        if kind == "missing":
            # Manim makes get_<attribute>() and set_<attribute>(value) for any attribute (get_width...)
            prefix, _, attr = name.partition("_")
            if prefix in ("get", "set") and attr and _bridge.attrKind(js, attr) == "value":
                if prefix == "get":
                    return lambda: _py(_bridge.get(js, attr))

                def setter(value):
                    _bridge.set(js, attr, _js(value))
                    return self
                return setter
            raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")
        if kind == "method":
            def method(*args, **kwargs):
                return _py(_bridge.call(js, name, _js(list(args)), _kw(kwargs)))
            method.__name__ = name
            return method
        return _py(_bridge.get(js, name))

    def __setattr__(self, name, value):
        # the engine's attribute, unless the object isn't made yet (a subclass setting things before calling
        # __init__) or the attribute is Python's (set before that, or defined by a Python class)
        js = self.__dict__.get("_js")
        if (js is not None and not name.startswith("_") and name not in self.__dict__
                and not any(name in c.__dict__ for c in type(self).__mro__ if "_name" not in c.__dict__)
                and _bridge.has(js, name)):
            _bridge.set(js, name, _js(value))
        else:
            object.__setattr__(self, name, value)

    def __eq__(self, other):
        return isinstance(other, _Wrap) and _bridge.id(self._js) == _bridge.id(other._js)

    def __hash__(self):
        return _bridge.id(self._js)


class _Thing(_Wrap):
    """An engine object that isn't a Manim object or animation (a camera...)."""

    def __init__(self, js):
        _adopt(self, js)

    def __repr__(self):
        return f"<{_bridge.get(_bridge.get(self._js, 'constructor'), 'name')}>"


def _defaults(cls, kwargs):
    """`kwargs` with the defaults set by set_default on `cls` and the classes it comes from."""
    merged = {}
    for c in reversed(cls.__mro__):
        merged.update(c.__dict__.get("_defaults", {}))
    return {**merged, **kwargs}


def _set_default(cls, **kwargs):
    """Like Manim's set_default: later objects of this class get these keyword arguments unless they pass their own.
    With no arguments it clears them."""
    cls._defaults = {**cls.__dict__.get("_defaults", {}), **kwargs} if kwargs else {}


_constructing = []  # the Python objects whose engine object is being made, innermost last


def _construct(obj, args, kwargs):
    """Makes `obj`'s engine object: its class's (a Python subclass gets an engine class whose overridden methods
    call Python's, see _subclass_of)."""
    cls = type(obj)
    sub = _subclass_of(cls)
    _constructing.append(obj)
    try:
        args, kwargs = _js(list(args)), _kw(_defaults(cls, kwargs))
        js = _bridge.make(_engine_name(cls), args, kwargs) if sub is None else _bridge.makeWith(sub, args, kwargs)
    finally:
        _constructing.pop()
    if obj.__dict__.get("_js") is None:
        _adopt(obj, js)


class Mobject(_Wrap):
    _name = "Mobject"

    def __init__(self, *args, **kwargs):
        _construct(self, args, kwargs)

    def __repr__(self):
        return type(self).__name__

    set_default = classmethod(_set_default)

    @property
    def animate(self):
        return _Animate(self)

    def split(self):
        """As Manim's: the object itself if it has points, then its parts (indexing, len() and loops use this)."""
        own = [self] if _bridge.call(self._js, "get_num_points", _js([]), _kw({})) > 0 else []
        return own + list(self.submobjects)

    def __getitem__(self, index):
        parts = self.split()
        if isinstance(index, slice):
            return (VGroup if isinstance(self, VMobject) else Group)(*parts[index])
        return parts[index]

    def __iter__(self):
        return iter(self.split())

    def __len__(self):
        return len(self.split())

    def __add__(self, other):
        return (VGroup if isinstance(self, VMobject) else Group)(self, other)

    def coords_to_point(self, *coords):
        """Axes.coords_to_point: one point, or many given as arrays (the engine's takes one point)."""
        c = np.asarray(coords, dtype=float)
        transposed = False
        if c.ndim == 3:  # c2p([[x1, y1, z1], [x2, y2, z2], ...])
            c = c[0]
            if c.shape[0] == 1:
                c = c[0]
            else:
                c = c.T
                transposed = True
        elif c.ndim == 2 and c.shape[0] == 1:  # c2p([x, y, z])
            c = c[0]
        one = lambda xs: _py(_bridge.call(self._js, "coords_to_point", _js([float(x) for x in xs]), _kw({})))  # noqa: E731
        if c.ndim == 1:
            return one(c)
        points = np.array([one(col) for col in c.T])
        return points if transposed else points.T

    c2p = coords_to_point

    def copy(self):
        """A copy, as Manim's: Python subclasses (a library's objects) stay their class, with their attributes."""
        return _copy_family(self, _bridge.call(self._js, "copy", _js([]), _kw({})))

    def __copy__(self):
        return self.copy()

    def __deepcopy__(self, memo):
        return self.copy()


def _copy_family(original, js_copy):
    """The copy `js_copy` of `original` as Python sees it. Each part of the original that has Python state (a
    Python subclass, or attributes set from Python) gets a twin of its class with those attributes, in which parts
    of the original are replaced by their copies (a molecule's list of its atoms lists the copied atoms)."""
    pairs = {}

    def walk(o, c):
        pairs[_bridge.id(o)] = c
        for a, b in zip(_bridge.get(o, "submobjects"), _bridge.get(c, "submobjects")):
            walk(a, b)

    walk(original._js, js_copy)
    made = {}
    for key, c in pairs.items():
        o = _wrappers.get(key)
        if o is not None and ("_name" not in type(o).__dict__ or len(o.__dict__) > 1):
            twin = type(o).__new__(type(o))
            _adopt(twin, c)
            made[key] = twin

    def remap(v):
        if isinstance(v, _Wrap) and not isinstance(v, _Thing):
            key = _bridge.id(v._js)
            return made.get(key) or (_wrap(pairs[key]) if key in pairs else v)
        if isinstance(v, np.ndarray):
            return v.copy()
        if isinstance(v, list):
            return [remap(x) for x in v]
        if isinstance(v, tuple):
            return tuple(remap(x) for x in v)
        if isinstance(v, dict):
            return {k: remap(x) for k, x in v.items()}
        return v

    for key, twin in made.items():
        for name, value in _wrappers[key].__dict__.items():
            if name != "_js":
                object.__setattr__(twin, name, remap(value))
    return _wrap(js_copy)


class Animation(_Wrap):
    _name = "Animation"

    def __init__(self, *args, **kwargs):
        _construct(self, args, kwargs)

    def __repr__(self):
        return f"{type(self).__name__}()"

    set_default = classmethod(_set_default)


class _Animate:
    """mobject.animate: method calls become one animation."""

    def __init__(self, mobject):
        object.__setattr__(self, "_js", _bridge.animate(mobject._js))

    def __call__(self, **kwargs):
        _bridge.builderArgs(self._js, _kw(kwargs))
        return self

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def method(*args, **kwargs):
            _bridge.builderCall(self._js, name, _js(list(args)), _kw(kwargs))
            return self
        return method


_CLASSES = {"Mobject": Mobject, "Animation": Animation}
_HANDWRITTEN = set(_Wrap.__dict__) | set(Mobject.__dict__) | set(Animation.__dict__)


def _engine_method(name, owner):
    """The engine class `owner`'s method `name`, called on an object of it or of a subclass. It calls that class's
    own code, even when a Python subclass overrides it (Python's super().name(...) and Owner.name(self, ...))."""
    def method(self, *args, **kwargs):
        return _py(_bridge.callAs(self._js, owner, name, _js(list(args)), _kw(kwargs)))
    method.__name__ = name
    return method


def _add_methods(cls, name):
    """The engine class's methods as `cls`'s own, so `VGroup.add(self, x)` and `super().add(x)` work in subclasses."""
    for method in _bridge.methods(name).to_py():
        if method not in _HANDWRITTEN and method not in cls.__dict__:
            setattr(cls, method, _engine_method(method, name))


# ---------------------------------------------------------------------------------------------- Python subclasses

_subclasses = {}  # Python class -> its engine class (None: it overrides nothing), for this run
_by_index = {}  # the engine classes' pyIndex -> Python class
_factories = {}  # Python class -> the class the engine makes it with (_engine_class)


def _overrides(cls):
    """The methods the engine calls Python for, on objects of a Python subclass: engine methods it overrides, and
    its own public methods (the engine finds methods by name, as Manim does: a graph's edges' set_points_by_ends)."""
    base = _engine_name(cls)
    names = []
    for c in cls.__mro__:
        if "_name" in c.__dict__:  # the engine's classes from here on
            break
        for name, value in c.__dict__.items():
            if name.startswith("__") or name in names or name in _HANDWRITTEN:
                continue
            if isinstance(value, (staticmethod, classmethod, property)) or not callable(value):
                continue
            if not name.startswith("_") or _bridge.hasMethod(base, name):
                names.append(name)
    return names


def _subclass_of(cls):
    """The engine class for a Python subclass that overrides engine methods (Manim calls them, as interpolate_mobject
    of an animation or set_points_by_ends of a graph's edge), else None."""
    if "_name" in cls.__dict__:
        return None
    if cls not in _subclasses:
        names = _overrides(cls)
        sub = _bridge.subclass(_engine_name(cls), cls.__name__, _js(names), _dispatcher) if names else None
        _subclasses[cls] = sub
        if sub is not None:
            _by_index[_bridge.pyIndex(sub.prototype)] = cls
    return _subclasses[cls]


def _owner(js):
    """The Python object of an engine object made as a Python subclass."""
    found = _wrappers.get(_bridge.id(js))
    if found is not None:
        return found
    cls = _by_index.get(_bridge.pyIndex(js))
    if _constructing and _constructing[-1].__dict__.get("_js") is None and type(_constructing[-1]) is cls:
        obj = _constructing[-1]  # being made: its engine __init__ calls an override
    else:  # a copy the engine made (an animation's starting copy...): its original's twin
        original = _wrappers.get(_bridge.get(js, "__pyOrigin"))
        cls = type(original) if original is not None else cls or Mobject
        obj = cls.__new__(cls)
        if original is not None:
            for name, value in original.__dict__.items():
                if name != "_js":
                    object.__setattr__(obj, name, value.copy() if isinstance(value, (np.ndarray, list, dict))
                                       else value)
    _adopt(obj, js)
    return obj


def _dispatch(js, name, args, kwargs):
    obj = _owner(js)
    kw = {str(k): _py(v) for k, v in _bridge.entries(kwargs)}
    return _js(getattr(obj, name)(*[_py(a) for a in args], **kw))


_dispatcher = create_proxy(_dispatch)  # kept for every run


def _engine_class(cls):
    """A Manim class passed to the engine (Graph(vertex_type=Dot), edge_type=MyLine): the engine's own, or for a
    Python class one that the engine makes by calling it."""
    if "_name" in cls.__dict__:
        return _bridge.engineClass(cls._name)
    if cls not in _factories:
        def make(kw):
            return _js(cls(**{str(k): _py(v) for k, v in _bridge.entries(kw)}))
        proxy = create_proxy(make)
        _proxies.append(proxy)
        base = _subclass_of(cls) or _bridge.engineClass(_engine_name(cls))
        _factories[cls] = _bridge.factory(base, proxy)
    return _factories[cls]


def _make_classes(table, base):
    pending = dict(table.to_py())
    while pending:
        for name, parent in list(pending.items()):
            if name in _CLASSES:
                del pending[name]
            elif parent is None or parent in _CLASSES:
                cls = type(name, (_CLASSES.get(parent, base),), {"_name": name, "__module__": __name__})
                _add_methods(cls, name)
                _CLASSES[name] = cls
                del pending[name]


_add_methods(Mobject, "Mobject")
_add_methods(Animation, "Animation")


_make_classes(_bridge.classes(), Mobject)
_make_classes(_bridge.animations(), Animation)
globals().update(_CLASSES)

for _name in _bridge.constants():
    _value = _py(_bridge.constant(_name))
    globals()[_name] = _value


# ---------------------------------------------------------------------------------------------- helpers

class _Config:
    """Manim's config: the engine's frame size and frame rate. Settings the engine has no use for (renderer...)
    are kept, so scripts and libraries that set them still run."""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        js = _bridge.config()
        if _bridge.has(js, name):
            return _py(_bridge.get(js, name))
        return self.__dict__.get("_extra", {}).get(name)

    def __setattr__(self, name, value):
        self.__dict__.setdefault("_extra", {})[name] = value

    __getitem__ = __getattr__
    __setitem__ = __setattr__


config = _Config()


class RendererType:
    CAIRO = "cairo"
    OPENGL = "opengl"


def _rgb(c):
    """A color (hex text, a color name or an [r, g, b] list) as r, g, b from 0 to 1."""
    if isinstance(c, str):
        text = c.strip()
        if not text.startswith("#"):
            named = globals().get(text.upper())
            if not isinstance(named, str):
                raise ValueError(f"Unknown color: {c}")
            text = named
        text = text.lstrip("#")
        if len(text) == 3:
            text = "".join(ch * 2 for ch in text)
        return np.array([int(text[i:i + 2], 16) / 255 for i in (0, 2, 4)])
    rgb = np.asarray(c, dtype=float)[:3]
    return rgb / 255 if rgb.max() > 1 else rgb


def _hex(rgb):
    return "#" + "".join(f"{round(float(np.clip(x, 0, 1)) * 255):02X}" for x in rgb[:3])


def ManimColor(c="#FFFFFF", alpha=1.0):  # noqa: N802 - Manim's name
    return _hex(_rgb(c))


def color_to_rgb(c):
    return _rgb(c)


def rgb_to_color(rgb):
    return _hex(rgb)


def color_to_int_rgb(c):
    return (_rgb(c) * 255).round().astype(int)


def interpolate_color(c1, c2, alpha):
    return _hex((1 - alpha) * _rgb(c1) + alpha * _rgb(c2))


def average_color(*colors):
    return _hex(np.mean([_rgb(c) for c in colors], axis=0))


def invert_color(c):
    return _hex(1 - _rgb(c))


def color_gradient(reference_colors, length_of_output):
    if length_of_output == 0:
        return []
    if isinstance(reference_colors, str):
        reference_colors = [reference_colors]
    rgbs = [_rgb(c) for c in reference_colors]
    if len(rgbs) == 1:
        return [_hex(rgbs[0])] * length_of_output
    alphas = np.linspace(0, len(rgbs) - 1, length_of_output)
    floors = alphas.astype(int)
    alphas_mod1 = alphas % 1
    alphas_mod1[-1] = 1
    floors[-1] = len(rgbs) - 2
    return [_hex((1 - a) * rgbs[i] + a * rgbs[i + 1]) for i, a in zip(floors, alphas_mod1)]


def random_bright_color():
    return interpolate_color(random_color(), WHITE, 0.5)


def random_color():
    import random
    return random.choice([v for k, v in globals().items() if k.isupper() and isinstance(v, str)
                          and v.startswith("#") and k not in ("BLACK", "WHITE")])


def get_norm(v):
    return float(np.linalg.norm(v))


def normalize(vect, fall_back=None):
    norm = np.linalg.norm(vect)
    if norm > 0:
        return np.asarray(vect, dtype=float) / norm
    return np.zeros(len(vect)) if fall_back is None else fall_back


def midpoint(point1, point2):
    return (np.asarray(point1, dtype=float) + np.asarray(point2, dtype=float)) / 2


def interpolate(start, end, alpha):
    return (1 - alpha) * np.asarray(start, dtype=float) + alpha * np.asarray(end, dtype=float) \
        if isinstance(start, (list, tuple, np.ndarray)) else (1 - alpha) * start + alpha * end


def inverse_interpolate(start, end, value):
    return np.true_divide(value - start, end - start)


def angle_of_vector(vector):
    return float(np.angle(complex(vector[0], vector[1])))


def angle_between_vectors(v1, v2):
    return float(2 * np.arctan2(np.linalg.norm(normalize(v1) - normalize(v2)),
                                np.linalg.norm(normalize(v1) + normalize(v2))))


def rotation_matrix(angle, axis, homogeneous=False):
    axis = normalize(np.asarray(axis, dtype=float))
    x, y, z = axis
    c, s = np.cos(angle), np.sin(angle)
    m = np.array([[c + x * x * (1 - c), x * y * (1 - c) - z * s, x * z * (1 - c) + y * s],
                  [y * x * (1 - c) + z * s, c + y * y * (1 - c), y * z * (1 - c) - x * s],
                  [z * x * (1 - c) - y * s, z * y * (1 - c) + x * s, c + z * z * (1 - c)]])
    if not homogeneous:
        return m
    out = np.identity(4)
    out[:3, :3] = m
    return out


def rotation_about_z(angle):
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def rotate_vector(vector, angle, axis=OUT):
    vector = np.asarray(vector, dtype=float)
    if len(vector) == 2:
        return rotation_matrix(angle, OUT)[:2, :2] @ vector
    return rotation_matrix(angle, axis) @ vector


def z_to_vector(vector):
    axis_z = normalize(vector)
    axis_y = normalize(np.cross(axis_z, RIGHT))
    axis_x = np.cross(axis_y, axis_z)
    if np.linalg.norm(axis_y) == 0:
        axis_x = normalize(np.cross(UP, axis_z))
        axis_y = -np.cross(axis_x, axis_z)
    return np.array([axis_x, axis_y, axis_z]).T


def get_unit_normal(v1, v2, tol=1e-6):
    v1, v2 = normalize(v1), normalize(v2)
    cp = np.cross(v1, v2)
    if np.linalg.norm(cp) < tol:
        new_cp = np.cross(np.cross(v1, OUT), v1)
        if np.linalg.norm(new_cp) < tol:
            return np.array(DOWN, dtype=float)
        return normalize(new_cp)
    return normalize(cp)


def perpendicular_bisector(line, norm_vector=OUT):
    p1, p2 = (np.asarray(p, dtype=float) for p in line)
    direction = np.cross(p1 - p2, norm_vector)
    m = midpoint(p1, p2)
    return [m + direction, m - direction]


def line_intersection(line1, line2):
    (x1, y1, *_), (x2, y2, *_) = line1
    (x3, y3, *_), (x4, y4, *_) = line2
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if den == 0:
        raise ValueError(f"The lines {line1} and {line2} are parallel")
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
    return np.array([x1 + t * (x2 - x1), y1 + t * (y2 - y1), 0.0])


def cartesian_to_spherical(vec):
    norm = np.linalg.norm(vec)
    if norm == 0:
        return np.zeros(3)
    return np.array([norm, np.arctan2(vec[1], vec[0]), np.arccos(vec[2] / norm)])


def spherical_to_cartesian(spherical):
    r, theta, phi = spherical
    return np.array([r * np.cos(theta) * np.sin(phi), r * np.sin(theta) * np.sin(phi), r * np.cos(phi)])


def cross(v1, v2):
    return np.cross(v1, v2)


def choose(n, k):
    from math import comb
    return comb(n, k)


def bezier(points):
    points = np.asarray(points, dtype=float)
    n = len(points) - 1
    return lambda t: sum(((1 - t) ** (n - k)) * (t ** k) * choose(n, k) * p for k, p in enumerate(points))


class VDict(VMobject):
    """Manim's VDict: a VGroup whose parts are also found by key (`d["a"]`, `d.add([("a", mob)])`)."""

    def __init__(self, mapping_or_iterable=(), show_keys=False, **kwargs):
        super().__init__(**kwargs)
        object.__setattr__(self, "submob_dict", {})
        self.add(mapping_or_iterable)

    def add(self, mapping_or_iterable):
        pairs = mapping_or_iterable.items() if isinstance(mapping_or_iterable, dict) else mapping_or_iterable
        for key, value in pairs:
            self.add_key_value_pair(key, value)
        return self

    def add_key_value_pair(self, key, value):
        if key in self.submob_dict:
            self.remove(key)
        self.submob_dict[key] = value
        VMobject.add(self, value)

    def remove(self, key):
        if key not in self.submob_dict:
            raise KeyError(f"The given key '{key}' is not present in the VDict")
        VMobject.remove(self, self.submob_dict.pop(key))
        return self

    def __getitem__(self, key):
        return self.submob_dict[key]

    def __setitem__(self, key, value):
        self.add_key_value_pair(key, value)

    def __delitem__(self, key):
        self.remove(key)

    def __contains__(self, key):
        return key in self.submob_dict

    def get_all_submobjects(self):
        return list(self.submob_dict.values())


_CLASSES["VDict"] = VDict


def _graph_item(self, key):
    """graph[v] is a vertex, graph[(u, v)] an edge (Manim's Graph.__getitem__)."""
    return _py(_bridge.call(self._js, "item", _js([key]), _kw({})))


GenericGraph.__getitem__ = _graph_item


class _ManimModules(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """`manim.<anything>` (manim.utils.color, manim.mobject.types.vectorized_mobject...): Manim's names all live in
    this one module, so each of its submodules is this module."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("manim.") and fullname.split(".", 1)[1].split(".")[0] in _MANIM_PACKAGES:
            return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
        return None

    def create_module(self, spec):
        return sys.modules[__name__]

    def exec_module(self, module):
        pass


_MANIM_PACKAGES = {"animation", "camera", "constants", "mobject", "scene", "utils", "renderer", "typing", "_config"}
sys.meta_path.insert(0, _ManimModules())


# ---------------------------------------------------------------------------------------------- scenes

class Scene:
    """A scene: construct() plays its animations with self.play and self.wait, which the engine records."""

    _kind = "Scene"

    def __init__(self):
        _bridge.newScene(type(self)._scene_kind())

    @classmethod
    def _scene_kind(cls):
        for c in cls.__mro__:
            if "_kind" in c.__dict__:
                return c.__dict__["_kind"]
        return "Scene"

    def setup(self):
        pass

    def construct(self):
        pass

    def play(self, *args, **kwargs):
        _bridge.scene("play", _js(list(args)), _kw(kwargs))

    def wait(self, duration=1.0, stop_condition=None, frozen_frame=None):
        _bridge.scene("wait", _js([duration, stop_condition, frozen_frame]), _kw({}))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        kind = _bridge.sceneAttrKind(name)
        if kind == "missing":
            raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")
        if kind == "method":
            def method(*args, **kwargs):
                return _py(_bridge.scene(name, _js(list(args)), _kw(kwargs)))
            method.__name__ = name
            return method
        return _py(_bridge.sceneAttr(name))

    @property
    def mobjects(self):
        return _py(_bridge.sceneAttr("mobjects"))


for _kind in _bridge.sceneKinds():
    if _kind != "Scene":
        globals()[_kind] = type(_kind, (Scene,), {"_kind": _kind, "__module__": __name__})

__all__ = [n for n in globals() if not n.startswith("_") and n not in ("importlib", "inspect", "sys", "traceback",
                                                                    "JsProxy", "create_proxy", "to_js", "SCRIPT")]
__all__ += ["np"]


# ---------------------------------------------------------------------------------------------- the editor

_kept = []  # the editor's classes' proxies: kept for good (the editor's sandbox runs no scripts)
_editor_factories = {}  # Python class -> the engine class the editor makes it with


def _tidy():
    """Forgets the wrappers of engine objects that hold nothing of Python's (made again when needed): the editor
    builds objects again and again, and would otherwise keep every one alive."""
    for key, obj in list(_wrappers.items()):
        if "_name" in type(obj).__dict__ and len(obj.__dict__) == 1:
            del _wrappers[key]


def _editor_class(cls):
    """The engine class the visual editor builds a library's class with: its make(kw) calls the Python class with the
    settings (as _engine_class, but kept for good)."""
    if cls not in _editor_factories:
        def make(kw):
            obj = cls(**{str(k): _py(v) for k, v in _bridge.entries(kw)})
            js = obj._js
            _tidy()
            return js
        proxy = create_proxy(make)
        _kept.append(proxy)
        base = _subclass_of(cls) or _bridge.engineClass(_engine_name(cls))
        _editor_factories[cls] = _bridge.factory(base, proxy)
    return _editor_factories[cls]


def _library_classes(package, names):
    """{name: engine class} for the classes `names` of a library's package (it is imported, or imported afresh when a
    new version of it was written), for the editor (engine/kits.js registers them under their names)."""
    module = importlib.import_module(str(package))
    out = _bridge.object()
    for name in names:
        cls = getattr(module, str(name), None)
        if not isinstance(cls, type) or not issubclass(cls, (Mobject, Animation)):
            raise ImportError(f"{package} has no Manim class {name}")
        _bridge.set(out, str(name), _editor_class(cls))
    return out


# ---------------------------------------------------------------------------------------------- running

class _Output:
    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        if text:
            _bridge.print(text, self.stream)
        return len(text)

    def flush(self):
        pass


def _user_traceback(exc):
    """The error as the user's script sees it: only its own lines."""
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename != __file__
              and not f.filename.startswith("<")]
    while frames and frames[0].filename != SCRIPT:  # Pyodide's own lines before the script's
        frames.pop(0)
    lines = ["Traceback (most recent call last):\n"] if frames else []
    lines += traceback.format_list(frames)
    lines += traceback.format_exception_only(type(exc), exc)
    return "".join(lines).rstrip()


def _run(code, scene_name=None):
    """Runs a script and the construct() of its scene (`scene_name`, or the first Scene class it defines)."""
    global _last_error, _scene_names
    _last_error = None
    _scene_names = []
    _wrappers.clear()
    _constructing.clear()
    _subclasses.clear()
    _by_index.clear()
    _factories.clear()
    for p in _proxies:
        p.destroy()
    _proxies.clear()
    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _Output("out"), _Output("err")
    try:
        namespace = {"__name__": "__main__", "__file__": SCRIPT}
        exec(compile(code, SCRIPT, "exec"), namespace)
        scenes = [v for v in namespace.values() if isinstance(v, type) and issubclass(v, Scene) and v.__module__ == "__main__"]
        _scene_names = [v.__name__ for v in scenes]
        # the scene asked for, else the first (the one shown before may have been renamed or deleted)
        scenes = [s for s in scenes if s.__name__ == scene_name] or scenes
        if not scenes:
            raise NameError("The code has no Scene class")
        scene = scenes[0]()
        scene.setup()
        scene.construct()
    except BaseException as exc:  # noqa: BLE001 - any error is the script's, shown in the console
        _last_error = _user_traceback(exc)
    finally:
        sys.stdout, sys.stderr = out, err
    return _last_error
