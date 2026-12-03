from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path


SHEET_NAMES = {
    "A": "目開け_口とじ",
    "B": "目開け_口中間",
    "C": "目開け_口開け",
    "D": "目閉じ_口とじ",
    "E": "目閉じ_口中間",
    "F": "目閉じ_口開け",
}


class ToolError(Exception):
    """A failure to show as a short message instead of a traceback."""


def run(cmd: list[str], *, input_bytes: bytes | None = None) -> bytes:
    try:
        return subprocess.run(
            cmd,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
    except FileNotFoundError as exc:
        raise ToolError(
            f"{cmd[0]} was not found. Install FFmpeg and make sure {cmd[0]} is on PATH."
        ) from exc
    except subprocess.CalledProcessError as exc:
        # Show what ffmpeg / ffprobe said; "returned non-zero exit status 1" alone
        # does not tell why it failed.
        detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise ToolError(
            f"{cmd[0]} failed (exit code {exc.returncode}): {detail or '(no message)'}"
        ) from exc


_ASCII_ALNUM = re.compile(r"[A-Za-z0-9]")


def find_source(source_dir: Path, sheet: str) -> Path:
    # "A_目開け_口とじ.png"・"A.png"・"A-目開け.png" は、どれも A のシートとして数える。
    # A の次が英字か数字の物（"ABC.png"・"A2.png"）は、別のファイルなので数えない。
    # 形の違う候補もまとめて数える（前は "A_" で始まる物があると、A.png などを見ずに
    # そちらを黙って使い、古いファイルが残っていると、意図しない方を変換することがあった）。
    matches = sorted(
        path
        for path in source_dir.glob(f"{sheet}*.png")
        if not _ASCII_ALNUM.match(path.stem[len(sheet) : len(sheet) + 1])
    )
    if not matches:
        raise ToolError(f"{sheet} sheet PNG was not found in {source_dir}")
    if len(matches) > 1:
        names = ", ".join(path.name for path in matches)
        raise ToolError(
            f"more than one {sheet} sheet PNG was found in {source_dir}: {names}. "
            "Keep only one of them."
        )
    return matches[0]


def copy_unless_same(src: Path, dst: Path) -> None:
    # Copying a file onto itself fails (PermissionError on Windows, SameFileError
    # elsewhere), e.g. when --source and --uploads-out are the same folder.
    if dst.exists() and os.path.samefile(src, dst):
        return
    shutil.copy2(src, dst)


def probe_size(path: Path) -> tuple[int, int]:
    out = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(path),
        ]
    ).decode("utf-8", errors="replace").strip()
    w, h = out.split("x")
    return int(w), int(h)


def decode_rgba(path: Path, target_size: int | None = None) -> bytes:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
    ]
    if target_size is not None:
        # Fit the source inside the target square without distorting the aspect
        # ratio, then pad the remaining area with transparency.
        resize_filter = (
            f"scale={target_size}:{target_size}:"
            "force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={target_size}:{target_size}:(ow-iw)/2:(oh-ih)/2:color=black@0,"
            "format=rgba"
        )
        cmd += ["-vf", resize_filter]
    cmd += ["-f", "rawvideo", "-pix_fmt", "rgba", "-"]
    return run(cmd)


class UnionFind:
    def __init__(self) -> None:
        self.parent: list[int] = []
        self.rank: list[int] = []

    def add(self) -> int:
        idx = len(self.parent)
        self.parent.append(idx)
        self.rank.append(0)
        return idx

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1


@dataclass
class Component:
    area: int = 0
    min_x: int = 10**9
    min_y: int = 10**9
    max_x: int = -1
    max_y: int = -1
    runs: list[tuple[int, int, int]] = field(default_factory=list)

    def add_run(self, y: int, x0: int, x1: int) -> None:
        self.area += x1 - x0 + 1
        self.min_x = min(self.min_x, x0)
        self.min_y = min(self.min_y, y)
        self.max_x = max(self.max_x, x1)
        self.max_y = max(self.max_y, y)
        self.runs.append((y, x0, x1))

    @property
    def center(self) -> tuple[float, float]:
        return ((self.min_x + self.max_x) / 2, (self.min_y + self.max_y) / 2)


@functools.lru_cache(maxsize=None)
def _over_table(threshold: int) -> bytes:
    """bytes.translate の表: alpha > threshold なら 1、ほかは 0。"""
    return bytes(1 if value > threshold else 0 for value in range(256))


@functools.lru_cache(maxsize=None)
def _band_table(low: int, high: int) -> bytes:
    """bytes.translate の表: low < alpha <= high なら 1、ほかは 0。"""
    return bytes(1 if low < value <= high else 0 for value in range(256))


