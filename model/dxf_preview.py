"""
差分DXFのブラウザ内プレビュー（モデル層。streamlit 非依存）

差分DXF（compare_dxf.py の出力）の5つのレイヤーを ezdxf で SVG に変換し、
自己完結した HTML（inline SVG + 素の JS による pan/zoom・レイヤー ON/OFF）として返す。

設計上の要点:
- 差分DXFの各図形は1つのレイヤーにだけ入る。「NEW 全体」「OLD 全体」は
  レイヤーの組み合わせとして、ブラウザ側のプリセットで表現する
- 各レイヤーを共通の render_box で個別に SVG 化し、座標系を揃えて重ねる
- SVG のクラス名（.C1 等）はレイヤー間で衝突するため、レイヤー固有の接頭辞を付ける
- 差分DXFは一部のレイヤーが既定で OFF（UNCHANGED_OFFSET_OLD）のため、レイヤー表示は
  RenderContext のレイヤープロパティ上書きで制御する（図形は BYLAYER なので、OFF のレイヤーも
  レイヤーの色で描ける）
- 外部 JS・CDN には依存しない（社内ネットワークで遮断される可能性があるため）
- 他図面の表示（`render_drawing_svg()`）は、アップロードされた DXF を元の色のまま1枚の SVG にする
  （レイヤー上書きなし＝DXF 上で非表示の画層は描かない）。既定はモデル空間で、`layout_name` にペーパースペースの
  レイアウト名を渡すとそのレイアウトを描く（ICADSX の図面は図面枠・図面情報をそこに持つ）。左パネルを操作だけにした viewer は
  `build_viewer_html(layer_panel=False)`
- `config.diff_config` が無いプロジェクトでは `render_drawing_svg()` と `layer_panel=False` の viewer だけを使える
- 文字の Search（任意。既定 OFF）: `render_*_svg(collect_texts=True)` が、描画される TEXT・MTEXT・ATTRIB を
  描画と同じ経路（`Frontend` のサブクラス）で集め、SVG 座標の矩形つきで `PreviewResult.texts` に入れる。
  `build_viewer_html(search_panel=True)` が左パネルに検索欄を出し、索引を JSON で埋め込んで、ブラウザの JS が
  照合と、一致した文字の赤い表示をする（再描画しない。拡大位置を保つ）。`search_panel=False` の HTML は Search の有無で変わらない
"""

import html
import io
import json
import unicodedata
from pathlib import Path
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import ezdxf
from ezdxf import bbox as ezdxf_bbox
from ezdxf import colors as ezdxf_colors
from ezdxf import path as ezdxf_path
from ezdxf import recover
from ezdxf.addons.drawing import Frontend, RenderContext, config as drawing_config, layout, svg
from ezdxf.fonts import font_manager as ezdxf_font_manager
from ezdxf.fonts import fonts as ezdxf_fonts
from ezdxf.entities.attrib import BaseAttrib
from ezdxf.math import BoundingBox2d, Vec3

try:
    from config import diff_config
except ImportError:
    # config.py に diff_config が無いプロジェクト（HostPL-comparer。config.py は DXF-extract-labels と共有）は
    # 差分DXFを描かない（render_drawing_svg() と build_viewer_html(layer_panel=False) だけを使う）
    diff_config = None

SVG_NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG_NS)

# プレビュー対象のカテゴリ別レイヤー: (レイヤー名, 表示名, 既定色(ACI))
PREVIEW_LAYERS: List[Tuple[str, str, int]] = [] if diff_config is None else [
    ("ADDED", "追加（NEWのみ）", diff_config.DEFAULT_ADDED_COLOR),
    ("DELETED", "削除（OLDのみ）", diff_config.DEFAULT_DELETED_COLOR),
    ("UNCHANGED", "変更なし", diff_config.DEFAULT_UNCHANGED_COLOR),
    ("UNCHANGED_OFFSET_NEW", "オフセット一致（NEW座標）", diff_config.DEFAULT_UNCHANGED_OFFSET_NEW_COLOR),
    ("UNCHANGED_OFFSET_OLD", "オフセット一致（OLD座標）", diff_config.DEFAULT_UNCHANGED_OFFSET_OLD_COLOR),
]

# ブラウザ側プリセット: 表示名 -> 対象レイヤー（None は「すべて」）
PRESETS: List[Tuple[str, Optional[List[str]]]] = [
    ("NEW 全体", ["ADDED", "UNCHANGED", "UNCHANGED_OFFSET_NEW"]),
    ("OLD 全体", ["DELETED", "UNCHANGED", "UNCHANGED_OFFSET_OLD"]),
    ("差分のみ", ["ADDED", "DELETED"]),
    ("すべて", None),
]

# リポジトリ同梱フォント（IPAex ゴシック。IPA フォントライセンス v1.0、無改変で再配布）。
# Streamlit Cloud にはシステムフォントが1つも無く、apt（packages.txt）でも入らなかったため、
# 同梱して ezdxf のフォント管理に直接登録する
BUNDLED_FONT_DIR = Path(__file__).resolve().parent.parent / "fonts"
BUNDLED_FONT_NAME = "ipaexg.ttf"

# 日本語を描画できるフォントの探索順（先に見つかったものを使う）
CJK_FONT_CANDIDATES = [
    BUNDLED_FONT_NAME,  # 同梱の IPAex ゴシック（どの環境でも同じ見た目になるよう最優先）
    "ipag.ttf",         # IPA ゴシック
    "Arial Unicode.ttf",  # macOS
    "ArialUni.ttf",     # Windows
    "msgothic.ttc",     # Windows
    "meiryo.ttc",       # Windows
    "NotoSansCJK-Regular.ttc",
    "NotoSansCJKjp-Regular.otf",
]


