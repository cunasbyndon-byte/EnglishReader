import os
import sys
import ctypes
import re
import json
import sqlite3
import shutil
import threading
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from datetime import datetime

import flet as ft
from pypdf import PdfReader


# =============================================================================
# 1. 路径与数据库初始化（兼容 Windows 本地调试与 iOS 沙盒持久化）
# =============================================================================
BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
DICT_DB_PATH = ASSETS_DIR / "dict.db"

STORAGE_ROOT = Path(
    os.environ.get("FLET_APP_STORAGE_DATA", str(BASE_DIR.parent / ".local_data"))
)
STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
VOCAB_DB_PATH = STORAGE_ROOT / "vocab.db"
BOOKS_DIR = STORAGE_ROOT / "books"
BOOKS_DIR.mkdir(parents=True, exist_ok=True)


def init_vocab_db() -> None:
    with sqlite3.connect(VOCAB_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                file_path TEXT NOT NULL DEFAULT '',
                total_pages INTEGER NOT NULL DEFAULT 0,
                current_page INTEGER NOT NULL DEFAULT 0,
                pages_json TEXT NOT NULL DEFAULT '[]',
                added_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vocab (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word TEXT NOT NULL UNIQUE,
                phonetic TEXT DEFAULT '',
                translation TEXT DEFAULT '',
                definition TEXT DEFAULT '',
                context TEXT DEFAULT '',
                added_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.commit()


# =============================================================================
# 2. 句子提取辅助（避免把 Mr. / Mrs. 等缩写误判为句号）
# =============================================================================
ABBREVS = {
    "mr.", "mrs.", "ms.", "dr.", "st.", "prof.",
    "jr.", "sr.", "no.", "vs.", "etc.", "rev.", "capt.", "col.",
}


def _is_sentence_end(token: str) -> bool:
    stripped = token.rstrip("'\"”’)]}")
    if not stripped or stripped[-1] not in ".!?":
        return False
    if stripped.lower() in ABBREVS:
        return False
    if len(stripped) == 2 and stripped[0].isupper() and stripped[1] == ".":
        return False
    return True


def extract_current_sentence(para_text: str, tok_idx: int) -> str:
    """根据点击的词索引，精准截取所在的完整英文句子"""
    tokens = para_text.split(" ")
    if not tokens:
        return ""
    tok_idx = max(0, min(tok_idx, len(tokens) - 1))

    start = tok_idx
    while start > 0 and not _is_sentence_end(tokens[start - 1]):
        start -= 1

    end = tok_idx
    while end < len(tokens) - 1 and not _is_sentence_end(tokens[end]):
        end += 1

    return " ".join(tokens[start : end + 1]).strip()


# =============================================================================
# 3. PDF 清洗提取：过滤页眉页脚 + 首字下沉归位 + 还原自然段 + 拼接断词 + 空白页兜底
# =============================================================================
def extract_clean_pdf_pages(
    pdf_path: str,
    top_margin_ratio: float = 0.12,
    bottom_margin_ratio: float = 0.12,
) -> list[str]:
    reader = PdfReader(pdf_path)
    raw_pages: list[list[str]] = []

    for page in reader.pages:
        box = page.mediabox
        page_bottom = float(box.bottom)
        page_height = float(box.top) - page_bottom
        if page_height <= 0:
            raw_pages.append([])
            continue

        # 收集正文区域内的文本碎片: (x, y, text, eff_font_size)
        raw_frags: list[tuple[float, float, str, float]] = []

        def visitor_body(text, cm, tm, font_dict, font_size):
            if not text or not text.strip():
                return
            x = cm[0] * tm[4] + cm[2] * tm[5] + cm[4]
            y = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
            rel_y = (y - page_bottom) / page_height
            if bottom_margin_ratio <= rel_y <= (1.0 - top_margin_ratio):
                scale_y = abs(tm[3]) if tm[3] != 0 else 1.0
                eff_size = abs((font_size or 10.0) * scale_y)
                raw_frags.append((x, y, text, eff_size))

        try:
            page.extract_text(visitor_text=visitor_body)
        except Exception:
            raw_frags = []

        if not raw_frags:
            fallback = (page.extract_text() or "").strip()
            raw_pages.append([fallback] if fallback else [])
            continue

        # 估算本页正文常见字号，用于识别首字下沉（Drop Cap）
        sizes = sorted(f[3] for f in raw_frags if f[3] > 0)
        body_size = sizes[len(sizes) // 2] if sizes else 10.0

        drop_caps: list[tuple[float, float, str, float]] = []
        fragments: list[tuple[float, float, str]] = []
        for x, y, text, sz in raw_frags:
            stripped = text.strip()
            # 单个大写字母且字号明显大于正文（>= 1.45倍），判定为首字下沉
            if len(stripped) == 1 and stripped.isupper() and sz >= body_size * 1.45:
                drop_caps.append((x, y, stripped, sz))
            else:
                fragments.append((x, y, text))

        # 按 Y 从上到下、X 从左到右聚合成行
        fragments.sort(key=lambda item: (-round(item[1] / 3.0), item[0]))
        lines: list[tuple[float, float, str]] = []
        for x, y, text in fragments:
            if lines and abs(lines[-1][1] - y) <= 3.5:
                prev_x, prev_y, prev_text = lines[-1]
                sep = "" if (prev_text.endswith(" ") or text.startswith(" ")) else " "
                lines[-1] = (prev_x, prev_y, prev_text + sep + text)
            else:
                lines.append((x, y, text.strip()))

        # 将首字下沉字母归位拼回其右侧最上方那一行的开头（不删除任何字母）
        for dx, dy, letter, dsize in drop_caps:
            target_idx = None
            for i, (lx, ly, ltext) in enumerate(lines):
                if (dy - 4.0) <= ly <= (dy + dsize * 1.3) and lx >= (dx - 2.0):
                    target_idx = i
                    break  # lines 已按从上到下排序，第一个命中的就是首行
            if target_idx is not None:
                lx, ly, ltext = lines[target_idx]
                lines[target_idx] = (dx, ly, letter + ltext)
            else:
                # 若未找到匹配行，按原坐标保留，确保不丢字
                lines.append((dx, dy, letter))
                lines.sort(key=lambda item: (-item[1], item[0]))

        xs = sorted(line[0] for line in lines if line[2])
        body_left_x = xs[max(0, int(len(xs) * 0.15))] if xs else 0.0

        y_gaps = [
            lines[i - 1][1] - lines[i][1]
            for i in range(1, len(lines))
            if 4 < (lines[i - 1][1] - lines[i][1]) < 40
        ]
        typical_gap = sorted(y_gaps)[len(y_gaps) // 2] if y_gaps else 14.0

        paragraphs: list[str] = []
        for idx, (lx, ly, ltext) in enumerate(lines):
            ltext = re.sub(r"\s+", " ", ltext).strip()
            if not ltext:
                continue
            if not paragraphs:
                paragraphs.append(ltext)
                continue

            prev_y = lines[idx - 1][1]
            is_indented = (lx - body_left_x) > 6.0
            is_large_gap = (prev_y - ly) > (typical_gap * 1.35)

            prev_text = paragraphs[-1].rstrip()
            # 章节/卷标题（如 CHAPTER III, VOLUME I）强制独立成段
            is_prev_heading = prev_text.isupper() and len(prev_text) < 40
            prev_ended = prev_text.endswith((".", "!", "?", ":", '"', "'", "”", "’"))
            starts_lower = bool(ltext) and ltext[0].islower()
            is_broken_sentence = (not prev_ended) and starts_lower and (not is_prev_heading)

            if is_prev_heading or ((is_indented or is_large_gap) and not is_broken_sentence):
                paragraphs.append(ltext)
            else:
                if paragraphs[-1].endswith("-") and not paragraphs[-1].endswith("--"):
                    paragraphs[-1] = paragraphs[-1][:-1] + ltext
                else:
                    paragraphs[-1] = paragraphs[-1] + " " + ltext

        raw_pages.append(paragraphs)

    # 跨页高频重复首尾行兜底清理（忽略数字页码）
    def normalize_line(s: str) -> str:
        return re.sub(r"\d+", "", s).strip().lower()

    edge_counter = Counter()
    total_pages = max(1, len(raw_pages))
    for paras in raw_pages:
        if not paras:
            continue
        if len(paras[0]) < 80:
            edge_counter[normalize_line(paras[0])] += 1
        if len(paras) > 1 and len(paras[-1]) < 80:
            edge_counter[normalize_line(paras[-1])] += 1

    repeated_edges = {
        norm
        for norm, cnt in edge_counter.items()
        if norm and cnt >= max(3, int(total_pages * 0.25))
    }

    cleaned_pages: list[str] = []
    for idx, paras in enumerate(raw_pages):
        if paras and normalize_line(paras[0]) in repeated_edges:
            paras = paras[1:]
        if paras and normalize_line(paras[-1]) in repeated_edges:
            paras = paras[:-1]

        page_str = "\n\n".join(paras).strip()

        if len(page_str) < 20:
            raw_text = (reader.pages[idx].extract_text() or "").strip()
            if raw_text:
                raw_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
                if raw_lines and normalize_line(raw_lines[0]) in repeated_edges:
                    raw_lines = raw_lines[1:]
                if raw_lines and normalize_line(raw_lines[-1]) in repeated_edges:
                    raw_lines = raw_lines[:-1]
                page_str = "\n\n".join(raw_lines)

        cleaned_pages.append(page_str)

    return cleaned_pages


# =============================================================================
# 4. 词典与翻译引擎：离线 ECDICT + 词形还原 + 短语/专有名词/整句在线兜底
# =============================================================================
class DictionaryEngine:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.has_offline = db_path.exists()

    def _query_offline_exact(self, term: str) -> dict | None:
        if not self.has_offline:
            return None
        try:
            with sqlite3.connect(self.db_path) as conn:
                cur = conn.execute(
                    "SELECT word, phonetic, definition, translation FROM stardict "
                    "WHERE LOWER(word) = LOWER(?) LIMIT 1",
                    (term,),
                )
                row = cur.fetchone()
                if row:
                    return {
                        "word": row[0],
                        "phonetic": (row[1] or "").strip(),
                        "definition": (row[2] or "").strip(),
                        "translation": (row[3] or "").replace("\\n", "\n").strip(),
                        "source": "离线词典",
                    }
        except Exception:
            pass
        return None

    def _generate_lemma_candidates(self, word: str) -> list[str]:
        w = word.lower().strip()
        cands = [w]
        if w.endswith("ies") and len(w) > 4:
            cands.append(w[:-3] + "y")
        if w.endswith("ied") and len(w) > 4:
            cands.append(w[:-3] + "y")
        if w.endswith("es") and len(w) > 3:
            cands.append(w[:-2])
        if w.endswith("s") and len(w) > 2:
            cands.append(w[:-1])
        if w.endswith("ed") and len(w) > 3:
            cands.append(w[:-2])
            cands.append(w[:-1])
        if w.endswith("ing") and len(w) > 4:
            cands.append(w[:-3])
            cands.append(w[:-3] + "e")
        if w.endswith("ly") and len(w) > 4:
            cands.append(w[:-2])
        return list(dict.fromkeys(cands))

    def _query_online_fallback(self, term: str, is_proper_noun: bool = False) -> dict:
        phonetic = ""
        definition = ""
        translation = ""

        # 1) 优先查有道词典完整释义接口（返回全部词性与所有中文意思 + 音标）
        try:
            yd_url = "https://dict.youdao.com/jsonapi?q=" + urllib.parse.quote(term)
            req = urllib.request.Request(yd_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ec_words = data.get("ec", {}).get("word", [])
                if ec_words:
                    w0 = ec_words[0]
                    phonetic = (w0.get("usphone") or w0.get("ukphone") or "").strip()
                    meanings = []
                    for tr_item in w0.get("trs", []):
                        for tr in tr_item.get("tr", []):
                            i_list = tr.get("l", {}).get("i", [])
                            if i_list and isinstance(i_list[0], str):
                                meanings.append(i_list[0].strip())
                    if meanings:
                        translation = "\n".join(meanings)
        except Exception:
            pass

        # 2) 有道 suggest 接口兜底（同样包含多词性全量中文释义）
        if not translation:
            try:
                sug_url = (
                    "https://dict.youdao.com/suggest?num=1&ver=3.0&doctype=json&cache=false&le=en&q="
                    + urllib.parse.quote(term)
                )
                req = urllib.request.Request(sug_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    sdata = json.loads(resp.read().decode("utf-8"))
                    entries = sdata.get("data", {}).get("entries", [])
                    if entries and entries[0].get("entry", "").lower() == term.lower():
                        explain = (entries[0].get("explain") or "").strip()
                        if explain:
                            # 按词性前缀自动换行，方便阅读
                            translation = re.sub(
                                r"\s+(?=(?:n|v|vt|vi|adj|adv|prep|conj|pron|art|int|num)\.)",
                                "\n",
                                explain,
                            )
            except Exception:
                pass

        # 3) 最终兜底：MyMemory 翻译（适合多词短语或生僻地名/人名）
        if not translation:
            try:
                url = (
                    "https://api.mymemory.translated.net/get?q="
                    + urllib.parse.quote(term)
                    + "&langpair=en|zh-CN"
                )
                req = urllib.request.Request(url, headers={"User-Agent": "EnglishReader/1.0"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    trans = data.get("responseData", {}).get("translatedText", "")
                    if trans and trans.lower() != term.lower():
                        translation = trans.strip()
            except Exception:
                pass

        # 4) 单词补充音标/英文释义（若上面未拿到音标）
        if " " not in term and (not phonetic or not definition):
            try:
                url = "https://api.dictionaryapi.dev/api/v2/entries/en/" + urllib.parse.quote(term)
                req = urllib.request.Request(url, headers={"User-Agent": "EnglishReader/1.0"})
                with urllib.request.urlopen(req, timeout=4) as resp:
                    arr = json.loads(resp.read().decode("utf-8"))
                    if isinstance(arr, list) and arr:
                        entry = arr[0]
                        if not phonetic:
                            phonetic = (entry.get("phonetic") or "").strip("/")
                            if not phonetic:
                                for p in entry.get("phonetics", []):
                                    if p.get("text"):
                                        phonetic = p["text"].strip("/")
                                        break
                        meanings = entry.get("meanings", [])
                        defs = []
                        for m in meanings[:2]:
                            pos = m.get("partOfSpeech", "")
                            for d in m.get("definitions", [])[:1]:
                                defs.append(f"{pos}. {d.get('definition', '')}")
                        definition = "\n".join(defs)
            except Exception:
                pass

        # 5) 专有名词/地名背景简介（Wikipedia 摘要兜底）
        if is_proper_noun and not definition:
            try:
                wiki_url = (
                    "https://en.wikipedia.org/api/rest_v1/page/summary/"
                    + urllib.parse.quote(term.replace(" ", "_"))
                )
                req = urllib.request.Request(wiki_url, headers={"User-Agent": "EnglishReader/1.0"})
                with urllib.request.urlopen(req, timeout=4) as resp:
                    wdata = json.loads(resp.read().decode("utf-8"))
                    extract = (wdata.get("extract") or "").strip()
                    if extract:
                        definition = extract[:220] + ("..." if len(extract) > 220 else "")
            except Exception:
                pass

        tag = "专有名词/地名" if is_proper_noun else ("短语/词组" if " " in term else "在线词典")
        return {
            "word": term,
            "phonetic": phonetic,
            "definition": definition,
            "translation": translation or "未找到释义（请检查网络连接或确认拼写）",
            "source": tag,
        }

    def lookup(self, raw_term: str, is_proper_noun: bool = False) -> dict:
        term = re.sub(r"\s+", " ", raw_term).strip(" '\".,;:!?()[]{}—-")
        if not term:
            return {
                "word": raw_term,
                "phonetic": "",
                "definition": "",
                "translation": "无效词汇",
                "source": "提示",
            }

        # 优先离线精确匹配
        res = self._query_offline_exact(term)
        if res:
            if " " in term:
                res["source"] = "离线短语"
            elif is_proper_noun:
                res["source"] = "专有名词"
            return res

        # 单词词形还原后再次离线匹配
        if " " not in term:
            for cand in self._generate_lemma_candidates(term):
                res = self._query_offline_exact(cand)
                if res:
                    res["word"] = f"{term} ({res['word']})" if cand != term.lower() else res["word"]
                    return res

        # 离线未命中走在线兜底
        return self._query_online_fallback(term, is_proper_noun=is_proper_noun)

    def translate_sentence(self, sentence: str) -> str:
        clean = re.sub(r"\s+", " ", sentence).strip()
        if not clean:
            return ""
        query_text = clean[:450]
        try:
            url = (
                "https://api.mymemory.translated.net/get?q="
                + urllib.parse.quote(query_text)
                + "&langpair=en|zh-CN"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "EnglishReader/1.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                trans = (data.get("responseData", {}).get("translatedText") or "").strip()
                if trans:
                    return trans
        except Exception:
            pass
        return "（当前离线或网络超时，暂无法获取整句翻译）"


# =============================================================================
# 5. 主应用界面（完整适配 Flet 1.1.4）
# =============================================================================
def main(page: ft.Page):
    init_vocab_db()
    dict_engine = DictionaryEngine(DICT_DB_PATH)

    page.title = "EnglishReader"
    page.theme_mode = ft.ThemeMode.LIGHT
    page.bgcolor = "#F7F4EB"  # 护眼米白纸张背景
    page.padding = 0
    page.window.width = 410
    page.window.height = 820

    # 状态变量
    state = {
        "tab": 0,  # 0: 书架, 1: 阅读, 2: 单词本
        "book_id": None,
        "book_title": "",
        "pages": [],
        "current_page": 0,
        "font_size": 19,
        "phrase_mode": False,
        "selected_tokens": [],  # [(para_idx, tok_idx, clean_word)]
    }

    # 语音缓存目录与链接打开服务
    tts_cache_dir = STORAGE_ROOT / "tts_cache"
    tts_cache_dir.mkdir(parents=True, exist_ok=True)

    url_launcher = ft.UrlLauncher() if hasattr(ft, "UrlLauncher") else None
    if url_launcher is not None:
        page.services.append(url_launcher)

    def _play_mp3_windows(mp3_path: str):
        """调用 Windows 系统自带 winmm.dll 静默播放 MP3，不跳转浏览器"""
        mci = ctypes.windll.winmm.mciSendStringW
        alias = "er_tts"
        mci(f"close {alias}", None, 0, None)
        mci(f'open "{mp3_path}" type mpegvideo alias {alias}', None, 0, None)
        mci(f"play {alias}", None, 0, None)

    def play_pronunciation(text: str, accent: int = 2):
        """accent=2 美音, accent=1 英音"""
        clean = re.sub(r"\(.*?\)", "", text).strip()
        if not clean:
            return
        tts_url = (
            "https://dict.youdao.com/dictvoice?audio="
            + urllib.parse.quote(clean)
            + f"&type={accent}"
        )

        # Windows 端：后台下载并静默播放（支持本地缓存，重复点击秒播）
        if sys.platform == "win32":
            def _worker():
                safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", clean.lower())[:40]
                mp3_file = tts_cache_dir / f"{accent}_{safe_name}.mp3"
                try:
                    if not mp3_file.exists() or mp3_file.stat().st_size == 0:
                        req = urllib.request.Request(
                            tts_url, headers={"User-Agent": "EnglishReader/1.0"}
                        )
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            mp3_file.write_bytes(resp.read())
                    _play_mp3_windows(str(mp3_file))
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True).start()
            return

        # iOS / 其他平台兜底
        if url_launcher is not None:
            page.run_task(url_launcher.launch_url, tts_url)
        elif hasattr(page, "launch_url"):
            page.launch_url(tts_url)

    def show_snack(msg: str):
        sb = ft.SnackBar(ft.Text(msg), duration=2000)
        if hasattr(page, "show_dialog"):
            page.show_dialog(sb)
        else:
            page.overlay.append(sb)
            sb.open = True
            page.update()

    # -------------------------------------------------------------------------
    # 数据库读写辅助
    # -------------------------------------------------------------------------
    def get_all_books():
        with sqlite3.connect(VOCAB_DB_PATH) as conn:
            return conn.execute(
                "SELECT id, title, total_pages, current_page, added_at FROM books ORDER BY id DESC"
            ).fetchall()

    def load_book(book_id: int):
        with sqlite3.connect(VOCAB_DB_PATH) as conn:
            row = conn.execute(
                "SELECT id, title, pages_json, current_page FROM books WHERE id = ?",
                (book_id,),
            ).fetchone()
        if not row:
            return
        state["book_id"] = row[0]
        state["book_title"] = row[1]
        state["pages"] = json.loads(row[2])
        state["current_page"] = min(row[3], max(0, len(state["pages"]) - 1))
        state["selected_tokens"] = []
        state["tab"] = 1
        nav_bar.selected_index = 1
        render_current_tab()

    def save_book_progress():
        if state["book_id"] is None:
            return
        with sqlite3.connect(VOCAB_DB_PATH) as conn:
            conn.execute(
                "UPDATE books SET current_page = ? WHERE id = ?",
                (state["current_page"], state["book_id"]),
            )
            conn.commit()

    def delete_book(book_id: int):
        with sqlite3.connect(VOCAB_DB_PATH) as conn:
            conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
            conn.commit()
        if state["book_id"] == book_id:
            state["book_id"] = None
            state["pages"] = []
        render_current_tab()

    def add_to_vocab(word: str, phonetic: str, translation: str, definition: str, context: str):
        with sqlite3.connect(VOCAB_DB_PATH) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO vocab (word, phonetic, translation, definition, context, added_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    word,
                    phonetic,
                    translation,
                    definition,
                    context[:200],
                    datetime.now().strftime("%Y-%m-%d %H:%M"),
                ),
            )
            conn.commit()
        show_snack(f"已加入单词本：{word}")

    # -------------------------------------------------------------------------
    # 底部查词、发音与整句异步翻译卡片
    # -------------------------------------------------------------------------
    def open_lookup_sheet(term: str, context_sentence: str = "", is_proper_noun: bool = False):
        info = dict_engine.lookup(term, is_proper_noun=is_proper_noun)
        display_word = info["word"]
        phonetic = info["phonetic"]
        translation = info["translation"]
        definition = info["definition"]
        source_tag = info["source"]

        phonetic_row_controls = [
            ft.Container(
                on_click=lambda _: play_pronunciation(term, accent=2),
                ink=True,
                padding=ft.Padding.symmetric(horizontal=10, vertical=6),
                bgcolor="#EEF2FF",
                border_radius=8,
                content=ft.Row(
                    tight=True,
                    spacing=6,
                    controls=[
                        ft.Icon(ft.Icons.VOLUME_UP, size=18, color="#2563EB"),
                        ft.Text(
                            f"[{phonetic}]" if phonetic else "点击朗读美音",
                            size=14 if phonetic else 13,
                            color="#1E3A8A",
                        ),
                    ],
                ),
            ),
            ft.TextButton(
                "英音",
                icon=ft.Icons.RECORD_VOICE_OVER,
                on_click=lambda _: play_pronunciation(term, accent=1),
            ),
        ]

        body_controls = [
            ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Row(
                        spacing=8,
                        expand=True,
                        wrap=True,
                        controls=[
                            ft.Text(
                                display_word,
                                size=21,
                                weight=ft.FontWeight.BOLD,
                                color="#111827",
                            ),
                            ft.Container(
                                padding=ft.Padding.symmetric(horizontal=8, vertical=2),
                                bgcolor="#E5E7EB",
                                border_radius=6,
                                content=ft.Text(source_tag, size=11, color="#374151"),
                            ),
                        ],
                    ),
                    ft.FilledButton(
                        "+ 单词本",
                        on_click=lambda _: add_to_vocab(
                            display_word, phonetic, translation, definition, context_sentence
                        ),
                    ),
                ],
            ),
            ft.Row(spacing=8, controls=phonetic_row_controls),
            ft.Divider(height=12, color="#E5E7EB"),
            ft.Text("中文释义", size=12, weight=ft.FontWeight.BOLD, color="#6B7280"),
            ft.Text(translation, size=15, color="#1F2937", selectable=True),
        ]

        if definition:
            body_controls.extend(
                [
                    ft.Text("英文释义 / 背景", size=12, weight=ft.FontWeight.BOLD, color="#6B7280"),
                    ft.Text(definition, size=13, color="#4B5563", selectable=True),
                ]
            )

        sentence_trans_text = None
        if context_sentence:
            sentence_trans_text = ft.Text(
                "正在翻译当前句子...",
                size=13,
                color="#2563EB",
                selectable=True,
            )
            body_controls.extend(
                [
                    ft.Text("当前句子与翻译", size=12, weight=ft.FontWeight.BOLD, color="#6B7280"),
                    ft.Container(
                        padding=10,
                        bgcolor="#F9FAFB",
                        border_radius=8,
                        content=ft.Column(
                            spacing=6,
                            controls=[
                                ft.Text(
                                    context_sentence,
                                    size=13,
                                    italic=True,
                                    color="#374151",
                                    selectable=True,
                                ),
                                ft.Divider(height=6, color="#E5E7EB"),
                                sentence_trans_text,
                            ],
                        ),
                    ),
                ]
            )

        bs = ft.BottomSheet(
            bgcolor="#FFFFFF",
            show_drag_handle=True,
            content=ft.Container(
                padding=ft.Padding.only(left=20, right=20, top=4, bottom=28),
                content=ft.Column(
                    tight=True,
                    scroll=ft.ScrollMode.AUTO,
                    spacing=10,
                    controls=body_controls,
                ),
            ),
        )
        if hasattr(page, "show_dialog"):
            page.show_dialog(bs)
        else:
            page.overlay.append(bs)
            bs.open = True
            page.update()

        # 弹窗打开后在后台线程请求整句翻译，避免界面卡顿
        if context_sentence and sentence_trans_text is not None:
            def _fetch_sentence_trans():
                translated = dict_engine.translate_sentence(context_sentence)
                sentence_trans_text.value = translated
                sentence_trans_text.color = "#1F2937"
                try:
                    page.update()
                except Exception:
                    pass

            threading.Thread(target=_fetch_sentence_trans, daemon=True).start()

    # -------------------------------------------------------------------------
    # 导入 PDF 处理（适配 Flet 1.x FilePicker 服务）
    # -------------------------------------------------------------------------
    file_picker = ft.FilePicker()
    page.services.append(file_picker)

    async def handle_pick_pdf(e):
        files = await file_picker.pick_files(allowed_extensions=["pdf"])
        if not files:
            return
        src_path = files[0].path
        if not src_path:
            show_snack("未能获取文件路径，请重试")
            return
        file_name = Path(src_path).stem
        dst_path = BOOKS_DIR / f"{int(datetime.now().timestamp())}_{Path(src_path).name}"
        try:
            show_snack("正在清洗页眉页脚并解析段落，请稍候...")
            shutil.copy2(src_path, dst_path)
            pages = extract_clean_pdf_pages(str(dst_path))
            if not pages:
                show_snack("未提取到文字（可能是扫描版图片 PDF）")
                return
            with sqlite3.connect(VOCAB_DB_PATH) as conn:
                conn.execute(
                    """
                    INSERT INTO books (title, file_path, total_pages, current_page, pages_json, added_at)
                    VALUES (?, ?, ?, 0, ?, ?)
                    """,
                    (
                        file_name,
                        str(dst_path),
                        len(pages),
                        json.dumps(pages, ensure_ascii=False),
                        datetime.now().strftime("%Y-%m-%d"),
                    ),
                )
                conn.commit()
            show_snack(f"导入成功：{file_name}（共 {len(pages)} 页）")
            render_current_tab()
        except Exception as ex:
            show_snack(f"导入失败：{ex}")

    # -------------------------------------------------------------------------
    # 视图 1：书架
    # -------------------------------------------------------------------------
    def build_shelf_view() -> ft.Control:
        books = get_all_books()
        items = []
        if not dict_engine.has_offline:
            items.append(
                ft.Container(
                    padding=12,
                    bgcolor="#FEF3C7",
                    border_radius=10,
                    content=ft.Text(
                        "提示：未检测到 src/assets/dict.db，当前将使用在线查词兜底。",
                        size=12,
                        color="#92400E",
                    ),
                )
            )

        if not books:
            items.append(
                ft.Container(
                    padding=40,
                    alignment=ft.Alignment.CENTER,
                    content=ft.Text(
                        "书架为空，点击右上角「+ 导入 PDF」添加英文名著。",
                        size=14,
                        color="#6B7280",
                    ),
                )
            )
        else:
            for bid, title, total_p, cur_p, added_at in books:
                items.append(
                    ft.Card(
                        bgcolor="#FFFFFF",
                        elevation=1,
                        content=ft.ListTile(
                            leading=ft.Icon(ft.Icons.MENU_BOOK, color="#2563EB"),
                            title=ft.Text(title, weight=ft.FontWeight.W_600, max_lines=2),
                            subtitle=ft.Text(f"第 {cur_p + 1} / {total_p} 页 · 导入于 {added_at}", size=12),
                            trailing=ft.IconButton(
                                ft.Icons.DELETE_OUTLINE,
                                icon_color="#9CA3AF",
                                on_click=lambda _, b=bid: delete_book(b),
                            ),
                            on_click=lambda _, b=bid: load_book(b),
                        ),
                    )
                )

        return ft.Column(
            expand=True,
            controls=[
                ft.Container(
                    padding=ft.Padding.only(left=16, right=16, top=52, bottom=12),
                    bgcolor="#FFFFFF",
                    border=ft.Border.only(bottom=ft.BorderSide(1, "#E5E7EB")),
                    content=ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.Text("我的书架", size=20, weight=ft.FontWeight.BOLD),
                            ft.FilledButton(
                                "+ 导入 PDF",
                                on_click=handle_pick_pdf,
                            ),
                        ],
                    ),
                ),
                ft.ListView(expand=True, padding=16, spacing=10, controls=items),
            ],
        )

    # -------------------------------------------------------------------------
    # 视图 2：阅读器（护眼衬线排版 + 单词/短语双模式）
    # -------------------------------------------------------------------------
    def handle_word_tap(para_idx: int, tok_idx: int, raw_token: str, para_text: str):
        clean_word = raw_token.strip(" '\".,;:!?()[]{}—-")
        if not clean_word:
            return

        # 判断是否像句中专有名词/地名（首字母大写且不在句首）
        is_proper = clean_word[0].isupper() and tok_idx > 0

        if not state["phrase_mode"]:
            cur_sentence = extract_current_sentence(para_text, tok_idx)
            open_lookup_sheet(clean_word, context_sentence=cur_sentence, is_proper_noun=is_proper)
            return

        # 短语选词模式：点选多个单词组成词组，最多选 6 个词
        sel = state["selected_tokens"]
        if sel and sel[0][0] != para_idx:
            sel.clear()

        if any(p == para_idx and t == tok_idx for p, t, _ in sel):
            state["selected_tokens"] = [x for x in sel if not (x[0] == para_idx and x[1] == tok_idx)]
        else:
            sel.append((para_idx, tok_idx, clean_word))
            sel.sort(key=lambda x: x[1])
            if len(sel) > 6:
                sel.pop(0)
        render_current_tab()

    def lookup_selected_phrase(_):
        if not state["selected_tokens"]:
            show_snack("请先点击需要组成短语的单词")
            return
        para_idx = state["selected_tokens"][0][0]
        first_tok_idx = state["selected_tokens"][0][1]
        phrase = " ".join(x[2] for x in state["selected_tokens"])
        page_text = state["pages"][state["current_page"]]
        paras = [p.strip() for p in page_text.split("\n\n") if p.strip()]
        raw_para = paras[para_idx] if para_idx < len(paras) else ""
        ctx = extract_current_sentence(raw_para, first_tok_idx) if raw_para else ""
        is_proper = all(w[0].isupper() for w in phrase.split() if w)
        open_lookup_sheet(phrase, context_sentence=ctx, is_proper_noun=is_proper)

    def build_reader_view() -> ft.Control:
        if state["book_id"] is None or not state["pages"]:
            return ft.Container(
                expand=True,
                alignment=ft.Alignment.CENTER,
                content=ft.Text("请先在「书架」中选择一本书籍开始阅读。", color="#6B7280"),
            )

        cur_idx = state["current_page"]
        total_pages = len(state["pages"])
        page_text = state["pages"][cur_idx]
        paragraphs = [p.strip() for p in page_text.split("\n\n") if p.strip()]

        selected_set = {(p, t) for p, t, _ in state["selected_tokens"]}

        para_controls = []
        for p_idx, para in enumerate(paragraphs):
            tokens = para.split(" ")
            word_widgets = []
            # 自然段首行视觉缩进
            word_widgets.append(ft.Container(width=state["font_size"] * 1.4))

            for t_idx, tok in enumerate(tokens):
                if not tok:
                    continue
                is_sel = (p_idx, t_idx) in selected_set
                word_widgets.append(
                    ft.Container(
                        on_click=lambda _, pi=p_idx, ti=t_idx, tk=tok, pt=para: handle_word_tap(
                            pi, ti, tk, pt
                        ),
                        padding=ft.Padding.symmetric(horizontal=2, vertical=1),
                        bgcolor="#DBEAFE" if is_sel else None,
                        border_radius=4 if is_sel else 0,
                        content=ft.Text(
                            tok,
                            size=state["font_size"],
                            font_family="Georgia",
                            color="#1D4ED8" if is_sel else "#1F2937",
                        ),
                    )
                )

            para_controls.append(
                ft.Container(
                    padding=ft.Padding.only(bottom=14),
                    content=ft.Row(
                        wrap=True,
                        spacing=3,
                        run_spacing=4,
                        controls=word_widgets,
                    ),
                )
            )

        def change_font(delta: int):
            state["font_size"] = max(14, min(28, state["font_size"] + delta))
            render_current_tab()

        def toggle_phrase_mode(_):
            state["phrase_mode"] = not state["phrase_mode"]
            state["selected_tokens"] = []
            render_current_tab()

        def turn_page(delta: int):
            new_idx = state["current_page"] + delta
            if 0 <= new_idx < total_pages:
                state["current_page"] = new_idx
                state["selected_tokens"] = []
                save_book_progress()
                render_current_tab()

        phrase_bar = ft.Container(
            visible=state["phrase_mode"],
            padding=ft.Padding.symmetric(horizontal=16, vertical=8),
            bgcolor="#EFF6FF",
            border=ft.Border.only(bottom=ft.BorderSide(1, "#BFDBFE")),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                controls=[
                    ft.Text(
                        "已选：" + " ".join(x[2] for x in state["selected_tokens"])
                        if state["selected_tokens"]
                        else "短语模式：依次点击多个单词组成词组",
                        size=13,
                        color="#1E40AF",
                        expand=True,
                        max_lines=1,
                        overflow=ft.TextOverflow.ELLIPSIS,
                    ),
                    ft.Row(
                        spacing=6,
                        controls=[
                            ft.TextButton(
                                "清空",
                                on_click=lambda _: (
                                    state["selected_tokens"].clear(),
                                    render_current_tab(),
                                ),
                            ),
                            ft.FilledButton("查短语", on_click=lookup_selected_phrase),
                        ],
                    ),
                ],
            ),
        )

        return ft.Column(
            expand=True,
            spacing=0,
            controls=[
                # 顶部阅读工具栏
                ft.Container(
                    padding=ft.Padding.only(left=14, right=14, top=50, bottom=10),
                    bgcolor="#FFFFFF",
                    border=ft.Border.only(bottom=ft.BorderSide(1, "#E5E7EB")),
                    content=ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.Text(
                                state["book_title"],
                                size=15,
                                weight=ft.FontWeight.BOLD,
                                expand=True,
                                max_lines=1,
                                overflow=ft.TextOverflow.ELLIPSIS,
                            ),
                            ft.Row(
                                spacing=4,
                                controls=[
                                    ft.OutlinedButton(
                                        "短语" if not state["phrase_mode"] else "短语✓",
                                        style=ft.ButtonStyle(
                                            bgcolor="#DBEAFE" if state["phrase_mode"] else None,
                                            padding=ft.Padding.symmetric(horizontal=10),
                                        ),
                                        on_click=toggle_phrase_mode,
                                    ),
                                    ft.OutlinedButton(
                                        "A-",
                                        style=ft.ButtonStyle(
                                            padding=ft.Padding.symmetric(horizontal=10)
                                        ),
                                        on_click=lambda _: change_font(-2),
                                    ),
                                    ft.OutlinedButton(
                                        "A+",
                                        style=ft.ButtonStyle(
                                            padding=ft.Padding.symmetric(horizontal=10)
                                        ),
                                        on_click=lambda _: change_font(2),
                                    ),
                                ],
                            ),
                        ],
                    ),
                ),
                phrase_bar,
                # 正文阅读区（改用 Column 滚动容器，避免 ListView 高度塌陷）
                ft.Container(
                    expand=True,
                    padding=ft.Padding.symmetric(horizontal=22, vertical=18),
                    content=ft.Column(
                        scroll=ft.ScrollMode.AUTO,
                        controls=para_controls
                        if para_controls
                        else [ft.Text("（本页无文本内容，请点击下一页）", color="#6B7280")],
                    ),
                ),
                # 底部翻页栏
                ft.Container(
                    padding=ft.Padding.symmetric(horizontal=16, vertical=10),
                    bgcolor="#FFFFFF",
                    border=ft.Border.only(top=ft.BorderSide(1, "#E5E7EB")),
                    content=ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.OutlinedButton(
                                "上一页",
                                disabled=(cur_idx == 0),
                                on_click=lambda _: turn_page(-1),
                            ),
                            ft.Text(f"第 {cur_idx + 1} / {total_pages} 页", size=13, color="#4B5563"),
                            ft.FilledButton(
                                "下一页",
                                disabled=(cur_idx >= total_pages - 1),
                                on_click=lambda _: turn_page(1),
                            ),
                        ],
                    ),
                ),
            ],
        )

    # -------------------------------------------------------------------------
    # 视图 3：单词本（支持点击发音与删除）
    # -------------------------------------------------------------------------
    def build_vocab_view() -> ft.Control:
        with sqlite3.connect(VOCAB_DB_PATH) as conn:
            rows = conn.execute(
                "SELECT id, word, phonetic, translation, added_at FROM vocab ORDER BY id DESC"
            ).fetchall()

        def del_vocab(vid: int):
            with sqlite3.connect(VOCAB_DB_PATH) as conn:
                conn.execute("DELETE FROM vocab WHERE id = ?", (vid,))
                conn.commit()
            render_current_tab()

        cards = []
        if not rows:
            cards.append(
                ft.Container(
                    padding=40,
                    alignment=ft.Alignment.CENTER,
                    content=ft.Text("单词本为空，阅读时点击单词即可收藏。", color="#6B7280"),
                )
            )
        else:
            for vid, word, phonetic, trans, added_at in rows:
                cards.append(
                    ft.Card(
                        bgcolor="#FFFFFF",
                        elevation=1,
                        content=ft.Container(
                            padding=12,
                            content=ft.Column(
                                spacing=4,
                                controls=[
                                    ft.Row(
                                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                        controls=[
                                            ft.Row(
                                                spacing=6,
                                                controls=[
                                                    ft.Text(word, size=16, weight=ft.FontWeight.BOLD),
                                                    ft.IconButton(
                                                        ft.Icons.VOLUME_UP,
                                                        icon_size=18,
                                                        icon_color="#2563EB",
                                                        on_click=lambda _, w=word: play_pronunciation(w),
                                                    ),
                                                ],
                                            ),
                                            ft.IconButton(
                                                ft.Icons.DELETE_OUTLINE,
                                                icon_size=18,
                                                icon_color="#9CA3AF",
                                                on_click=lambda _, i=vid: del_vocab(i),
                                            ),
                                        ],
                                    ),
                                    ft.Text(f"[{phonetic}]", size=12, color="#6B7280")
                                    if phonetic
                                    else ft.Container(),
                                    ft.Text(trans or "", size=14, color="#374151"),
                                ],
                            ),
                        ),
                    )
                )

        return ft.Column(
            expand=True,
            controls=[
                ft.Container(
                    padding=ft.Padding.only(left=16, right=16, top=52, bottom=12),
                    bgcolor="#FFFFFF",
                    border=ft.Border.only(bottom=ft.BorderSide(1, "#E5E7EB")),
                    content=ft.Text(f"单词本（{len(rows)}）", size=20, weight=ft.FontWeight.BOLD),
                ),
                ft.ListView(expand=True, padding=16, spacing=10, controls=cards),
            ],
        )

    # -------------------------------------------------------------------------
    # 底部导航与页面容器
    # -------------------------------------------------------------------------
    content_host = ft.Container(expand=True)

    def on_nav_change(e):
        state["tab"] = e.control.selected_index
        render_current_tab()

    nav_bar = ft.NavigationBar(
        selected_index=0,
        bgcolor="#FFFFFF",
        on_change=on_nav_change,
        destinations=[
            ft.NavigationBarDestination(icon=ft.Icons.BOOK_OUTLINED, selected_icon=ft.Icons.BOOK, label="书架"),
            ft.NavigationBarDestination(icon=ft.Icons.CHROME_READER_MODE_OUTLINED, selected_icon=ft.Icons.CHROME_READER_MODE, label="阅读"),
            ft.NavigationBarDestination(icon=ft.Icons.BOOKMARK_BORDER, selected_icon=ft.Icons.BOOKMARK, label="单词本"),
        ],
    )

    def render_current_tab():
        if state["tab"] == 0:
            content_host.content = build_shelf_view()
        elif state["tab"] == 1:
            content_host.content = build_reader_view()
        else:
            content_host.content = build_vocab_view()
        page.update()

    page.add(ft.Column(expand=True, spacing=0, controls=[content_host, nav_bar]))
    render_current_tab()


if __name__ == "__main__":
    ft.run(main)