def _runs_of_ones(mask: bytes | bytearray, offset: int = 0) -> list[tuple[int, int]]:
    """0/1 の並びから、1 が続く区間（両端を含む）を返す。offset を足した位置で返す。"""
    runs: list[tuple[int, int]] = []
    x = mask.find(1)
    while x >= 0:
        end = mask.find(0, x)
        if end < 0:
            end = len(mask)
        runs.append((offset + x, offset + end - 1))
        x = mask.find(1, end)
    return runs


def alpha_runs_for_row(
    data: bytes,
    width: int,
    y: int,
    alpha_threshold: int,
    remove_gray_residue: bool,
    gray_alpha_max: int,
    gray_min: int,
    gray_max: int,
    gray_delta: int,
) -> list[tuple[int, int]]:
    """1 行の中で、前景の画素が続く区間を返す。

    前景: alpha が alpha_threshold より大きい画素。ただし remove_gray_residue の時は、
    半透明（alpha <= gray_alpha_max）で色の差の小さい灰色の画素を、背景のゴミとして除く。
    画素ごとに Python の関数を呼ぶと 1 シートで 2,000 万回になり遅かったので、alpha を
    行ごとにまとめて取り出して、bytes.translate と find で数える（判定は前と同じ）。
    """
    row_start = y * width * 4
    alpha = data[row_start + 3 : row_start + width * 4 : 4]
    mask = bytearray(alpha.translate(_over_table(alpha_threshold)))
    if remove_gray_residue and gray_alpha_max > alpha_threshold:
        # 灰色のゴミかどうかは、半透明の画素（輪郭のまわりなど）だけを見ればよい
        band = alpha.translate(_band_table(alpha_threshold, gray_alpha_max))
        x = band.find(1)
        while x >= 0:
            idx = row_start + x * 4
            r = data[idx]
            g = data[idx + 1]
            b = data[idx + 2]
            mx = max(r, g, b)
            mn = min(r, g, b)
            mean = (r + g + b) // 3
            if mx - mn <= gray_delta and gray_min <= mean <= gray_max:
                mask[x] = 0
            x = band.find(1, x + 1)
    return _runs_of_ones(mask)

def components_from_sheet(
    data: bytes,
    width: int,
    height: int,
    alpha_threshold: int,
    remove_gray_residue: bool,
    gray_alpha_max: int,
    gray_min: int,
    gray_max: int,
    gray_delta: int,
) -> dict[int, Component]:
    """Find 8-connected alpha components on the full source sheet.

    The source characters can exceed their nominal 900 px grid cell. Full-sheet
    connected components keep the whole character together and prevent
    neighboring characters from being copied into the wrong frame.
    """

    uf = UnionFind()
    all_runs: list[tuple[int, int, int, int]] = []  # y, x0, x1, provisional id
    prev: list[tuple[int, int, int]] = []  # x0, x1, provisional id

    for y in range(height):
        row_runs: list[tuple[int, int, int]] = []
        prev_i = 0
        for x0, x1 in alpha_runs_for_row(
            data,
            width,
            y,
            alpha_threshold,
            remove_gray_residue,
            gray_alpha_max,
            gray_min,
            gray_max,
            gray_delta,
        ):
            run_id = uf.add()
            while prev_i < len(prev) and prev[prev_i][1] < x0 - 1:
                prev_i += 1
            j = prev_i
            while j < len(prev) and prev[j][0] <= x1 + 1:
                uf.union(run_id, prev[j][2])
                j += 1
            row_runs.append((x0, x1, run_id))
            all_runs.append((y, x0, x1, run_id))
        prev = row_runs

    components: dict[int, Component] = {}
    for y, x0, x1, run_id in all_runs:
        root = uf.find(run_id)
        if root not in components:
            components[root] = Component()
        components[root].add_run(y, x0, x1)
    return components