@dataclass
class LayerSvg:
    name: str
    label: str
    color_hex: str
    count: int
    inner_svg: str  # <defs> の style と <g> を含む断片（クラス名はレイヤー固有の接頭辞付き）


@dataclass
class PreviewResult:
    layers: List[LayerSvg] = field(default_factory=list)
    view_box: Tuple[int, int] = (0, 0)
    cjk_font: Optional[str] = None
    empty: bool = False
    # render_drawing_svg が描いたペーパースペースのレイアウト名（モデル空間を描いたときは None）
    layout_name: Optional[str] = None
    # collect_texts=True のときだけ入る検索用の索引: {"t": 表示文字列, "n": 照合用に正規化した文字列,
    # "l": レイヤー名, "b": [x, y, w, h]（SVG 座標）, 省略可: "g"（n の各文字の輪郭の番号）・"w"（文字ごとの対応なし）}
    texts: List[dict] = field(default_factory=list)


def _register_bundled_font() -> None:
    """同梱フォントを ezdxf のフォント管理に登録する（未登録のときだけ）。

    フォントが1つも無い環境（Streamlit Cloud）では、文字の描画時に ezdxf が
    FontNotFoundError（"no fonts available, not even fallback fonts"）を出す。
    ezdxf は「見つからなかったフォントの代替」を最初に引いた時点で固定して
    キャッシュするため、登録後はその固定値も消して同梱フォントを代替にする。
    """
    manager = ezdxf_fonts.font_manager
    if not (BUNDLED_FONT_DIR / BUNDLED_FONT_NAME).is_file():
        return
    if not manager.has_font(BUNDLED_FONT_NAME):
        manager.build([str(BUNDLED_FONT_DIR)], support_dirs=False)
    if BUNDLED_FONT_NAME not in ezdxf_font_manager.DEFAULT_FONTS:
        ezdxf_font_manager.DEFAULT_FONTS.append(BUNDLED_FONT_NAME)
    manager._fallback_font_name = ""


def find_cjk_font() -> Optional[str]:
    """日本語を描画できるフォントのファイル名を返す。見つからなければ None。

    同梱フォントを先に登録してから `CJK_FONT_CANDIDATES` の順に探す。
    """
    _register_bundled_font()
    manager = ezdxf_fonts.font_manager
    for name in CJK_FONT_CANDIDATES:
        if manager.has_font(name):
            return name
    return None


def _aci_to_hex(aci: int) -> str:
    """ACI 色番号を CSS 色に変換する。7 は黒背景上で白に描かれるため白にする。"""
    if aci == 7:
        return "#ffffff"
    r, g, b = ezdxf_colors.aci2rgb(aci)
    return f"#{r:02x}{g:02x}{b:02x}"


def _read_doc(dxf_bytes: bytes):
    doc, _auditor = recover.read(io.BytesIO(dxf_bytes))
    return doc


def _apply_cjk_font(doc, font_name: str) -> None:
    """描画用に読み込んだ doc（コピー）の全テキストスタイルのフォントを差し替える。"""
    for style in doc.styles:
        style.dxf.font = font_name
        if style.dxf.hasattr("bigfont"):
            style.dxf.bigfont = ""


def normalize_search_text(text: str) -> str:
    """検索の照合用に文字列を正規化する（全角・半角を区別しない NFKC、連続する空白を1つにして前後を除く）。
    ブラウザ側 JS の `normalizeText()` と同じ規則にする。"""
    return " ".join(unicodedata.normalize("NFKC", text or "").split())


class _TextCollectingFrontend(Frontend):
    """描画と同じ経路で、描かれる文字（TEXT・MTEXT・ATTRIB）とその範囲を集める Frontend。

    ブロック内の文字は展開後の実体（WCS）が渡され、非表示（off/frozen・invisible）の文字は渡されない。
    範囲は、その文字を描くときに backend へ渡された輪郭（`draw_filled_paths`）から求める。図形の外接矩形
    （`ezdxf.bbox`）は描画と別の文字幅の見積りで、MTEXT では実際の文字より狭くなったため使わない。
    輪郭が1つも描かれなかった文字（高さが小さすぎるなど）は、画面に出ないので集めない。
    埋め込み MTEXT を持つ ATTRIB は `draw_text_entity` から `draw_mtext_entity` が呼ばれるため、二重に集めない。
    """

    def __init__(self, ctx, out, config, *, collected: list, bbox_cache=None):
        super().__init__(ctx, out, config=config, bbox_cache=bbox_cache)
        self._collected = collected  # [(文字列, (x0, y0, x1, y1), [輪郭の path のリスト, ...])]（WCS）
        self._current: Optional[list] = None  # 描画中の文字: [文字列, x0, y0, x1, y1, 輪郭の呼び出しごとの path リスト]
        backend = out
        original = backend.draw_filled_paths

        def tracked(paths, properties):
            paths = list(paths)
            current = self._current
            if current is not None and paths:
                box = ezdxf_path.bbox(paths, fast=True)
                if box.has_data:
                    current[1] = min(current[1], box.extmin.x)
                    current[2] = min(current[2], box.extmin.y)
                    current[3] = max(current[3], box.extmax.x)
                    current[4] = max(current[4], box.extmax.y)
                current[5].append([p.clone() for p in paths])  # 検索で文字を赤くするため、SVG の要素と突き合わせる
            original(paths, properties)

        backend.draw_filled_paths = tracked

    @staticmethod
    def _text_of(entity) -> str:
        try:
            if isinstance(entity, BaseAttrib) and entity.has_embedded_mtext_entity:
                return entity.virtual_mtext_entity().plain_text()
            return entity.plain_text()
        except Exception:
            return ""

    def _draw_tracked(self, entity, draw) -> None:
        if self._current is not None:  # 外側の文字（埋め込み MTEXT の ATTRIB）の描画中。二重に集めない
            draw()
            return
        text = self._text_of(entity)
        self._current = [text, float("inf"), float("inf"), float("-inf"), float("-inf"), []]
        try:
            draw()
        finally:
            current, self._current = self._current, None
        if current[0].strip() and current[1] <= current[3]:
            self._collected.append((current[0], tuple(current[1:5]), current[5]))

    def draw_text_entity(self, entity, properties) -> None:
        self._draw_tracked(entity, lambda: super(_TextCollectingFrontend, self).draw_text_entity(entity, properties))

    def draw_mtext_entity(self, entity, properties) -> None:
        self._draw_tracked(entity, lambda: super(_TextCollectingFrontend, self).draw_mtext_entity(entity, properties))


