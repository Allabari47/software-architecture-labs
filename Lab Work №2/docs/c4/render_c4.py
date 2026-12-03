"""Экспорт двух диаграмм с ручным размещением стрелок и подписей.
Запуск из любой папки: python render_c4.py /путь/к/plantuml.jar
Нужны Java, Graphviz и Inkscape. Исходники читаются рядом со скриптом.
"""
from pathlib import Path
import math
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

SVG = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG)
ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")


def card(root, name):
    """Границы прямоугольной карточки или цилиндра из C4-PlantUML."""
    shape = root.find(f".//*[@id='entity_{name}']")[0]
    if shape.tag == f"{{{SVG}}}rect":
        x, y, w, h = (float(shape.get(k)) for k in ("x", "y", "width", "height"))
        return x, y, x + w, y + h
    points = re.findall(r"(-?[\d.]+),(-?[\d.]+)", shape.get("d"))
    xs, ys = zip(*[(float(x), float(y)) for x, y in points])
    return min(xs), min(ys), max(xs), max(ys)


def centre_x(bounds):
    return (bounds[0] + bounds[2]) / 2


def link(root, key):
    return root.find(f".//*[@id='link_{key}']")


def move_text(group, dx, dy):
    for text in group.findall("{*}text"):
        text.set("x", str(float(text.get("x")) + dx))
        text.set("y", str(float(text.get("y")) + dy))


def place_label(group, x, y, align="center"):
    words = [t for t in group.findall("{*}text") if (t.text or "").strip()]
    left = min(float(t.get("x")) for t in words)
    right = max(float(t.get("x")) + float(t.get("textLength")) for t in words)
    top = min(float(t.get("y")) - float(t.get("font-size")) * .8 for t in words)
    bottom = max(float(t.get("y")) + float(t.get("font-size")) * .2 for t in words)
    anchor = {"left": left, "center": (left + right) / 2, "right": right}[align]
    move_text(group, x - anchor, y - (top + bottom) / 2)


def xy(point):
    return f"{point[0]:.3f},{point[1]:.3f}"


def arrow(group, start, end, controls=None, *, quarter_arc=False):
    """Наконечник C4 направлен по касательной к последнему участку."""
    path = group.find("{*}path")
    if controls:
        first, last = controls
        path.set("d", f"M{xy(start)} C{xy(first)} {xy(last)} {xy(end)}")
    elif quarter_arc:
        # Четверть эллипса выходит из боковой грани горизонтально и входит в хранилище снизу.
        rx, ry = abs(end[0] - start[0]), start[1] - end[1]
        sweep = int(end[0] < start[0])
        path.set("d", f"M{xy(start)} A{rx:.3f},{ry:.3f} 0 0,{sweep} {xy(end)}")
        last = (end[0], start[1])
    else:
        last = start
        path.set("d", f"M{xy(start)} L{xy(end)}")
    dx, dy = end[0] - last[0], end[1] - last[1]
    length = math.hypot(dx, dy)
    ux, uy = dx / length, dy / length
    base = (end[0] - 11 * ux, end[1] - 11 * uy)
    left = (base[0] - 4.125 * uy, base[1] + 4.125 * ux)
    right = (base[0] + 4.125 * uy, base[1] - 4.125 * ux)
    group.find("{*}polygon").set("points", " ".join(map(xy, [end, left, right, end])))


def layout_containers(root):
    web = card(root, "web")
    backend_x = centre_x(card(root, "backend"))
    ml_x = centre_x(card(root, "ml"))
    axis = (backend_x + ml_x) / 2
    train = card(root, "train")
    researcher = card(root, "researcher")
    for name, x in [("db", backend_x), ("archive", ml_x), ("train", axis), ("researcher", axis)]:
        dx = x - centre_x(card(root, name))
        root.find(f".//*[@id='entity_{name}']").set("transform", f"translate({dx:.3f} 0)")

    # Верхние связи идут вертикально, нижние выходят из боковых граней подготовки моделей.
    for sign, x, source, store in [(-1, backend_x, "backend", "db"), (1, ml_x, "ml", "archive")]:
        box = card(root, store)
        start_y, end_y = card(root, source)[3], box[1]
        group = link(root, f"{source}_{store}")
        arrow(group, (x, start_y), (x, end_y))
        place_label(group, x - sign * 18, (start_y + end_y) / 2,
                    "left" if sign < 0 else "right")

        start = (axis + sign * (train[2] - train[0]) / 2,
                 train[1] + .18 * (train[3] - train[1]))
        end = (x, box[3])
        group = link(root, f"{store}_train")
        arrow(group, start, end, quarter_arc=True)
        place_label(group, x - sign * 64, (start[1] + end[1]) / 2,
                    "left" if sign < 0 else "right")

    cli = link(root, "train_researcher")
    arrow(cli, (axis, researcher[1]), (axis, train[3]))
    place_label(cli, axis + 18, (train[3] + researcher[1]) / 2, "left")

    # Касательная в начале горизонтальна, поэтому линия выходит из левой грани.
    https = link(root, "web_researcher")
    left = axis - (researcher[2] - researcher[0]) / 2
    middle = (researcher[1] + researcher[3]) / 2
    web_x = centre_x(web)
    arrow(https, (left, middle), (web_x, web[3]), [
        (left - .64 * (left - web_x), middle), (web_x, (middle + web[3]) / 2),
    ])
    # Середина кривой Безье при t = 0.5.
    label_x = web_x + .26 * (left - web_x) + 32
    label_y = middle + .3125 * (web[3] - middle)
    place_label(https, label_x, label_y, "left")


def layout_ml(root):
    # Исходные пути и наконечники сохраняются. Смещения даны в координатах SVG.
    for name, dx, dy in [("archive_loader", 14, 0), ("detector_service", 14, 0),
                         ("attention_result", 1, -22), ("api_service", 7, 0)]:
        move_text(link(root, name), dx, dy)


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Использование: python render_c4.py путь/к/plantuml.jar")
    jar = Path(sys.argv[1]).resolve(strict=True)
    directory = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as work:
        for name, layout in [("02-containers", layout_containers), ("04-ml-service", layout_ml)]:
            source = directory / (name + ".puml")
            subprocess.run(["java", "-Djava.awt.headless=true", "-jar", str(jar),
                            "-charset", "UTF-8", "-tsvg", "-o", work, str(source)], check=True)
            svg = Path(work) / (name + ".svg")
            tree = ET.parse(svg)
            layout(tree.getroot())
            tree.write(svg, encoding="utf-8", xml_declaration=True)
            png = Path(work) / (name + ".png")
            subprocess.run(["inkscape", str(svg), "--export-background=white",
                            "--export-background-opacity=1", f"--export-filename={png}"], check=True)
            (directory / png.name).write_bytes(png.read_bytes())


if __name__ == "__main__":
    main()