def assign_components_to_cells(
    components: dict[int, Component],
    cell: int,
    min_area: int,
) -> dict[tuple[int, int], list[int]]:
    assignments: dict[tuple[int, int], list[int]] = {
        (row, col): [] for row in range(5) for col in range(5)
    }
    for comp_id, comp in components.items():
        if comp.area < min_area:
            continue
        cx, cy = comp.center
        # 中心が入っているコマに割り当てる（境目ちょうどの時は、右・下のコマ）。
        # 前は round() で、Python の round は偶数への丸めなので、境目ごとに寄る向きが変わっていた。
        col = min(4, max(0, int(cx // cell)))
        row = min(4, max(0, int(cy // cell)))
        assignments[(row, col)].append(comp_id)
    return assignments


def compose_cell_from_components(
    data: bytes,
    sheet_w: int,
    components: dict[int, Component],
    comp_ids: list[int],
    canvas_size: int,
    anchor_x: int,
    anchor_y: int,
) -> tuple[bytes, tuple[int, int], tuple[int, int, int, int], int]:
    if not comp_ids:
        raise ValueError("no component was assigned to this cell")

    min_x = min(components[comp_id].min_x for comp_id in comp_ids)
    min_y = min(components[comp_id].min_y for comp_id in comp_ids)
    max_x = max(components[comp_id].max_x for comp_id in comp_ids)
    max_y = max(components[comp_id].max_y for comp_id in comp_ids)
    area = sum(components[comp_id].area for comp_id in comp_ids)

    center_x = (min_x + max_x) / 2
    dst_x = round(anchor_x - center_x)
    dst_y = anchor_y - max_y
    canvas = bytearray(canvas_size * canvas_size * 4)

    for comp_id in comp_ids:
        for y, x0, x1 in components[comp_id].runs:
            dst_row = dst_y + y
            if dst_row < 0 or dst_row >= canvas_size:
                continue
            src_start = x0
            src_end = x1
            dst_start = dst_x + src_start
            dst_end = dst_x + src_end
            if dst_end < 0 or dst_start >= canvas_size:
                continue
            if dst_start < 0:
                src_start += -dst_start
                dst_start = 0
            if dst_end >= canvas_size:
                src_end -= dst_end - canvas_size + 1
                dst_end = canvas_size - 1
            src_i = (y * sheet_w + src_start) * 4
            dst_i = (dst_row * canvas_size + dst_start) * 4
            byte_count = (src_end - src_start + 1) * 4
            canvas[dst_i : dst_i + byte_count] = data[src_i : src_i + byte_count]

    return bytes(canvas), (dst_x, dst_y), (min_x, min_y, max_x, max_y), area


def clipped_pixels(
    components: dict[int, Component],
    comp_ids: list[int],
    offset: tuple[int, int],
    canvas_size: int,
) -> int:
    """キャンバスに入りきらず、切れてしまう画素の数（compose_cell_from_components と同じ置き方で数える）。"""
    dst_x, dst_y = offset
    clipped = 0
    for comp_id in comp_ids:
        for y, x0, x1 in components[comp_id].runs:
            inside = 0
            if 0 <= dst_y + y < canvas_size:
                inside = max(0, min(dst_x + x1, canvas_size - 1) - max(dst_x + x0, 0) + 1)
            clipped += (x1 - x0 + 1) - inside
    return clipped


def clipped_sides(
    bbox: tuple[int, int, int, int], offset: tuple[int, int], canvas_size: int
) -> list[str]:
    """キャンバスからはみ出す側（top・bottom・left・right）。"""
    min_x, min_y, max_x, max_y = bbox
    dst_x, dst_y = offset
    sides = []
    if min_y + dst_y < 0:
        sides.append("top")
    if max_y + dst_y >= canvas_size:
        sides.append("bottom")
    if min_x + dst_x < 0:
        sides.append("left")
    if max_x + dst_x >= canvas_size:
        sides.append("right")
    return sides


def cell_bbox(
    data: bytes,
    sheet_w: int,
    row: int,
    col: int,
    cell: int,
    alpha_threshold: int,
    y_start: int,
    y_end: int,
) -> tuple[int, int, int, int]:
    x0 = col * cell
    y0 = row * cell
    min_x = cell
    min_y = cell
    max_x = -1
    max_y = -1
    table = _over_table(alpha_threshold)
    for y in range(y_start, y_end + 1):
        base = ((y0 + y) * sheet_w + x0) * 4
        mask = data[base + 3 : base + cell * 4 : 4].translate(table)
        first = mask.find(1)
        if first < 0:
            continue
        last = mask.rfind(1)
        if first < min_x:
            min_x = first
        if last > max_x:
            max_x = last
        if y < min_y:
            min_y = y
        if y > max_y:
            max_y = y
    if max_x < 0:
        raise ValueError(f"empty cell row={row} col={col}")
    return min_x, min_y, max_x, max_y


def active_row_range(
    data: bytes,
    sheet_w: int,
    row: int,
    col: int,
    cell: int,
    alpha_threshold: int,
    row_threshold: int,
    row_margin: int,
) -> tuple[int, int]:
    """Return the dominant vertical row cluster for a grid cell.

    Some source sheets let the next row's head overlap into the lower part of
    the previous 900 px cell. Selecting the strongest row cluster removes that
    unrelated lower-row fragment while preserving detached details that are
    horizontally separated but vertically aligned with the current character.
    """

    x0 = col * cell
    y0 = row * cell
    counts: list[int] = []
    table = _over_table(alpha_threshold)
    for y in range(cell):
        base = ((y0 + y) * sheet_w + x0) * 4
        counts.append(data[base + 3 : base + cell * 4 : 4].translate(table).count(1))

    clusters: list[tuple[int, int, int]] = []
    start: int | None = None
    total = 0
    for i, count in enumerate(counts):
        if count >= row_threshold:
            if start is None:
                start = i
                total = 0
            total += count
        elif start is not None:
            clusters.append((start, i - 1, total))
            start = None
            total = 0
    if start is not None:
        clusters.append((start, cell - 1, total))

    if not clusters:
        non_empty = [i for i, count in enumerate(counts) if count > 0]
        if not non_empty:
            raise ValueError(f"empty cell row={row} col={col}")
        return max(0, non_empty[0] - row_margin), min(cell - 1, non_empty[-1] + row_margin)

    y_start, y_end, _ = max(clusters, key=lambda item: item[2])
    return max(0, y_start - row_margin), min(cell - 1, y_end + row_margin)


def compose_cell(
    data: bytes,
    sheet_w: int,
    row: int,
    col: int,
    cell: int,
    canvas_size: int,
    anchor_x: int,
    anchor_y: int,
    alpha_threshold: int,
    row_threshold: int,
    row_margin: int,
) -> tuple[bytes, tuple[int, int]]:
    active_y0, active_y1 = active_row_range(
        data,
        sheet_w,
        row,
        col,
        cell,
        alpha_threshold,
        row_threshold,
        row_margin,
    )
    min_x, _min_y, max_x, max_y = cell_bbox(
        data, sheet_w, row, col, cell, alpha_threshold, active_y0, active_y1
    )
    center_x = (min_x + max_x) / 2
    dst_x = round(anchor_x - center_x)
    dst_y = anchor_y - max_y

    # The current assets fit inside this range. Clipping keeps the script safe
    # if a future source sheet has a larger offset.
    canvas = bytearray(canvas_size * canvas_size * 4)
    src_x0 = col * cell
    src_y0 = row * cell
    copy_x0 = max(0, -dst_x)
    copy_y0 = max(active_y0, -dst_y)
    copy_x1 = min(cell, canvas_size - dst_x)
    copy_y1 = min(active_y1 + 1, canvas_size - dst_y)

    table = _over_table(alpha_threshold)
    copy_w = copy_x1 - copy_x0
    for y in range(copy_y0, copy_y1):
        if copy_w <= 0:
            break
        src_base = ((src_y0 + y) * sheet_w + src_x0 + copy_x0) * 4
        dst_base = ((dst_y + y) * canvas_size + dst_x + copy_x0) * 4
        # alpha_threshold より濃い画素だけを、続いている区間ごとにまとめて写す
        mask = data[src_base + 3 : src_base + copy_w * 4 : 4].translate(table)
        for run_x0, run_x1 in _runs_of_ones(mask):
            n = (run_x1 - run_x0 + 1) * 4
            canvas[dst_base + run_x0 * 4 : dst_base + run_x0 * 4 + n] = data[src_base + run_x0 * 4 : src_base + run_x0 * 4 + n]

    return bytes(canvas), (dst_x, dst_y)


def encode_image(
    raw_rgba: bytes,
    out_path: Path,
    canvas_size: int,
    image_format: str,
    quality: int,
    lossless: bool = False,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if image_format == "png":
        cmd = [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "-s",
            f"{canvas_size}x{canvas_size}",
            "-i",
            "-",
            "-frames:v",
            "1",
            "-compression_level",
            "6",
            str(out_path),
        ]
    elif image_format == "webp":
        cmd = [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "-s",
            f"{canvas_size}x{canvas_size}",
            "-i",
            "-",
            "-frames:v",
            "1",
            "-c:v",
            "libwebp",
        ]
        # Lossy by default, like the published frames (about 45 KB each).
        # Lossless frames are about 4 times larger.
        if lossless:
            cmd += ["-lossless", "1"]
        else:
            cmd += ["-lossless", "0", "-quality", str(quality)]
        cmd += [
            "-compression_level",
            "6",
            str(out_path),
        ]
    else:
        raise ValueError(f"unsupported format: {image_format}")
    run(
        cmd,
        input_bytes=raw_rgba,
    )


def encode_frame(
    raw_rgba: bytes,
    out_path: Path,
    canvas_size: int,
    image_format: str,
    quality: int,
    lossless: bool = False,
) -> None:
    """作業フォルダに 1 枚書く。ffmpeg が書き終えてから本来の名前にする
    （途中で止まった書きかけを、出来上がった物と見なさないため）。"""
    part = out_path.with_name(f"{out_path.stem}.part{out_path.suffix}")
    encode_image(raw_rgba, part, canvas_size, image_format, quality, lossless)
    replace_file(part, out_path)


def replace_file(src: Path, dst: Path) -> None:
    """os.replace(src, dst)。Windows では、ウイルス対策・検索の索引づけなどが置き換える先を
    少しの間開いていて、PermissionError になることがあるので、少し待って何度か試す。"""
    for wait in (0.05, 0.1, 0.2, 0.4, 0.8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(src, dst)


# ── 作業フォルダ（--work-dir） ────────────────────────────────────────────
# 画像は、まず作業フォルダに作る。150 枚そろって、確かめてから、--slices-out の画像を入れ替える。
# 途中で止まっても（入力の不足・空のコマ・ffmpeg の失敗・Ctrl+C など）、使っている画像は変わらない。
# manifest.json には、どのシート（中身のハッシュ）と、どの設定で作ったかを書いておく。
# --resume は、それが今と同じ物だけを使う（ファイルの日時では決めない。git の clone・checkout や、
# zip の展開・コピーでは、日時が中身と関係なく変わるため）。

MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.json"
# 出来上がる画像を変える設定（--source・出力先・--jobs などは、画像を変えないので入れない）
OUTPUT_SETTINGS = (
    "cell",
    "canvas",
    "anchor_x",
    "anchor_y",
    "alpha_threshold",
    "remove_gray_residue",
    "gray_residue_alpha_max",
    "gray_residue_min",
    "gray_residue_max",
    "gray_residue_delta",
    "row_threshold",
    "row_margin",
    "format",
    "quality",
    "lossless",
    "min_component_area",
    "component_mode",
)
# この道具が作業フォルダに作る画像の名前（これ以外のファイルは消さない）
_FRAME_FILE = re.compile(r"r[0-4]c[0-4](?:\.part)?\.(?:png|webp)")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def frame_key(sheet: str, row: int, col: int) -> str:
    return f"{sheet}/r{row}c{col}"


def all_frame_keys() -> list[str]:
    return [
        frame_key(sheet, row, col)
        for sheet in SHEET_NAMES
        for row in range(5)
        for col in range(5)
    ]


def paths_overlap(a: Path, b: Path) -> bool:
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def load_manifest(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def is_own_manifest(data: dict | None) -> bool:
    """この道具が書いた記録か（--work-dir に、ほかの manifest.json があっても上書きしないため）。"""
    return isinstance(data, dict) and {"version", "tool", "settings", "sources", "frames"} <= data.keys()


def save_manifest(path: Path, manifest: dict) -> None:
    # 書いている途中で止まっても壊れないよう、隣に書いてから置き換える
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.part")
    part.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    replace_file(part, path)


def reusable_frames(
    previous: dict | None, current: dict, frames_dir: Path, image_format: str
) -> dict:
    """--resume: 前の途中の結果のうち、今と同じシート・同じ設定で作った画像の記録を返す。"""
    if not previous:
        print(
            f"NOTE: --resume: no unfinished run was found in {frames_dir.parent}; "
            "making all frames"
        )
        return {}
    if any(previous.get(name) != current[name] for name in ("version", "tool", "settings")):
        print(
            "NOTE: --resume: the settings (or this tool) changed since the unfinished run; "
            "making all frames again"
        )
        return {}
    old_sources = previous.get("sources") or {}
    old_frames = previous.get("frames") or {}
    frames = {}
    for sheet in SHEET_NAMES:
        if old_sources.get(sheet) != current["sources"][sheet]:
            print(
                f"NOTE: --resume: the {sheet} sheet is not the same file as in the "
                "unfinished run; making its frames again"
            )
            continue
        for row in range(5):
            for col in range(5):
                key = frame_key(sheet, row, col)
                path = frames_dir / f"{key}.{image_format}"
                if key in old_frames and path.is_file() and path.stat().st_size > 0:
                    frames[key] = old_frames[key]
    return frames


def remove_unlisted_frames(frames_dir: Path, keep: set[str], image_format: str) -> None:
    """作業フォルダの画像のうち、keep に無い物（書きかけ・前の設定の物など）を消す。
    この道具が作る名前の画像だけを消し、ほかのファイルには触らない。"""
    for sheet in SHEET_NAMES:
        sheet_dir = frames_dir / sheet
        if not sheet_dir.is_dir():
            continue
        for path in sheet_dir.iterdir():
            if not path.is_file() or not _FRAME_FILE.fullmatch(path.name):
                continue
            stem = path.name.split(".")[0]
            if path.name == f"{stem}.{image_format}" and f"{sheet}/{stem}" in keep:
                continue
            path.unlink()
        with contextlib.suppress(OSError):
            sheet_dir.rmdir()  # 空になった時だけ消える


def remove_work_dir(work_dir: Path, frames_dir: Path) -> None:
    """作業フォルダの、この道具が作った物だけを消す（ほかのファイルがあれば、そのフォルダは残る）。"""
    remove_unlisted_frames(frames_dir, set(), "")
    for name in (MANIFEST_NAME, f"{MANIFEST_NAME}.part"):
        with contextlib.suppress(FileNotFoundError):
            (work_dir / name).unlink()
    for folder in (frames_dir, work_dir):
        with contextlib.suppress(OSError):
            folder.rmdir()


def install_file(src: Path, dst: Path) -> None:
    """src を dst へ写す。途中で止まっても dst が書きかけにならないよう、隣に写してから置き換える。"""
    part = dst.with_name(f".{dst.name}.part")
    try:
        shutil.copy2(src, part)
        replace_file(part, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise


def record_frame(manifest: dict, manifest_path: Path, key: str, out: Path, info: dict) -> None:
    manifest["frames"][key] = info
    save_manifest(manifest_path, manifest)
    line = f"  {out.as_posix()} offset={tuple(info['offset'])}"
    # 既定の方式（連結成分）の時は、シートの中のキャラの外枠と画素の数も出す
    # （--jobs の時も出す。前は --jobs を付けると offset だけだった）
    if info["parts"] is not None:
        line += f" bbox={tuple(info['bbox'])} area={info['area']}"
    print(line)


def make_sheet_frames(
    args: argparse.Namespace,
    sheet: str,
    src: Path,
    resize_target: int | None,
    frames_dir: Path,
    manifest: dict,
    manifest_path: Path,
) -> None:
    """1 枚のシートの、まだ無いコマを作業フォルダに作り、1 枚できるごとに manifest に書く。"""
    pending = [
        (row, col)
        for row in range(5)
        for col in range(5)
        if frame_key(sheet, row, col) not in manifest["frames"]
    ]
    print(f"{sheet}: {src.name} ({len(pending)} pending)")
    if not pending:
        return

    width = args.cell * 5  # 大きさの違うシートも、decode_rgba でこの大きさにしてある
    data = decode_rgba(src, target_size=resize_target)
    if args.component_mode:
        components = components_from_sheet(
            data,
            width,
            width,
            args.alpha_threshold,
            args.remove_gray_residue,
            args.gray_residue_alpha_max,
            args.gray_residue_min,
            args.gray_residue_max,
            args.gray_residue_delta,
        )
        assignments = assign_components_to_cells(
            components, args.cell, args.min_component_area
        )
        large_count = sum(
            1 for comp in components.values() if comp.area >= args.min_component_area
        )
        print(f"  components={len(components)} large={large_count}")
        for row in range(5):
            row_summary = []
            for col in range(5):
                ids = assignments[(row, col)]
                area = sum(components[i].area for i in ids)
                row_summary.append(f"{len(ids)}:{area}")
            print(f"  row{row} comps(area) {' '.join(row_summary)}")
        # キャラが見つからないコマがあれば、作り始める前に止める（使っている画像は、まだ変えていない）
        empty = [f"r{row}c{col}" for (row, col), ids in sorted(assignments.items()) if not ids]
        if empty:
            raise ToolError(
                f"no character was found in {', '.join(empty)} of the {sheet} sheet "
                f"({src.name}). Nothing was replaced. Check the sheet, or try another "
                "--alpha-threshold or --min-component-area."
            )

    jobs = max(1, args.jobs)
    made = []  # (key, out, info, future)
    executor = ThreadPoolExecutor(max_workers=jobs) if jobs > 1 else None
    try:
        for row, col in pending:
            key = frame_key(sheet, row, col)
            out = frames_dir / f"{key}.{args.format}"
            if args.component_mode:
                ids = assignments[(row, col)]
                raw, offset, bbox, area = compose_cell_from_components(
                    data,
                    width,
                    components,
                    ids,
                    args.canvas,
                    args.anchor_x,
                    args.anchor_y,
                )
                info = {
                    "parts": len(ids),
                    "area": area,
                    "bbox": list(bbox),
                    "offset": list(offset),
                    "clipped": clipped_pixels(components, ids, offset, args.canvas),
                    "sides": clipped_sides(bbox, offset, args.canvas),
                }
            else:
                try:
                    raw, offset = compose_cell(
                        data,
                        width,
                        row,
                        col,
                        args.cell,
                        args.canvas,
                        args.anchor_x,
                        args.anchor_y,
                        args.alpha_threshold,
                        args.row_threshold,
                        args.row_margin,
                    )
                except ValueError as exc:
                    raise ToolError(
                        f"{exc} in the {sheet} sheet ({src.name}). Nothing was replaced."
                    ) from exc
                # 単純なコマ切りでは、部品の数・外枠・切れた画素は数えない
                info = {
                    "parts": None,
                    "area": None,
                    "bbox": None,
                    "offset": list(offset),
                    "clipped": 0,
                    "sides": [],
                }
            encode_args = (raw, out, args.canvas, args.format, args.quality, args.lossless)
            if executor:
                made.append((key, out, info, executor.submit(encode_frame, *encode_args)))
            else:
                encode_frame(*encode_args)
                record_frame(manifest, manifest_path, key, out, info)

        for key, out, info, future in made:
            future.result()
            record_frame(manifest, manifest_path, key, out, info)
    finally:
        # On an error, drop the frames that have not started yet and wait for
        # the ones already running, so no ffmpeg is left writing a frame.
        if executor:
            executor.shutdown(wait=True, cancel_futures=True)


def install_frames(
    args: argparse.Namespace, sources: dict[str, Path], frames_dir: Path, manifest: dict
) -> None:
    """150 枚そろったのを確かめてから、--slices-out の画像を入れ替え、作業フォルダを片付ける。"""
    keys = all_frame_keys()
    frames = manifest["frames"]
    missing = [
        key
        for key in keys
        if key not in frames or not (frames_dir / f"{key}.{args.format}").is_file()
    ]
    if missing:
        raise ToolError(
            f"{len(missing)} frames are missing in {frames_dir} "
            f"({', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}). "
            "Nothing was replaced. Run again with --resume."
        )

    multi = [
        f"{key} ({frames[key]['parts']} parts)"
        for key in keys
        if (frames[key].get("parts") or 0) > 1
    ]
    if multi:
        print(
            "WARNING: these frames are made of more than one part (see comps(area) above): "
            + ", ".join(multi)
            + ". Look at them: no other character or leftover background should be in them, "
            "and the character should not be shifted."
        )
    cut = [
        f"{key} ({frames[key]['clipped']} px, {'/'.join(frames[key].get('sides') or []) or '?'})"
        for key in keys
        if frames[key].get("clipped")
    ]
    if cut:
        message = (
            "part of the character does not fit in the canvas and is cut off: "
            + ", ".join(cut)
            + "."
        )
        if not args.allow_clipping:
            raise ToolError(
                message
                + " Nothing was replaced. Make --canvas larger or move --anchor-x / --anchor-y, "
                "or run again with --resume --allow-clipping to use these frames "
                f"(they are kept in {args.work_dir})."
            )
        print("WARNING: " + message)

    dst = args.slices_out
    try:
        for key in keys:
            name = f"{key}.{args.format}"
            dst = args.slices_out / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            install_file(frames_dir / name, dst)
    except OSError as exc:
        raise ToolError(
            f"could not replace {dst}: {exc}. The new frames are kept in {args.work_dir}; "
            "run again with --resume to finish replacing them."
        ) from exc
    except KeyboardInterrupt:
        # 入れ替えの途中（150 枚を写す短い間）で止めた時だけは、一部が入れ替わっている
        print(
            f"Stopped while replacing the frames in {args.slices_out}: some of them are "
            f"already replaced. The new frames are kept in {args.work_dir}; run again with "
            "--resume to finish replacing them.",
            file=sys.stderr,
        )
        raise

    args.sheets_out.mkdir(parents=True, exist_ok=True)
    args.uploads_out.mkdir(parents=True, exist_ok=True)
    for sheet, src in sources.items():
        copy_unless_same(src, args.sheets_out / f"{sheet}.png")
        copy_unless_same(src, args.uploads_out / src.name)
    remove_work_dir(args.work_dir, frames_dir)
    print(f"Replaced the {len(keys)} frames in {args.slices_out.as_posix()}.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Slice 5x5 character sheets into anchored 1200x1200 frames."
    )
    parser.add_argument("--source", default="新キャラ資料", type=Path)
    parser.add_argument("--sheets-out", default="sheets", type=Path)
    parser.add_argument("--uploads-out", default="uploads", type=Path)
    parser.add_argument("--slices-out", default="public/slices2", type=Path)
    parser.add_argument(
        "--work-dir",
        default="slices-work",
        type=Path,
        help="Folder for the frames being made. They replace the frames in --slices-out only "
        "after all 150 are made and checked, so a run that stops partway changes nothing there.",
    )
    parser.add_argument("--cell", default=900, type=int)
    parser.add_argument("--canvas", default=1200, type=int)
    parser.add_argument("--anchor-x", default=600, type=int)
    parser.add_argument("--anchor-y", default=900, type=int)
    parser.add_argument("--alpha-threshold", default=64, type=int)
    parser.add_argument(
        "--remove-gray-residue",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Drop low-saturation semi-transparent gray background residue from source cutouts.",
    )
    parser.add_argument("--gray-residue-alpha-max", default=220, type=int)
    parser.add_argument("--gray-residue-min", default=90, type=int)
    parser.add_argument("--gray-residue-max", default=205, type=int)
    parser.add_argument("--gray-residue-delta", default=14, type=int)
    parser.add_argument("--row-threshold", default=20, type=int)
    parser.add_argument("--row-margin", default=8, type=int)
    parser.add_argument("--format", default="webp", choices=["png", "webp"])
    parser.add_argument(
        "--quality",
        default=92,
        type=int,
        help="WebP quality (0-100) for lossy frames. Ignored with --lossless and for PNG.",
    )
    parser.add_argument(
        "--lossless",
        action="store_true",
        help="Write lossless WebP frames (about 4 times larger than the default lossy ones).",
    )
    parser.add_argument("--jobs", default=1, type=int)
    parser.add_argument("--min-component-area", default=80, type=int)
    parser.add_argument(
        "--component-mode",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Use full-sheet connected components instead of simple grid-cell crops.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue a run that stopped partway: reuse the frames in --work-dir that were made "
        "from the same sheet files (compared by their contents) with the same settings.",
    )
    parser.add_argument(
        "--allow-clipping",
        action="store_true",
        help="Replace the frames even if part of a character does not fit in the canvas "
        "and is cut off.",
    )
    args = parser.parse_args()

    if not 0 <= args.quality <= 100:
        parser.error("--quality must be between 0 and 100")
    frames_dir = args.work_dir / "frames"
    # 作業フォルダは片付けで消すので、使っている画像のフォルダと重ねない（どちらがどちらの中でも）
    if paths_overlap(args.work_dir, args.slices_out):
        parser.error(
            "--work-dir and --slices-out must not be inside each other "
            f"({args.work_dir} and {args.slices_out})"
        )
    missing = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        parser.exit(
            1,
            f"error: {' and '.join(missing)} not found on PATH. "
            "Install FFmpeg (it includes ffprobe) and run this again.\n",
        )
    if not args.component_mode and args.remove_gray_residue:
        print("NOTE: --remove-gray-residue is not applied with --no-component-mode")

    # 1. 何かを書く前に、6 枚のシートを全部確かめる（無い・候補が 2 つある・読めない時は、ここで止まる）
    sources = {sheet: find_source(args.source, sheet) for sheet in SHEET_NAMES}
    expected = args.cell * 5
    resize_targets = {}
    for sheet, src in sources.items():
        w_orig, h_orig = probe_size(src)
        if (w_orig, h_orig) != (expected, expected):
            print(
                f"  NOTE: {src.name} is {w_orig}x{h_orig}, "
                f"will fit into {expected}x{expected} without stretching"
            )
            resize_targets[sheet] = expected
        else:
            resize_targets[sheet] = None

    # 2. 作業フォルダの記録。--resume の時は、同じシート・同じ設定で作った分だけを使う
    manifest = {
        "version": MANIFEST_VERSION,
        "tool": file_sha256(Path(__file__)),
        "settings": {name: getattr(args, name) for name in OUTPUT_SETTINGS},
        "sources": {sheet: file_sha256(src) for sheet, src in sources.items()},
        "frames": {},
    }
    manifest_path = args.work_dir / MANIFEST_NAME
    previous = load_manifest(manifest_path)
    if manifest_path.exists() and not is_own_manifest(previous):
        raise ToolError(
            f"{manifest_path} was not made by this tool. Choose another --work-dir "
            "(a new or empty folder)."
        )
    if args.resume:
        manifest["frames"] = reusable_frames(previous, manifest, frames_dir, args.format)
    remove_unlisted_frames(frames_dir, set(manifest["frames"]), args.format)
    save_manifest(manifest_path, manifest)

    # 3. シートごとに、作業フォルダへ作る
    for sheet, src in sources.items():
        make_sheet_frames(
            args, sheet, src, resize_targets[sheet], frames_dir, manifest, manifest_path
        )

    # 4. 150 枚そろって、確かめてから、使っている画像を入れ替える
    install_frames(args, sources, frames_dir, manifest)


if __name__ == "__main__":
    try:
        main()
    except ToolError as exc:
        sys.exit(f"error: {exc}")