def _glyph_map(raw: str, normalized: str, glyph_count: int):
    """照合用の文字列 `normalized` の各文字が、描かれた文字（輪郭 glyph）の何番目かを返す（検索した文字だけを赤くするため）。

    輪郭は空白以外の文字ごとに1つ、読む順に渡される。戻り値:
    - None: 空白以外の文字が順に 0, 1, 2... に対応する（通常。索引に対応表を入れない）
    - list: 正規化で文字数が変わる文字（㈱ → (株) など）があるときの対応表（空白は -1）
    - False: 対応を決められない（輪郭の数が文字数と合わない・サロゲートペア・正規化の結果が合わない）。ラベル全体で示す
    """
    visible = [c for c in raw if not c.isspace()]
    if len(visible) != glyph_count or any(ord(c) > 0xFFFF for c in normalized):
        return False
    chars: List[str] = []
    mapping: List[int] = []
    glyph = -1
    for c in raw:
        if c.isspace():
            pieces = [(" ", -1)]
        else:
            glyph += 1
            pieces = [(ch, -1 if ch.isspace() else glyph) for ch in unicodedata.normalize("NFKC", c)]
        for ch, g in pieces:
            if ch.isspace():
                if chars and chars[-1] != " ":
                    chars.append(" ")
                    mapping.append(-1)
            else:
                chars.append(ch)
                mapping.append(g)
    while chars and chars[-1] == " ":
        chars.pop()
        mapping.pop()
    if "".join(chars) != normalized:
        return False
    mapped = [g for g in mapping if g >= 0]
    if mapped == list(range(glyph_count)):
        return None
    return mapping


def _text_index(collected: list, layer_name: str, matrix) -> List[dict]:
    """集めた文字を、SVG 座標の矩形つきの索引にする（`matrix` は backend.transformation_matrix）。"""
    index: List[dict] = []
    for text, (x0, y0, x1, y1), calls in collected:
        p1, p2 = matrix.transform(Vec3(x0, y0, 0)), matrix.transform(Vec3(x1, y1, 0))
        sx0, sx1 = sorted((p1.x, p2.x))
        sy0, sy1 = sorted((p1.y, p2.y))
        normalized = normalize_search_text(text)
        entry = {"t": text, "n": normalized, "l": layer_name,
                 "b": [round(sx0), round(sy0), max(1, round(sx1 - sx0)), max(1, round(sy1 - sy0))]}
        mapping = _glyph_map(text, normalized, sum(1 for paths in calls for path in paths if len(path)))
        if mapping is False:
            entry["w"] = 1  # 文字ごとの対応が取れない: 検索ではラベル全体を示す
        elif mapping is not None:
            entry["g"] = mapping
        index.append(entry)
    return index


def _tag_glyphs(groups: List[ET.Element], collected: list, matrix, base: int) -> None:
    """文字を描いた SVG の `<path>` に `data-t="<索引の番号>"` を付ける（ブラウザが検索で文字を赤くするため）。

    文字1つの輪郭は backend に渡した path と同じ文字列（`d`）の要素になる（要素は統合されない）ので、同じ変換と書式で
    `d` を作って突き合わせる。見つからない文字は付けない（検索しても赤くならない）。同じ `d` の要素が複数あるときは先頭から順に割り当てる。
    """
    by_d: dict = {}
    for g in groups:
        for el in g.iter():
            if el.tag.split("}")[-1] == "path":
                by_d.setdefault(el.get("d"), []).append(el)
    for offset, (_text, _box, calls) in enumerate(collected):
        for paths in calls:
            parts = []
            for path in paths:
                if len(path):
                    moved = path.clone()
                    moved.transform_inplace(matrix)
                    parts.append(svg.SVGRenderBackend.make_path_str(moved, close=True))
            elements = by_d.get(" ".join(parts))
            if elements:
                elements.pop(0).set("data-t", str(base + offset))


def _draw_layer(doc, layer_name: str, collected: Optional[list] = None) -> svg.SVGBackend:
    """指定レイヤーだけを表示状態にして SVGBackend に描画する。collected を渡すと描かれる文字も集める。"""
    ctx = RenderContext(doc)

    def _override(layer_properties):
        for lp in layer_properties:
            lp.is_visible = lp.layer == layer_name

    ctx.set_layer_properties_override(_override)
    backend = svg.SVGBackend()
    cfg = drawing_config.Configuration(background_policy=drawing_config.BackgroundPolicy.BLACK)
    if collected is None:
        Frontend(ctx, backend, config=cfg).draw_layout(doc.modelspace())
    else:
        _TextCollectingFrontend(ctx, backend, cfg, collected=collected).draw_layout(doc.modelspace())
    return backend


