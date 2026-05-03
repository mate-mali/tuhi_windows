#!/usr/bin/env python3
#
# Plain-Python replacement for tuhi/export.py — no GObject dependency.
# Requires: svgwrite, pycairo
#

import svgwrite
from svgwrite import mm
import cairo


class ImageExportBase:
    """
    Base class for drawing exporters.  Accepts the JSON dict produced by
    Drawing.to_json() (after json.loads()), an orientation string and an
    output filename, then immediately converts on construction.
    """

    _output_scaling_factor = 1000
    _base_pen_width = 0.4
    _pen_pressure_width_factor = 0.2

    def __init__(self, json_data: dict, orientation: str, filename: str):
        self.json = json_data
        self.timestamp = json_data['timestamp']
        self.filename = filename
        self.orientation = orientation.lower()
        self._convert()

    @property
    def output_dimensions(self):
        dimensions = self.json['dimensions']
        if dimensions == [0, 0]:
            width, height = 100, 100
        else:
            width = dimensions[0] / self._output_scaling_factor
            height = dimensions[1] / self._output_scaling_factor

        if self.orientation in ('portrait', 'reverse-portrait'):
            return height, width
        return width, height

    @property
    def output_strokes(self):
        width, height = self.output_dimensions
        strokes = []

        for s in self.json['strokes']:
            points = []
            for p in s['points']:
                x, y = p['position']
                x /= self._output_scaling_factor
                y /= self._output_scaling_factor

                if self.orientation == 'reverse-portrait':
                    x, y = y, height - x
                elif self.orientation == 'portrait':
                    x, y = width - y, x
                elif self.orientation == 'reverse-landscape':
                    x, y = width - x, height - y

                delta = (p['pressure'] - 0x8000) / 0x8000
                stroke_width = self._base_pen_width + self._pen_pressure_width_factor * delta
                points.append((x, y, stroke_width))
            strokes.append(points)

        return strokes

    def _convert(self):
        raise NotImplementedError


class JsonSvg(ImageExportBase):

    _output_scaling_factor = 1000
    _base_pen_width = 0.4
    _pen_pressure_width_factor = 0.2
    _width_precision = 10   # rounding factor for stroke width

    def _convert(self):
        width, height = self.output_dimensions
        svg = svgwrite.Drawing(
            filename=self.filename,
            size=(width * mm, height * mm),
            viewBox=f'0 0 {width} {height}',
        )

        g = svgwrite.container.Group(id='layer0')
        for sk_num, stroke_points in enumerate(self.output_strokes):
            path = None
            prev_width = None
            for i, (x, y, stroke_width) in enumerate(stroke_points):
                if not x or not y:
                    continue
                # Reduce precision
                stroke_width = int(stroke_width * self._width_precision) / self._width_precision
                if prev_width != stroke_width:
                    if path:
                        g.add(path)
                    # Convert mm width to px at 96 dpi (SVG/CSS spec)
                    width_px = stroke_width * 0.26458
                    path = svg.path(
                        id=f'sk_{sk_num}_{i}',
                        style=f'fill:none;stroke:black;stroke-width:{width_px}',
                    )
                    prev_width = stroke_width
                    path.push('M', f'{x:.2f}', f'{y:.2f}')
                else:
                    path.push('L', f'{x:.2f}', f'{y:.2f}')
            if path:
                g.add(path)

        svg.add(g)
        svg.save()


class JsonPng(ImageExportBase):

    _output_scaling_factor = 100
    _base_pen_width = 3
    _pen_pressure_width_factor = 1

    def _convert(self):
        width, height = self.output_dimensions
        width, height = int(width), int(height)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        ctx = cairo.Context(surface)

        # Transparent background
        ctx.set_source_rgba(0, 0, 0, 0)
        ctx.paint()

        ctx.set_antialias(cairo.Antialias.DEFAULT)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_source_rgb(0, 0, 0)

        for stroke_points in self.output_strokes:
            for i, (x, y, stroke_width) in enumerate(stroke_points):
                ctx.set_line_width(stroke_width)
                if i == 0:
                    ctx.move_to(x, y)
                else:
                    ctx.line_to(x, y)
            ctx.stroke()

        surface.write_to_png(self.filename)
