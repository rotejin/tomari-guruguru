"""自分のキャラを作る道具（tools/slice_character_sheets.py）の検査。

    python -B -m unittest discover -s tests -p "test_*.py"

標準ライブラリだけで動き、ffmpeg は要らない（ffmpeg を呼ぶ所は、呼び出しの中身だけを見る）。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True  # tools/ に __pycache__ を作らない

TOOL = Path(__file__).resolve().parent.parent / "tools" / "slice_character_sheets.py"
spec = importlib.util.spec_from_file_location("slice_character_sheets", TOOL)
slicer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = slicer  # dataclass が、この名前でモジュールを探すため
spec.loader.exec_module(slicer)


class EncodeImageTest(unittest.TestCase):
    """WebP は既定で非可逆（--quality を使う）。--lossless の時だけ可逆。"""

    def encode(self, **kwargs) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(slicer, "run") as run:
            slicer.encode_image(b"\0" * 16, Path(tmp) / "out" / "r0c0.webp", 2, "webp", **kwargs)
            self.assertEqual(run.call_count, 1)
            return run.call_args.args[0]

    def test_webp_is_lossy_with_the_quality_by_default(self) -> None:
        cmd = self.encode(quality=85)
        self.assertEqual(cmd[cmd.index("-lossless") + 1], "0")
        self.assertEqual(cmd[cmd.index("-quality") + 1], "85")

    def test_webp_is_lossless_only_when_asked(self) -> None:
        cmd = self.encode(quality=85, lossless=True)
        self.assertEqual(cmd[cmd.index("-lossless") + 1], "1")
        self.assertNotIn("-quality", cmd)

    def test_png_does_not_use_webp_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(slicer, "run") as run:
            slicer.encode_image(b"\0" * 16, Path(tmp) / "r0c0.png", 2, "png", 92)
            cmd = run.call_args.args[0]
        self.assertNotIn("-lossless", cmd)
        self.assertNotIn("-quality", cmd)


class RunTest(unittest.TestCase):
    """ffmpeg・ffprobe が失敗した時は、その理由（stderr）を出す。"""

    def test_failure_shows_what_the_program_said(self) -> None:
        cmd = [sys.executable, "-c", "import sys; sys.stderr.write('Invalid data found'); sys.exit(3)"]
        with self.assertRaises(slicer.ToolError) as caught:
            slicer.run(cmd)
        self.assertIn("Invalid data found", str(caught.exception))
        self.assertIn("exit code 3", str(caught.exception))

    def test_missing_program_is_explained(self) -> None:
        with self.assertRaises(slicer.ToolError) as caught:
            slicer.run(["no-such-program-for-slice-test"])
        self.assertIn("not found", str(caught.exception))

    def test_success_returns_stdout(self) -> None:
        out = slicer.run([sys.executable, "-c", "import sys; sys.stdout.write('4500x4500')"])
        self.assertEqual(out, b"4500x4500")


class FindSourceTest(unittest.TestCase):
    def folder(self, *names: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in names:
            (Path(tmp.name) / name).write_bytes(b"")
        return Path(tmp.name)

    def test_usual_name(self) -> None:
        src = self.folder("A_目開け_口とじ.png", "B_目開け_口中間.png")
        self.assertEqual(slicer.find_source(src, "A").name, "A_目開け_口とじ.png")

    def test_short_names_still_work(self) -> None:
        src = self.folder("A.png", "B-目開け.png")
        self.assertEqual(slicer.find_source(src, "A").name, "A.png")
        self.assertEqual(slicer.find_source(src, "B").name, "B-目開け.png")

    def test_other_files_that_only_start_with_the_letter_are_not_used(self) -> None:
        src = self.folder("ABC.png", "A2.png", "BG.png")
        for sheet in ("A", "B"):
            with self.subTest(sheet=sheet), self.assertRaises(slicer.ToolError) as caught:
                slicer.find_source(src, sheet)
            self.assertIn("was not found", str(caught.exception))

    def test_two_candidates_stop_instead_of_picking_one(self) -> None:
        src = self.folder("A_目開け_口とじ.png", "A_目開け_口とじ_old.png")
        with self.assertRaises(slicer.ToolError) as caught:
            slicer.find_source(src, "A")
        self.assertIn("A_目開け_口とじ_old.png", str(caught.exception))

    def test_long_and_short_names_together_stop(self) -> None:
        # 前は "A_" で始まる物があると、A.png・A-….png を見ずに、"A_" の方を黙って使っていた
        for other in ("A.png", "A-新.png"):
            with self.subTest(other=other):
                src = self.folder("A_目開け_口とじ.png", other)
                with self.assertRaises(slicer.ToolError) as caught:
                    slicer.find_source(src, "A")
                self.assertIn(other, str(caught.exception))
                self.assertIn("A_目開け_口とじ.png", str(caught.exception))


class CopyUnlessSameTest(unittest.TestCase):
    def test_copy_onto_itself_is_skipped(self) -> None:
        # --source と --uploads-out が同じフォルダの時（Windows では PermissionError で止まっていた）
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "A_目開け_口とじ.png"
            path.write_bytes(b"sheet")
            slicer.copy_unless_same(path, Path(tmp) / "." / path.name)
            self.assertEqual(path.read_bytes(), b"sheet")

    def test_other_destination_is_copied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "A_目開け_口とじ.png"
            src.write_bytes(b"sheet")
            dst = Path(tmp) / "sheets" / "A.png"
            dst.parent.mkdir()
            slicer.copy_unless_same(src, dst)
            self.assertEqual(dst.read_bytes(), b"sheet")


class MainArgumentsTest(unittest.TestCase):
    def setUp(self) -> None:
        # 出力先は全部、一時フォルダの中に向ける（止まらなかった時に、リポジトリの中に作らないため）
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.outs = [self.tmp / "sheets", self.tmp / "uploads", self.tmp / "slices"]

    def call_main(self, *args: str) -> None:
        argv = ["slice_character_sheets.py", "--source", str(self.tmp),
                "--sheets-out", str(self.outs[0]), "--uploads-out", str(self.outs[1]),
                "--slices-out", str(self.outs[2]), *args]
        with mock.patch.object(sys, "argv", argv):
            slicer.main()

    def test_missing_ffmpeg_stops_before_doing_anything(self) -> None:
        with mock.patch.object(slicer.shutil, "which", return_value=None), \
                mock.patch("sys.stderr"), \
                self.assertRaises(SystemExit) as caught:
            self.call_main()
        self.assertEqual(caught.exception.code, 1)
        self.assertFalse(any(out.exists() for out in self.outs))

    def test_quality_out_of_range_is_refused(self) -> None:
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as caught:
            self.call_main("--quality", "101")
        self.assertEqual(caught.exception.code, 2)
        self.assertFalse(any(out.exists() for out in self.outs))


# ── 速くした走査が、前と同じ結果になるか ─────────────────────────────────────
# 前（画素ごとに Python で見ていた時）の実装を、そのまま写して比べる。

def _old_alpha_runs_for_row(data, width, y, alpha_threshold, remove_gray_residue,
                            gray_alpha_max, gray_min, gray_max, gray_delta):
    row_start = y * width * 4
    runs = []

    def is_foreground(x_pos):
        idx = row_start + x_pos * 4
        alpha = data[idx + 3]
        if alpha <= alpha_threshold:
            return False
        if remove_gray_residue and alpha <= gray_alpha_max:
            r, g, b = data[idx], data[idx + 1], data[idx + 2]
            if max(r, g, b) - min(r, g, b) <= gray_delta and gray_min <= (r + g + b) // 3 <= gray_max:
                return False
        return True

    x = 0
    while x < width:
        while x < width and not is_foreground(x):
            x += 1
        if x >= width:
            break
        start = x
        while x < width and is_foreground(x):
            x += 1
        runs.append((start, x - 1))
    return runs


def _old_cell_bbox(data, sheet_w, row, col, cell, alpha_threshold, y_start, y_end):
    x0, y0 = col * cell, row * cell
    min_x = min_y = cell
    max_x = max_y = -1
    for y in range(y_start, y_end + 1):
        base = ((y0 + y) * sheet_w + x0) * 4
        for x in range(cell):
            if data[base + x * 4 + 3] > alpha_threshold:
                min_x, min_y = min(min_x, x), min(min_y, y)
                max_x, max_y = max(max_x, x), max(max_y, y)
    if max_x < 0:
        raise ValueError(f"empty cell row={row} col={col}")
    return min_x, min_y, max_x, max_y


def _old_active_row_range(data, sheet_w, row, col, cell, alpha_threshold, row_threshold, row_margin):
    x0, y0 = col * cell, row * cell
    counts = []
    for y in range(cell):
        base = ((y0 + y) * sheet_w + x0) * 4
        counts.append(sum(1 for x in range(cell) if data[base + x * 4 + 3] > alpha_threshold))
    clusters, start, total = [], None, 0
    for i, count in enumerate(counts):
        if count >= row_threshold:
            if start is None:
                start, total = i, 0
            total += count
        elif start is not None:
            clusters.append((start, i - 1, total))
            start, total = None, 0
    if start is not None:
        clusters.append((start, cell - 1, total))
    if not clusters:
        non_empty = [i for i, count in enumerate(counts) if count > 0]
        if not non_empty:
            raise ValueError(f"empty cell row={row} col={col}")
        return max(0, non_empty[0] - row_margin), min(cell - 1, non_empty[-1] + row_margin)
    y_start, y_end, _ = max(clusters, key=lambda item: item[2])
    return max(0, y_start - row_margin), min(cell - 1, y_end + row_margin)


def _old_compose_cell(data, sheet_w, row, col, cell, canvas_size, anchor_x, anchor_y,
                      alpha_threshold, row_threshold, row_margin):
    active_y0, active_y1 = _old_active_row_range(
        data, sheet_w, row, col, cell, alpha_threshold, row_threshold, row_margin)
    min_x, _min_y, max_x, max_y = _old_cell_bbox(
        data, sheet_w, row, col, cell, alpha_threshold, active_y0, active_y1)
    dst_x = round(anchor_x - (min_x + max_x) / 2)
    dst_y = anchor_y - max_y
    canvas = bytearray(canvas_size * canvas_size * 4)
    src_x0, src_y0 = col * cell, row * cell
    copy_x0 = max(0, -dst_x)
    copy_y0 = max(active_y0, -dst_y)
    copy_x1 = min(cell, canvas_size - dst_x)
    copy_y1 = min(active_y1 + 1, canvas_size - dst_y)
    for y in range(copy_y0, copy_y1):
        src_base = ((src_y0 + y) * sheet_w + src_x0 + copy_x0) * 4
        dst_base = ((dst_y + y) * canvas_size + dst_x + copy_x0) * 4
        for x in range(copy_x0, copy_x1):
            src_i = src_base + (x - copy_x0) * 4
            if data[src_i + 3] > alpha_threshold:
                dst_i = dst_base + (x - copy_x0) * 4
                canvas[dst_i: dst_i + 4] = data[src_i: src_i + 4]
    return bytes(canvas), (dst_x, dst_y)


def _random_rgba(rng, n_pixels):
    """透明・不透明・半透明の灰色・半透明の色が混ざった画素を作る。"""
    out = bytearray()
    for _ in range(n_pixels):
        kind = rng.random()
        if kind < 0.35:
            out += bytes((rng.randrange(256), rng.randrange(256), rng.randrange(256), 0))
        elif kind < 0.6:
            out += bytes((rng.randrange(256), rng.randrange(256), rng.randrange(256), 255))
        elif kind < 0.85:
            v = rng.randrange(70, 225)
            out += bytes((v, min(255, v + rng.randrange(0, 20)), v, rng.randrange(1, 255)))
        else:
            out += bytes((rng.randrange(256), rng.randrange(256), rng.randrange(256), rng.randrange(1, 255)))
    return bytes(out)


def _outcome(fn, *args):
    try:
        return fn(*args)
    except ValueError as exc:
        return ("ValueError", str(exc))


class FastScanTest(unittest.TestCase):
    """画素の走査を速くした（bytes.translate と find）物が、前と同じ結果になる。"""

    def test_row_runs_are_the_same_as_before(self) -> None:
        import random
        rng = random.Random(20261128)
        width, height = 97, 40
        data = _random_rgba(rng, width * height)
        settings = [
            (64, True, 220, 90, 205, 14),   # 既定
            (64, False, 220, 90, 205, 14),  # --no-remove-gray-residue
            (0, True, 254, 0, 255, 255),    # 端の値
            (200, True, 150, 90, 205, 14),  # gray_alpha_max がしきい値より小さい
            (32, True, 255, 50, 230, 30),
        ]
        for setting in settings:
            for y in range(height):
                with self.subTest(setting=setting, y=y):
                    self.assertEqual(slicer.alpha_runs_for_row(data, width, y, *setting),
                                     _old_alpha_runs_for_row(data, width, y, *setting))

    def test_grid_cell_helpers_are_the_same_as_before(self) -> None:
        import random
        rng = random.Random(7)
        cell = 13
        sheet_w = cell * 5
        # ところどころ空のセルも作る
        data = bytearray(_random_rgba(rng, sheet_w * sheet_w))
        for y in range(cell, 2 * cell):
            for x in range(cell, 2 * cell):
                data[(y * sheet_w + x) * 4 + 3] = 0
        data = bytes(data)
        for threshold in (0, 64, 200, 254):
            for row, col in ((0, 0), (1, 1), (2, 3), (4, 4)):
                with self.subTest(threshold=threshold, cell=(row, col)):
                    for y_range in ((0, cell - 1), (3, 7)):
                        self.assertEqual(
                            _outcome(slicer.cell_bbox, data, sheet_w, row, col, cell, threshold, *y_range),
                            _outcome(_old_cell_bbox, data, sheet_w, row, col, cell, threshold, *y_range))
                    for row_threshold, margin in ((2, 1), (9, 0), (14, 3)):
                        self.assertEqual(
                            _outcome(slicer.active_row_range, data, sheet_w, row, col, cell, threshold, row_threshold, margin),
                            _outcome(_old_active_row_range, data, sheet_w, row, col, cell, threshold, row_threshold, margin))
                    for canvas, ax, ay in ((20, 10, 15), (8, 4, 6), (20, -3, 30), (20, 25, -2)):
                        self.assertEqual(
                            _outcome(slicer.compose_cell, data, sheet_w, row, col, cell, canvas, ax, ay, threshold, 2, 1),
                            _outcome(_old_compose_cell, data, sheet_w, row, col, cell, canvas, ax, ay, threshold, 2, 1))


class ReplaceFileTest(unittest.TestCase):
    """Windows で、置き換える先をほかのプログラムが少しの間開いていても、待って置き換える。"""

    def test_a_briefly_locked_file_is_replaced_after_a_short_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "a.part", Path(tmp) / "a"
            src.write_bytes(b"new")
            dst.write_bytes(b"old")
            real_replace = os.replace
            calls = []

            def locked_twice(a, b):
                calls.append(a)
                if len(calls) <= 2:
                    raise PermissionError(13, "locked (test)")
                real_replace(a, b)

            with mock.patch.object(slicer.os, "replace", side_effect=locked_twice),                     mock.patch.object(slicer.time, "sleep") as sleep:
                slicer.replace_file(src, dst)
            self.assertEqual(dst.read_bytes(), b"new")
            self.assertEqual((len(calls), sleep.call_count), (3, 2))

    def test_a_file_that_stays_locked_raises(self) -> None:
        with mock.patch.object(slicer.os, "replace", side_effect=PermissionError(13, "locked")),                 mock.patch.object(slicer.time, "sleep"):
            with self.assertRaises(PermissionError):
                slicer.replace_file(Path("a"), Path("b"))


# ── 既定の方式（シート全体の連結成分）─────────────────────────────────────────

CELL = 8  # 1 コマ 8px の小さな人工シート（本物は 900px）
SIDE = CELL * 5
INK = (200, 60, 40)


def sheet_rgba(empty=(), tall=(), extra=()):
    """5×5 の人工シート。各コマの下の方（x=3〜4, y=4〜6）に、幅 2・高さ 3 のキャラを置く。
    empty: キャラを置かないコマ。tall: 高さ 7 のキャラ（y=0〜6）。extra: 左上に離れた小物（2 画素）。"""
    buf = bytearray(SIDE * SIDE * 4)

    def put(x, y):
        buf[(y * SIDE + x) * 4:(y * SIDE + x) * 4 + 4] = bytes((*INK, 255))

    for r in range(5):
        for c in range(5):
            if (r, c) in empty:
                continue
            for y in range(r * CELL + (0 if (r, c) in tall else 4), r * CELL + 7):
                put(c * CELL + 3, y)
                put(c * CELL + 4, y)
            if (r, c) in extra:
                put(c * CELL, r * CELL)
                put(c * CELL + 1, r * CELL)
    return bytes(buf)


def components_of(data):
    comps = slicer.components_from_sheet(data, SIDE, SIDE, 64, True, 220, 90, 205, 14)
    return comps, slicer.assign_components_to_cells(comps, CELL, 2)


def opaque_box(canvas, size):
    """キャンバスの、色のある画素の外枠（x0, y0, x1, y1）と数。"""
    points = [((i // 4) % size, (i // 4) // size) for i in range(3, len(canvas), 4) if canvas[i]]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys), len(points)


class ComponentModeTest(unittest.TestCase):
    """既定の方式: シート全体の連結成分 → コマに割り当て → 足元と中心をそろえて置く。"""

    def test_pixels_touching_at_a_corner_are_one_part(self) -> None:
        # 斜めに接する画素はつながっている（8 近傍）。1 列あいていれば、別の部品
        w, h = 6, 3
        data = bytearray(w * h * 4)
        for x, y in ((1, 0), (2, 1), (5, 1), (5, 2)):
            data[(y * w + x) * 4:(y * w + x) * 4 + 4] = bytes((*INK, 255))
        comps = slicer.components_from_sheet(bytes(data), w, h, 64, True, 220, 90, 205, 14)
        boxes = sorted((c.min_x, c.min_y, c.max_x, c.max_y, c.area) for c in comps.values())
        self.assertEqual(boxes, [(1, 0, 2, 1, 2), (5, 1, 5, 2, 2)])

    def test_each_character_goes_to_the_cell_its_center_is_in(self) -> None:
        data = bytearray(sheet_rgba())
        # --min-component-area より小さいゴミ（1 画素）は、どのコマにも入れない
        data[(7 * SIDE + 0) * 4:(7 * SIDE + 0) * 4 + 4] = bytes((*INK, 255))
        comps, cells = components_of(bytes(data))
        self.assertEqual(len(comps), 26)
        for (r, c), ids in cells.items():
            with self.subTest(cell=(r, c)):
                self.assertEqual(len(ids), 1)
                comp = comps[ids[0]]
                self.assertEqual((comp.min_x, comp.min_y, comp.area), (c * CELL + 3, r * CELL + 4, 6))

    def test_a_center_on_a_cell_border_goes_to_the_right_and_lower_cell(self) -> None:
        # 前は round() の偶数への丸めで、境目ごとに寄る向きが変わっていた（x=8・24 は左、x=16・32 は右）
        comps = {}
        for i, center in enumerate((8, 16, 24, 32)):
            comps[i] = slicer.Component()
            comps[i].add_run(center, center - 2, center + 2)  # 中心が (center, center)
        cells = slicer.assign_components_to_cells(comps, CELL, 1)
        placed = {i: cell for cell, ids in cells.items() for i in ids}
        self.assertEqual(placed, {0: (1, 1), 1: (2, 2), 2: (3, 3), 3: (4, 4)})

    def test_the_feet_go_on_anchor_y_and_the_center_on_anchor_x(self) -> None:
        data = sheet_rgba()
        comps, cells = components_of(data)
        canvas, offset, bbox, area = slicer.compose_cell_from_components(
            data, SIDE, comps, cells[(2, 3)], 12, 6, 8)
        x0, y0, x1, y1, n = opaque_box(canvas, 12)
        self.assertEqual(bbox, (3 * CELL + 3, 2 * CELL + 4, 3 * CELL + 4, 2 * CELL + 6))
        self.assertEqual((y1, y1 - y0 + 1, n), (8, 3, area), "足元が anchor_y・形はそのまま")
        self.assertLessEqual(abs((x0 + x1) / 2 - 6), 0.5, "中心が anchor_x（丸めの 0.5 まで）")
        self.assertEqual(canvas[(y1 * 12 + x0) * 4:(y1 * 12 + x0) * 4 + 4], bytes((*INK, 255)))
        self.assertEqual(slicer.clipped_pixels(comps, cells[(2, 3)], offset, 12), 0)
        self.assertEqual(slicer.clipped_sides(bbox, offset, 12), [])

    def test_parts_of_one_cell_are_placed_together(self) -> None:
        data = sheet_rgba(extra=[(1, 1)])
        comps, cells = components_of(data)
        self.assertEqual(len(cells[(1, 1)]), 2)
        canvas, _offset, _bbox, area = slicer.compose_cell_from_components(
            data, SIDE, comps, cells[(1, 1)], 12, 6, 8)
        x0, y0, x1, y1, n = opaque_box(canvas, 12)
        self.assertEqual((n, area), (8, 8), "キャラ（6 画素）と小物（2 画素）の両方")
        self.assertEqual((y1, y1 - y0 + 1), (8, 7), "小物の上から、キャラの足元まで")

    def test_a_character_taller_than_the_room_above_the_feet_is_counted_as_cut_off(self) -> None:
        data = sheet_rgba(tall=[(2, 2)])
        comps, cells = components_of(data)
        ids = cells[(2, 2)]
        canvas, offset, bbox, area = slicer.compose_cell_from_components(data, SIDE, comps, ids, 12, 6, 5)
        # 高さ 7 のキャラを足元 y=5 に置くと、上の 1 行（2 画素）がキャンバスの外に出る
        self.assertEqual((area, opaque_box(canvas, 12)[4]), (14, 12))
        self.assertEqual(slicer.clipped_pixels(comps, ids, offset, 12), 2)
        self.assertEqual(slicer.clipped_sides(bbox, offset, 12), ["top"])


class MainRunTest(unittest.TestCase):
    """main() を通しで動かす（ffmpeg・ffprobe の代わりに偽物を使い、画像の中身は作った時の印にする）。
    1 コマ 8px の人工シート、キャンバス 12px、足元 y=5（高さ 6 までのキャラなら切れない）。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.src = self.tmp / "src"
        self.src.mkdir()
        for sheet in slicer.SHEET_NAMES:
            (self.src / f"{sheet}_x.png").write_bytes(f"sheet {sheet}".encode())
        self.slices = self.tmp / "slices"
        self.work = self.tmp / "work"
        self.sheets = {sheet: sheet_rgba() for sheet in slicer.SHEET_NAMES}
        self.encoded = []  # 偽の ffmpeg が書いた画像
        self.fail_after = None  # この枚数を書いた後は、偽の ffmpeg が失敗する
        self.interrupt_after = None  # この枚数を書いた後は、書いている途中で Ctrl+C
        for patch in (
            mock.patch.object(slicer.shutil, "which", return_value="ffmpeg"),
            mock.patch.object(slicer, "probe_size", return_value=(SIDE, SIDE)),
            mock.patch.object(slicer, "decode_rgba",
                              side_effect=lambda path, target_size=None: self.sheets[path.name[0]]),
            mock.patch.object(slicer, "encode_image", side_effect=self.fake_encode),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def fake_encode(self, raw, out_path, canvas, image_format, quality, lossless=False):
        if self.fail_after is not None and len(self.encoded) >= self.fail_after:
            raise slicer.ToolError("ffmpeg failed (test)")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if self.interrupt_after is not None and len(self.encoded) >= self.interrupt_after:
            out_path.write_bytes(b"ne")  # 書きかけ
            raise KeyboardInterrupt
        out_path.write_bytes(b"new")
        self.encoded.append(out_path)

    def run_main(self, *extra: str) -> str:
        argv = ["slice_character_sheets.py", "--source", str(self.src),
                "--sheets-out", str(self.tmp / "sheets"), "--uploads-out", str(self.tmp / "uploads"),
                "--slices-out", str(self.slices), "--work-dir", str(self.work),
                "--cell", str(CELL), "--canvas", "12", "--anchor-x", "6", "--anchor-y", "5",
                "--min-component-area", "2", *extra]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
            slicer.main()
        return out.getvalue()

    def fails(self, *extra: str) -> str:
        with self.assertRaises(slicer.ToolError) as caught:
            self.run_main(*extra)
        return str(caught.exception)

    def put_frames_in_use(self) -> None:
        for key in slicer.all_frame_keys():
            path = self.slices / f"{key}.webp"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"in use")

    def frames_in_use(self) -> set[bytes]:
        return {path.read_bytes() for path in self.slices.rglob("*.webp")}

    def test_all_frames_are_replaced_and_the_work_folder_is_removed(self) -> None:
        self.put_frames_in_use()
        out = self.run_main()
        self.assertEqual(len(self.encoded), 150)
        self.assertEqual(len(list(self.slices.rglob("*.webp"))), 150)
        self.assertEqual(self.frames_in_use(), {b"new"})
        self.assertFalse(self.work.exists())
        self.assertTrue((self.tmp / "sheets" / "F.png").exists())
        self.assertIn("Replaced the 150 frames", out)

    def test_a_missing_sheet_stops_before_anything_is_written(self) -> None:
        # 前は、A の 25 枚を入れ替えてから、B が無いことに気付いて止まっていた
        self.put_frames_in_use()
        (self.src / "B_x.png").unlink()
        self.assertIn("B sheet PNG was not found", self.fails())
        self.assertEqual(self.encoded, [])
        self.assertEqual(self.frames_in_use(), {b"in use"})
        self.assertFalse(self.work.exists())
        self.assertFalse((self.tmp / "sheets").exists())

    def test_an_empty_cell_stops_without_replacing_anything(self) -> None:
        # 前は、A の 25 枚と B の空のコマの前までを入れ替えてから、トレースバックで止まっていた
        self.put_frames_in_use()
        self.sheets["B"] = sheet_rgba(empty=[(2, 2)])
        self.assertIn("r2c2 of the B sheet", self.fails())
        self.assertEqual(self.frames_in_use(), {b"in use"})

    def test_a_failed_frame_keeps_the_frames_in_use_and_resume_makes_only_the_rest(self) -> None:
        self.put_frames_in_use()
        self.fail_after = 30  # A の 25 枚と B の 5 枚を書いた後で、ffmpeg が失敗する
        self.assertIn("ffmpeg failed", self.fails())
        self.assertEqual(self.frames_in_use(), {b"in use"})
        self.fail_after = None
        self.encoded.clear()
        self.run_main("--resume")
        self.assertEqual(len(self.encoded), 120)
        self.assertEqual(self.frames_in_use(), {b"new"})
        self.assertFalse(self.work.exists())

    def test_ctrl_c_while_writing_a_frame_keeps_the_frames_in_use(self) -> None:
        self.put_frames_in_use()
        self.interrupt_after = 30
        with self.assertRaises(KeyboardInterrupt):
            self.run_main()
        self.assertEqual(self.frames_in_use(), {b"in use"})
        self.assertTrue((self.work / "frames" / "B" / "r1c0.part.webp").exists(), "書きかけは別の名前")
        self.interrupt_after = None
        self.encoded.clear()
        self.run_main("--resume")
        self.assertEqual(len(self.encoded), 120)
        self.assertEqual(self.frames_in_use(), {b"new"})
        self.assertFalse(self.work.exists())

    def test_ctrl_c_while_replacing_can_be_finished_with_resume(self) -> None:
        # 入れ替え（150 枚を写す短い間）の途中で止めた時だけは、一部が入れ替わっている
        self.put_frames_in_use()
        real_install = slicer.install_file
        calls = []

        def stop_at_the_tenth(src, dst):
            calls.append(dst)
            if len(calls) == 10:
                raise KeyboardInterrupt
            real_install(src, dst)

        err = io.StringIO()
        with mock.patch.object(slicer, "install_file", side_effect=stop_at_the_tenth),                 contextlib.redirect_stderr(err), self.assertRaises(KeyboardInterrupt):
            self.run_main()
        self.assertIn("run again with --resume to finish replacing them", err.getvalue())
        self.assertEqual(self.frames_in_use(), {b"new", b"in use"})
        self.encoded.clear()
        self.run_main("--resume")
        self.assertEqual(self.encoded, [], "作り直さずに、入れ替えだけを終える")
        self.assertEqual(self.frames_in_use(), {b"new"})
        self.assertEqual(list(self.slices.rglob("*.part")), [])

    def test_the_simple_crop_mode_also_stops_on_an_empty_cell(self) -> None:
        self.put_frames_in_use()
        self.sheets["D"] = sheet_rgba(empty=[(4, 0)])
        self.assertIn("empty cell row=4 col=0 in the D sheet", self.fails("--no-component-mode"))
        self.assertEqual(self.frames_in_use(), {b"in use"})
        self.sheets["D"] = sheet_rgba()
        out = self.run_main("--no-component-mode")
        self.assertEqual((out.count("offset="), out.count("bbox=")), (150, 0), "外枠は数えないので出さない")
        self.assertEqual(self.frames_in_use(), {b"new"})

    def test_resume_makes_everything_again_when_a_setting_changed(self) -> None:
        # 前は、設定を変えても、前の設定で作った画像をそのまま使っていた
        self.fail_after = 30
        self.fails()
        self.fail_after = None
        self.encoded.clear()
        out = self.run_main("--resume", "--quality", "80")
        self.assertIn("settings (or this tool) changed", out)
        self.assertEqual(len(self.encoded), 150)

    def test_resume_makes_a_sheet_again_when_its_file_changed_even_if_it_looks_older(self) -> None:
        # 前は、ファイルの日時だけを見ていたので、中身が変わっても日時が古ければ前の画像を使った
        # （git の checkout で出力の日時は新しくなり、zip の展開やコピーでは元の古い日時が残る）
        self.fail_after = 30
        self.fails()
        source = self.src / "A_x.png"
        before = source.stat()
        source.write_bytes(b"another sheet A")
        os.utime(source, (before.st_atime, before.st_mtime - 86400))
        self.fail_after = None
        self.encoded.clear()
        out = self.run_main("--resume")
        self.assertIn("the A sheet is not the same file", out)
        self.assertEqual(len(self.encoded), 25 + 20 + 100)

    def test_a_cut_off_character_stops_until_allowed(self) -> None:
        # 前は、キャンバスからはみ出した所を、知らせずに切っていた（髪の上が切れる など）
        self.put_frames_in_use()
        self.sheets["A"] = sheet_rgba(tall=[(2, 2)])  # 高さ 7（足元の上には 6 まで）
        self.assertIn("A/r2c2 (2 px, top)", self.fails())
        self.assertEqual(self.frames_in_use(), {b"in use"})
        self.encoded.clear()
        self.assertIn("A/r2c2", self.fails("--resume"), "--allow-clipping が無ければ、続きからでも止まる")
        out = self.run_main("--resume", "--allow-clipping")
        self.assertEqual(self.encoded, [], "作り直さずに、作ってあった画像で入れ替える")
        self.assertIn("WARNING: part of the character does not fit", out)
        self.assertEqual(self.frames_in_use(), {b"new"})

    def test_cells_made_of_more_than_one_part_are_listed(self) -> None:
        self.sheets["C"] = sheet_rgba(extra=[(1, 1)])
        out = self.run_main("--anchor-y", "8")  # 小物を含めた高さ 7 が、切れずに入るように
        self.assertIn("WARNING: these frames are made of more than one part", out)
        self.assertIn("C/r1c1 (2 parts)", out)
        self.assertEqual(self.frames_in_use(), {b"new"})

    def test_parallel_jobs_print_every_frame_with_its_bbox(self) -> None:
        # 前は --jobs が 2 以上だと、1 枚ずつのログに bbox・area が出なかった
        out = self.run_main("--jobs", "3")
        self.assertEqual(out.count("bbox="), 150)
        self.assertEqual(self.frames_in_use(), {b"new"})

    def test_a_manifest_json_this_tool_did_not_make_is_not_overwritten(self) -> None:
        self.work.mkdir()
        other = self.work / "manifest.json"
        other.write_text('{"name": "another app"}', encoding="utf-8")
        self.assertIn("was not made by this tool", self.fails())
        self.assertEqual(other.read_text(encoding="utf-8"), '{"name": "another app"}')
        self.assertEqual(self.encoded, [])

    def test_the_work_folder_and_the_frames_in_use_must_not_be_inside_each_other(self) -> None:
        for work, slices in ((self.tmp, self.tmp / "slices"), (self.tmp / "slices" / "w", self.tmp / "slices")):
            with self.subTest(work=work, slices=slices):
                with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as caught:
                    self.run_main("--work-dir", str(work), "--slices-out", str(slices))
                self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.encoded, [])


if __name__ == "__main__":
    unittest.main()