def _prefix_classes(root: ET.Element, prefix: str) -> Tuple[List[ET.Element], List[ET.Element]]:
    """SVG ルートから style 要素群と描画グループを取り出し、クラス名に接頭辞を付ける。"""
    styles: List[ET.Element] = []
    groups: List[ET.Element] = []
    for child in root:
        tag = child.tag.split("}")[-1]
        if tag == "defs":
            for style in child:
                style.text = (style.text or "").replace(".C", f".{prefix}C")
                styles.append(style)
        elif tag == "g":
            for el in child.iter():
                cls = el.get("class")
                if cls:
                    el.set("class", f"{prefix}{cls}")
            groups.append(child)
        # tag == "rect"（背景）は外側で一括して描くため捨てる
    return styles, groups


def render_layers_svg(dxf_bytes: bytes, collect_texts: bool = False) -> PreviewResult:
    """差分DXFのバイト列からカテゴリ別レイヤーの SVG を生成する。

    元の dxf_bytes は変更しない（フォント差し替えは読み込んだ doc に対してのみ行う）。
    collect_texts=True のとき、描かれる文字を `PreviewResult.texts`（検索用の索引）に入れる。
    """
    if not PREVIEW_LAYERS:
        raise RuntimeError("差分DXFのレイヤー色（config.diff_config）がありません")
    doc = _read_doc(dxf_bytes)
    cjk_font = find_cjk_font()
    if cjk_font:
        _apply_cjk_font(doc, cjk_font)

    msp = doc.modelspace()
    counts = {name: 0 for name, _, _ in PREVIEW_LAYERS}
    for entity in msp:
        layer = entity.dxf.layer
        if layer in counts:
            counts[layer] += 1

    result = PreviewResult(cjk_font=cjk_font)
    if not any(counts.values()):
        result.empty = True
        for name, label, aci in PREVIEW_LAYERS:
            result.layers.append(LayerSvg(name, label, _aci_to_hex(aci), 0, ""))
        return result

    # パス1: 全レイヤーを描画して共通の描画範囲（和集合）を求める
    backends = {}
    collected_by_layer = {}
    render_box = BoundingBox2d()
    for name, _label, _aci in PREVIEW_LAYERS:
        if counts[name] == 0:
            continue
        collected = [] if collect_texts else None
        backend = _draw_layer(doc, name, collected)
        backends[name] = backend
        collected_by_layer[name] = collected
        bbox = backend.player().bbox()
        if bbox.has_data:
            render_box = render_box.union(bbox)

    if not render_box.has_data:
        result.empty = True
        for name, label, aci in PREVIEW_LAYERS:
            result.layers.append(LayerSvg(name, label, _aci_to_hex(aci), counts[name], ""))
        return result

    # パス2: 共通の render_box で SVG 化（座標変換が全レイヤーで揃う）
    page = layout.Page(0, 0, layout.Units.mm)
    view_box: Tuple[int, int] = (0, 0)
    for index, (name, label, aci) in enumerate(PREVIEW_LAYERS):
        backend = backends.get(name)
        if backend is None:
            result.layers.append(LayerSvg(name, label, _aci_to_hex(aci), 0, ""))
            continue
        root = backend.get_xml_root_element(page, render_box=render_box)
        vb = [int(float(v)) for v in root.get("viewBox", "0 0 0 0").split()]
        view_box = (vb[2], vb[3])
        styles, groups = _prefix_classes(root, f"L{index}")
        if collect_texts:
            _tag_glyphs(groups, collected_by_layer[name], backend.transformation_matrix, len(result.texts))
        parts = [ET.tostring(s, encoding="unicode") for s in styles]
        parts.append(f'<g class="layer" data-layer="{name}">')
        parts.extend(ET.tostring(g, encoding="unicode") for g in groups)
        parts.append("</g>")
        result.layers.append(LayerSvg(name, label, _aci_to_hex(aci), counts[name], "".join(parts)))
        if collect_texts:
            result.texts.extend(_text_index(collected_by_layer[name], name, backend.transformation_matrix))

    result.view_box = view_box
    return result


# ICADSX で作られた図面は、図面枠・図面情報・寸法込みの完成図をこのペーパースペースに VIEWPORT 越しに持つ
# （モデル空間だけを描くと図面枠が出ない）。DXF-viewer の `_initial_layout_name()` と同じ規則で、名前の有無だけで判定する
PAPER_LAYOUT_NAME = "ICADSX Layout"
# `render_drawing_svg(layout_name=AUTO_LAYOUT)`: PAPER_LAYOUT_NAME のレイアウトがあればそれ、無ければモデル空間を描く
AUTO_LAYOUT = object()


def render_drawing_svg(dxf_bytes: bytes, collect_texts: bool = False, layout_name=None) -> PreviewResult:
    """任意の DXF を、元の色のまま1枚の SVG にする（「他図面の表示」用）。

    差分DXFと違いレイヤーの上書きはしないので、DXF 上で非表示（off/frozen）の画層は描かれない。
    結果は `layers` に1件（name="DRAWING"）だけ持つ。元の dxf_bytes は変更しない。
    collect_texts=True のとき、描かれる文字を `PreviewResult.texts`（レイヤー名は "DRAWING"）に入れる。
    layout_name=None（既定）はモデル空間を描く。ペーパースペースのレイアウト名を渡すと、そのレイアウト（図面枠・図面情報と、
    VIEWPORT 越しのモデル空間）を描く（名前のレイアウトが無ければ例外）。`AUTO_LAYOUT` を渡すと、`PAPER_LAYOUT_NAME` の
    レイアウトがあればそれを、無ければモデル空間を描く（ペーパースペースに描くものが無ければモデル空間で描き直す）。
    描いたレイアウト名は `PreviewResult.layout_name`（モデル空間は None）。
    """
    doc = _read_doc(dxf_bytes)
    cjk_font = find_cjk_font()
    if cjk_font:
        _apply_cjk_font(doc, cjk_font)

    if layout_name is not AUTO_LAYOUT:
        return _render_drawing_layout(doc, cjk_font, collect_texts, layout_name)
    paper = PAPER_LAYOUT_NAME if PAPER_LAYOUT_NAME in doc.layouts.names_in_taborder() else None
    result = _render_drawing_layout(doc, cjk_font, collect_texts, paper)
    if paper is not None and result.empty:
        result = _render_drawing_layout(doc, cjk_font, collect_texts, None)
    return result


