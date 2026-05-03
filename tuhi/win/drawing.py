#!/usr/bin/env python3
#
# Plain-Python replacement for tuhi/drawing.py — no GObject dependency.
#

import json
import logging

logger = logging.getLogger('tuhi.win.drawing')


class Point:
    __slots__ = ('position', 'pressure')

    def __init__(self):
        self.position = None
        self.pressure = None

    def to_dict(self) -> dict:
        d = {}
        if self.position is not None:
            d['position'] = self.position
        if self.pressure is not None:
            d['pressure'] = self.pressure
        return d


class Stroke:
    def __init__(self):
        self.points: list = []
        self._position = (0, 0)
        self._pressure = 0
        self._sealed = False

    @property
    def sealed(self) -> bool:
        return self._sealed

    def seal(self) -> None:
        self._sealed = True

    def new_abs(self, position=None, pressure=None) -> None:
        p = Point()
        if position is not None:
            self._position = position
            p.position = list(position)   # JSON-serialisable
        if pressure is not None:
            self._pressure = pressure
            p.pressure = pressure
        self.points.append(p)

    def to_dict(self) -> dict:
        return {'points': [p.to_dict() for p in self.points]}


class Drawing:
    JSON_FILE_FORMAT_VERSION = 1

    def __init__(self, name: str, dimensions: tuple, timestamp: int):
        self.name = name
        self.dimensions = dimensions
        self.timestamp = timestamp    # UNIX seconds
        self.strokes: list = []
        self._current_stroke = -1
        self.session_id = 'unset'

    # ------------------------------------------------------------------
    # Building a drawing
    # ------------------------------------------------------------------

    @property
    def current_stroke(self):
        if self._current_stroke < 0:
            return None
        s = self.strokes[self._current_stroke]
        return s if not s.sealed else None

    def new_stroke(self) -> Stroke:
        if self.current_stroke is not None:
            self.current_stroke.seal()
        s = Stroke()
        self.strokes.append(s)
        self._current_stroke += 1
        return s

    def seal(self) -> None:
        for s in self.strokes:
            s.seal()
        self.strokes = [s for s in self.strokes if s.points]

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def to_json(self) -> str:
        data = {
            'version': self.JSON_FILE_FORMAT_VERSION,
            'devicename': self.name,
            'sessionid': self.session_id,
            'dimensions': list(self.dimensions),
            'timestamp': self.timestamp,
            'strokes': [s.to_dict() for s in self.strokes],
        }
        return json.dumps(data, indent=2)

    @classmethod
    def from_json(cls, path) -> 'Drawing':
        with open(path, 'r') as fh:
            try:
                data = json.load(fh)
                if data['version'] != cls.JSON_FILE_FORMAT_VERSION:
                    logger.error(f'{path}: unsupported file format version {data["version"]}')
                    return None
                d = cls(data['devicename'], tuple(data['dimensions']), data['timestamp'])
                d.session_id = data.get('sessionid', 'unset')
                for s in data['strokes']:
                    stroke = d.new_stroke()
                    for p in s['points']:
                        stroke.new_abs(p.get('position'), p.get('pressure'))
                return d
            except (KeyError, ValueError) as exc:
                logger.error(f'{path}: failed to parse — {exc}')
                return None

    def __repr__(self) -> str:
        return f'Drawing from {self.name} at {self.timestamp}, {len(self.strokes)} strokes'
