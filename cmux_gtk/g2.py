"""G2 (curvature-continuous) rounded corners, which CSS cannot draw.

A CSS `border-radius` corner is a circular arc: its curvature jumps from 0 on the straight edge to 1/r on the arc,
which is only G1. A superellipse corner (|x|^n + |y|^n = 1 with n > 2) leaves each edge with zero curvature and
changes it continuously, like the smooth corners of macOS and Figma.

`G2Bin` draws its child clipped to that outline, so the child's CSS background (with `border-radius: 0`) takes the
shape, and strokes a border along the same outline; a CSS border would be cut off at the corners.
"""
import math

from gi.repository import Adw, Gdk, Gsk

EXPONENT = 4  # the superellipse power: 2 is a circle, higher is squarer
# Corner length per CSS radius: a circular corner of radius r and a G2 corner of 1.84 r are equally far from the box
# corner at 45 degrees (0.414 r against 0.225 * 1.84 r), so a G2 card keeps the same amount of rounding.
SCALE = 1.84
STEPS = 16  # segments per corner; at the radii used here (up to ~20 px) the polygon is finer than a pixel


def corner(steps=STEPS, n=EXPONENT):
    """The unit top-left corner, from the left edge (0, 1) to the top edge (1, 0), the box corner at (0, 0)."""
    return [(1 - math.cos(t) ** (2 / n), 1 - math.sin(t) ** (2 / n))
            for t in (math.pi / 2 * i / steps for i in range(steps + 1))]


def outline(width, height, radius, steps=STEPS):
    """Points of a width x height G2 rounded rectangle, clockwise from the top-left corner."""
    e = max(0.0, min(radius * SCALE, width / 2, height / 2))
    unit = [(x * e, y * e) for x, y in corner(steps)]
    return (unit
            + [(width - x, y) for x, y in reversed(unit)]
            + [(width - x, height - y) for x, y in unit]
            + [(x, height - y) for x, y in reversed(unit)])


def path(width, height, radius, inset=0.0):
    builder = Gsk.PathBuilder.new()
    points = outline(width - 2 * inset, height - 2 * inset, radius)
    builder.move_to(points[0][0] + inset, points[0][1] + inset)
    for x, y in points[1:]:
        builder.line_to(x + inset, y + inset)
    builder.close()
    return builder.to_path()


def rgba(spec):
    color = Gdk.RGBA()
    color.parse(spec)
    return color


class G2Bin(Adw.Bin):
    """A child clipped to a G2 rounded rectangle of `radius`, with the border `border()` returns: None, or
    (Gdk.RGBA, width, dash pattern or None)."""

    def __init__(self, child, radius, border=None, **kwargs):
        super().__init__(child=child, **kwargs)
        self.radius, self.border = radius, border or (lambda: None)

    def do_snapshot(self, snapshot):
        child, width, height = self.get_child(), self.get_width(), self.get_height()
        if child is None or width <= 0 or height <= 0:
            return
        snapshot.push_fill(path(width, height, self.radius), Gsk.FillRule.WINDING)
        self.snapshot_child(child, snapshot)
        snapshot.pop()
        border = self.border()
        if border:
            color, line, dash = border
            stroke = Gsk.Stroke.new(line)
            if dash:
                stroke.set_dash(dash)
            # inset by half the line, so the whole border sits inside the shape, as a CSS border does
            snapshot.append_stroke(path(width, height, self.radius, line / 2), stroke, color)