def _render_drawing_layout(doc, cjk_font: Optional[str], collect_texts: bool,
                           layout_name: Optional[str]) -> PreviewResult:
    """読み込み済みの doc の1つのレイアウト（None はモデル空間）を、元の色のまま1枚の SVG にする。"""
    msp = doc.modelspace() if layout_name is None else doc.layouts.get(layout_name)
    count = len(msp)
    # ペーパースペースは VIEWPORT ごとにモデル空間を描き直すので、ビューポートから見えない図形を省くキャッシュを渡す
    # （34 VIEWPORT・40MB の図面で 72 秒 → 5 秒）。モデル空間の出力は変えないよう、渡さない
    bbox_cache = None if layout_name is None else ezdxf_bbox.Cache()
    result = PreviewResult(cjk_font=cjk_font, layout_name=layout_name)
    layer = LayerSvg("DRAWING", "図面", "#ffffff", count, "")
    result.layers.append(layer)

    backend = svg.SVGBackend()
    cfg = drawing_config.Configuration(background_policy=drawing_config.BackgroundPolicy.BLACK)
    collected: Optional[list] = [] if collect_texts else None
    if collected is None:
        Frontend(RenderContext(doc), backend, config=cfg, bbox_cache=bbox_cache).draw_layout(msp)
    else:
        _TextCollectingFrontend(RenderContext(doc), backend, cfg, collected=collected,
                                bbox_cache=bbox_cache).draw_layout(msp)
    bbox = backend.player().bbox()
    if not count or not bbox.has_data:
        result.empty = True
        return result

    root = backend.get_xml_root_element(layout.Page(0, 0, layout.Units.mm), render_box=bbox)
    vb = [int(float(v)) for v in root.get("viewBox", "0 0 0 0").split()]
    result.view_box = (vb[2], vb[3])
    styles, groups = _prefix_classes(root, "D0")
    if collected is not None:
        _tag_glyphs(groups, collected, backend.transformation_matrix, 0)
    parts = [ET.tostring(st, encoding="unicode") for st in styles]
    parts.append('<g class="layer" data-layer="DRAWING">')
    parts.extend(ET.tostring(g, encoding="unicode") for g in groups)
    parts.append("</g>")
    layer.inner_svg = "".join(parts)
    if collected is not None:
        result.texts = _text_index(collected, "DRAWING", backend.transformation_matrix)
    return result


_VIEWER_CSS = """
html,body{margin:0;height:100%;background:#000;color:#ddd;
  font-family:-apple-system,"Hiragino Sans","Yu Gothic UI","Meiryo",sans-serif;font-size:13px}
#wrap{display:flex;height:100%}
#side{width:230px;flex:none;padding:8px;box-sizing:border-box;overflow:auto;
  background:#1c1c1c;border-right:1px solid #333}
#side h4{margin:6px 0 4px;font-size:12px;color:#aaa;font-weight:600}
#side label{display:flex;align-items:center;gap:6px;margin:3px 0;cursor:pointer}
#side label.off{opacity:.4;cursor:default}
.sw{display:inline-block;width:12px;height:12px;border:1px solid #666;flex:none}
.cnt{margin-left:auto;color:#888}
button{background:#2d2d2d;color:#ddd;border:1px solid #555;border-radius:4px;
  padding:3px 8px;margin:2px 2px 2px 0;cursor:pointer;font-size:12px}
button:hover{background:#3a3a3a}
#stage{flex:1;min-width:0;position:relative}
#cv{width:100%;height:100%;display:block;cursor:grab;touch-action:none}
#cv.drag{cursor:grabbing}
#cv .layer path{vector-effect:non-scaling-stroke;stroke-width:1px}
#note{position:absolute;right:8px;bottom:6px;color:#777;font-size:11px;pointer-events:none}
#wrap:fullscreen{height:100vh !important}
"""

_VIEWER_JS = """
(function(){
// zoom-sens:begin  ズーム感度（回転量に比例）。テストがこの範囲を Node で実行する
var ZOOM_SENS_KEY = 'dxfViewerZoomSensitivity', ZOOM_SENS_MIN = 0.1, ZOOM_SENS_MAX = 3, ZOOM_SENS_DEFAULT = 1;
var zoomSensMem = ZOOM_SENS_DEFAULT;
function clampZoomSens(v) {
  v = Number(v);
  if (!isFinite(v)) return ZOOM_SENS_DEFAULT;
  return Math.round(Math.min(ZOOM_SENS_MAX, Math.max(ZOOM_SENS_MIN, v)) * 10) / 10;
}
function getZoomSens() {
  try { var s = localStorage.getItem(ZOOM_SENS_KEY); if (s !== null) return clampZoomSens(s); } catch (err) {}
  return zoomSensMem;
}
function setZoomSens(v) {
  zoomSensMem = clampZoomSens(v);
  try { localStorage.setItem(ZOOM_SENS_KEY, String(zoomSensMem)); } catch (err) {}
  return zoomSensMem;
}
// 戻り値は viewBox の幅に掛ける倍率（>1 で縮小表示、<1 で拡大表示）
function zoomFactor(e, sens) {
  var d = e.deltaY;
  if (e.deltaMode === 1) d *= 40; else if (e.deltaMode === 2) d *= 800;  // 行・ページ単位をピクセルに換算
  var rate = e.ctrlKey ? 0.01 : 0.002;  // ピンチ（ctrlKey 付き）は1回の回転量が小さいので係数を大きくする
  var x = Math.max(-0.5, Math.min(0.5, d * rate * sens));  // 1回で跳びすぎないよう上限
  return Math.exp(x);
}
// zoom-sens:end
  var initialHtml='<!doctype html>'+document.documentElement.outerHTML;
  var svg=document.getElementById('cv');
  var vb0=svg.getAttribute('viewBox').split(' ').map(Number);
  var vb=vb0.slice();
  function apply(){svg.setAttribute('viewBox',vb.join(' '));}
  function reset(){vb=vb0.slice();apply();}
  function pt(e){var r=svg.getBoundingClientRect();
    var s=Math.max(vb[2]/r.width,vb[3]/r.height);
    var offx=(r.width-vb[2]/s)/2, offy=(r.height-vb[3]/s)/2;
    return {x:vb[0]+(e.clientX-r.left-offx)*s,y:vb[1]+(e.clientY-r.top-offy)*s,s:s};}
  svg.addEventListener('wheel',function(e){
    e.preventDefault();
    var p=pt(e),k=zoomFactor(e,getZoomSens());
    var nw=vb[2]*k,nh=vb[3]*k;
    if(nw>vb0[2]*20||nw<vb0[2]/2000)return;
    vb=[p.x-(p.x-vb[0])*k,p.y-(p.y-vb[1])*k,nw,nh];apply();
  },{passive:false});
  var drag=null;
  svg.addEventListener('pointerdown',function(e){
    drag={x:e.clientX,y:e.clientY,vb:vb.slice(),s:pt(e).s};
    svg.setPointerCapture(e.pointerId);svg.classList.add('drag');});
  svg.addEventListener('pointermove',function(e){
    if(!drag)return;
    vb=[drag.vb[0]-(e.clientX-drag.x)*drag.s,drag.vb[1]-(e.clientY-drag.y)*drag.s,drag.vb[2],drag.vb[3]];apply();});
  function end(){drag=null;svg.classList.remove('drag');}
  svg.addEventListener('pointerup',end);svg.addEventListener('pointercancel',end);
  svg.addEventListener('dblclick',reset);
  document.getElementById('fit').addEventListener('click',reset);
  var zs=document.querySelector('[data-zoom-sens]'),zv=document.querySelector('[data-zoom-sens-val]');
  if(zs){
    var zsShow=function(v){zs.value=v;if(zv)zv.textContent='\u00d7'+Number(v).toFixed(1);};
    zsShow(getZoomSens());
    zs.addEventListener('input',function(){zsShow(setZoomSens(zs.value));});
  }

  var wrap=document.getElementById('wrap'),fsBtn=document.getElementById('fs'),fsNote=document.getElementById('fsnote');
  function fsLabel(){fsBtn.textContent=document.fullscreenElement?'全画面を終了':'全画面';}
  fsBtn.addEventListener('click',function(){
    fsNote.textContent='';
    if(document.fullscreenElement){document.exitFullscreen();return;}
    var p=wrap.requestFullscreen?wrap.requestFullscreen():null;
    if(!p){fsNote.textContent='この環境では全画面にできません';return;}
    p.catch(function(){fsNote.textContent='この環境では全画面にできません';});});
  document.addEventListener('fullscreenchange',fsLabel);

  var popBtn=document.getElementById('pop');
  if(window.name.indexOf('dxfPreviewPopup')===0){
    wrap.style.height='100%';popBtn.style.display='none';
  }else{
    popBtn.addEventListener('click',function(){
      fsNote.textContent='';
      var w=window.open('','dxfPreviewPopup'+Date.now(),'width=1280,height=860');
      if(!w){fsNote.textContent='ポップアップがブロックされました。ブラウザーで許可してください';return;}
      try{w.document.open();w.document.write(initialHtml);w.document.close();}
      catch(err){w.close();fsNote.textContent='この環境では別ウィンドウを開けません';}});
  }

  var boxes=Array.prototype.slice.call(document.querySelectorAll('input[data-layer]'));
  function show(name,on){
    var g=svg.querySelector('g.layer[data-layer="'+name+'"]');
    if(g)g.style.display=on?'':'none';}
  boxes.forEach(function(b){
    b.addEventListener('change',function(){show(b.getAttribute('data-layer'),b.checked);});});
  document.querySelectorAll('button[data-preset]').forEach(function(btn){
    btn.addEventListener('click',function(){
      var want=btn.getAttribute('data-preset');
      var set=want==='*'?null:want.split(',');
      boxes.forEach(function(b){
        if(b.disabled)return;
        var on=set===null||set.indexOf(b.getAttribute('data-layer'))>=0;
        b.checked=on;show(b.getAttribute('data-layer'),on);});});});
})();
"""


_SEARCH_CSS = """
#side input[type=search]{width:100%;box-sizing:border-box;background:#111;color:#ddd;
  border:1px solid #555;border-radius:4px;padding:4px 6px;font-size:13px;margin:2px 0 4px}
[data-search-count]{color:#ff6a6a;margin-top:4px;min-height:1.2em}
#search-glyphs path{pointer-events:none}
#cv.dim g.layer{opacity:.7}
"""

_SEARCH_JS = """
(function(){
// text-search:begin  文字の照合。テストがこの範囲を Node で実行する
function normalizeText(s) {
  s = String(s == null ? '' : s);
  try { s = s.normalize('NFKC'); } catch (err) {}
  return s.replace(/\\s+/g, ' ').trim();
}
// 一致した範囲 [[開始, 終了), ...]（text と query は normalizeText() 済み）。空の query は一致なし（[]）。
// 部分一致は重なる出現も含めて全て。大文字小文字の変換で文字数が変わる文字があるときは、位置を決められないので null
// （呼び出し側は文字全体を一致として扱う）
function matchRanges(text, query, caseSensitive, exact) {
  if (!query) return [];
  var t = text, q = query;
  if (!caseSensitive) {
    t = text.toLowerCase(); q = query.toLowerCase();
    if (t.length !== text.length) return exact ? (t === q ? null : []) : (t.indexOf(q) >= 0 ? null : []);
  }
  if (exact) return t === q ? [[0, t.length]] : [];
  var out = [], i = t.indexOf(q);
  while (i >= 0) { out.push([i, i + q.length]); i = t.indexOf(q, i + 1); }
  return out;
}
function matchText(text, query, caseSensitive, exact) {
  var r = matchRanges(text, query, caseSensitive, exact);
  return r === null || r.length > 0;
}
// n の各文字に対応する文字の輪郭（glyph）の番号。空白は -1。g（索引の対応表）が無ければ、空白以外を順に 0, 1, 2...
function glyphIndexes(n, g) {
  if (g) return g;
  var out = [], k = 0;
  for (var i = 0; i < n.length; i++) out.push(n.charAt(i) === ' ' ? -1 : k++);
  return out;
}
// 範囲に含まれる glyph の番号 {番号: true}
function selectedGlyphs(idx, ranges) {
  var sel = {};
  ranges.forEach(function (r) { for (var i = r[0]; i < r[1]; i++) if (idx[i] >= 0) sel[idx[i]] = true; });
  return sel;
}
function glyphTotal(idx) {
  var m = -1;
  for (var i = 0; i < idx.length; i++) if (idx[i] > m) m = idx[i];
  return m + 1;
}
// 描画された path の d を glyph ごとに分ける（glyph の先頭だけが絶対座標の M。中の別の輪郭は相対の m）
function splitGlyphs(d) {
  return String(d == null ? '' : d).split(/(?=M)/).filter(function (x) { return x.length > 0; });
}
// text-search:end
  var svg=document.getElementById('cv'),glyphsG=document.getElementById('search-glyphs');
  var q=document.querySelector('[data-search-q]'),cs=document.querySelector('[data-search-case]'),
      ex=document.querySelector('[data-search-exact]'),countEl=document.querySelector('[data-search-count]');
  var items=[];
  try{items=JSON.parse(document.getElementById('text-index').textContent||'[]');}catch(err){}
  var glyphMap=null;
  var HIT_COLOR='#ff2a2a';
  function layerOn(name){var b=document.querySelector('input[data-layer="'+name+'"]');return !b||b.checked;}
  // 赤い文字をレイヤーの ON/OFF に合わせる。表示中の一致が1つでもあるときだけ、図面を薄くする
  function sync(){
    var visible=0;
    Array.prototype.forEach.call(glyphsG.childNodes,function(r){
      var on=layerOn(r.getAttribute('data-hit-layer'));
      r.style.display=on?'':'none';
      if(on)visible++;});
    svg.classList.toggle('dim',visible>0);}
  // 文字を描いた path（data-t = 索引の番号）。最初の検索のときに集める
  function pathsOf(k){
    if(glyphMap===null){
      glyphMap={};
      Array.prototype.forEach.call(svg.querySelectorAll('g.layer path[data-t]'),function(el){
        var t=el.getAttribute('data-t');(glyphMap[t]=glyphMap[t]||[]).push(el);});}
    return glyphMap[k]||[];}
  function clearHits(){
    while(glyphsG.firstChild)glyphsG.removeChild(glyphsG.firstChild);
    svg.classList.remove('dim');}
  // 一致した文字の輪郭を、元の path の複製として赤で重ねる。範囲（ranges）があれば、その文字だけにする。
  // 範囲が決められない（null）・対応が合わないときは、ラベル全体にする
  function addHit(it,k,ranges){
    var els=pathsOf(k),sel=null,perEl=null;
    if(ranges!==null&&!it.w){
      var idx=glyphIndexes(it.n,it.g),total=0;
      perEl=els.map(function(el){var p=splitGlyphs(el.getAttribute('d'));total+=p.length;return p;});
      if(total===glyphTotal(idx))sel=selectedGlyphs(idx,ranges);}
    var offset=0;
    els.forEach(function(el,j){
      var d=null;
      if(sel){
        var chosen=[];
        perEl[j].forEach(function(part,i){if(sel[offset+i])chosen.push(part);});
        offset+=perEl[j].length;
        if(!chosen.length)return;
        d=chosen.join(' ');}
      var c=el.cloneNode(false);
      c.removeAttribute('data-t');
      if(d!==null)c.setAttribute('d',d);
      c.style.fill=HIT_COLOR;c.style.fillOpacity='1';
      // 全体表示で小さい文字も見えるよう、画面上で一定の細い縁を付ける
      c.style.stroke=HIT_COLOR;c.style.strokeWidth='1px';c.style.vectorEffect='non-scaling-stroke';
      c.setAttribute('data-hit-layer',it.l);
      glyphsG.appendChild(c);});}
  function run(){
    clearHits();
    var qn=normalizeText(q.value);
    if(!qn){countEl.textContent='';return;}
    var n=0;
    items.forEach(function(it,k){
      var ranges=matchRanges(it.n,qn,cs.checked,ex.checked);
      if(ranges!==null&&!ranges.length)return;
      n++;addHit(it,k,ranges);});
    countEl.textContent=n?n+' 件':'一致なし';
    sync();}
  function clearAll(){q.value='';clearHits();countEl.textContent='';}
  document.querySelector('[data-search-run]').addEventListener('click',run);
  document.querySelector('[data-search-clear]').addEventListener('click',clearAll);
  q.addEventListener('keydown',function(e){if(e.key==='Enter'){e.preventDefault();run();}});
  [cs,ex].forEach(function(c){c.addEventListener('change',function(){if(q.value)run();});});
  document.querySelectorAll('input[data-layer]').forEach(function(b){b.addEventListener('change',sync);});
  document.querySelectorAll('button[data-preset]').forEach(function(b){b.addEventListener('click',sync);});
})();
"""


def _search_panel_html() -> str:
    """左パネル先頭の Search 欄（レイヤーのチェックボックスの目印 `data-layer` は使わない）。"""
    return (
        '<h4>Search</h4>'
        '<input type="search" data-search-q placeholder="ラベルを検索" autocomplete="off">'
        '<label><input type="checkbox" data-search-case><span>大文字小文字を区別</span></label>'
        '<label><input type="checkbox" data-search-exact><span>完全一致</span></label>'
        '<div><button data-search-run>検索</button><button data-search-clear>クリア</button></div>'
        '<div data-search-count></div>'
    )


def _search_index_script(result: PreviewResult) -> str:
    """検索の索引を JSON で埋め込む（`<` は \\u003c にして `</script>` を含む文字でも壊れない）。"""
    payload = json.dumps(result.texts, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return f'<script type="application/json" id="text-index">{payload}</script>'


def build_viewer_html(result: PreviewResult, height_px: int = 720, layer_panel: bool = True,
                      search_panel: bool = False) -> str:
    """自己完結した HTML（inline SVG + CSS + 素の JS）を生成する。外部参照は含まない。

    layer_panel=False のとき、左パネルは操作（全体表示・全画面・別ウィンドウ）と操作方法だけにする（他図面用）。
    search_panel=True のとき、左パネルの先頭に Search 欄を出し、`result.texts`（`collect_texts=True` で作る索引）を
    埋め込む。False（既定）の HTML は Search の有無で変わらない。
    """
    if result.empty:
        return (
            f'<div style="height:{height_px}px;display:flex;align-items:center;'
            'justify-content:center;background:#000;color:#aaa;font-family:sans-serif">'
            "描画対象のエンティティがありません</div>"
        )

    w, h = result.view_box
    layer_rows = []
    for layer in result.layers:
        disabled = layer.count == 0
        layer_rows.append(
            f'<label class="{"off" if disabled else ""}">'
            f'<input type="checkbox" data-layer="{html.escape(layer.name)}" '
            f'{"disabled" if disabled else "checked"}>'
            f'<span class="sw" style="background:{layer.color_hex}"></span>'
            f"<span>{html.escape(layer.label)}</span>"
            f'<span class="cnt">{layer.count}</span></label>'
        )
    preset_buttons = []
    for label, names in PRESETS:
        value = "*" if names is None else ",".join(names)
        preset_buttons.append(f'<button data-preset="{html.escape(value)}">{html.escape(label)}</button>')

    if layer_panel:
        panel_top = (f'<h4>表示プリセット</h4>{"".join(preset_buttons)}'
                     f'<h4>レイヤー</h4>{"".join(layer_rows)}')
        side_style = ""
    else:
        panel_top = ""
        side_style = ' style="width:160px"'
    # search_extra（索引・Search の JS・CSS）は viewer の JS より前に置く。別ウィンドウは、viewer の JS が実行された
    # 時点の `document.documentElement.outerHTML`（initialHtml）から作るため、後ろに置くと別ウィンドウに入らない
    search_extra = ""
    hits_layer = ""
    if search_panel:
        panel_top = _search_panel_html() + panel_top
        if not layer_panel:
            side_style = ""  # Search 欄が入るので、既定の幅（230px）にする
        hits_layer = ('<g id="search-glyphs" fill-rule="evenodd" stroke-linecap="round" stroke-linejoin="round"></g>')
        search_extra = (f"<style>{_SEARCH_CSS}</style>{_search_index_script(result)}"
                        f"<script>{_SEARCH_JS}</script>")

    body = "".join(layer.inner_svg for layer in result.layers)
    font_note = "" if result.cjk_font else "日本語フォントが見つからないため、日本語の文字は表示されません。"
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>{_VIEWER_CSS}</style></head>
<body><div id="wrap" style="height:{height_px}px">
<div id="side"{side_style}>
{panel_top}
<h4>操作</h4><button id="fit">全体表示</button><button id="fs">全画面</button><button id="pop">別ウィンドウ</button><div id="fsnote" style="color:#e8a"></div>
<div class="zoom-sens" style="margin-top:6px"><label style="display:flex;align-items:center;gap:6px;margin:0;cursor:default">
<span>ズーム感度</span><input type="range" data-zoom-sens min="0.1" max="3" step="0.1" value="1" style="flex:1;min-width:60px">
<span data-zoom-sens-val>×1.0</span></label>
<div style="color:#888;font-size:11px">タッチパッドで速すぎるときは左へ</div></div>
<div style="color:#888;margin-top:6px;line-height:1.5">ホイール・ピンチ: 拡大縮小<br>ドラッグ: 移動<br>ダブルクリック: 全体表示</div>
<div style="color:#e8a;margin-top:8px">{html.escape(font_note)}</div>
</div>
<div id="stage"><svg id="cv" xmlns="{SVG_NS}" viewBox="0 0 {w} {h}" preserveAspectRatio="xMidYMid meet">
<rect x="0" y="0" width="{w}" height="{h}" fill="#000"/>{body}{hits_layer}</svg>
<div id="note">線幅は拡大しても一定です</div></div>
</div>{search_extra}<script>{_VIEWER_JS}</script></body></html>"""
