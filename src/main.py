import asyncio
import json
import os
import re
import shutil
import sqlite3
import urllib.request
from datetime import datetime
from pathlib import Path

import flet as ft
from pypdf import PdfReader

# 路径管理：只读资源随包读取，用户数据与导入的 PDF 写入应用持久化目录
SRC_DIR = Path(__file__).resolve().parent
DICT_DB_PATH = SRC_DIR / "assets" / "dict.db"

STORAGE_ROOT = Path(
    os.getenv("FLET_APP_STORAGE_DATA") or (SRC_DIR.parent / ".local_data")
)
BOOKS_DIR = STORAGE_ROOT / "books"
USER_DB_PATH = STORAGE_ROOT / "vocab.db"
BOOKS_DIR.mkdir(parents=True, exist_ok=True)


# ==================== 1. 本地数据库（书架 & 个人单词本） ====================

class UserStorage:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS books (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    file_path TEXT UNIQUE NOT NULL,
                    total_pages INTEGER NOT NULL,
                    current_page INTEGER DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_vocab (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    word TEXT UNIQUE NOT NULL,
                    lemma TEXT,
                    phonetic TEXT,
                    translation TEXT,
                    definition TEXT,
                    book_title TEXT,
                    sentence TEXT,
                    created_at TEXT NOT NULL
                )
            """)

    def add_book(self, title: str, file_path: str, total_pages: int):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO books
                (title, file_path, total_pages, current_page, updated_at)
                VALUES (
                    ?, ?, ?,
                    COALESCE((SELECT current_page FROM books WHERE file_path = ?), 0),
                    ?
                )
                """,
                (title, file_path, total_pages, file_path, now),
            )

    def list_books(self):
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM books ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_book(self, book_id: int):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_page(self, book_id: int, page_idx: int):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        with self._conn() as conn:
            conn.execute(
                "UPDATE books SET current_page = ?, updated_at = ? WHERE id = ?",
                (page_idx, now, book_id),
            )

    def delete_book(self, book_id: int):
        book = self.get_book(book_id)
        if not book:
            return
        with self._conn() as conn:
            conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
        try:
            Path(book["file_path"]).unlink(missing_ok=True)
        except OSError:
            pass

    def is_word_saved(self, word: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM user_vocab WHERE word = ?", (word.lower(),)
            ).fetchone()
            return row is not None

    def save_word(self, item: dict):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO user_vocab
                (word, lemma, phonetic, translation, definition, book_title, sentence, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["word"].lower(),
                    item.get("lemma", ""),
                    item.get("phonetic", ""),
                    item.get("translation", ""),
                    item.get("definition", ""),
                    item.get("book_title", ""),
                    item.get("sentence", ""),
                    now,
                ),
            )

    def remove_word(self, word: str):
        with self._conn() as conn:
            conn.execute("DELETE FROM user_vocab WHERE word = ?", (word.lower(),))

    def list_vocab(self, keyword: str = ""):
        kw = keyword.strip().lower()
        with self._conn() as conn:
            if not kw:
                rows = conn.execute(
                    "SELECT * FROM user_vocab ORDER BY id DESC"
                ).fetchall()
            else:
                like = f"%{kw}%"
                rows = conn.execute(
                    """
                    SELECT * FROM user_vocab
                    WHERE lower(word) LIKE ?
                       OR lower(translation) LIKE ?
                       OR lower(book_title) LIKE ?
                    ORDER BY id DESC
                    """,
                    (like, like, like),
                ).fetchall()
            return [dict(r) for r in rows]


# ==================== 2. 离线全义词典 & 词形还原引擎 ====================

class DictionaryEngine:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    def has_offline_db(self) -> bool:
        return self.db_path.exists()

    def _open_readonly(self):
        # iOS 打包资源目录为只读，必须使用 immutable 只读 URI 避免 SQLite 创建临时 journal 报错
        uri = f"{self.db_path.as_uri()}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _query_exact(self, conn, w: str):
        row = conn.execute(
            "SELECT word, phonetic, definition, translation, exchange "
            "FROM dictionary WHERE word = ? LIMIT 1",
            (w,),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _parse_lemma(exchange: str):
        if not exchange:
            return None
        for part in exchange.split("/"):
            if part.startswith("0:"):
                return part[2:].strip().lower()
        return None

    @staticmethod
    def _guess_candidates(w: str):
        cands = []
        if len(w) <= 3:
            return cands
        if w.endswith(("ies", "ied")):
            cands.append(w[:-3] + "y")
        if w.endswith("es"):
            cands.append(w[:-2])
        if w.endswith("s") and not w.endswith("ss"):
            cands.append(w[:-1])
        if w.endswith("ed"):
            cands.extend([w[:-2], w[:-1]])
            if len(w) > 4 and w[-3] == w[-4]:
                cands.append(w[:-3])
        if w.endswith("ing"):
            cands.extend([w[:-3], w[:-3] + "e"])
            if len(w) > 5 and w[-4] == w[-5]:
                cands.append(w[:-4])
        if w.endswith("ly"):
            cands.append(w[:-2])
        return cands

    def lookup(self, raw_word: str):
        clean = re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", raw_word).lower()
        if not clean:
            return None
        if self.has_offline_db():
            return self._lookup_offline(clean)
        return self._lookup_online_fallback(clean)

    def _lookup_offline(self, w: str):
        conn = self._open_readonly()
        try:
            hit = self._query_exact(conn, w)
            lemma_hit = None
            if hit:
                lemma = self._parse_lemma(hit.get("exchange", ""))
                if lemma and lemma != w:
                    lemma_hit = self._query_exact(conn, lemma)
            else:
                for cand in self._guess_candidates(w):
                    found = self._query_exact(conn, cand)
                    if found:
                        lemma_hit = found
                        break

            if not hit and not lemma_hit:
                return {
                    "word": w,
                    "lemma": "",
                    "phonetic": "",
                    "translation": "本地词典未收录该词条",
                    "definition": "",
                }

            main = hit or lemma_hit
            trans_parts, def_parts = [], []
            if hit and hit.get("translation"):
                trans_parts.append(hit["translation"].replace("\\n", "\n"))
            if lemma_hit and lemma_hit.get("translation"):
                tr = lemma_hit["translation"].replace("\\n", "\n")
                if tr not in trans_parts:
                    trans_parts.append(f"【原型 {lemma_hit['word']}】\n{tr}")

            if hit and hit.get("definition"):
                def_parts.append(hit["definition"].replace("\\n", "\n"))
            if lemma_hit and lemma_hit.get("definition"):
                df = lemma_hit["definition"].replace("\\n", "\n")
                if df not in def_parts:
                    def_parts.append(f"[Base: {lemma_hit['word']}]\n{df}")

            return {
                "word": w,
                "lemma": lemma_hit["word"] if lemma_hit else "",
                "phonetic": (main.get("phonetic") or "").strip(),
                "translation": "\n\n".join(trans_parts).strip(),
                "definition": "\n\n".join(def_parts).strip(),
            }
        finally:
            conn.close()

    def _lookup_online_fallback(self, w: str):
        url = f"https://api.dictionaryapi.dev/api/v2/entries/en/{w}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            entry = data[0]
            phonetic = entry.get("phonetic", "")
            if not phonetic:
                for p in entry.get("phonetics", []):
                    if p.get("text"):
                        phonetic = p["text"]
                        break
            lines = []
            for m in entry.get("meanings", []):
                pos = m.get("partOfSpeech", "")
                for i, d in enumerate(m.get("definitions", []), 1):
                    lines.append(f"{i}. [{pos}] {d.get('definition', '')}")
            return {
                "word": w,
                "lemma": "",
                "phonetic": phonetic.strip("/"),
                "translation": "（当前为在线测试模式：放入 src/assets/dict.db 后即可离线显示全部中文释义）",
                "definition": "\n".join(lines),
            }
        except Exception:
            return {
                "word": w,
                "lemma": "",
                "phonetic": "",
                "translation": "未检测到 dict.db，且在线查词失败（请检查网络或先生成词典库）。",
                "definition": "",
            }


# ==================== 3. PDF 文本解析与断词修复 ====================

class PDFEngine:
    def __init__(self):
        self._cache_path = None
        self._reader = None

    def _get_reader(self, file_path: str) -> PdfReader:
        if self._cache_path != file_path or self._reader is None:
            self._reader = PdfReader(file_path)
            self._cache_path = file_path
        return self._reader

    def get_page_count(self, file_path: str) -> int:
        return len(self._get_reader(file_path).pages)

    def extract_paragraphs(self, file_path: str, page_idx: int):
        reader = self._get_reader(file_path)
        if page_idx < 0 or page_idx >= len(reader.pages):
            return []
        raw = reader.pages[page_idx].extract_text() or ""
        if not raw.strip():
            return []
        # 修复英文名著常见行尾连字符断词 (unfor-\ntunate -> unfortunate)
        text = re.sub(r"-\s*\r?\n\s*", "", raw)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        blocks = re.split(r"\n{2,}", text)
        return [re.sub(r"\s*\n\s*", " ", b).strip() for b in blocks if b.strip()]


def extract_sentence(paragraph: str, word: str) -> str:
    sents = re.findall(r"[^.!?]+[.!?]*", paragraph) or [paragraph]
    target = word.lower()
    for s in sents:
        if target in s.lower():
            return s.strip()[:260]
    return paragraph.strip()[:220]


# ==================== 4. Flet 1.x 移动端界面 ====================

TOKEN_RE = re.compile(r"([A-Za-z]+(?:['’-][A-Za-z]+)*)|([^A-Za-z]+)")


async def main(page: ft.Page):
    page.title = "EnglishReader"
    page.bgcolor = "#F8F5EE"
    page.padding = 0
    page.theme_mode = ft.ThemeMode.LIGHT

    # 在 PyCharm 桌面端调试时自动模拟 iPhone 屏幕尺寸
    if page.platform in (
        ft.PagePlatform.WINDOWS,
        ft.PagePlatform.MACOS,
        ft.PagePlatform.LINUX,
    ):
        page.window.width = 410
        page.window.height = 840

    storage = UserStorage(USER_DB_PATH)
    dictionary = DictionaryEngine(DICT_DB_PATH)
    pdf_engine = PDFEngine()

    # Flet 1.0+: FilePicker 是服务，不要加入 page.overlay
    file_picker = ft.FilePicker()

    state = {
        "tab": 0,
        "book": None,
        "page_idx": 0,
        "font_size": 18,
        "vocab_kw": "",
    }

    def toast(msg: str):
        page.show_dialog(ft.SnackBar(content=ft.Text(msg), duration=1800))

    # --- 核心视图容器 ---
    content_host = ft.Container(expand=True, padding=ft.Padding.symmetric(horizontal=14, vertical=8))
    header_title = ft.Text("英文名著书架", size=19, weight=ft.FontWeight.BOLD, expand=True)
    header_action = ft.Row(spacing=6)

    # --- 导入 PDF 逻辑 ---
    async def on_import_pdf(e):
        files = await file_picker.pick_files(
            allowed_extensions=["pdf"], allow_multiple=False
        )
        if not files:
            return
        picked = files[0]
        if not picked.path:
            toast("无法读取文件路径")
            return
        src_path = Path(picked.path)
        dest_path = BOOKS_DIR / src_path.name
        await asyncio.to_thread(shutil.copy2, src_path, dest_path)
        try:
            total = await asyncio.to_thread(pdf_engine.get_page_count, str(dest_path))
        except Exception as ex:
            toast(f"PDF 解析失败：{ex}")
            return
        if total <= 0:
            toast("该 PDF 无有效页面")
            return
        storage.add_book(src_path.stem, str(dest_path), total)
        toast(f"已导入《{src_path.stem}》({total} 页)")
        await render_books_view()

    # --- 底部全义查词弹窗 ---
    async def open_word_sheet(word: str, sentence: str):
        book_title = state["book"]["title"] if state["book"] else ""
        res = await asyncio.to_thread(dictionary.lookup, word)
        if not res:
            return
        res["sentence"] = sentence
        res["book_title"] = book_title
        is_saved = storage.is_word_saved(res["word"])

        save_btn = ft.Button(
            content="✓ 已在单词本（移出）" if is_saved else "+ 加入单词本",
            bgcolor=ft.Colors.GREEN_700 if is_saved else ft.Colors.BLUE_700,
            color=ft.Colors.WHITE,
        )

        def on_toggle_save(ev):
            nonlocal is_saved
            if is_saved:
                storage.remove_word(res["word"])
                is_saved = False
                save_btn.content = "+ 加入单词本"
                save_btn.bgcolor = ft.Colors.BLUE_700
                toast("已从单词本移除")
            else:
                storage.save_word(res)
                is_saved = True
                save_btn.content = "✓ 已在单词本（移出）"
                save_btn.bgcolor = ft.Colors.GREEN_700
                toast(f"已将 {res['word']} 加入单词本")
            save_btn.update()

        save_btn.on_click = on_toggle_save

        title_text = res["word"]
        if res.get("lemma") and res["lemma"] != res["word"]:
            title_text = f"{res['word']}  →  {res['lemma']}"

        body_controls = [
            ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Column(
                        spacing=2,
                        expand=True,
                        controls=[
                            ft.Text(title_text, size=22, weight=ft.FontWeight.BOLD),
                            ft.Text(
                                f"/{res['phonetic']}/" if res.get("phonetic") else "",
                                size=14,
                                color=ft.Colors.GREY_600,
                            ),
                        ],
                    ),
                    save_btn,
                ],
            ),
            ft.Divider(height=12),
            ft.Text("全部中文释义", size=12, weight=ft.FontWeight.BOLD, color=ft.Colors.GREY_600),
            ft.Text(res.get("translation") or "无中文释义", size=15, selectable=True),
        ]

        if res.get("definition"):
            body_controls.extend([
                ft.Divider(height=12),
                ft.Text("英文全义", size=12, weight=ft.FontWeight.BOLD, color=ft.Colors.GREY_600),
                ft.Text(res["definition"], size=14, color=ft.Colors.GREY_800, selectable=True),
            ])

        if sentence:
            body_controls.extend([
                ft.Divider(height=12),
                ft.Text("原句上下文", size=12, weight=ft.FontWeight.BOLD, color=ft.Colors.GREY_600),
                ft.Container(
                    bgcolor="#F6F4EE",
                    border_radius=8,
                    padding=10,
                    content=ft.Text(sentence, size=13, italic=True, color=ft.Colors.GREY_700),
                ),
            ])

        sheet = ft.BottomSheet(
            scrollable=True,
            show_drag_handle=True,
            content=ft.Container(
                padding=ft.Padding.only(left=18, right=18, top=6, bottom=28),
                content=ft.Column(spacing=8, controls=body_controls),
            ),
        )
        page.show_dialog(sheet)

    # --- 视图 1：书架 ---
    async def render_books_view():
        state["tab"] = 0
        nav_bar.selected_index = 0
        header_title.value = "英文名著书架"
        header_action.controls = [
            ft.Button(
                content="+ 导入 PDF",
                bgcolor=ft.Colors.BLUE_700,
                color=ft.Colors.WHITE,
                on_click=on_import_pdf,
            )
        ]

        books = storage.list_books()
        if not books:
            content_host.content = ft.Container(
                alignment=ft.Alignment(0, 0),
                padding=32,
                content=ft.Text(
                    "书架为空。\n点击右上角「+ 导入 PDF」，选择英文名著开始阅读。",
                    text_align=ft.TextAlign.CENTER,
                    color=ft.Colors.GREY_600,
                    size=15,
                ),
            )
        else:
            cards = []
            for b in books:
                async def on_open(ev, book_id=b["id"]):
                    book = storage.get_book(book_id)
                    if not book or not Path(book["file_path"]).exists():
                        toast("PDF 文件不存在，请重新导入")
                        return
                    state["book"] = book
                    state["page_idx"] = book["current_page"]
                    await render_reader_view()

                async def on_delete(ev, book_id=b["id"]):
                    storage.delete_book(book_id)
                    if state["book"] and state["book"]["id"] == book_id:
                        state["book"] = None
                    toast("已删除书籍")
                    await render_books_view()

                cards.append(
                    ft.Container(
                        bgcolor=ft.Colors.WHITE,
                        border=ft.Border.all(1, "#E5E0D5"),
                        border_radius=12,
                        padding=14,
                        on_click=on_open,
                        content=ft.Row(
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                            controls=[
                                ft.Column(
                                    spacing=4,
                                    expand=True,
                                    controls=[
                                        ft.Text(b["title"], size=16, weight=ft.FontWeight.W_600),
                                        ft.Text(
                                            f"第 {b['current_page'] + 1} / {b['total_pages']} 页 · {b['updated_at']}",
                                            size=12,
                                            color=ft.Colors.GREY_600,
                                        ),
                                    ],
                                ),
                                ft.IconButton(
                                    icon=ft.Icons.DELETE_OUTLINE,
                                    icon_color=ft.Colors.RED_600,
                                    on_click=on_delete,
                                ),
                            ],
                        ),
                    )
                )
            content_host.content = ft.ListView(expand=True, spacing=10, controls=cards)
        page.update()

    # --- 视图 2：阅读与点词 ---
    async def render_reader_view():
        state["tab"] = 1
        nav_bar.selected_index = 1
        book = state["book"]
        header_action.controls = []

        if not book:
            header_title.value = "阅读"
            content_host.content = ft.Container(
                alignment=ft.Alignment(0, 0),
                padding=32,
                content=ft.Text("请先从书架打开一本英文名著 PDF。", color=ft.Colors.GREY_600),
            )
            page.update()
            return

        header_title.value = book["title"]
        page_idx = state["page_idx"]
        total_pages = book["total_pages"]

        async def change_font(delta: int):
            state["font_size"] = max(14, min(28, state["font_size"] + delta))
            await render_reader_view()

        async def turn_page(delta: int):
            nxt = state["page_idx"] + delta
            if nxt < 0 or nxt >= total_pages:
                toast("已经是第一页" if delta < 0 else "已经是最后一页")
                return
            state["page_idx"] = nxt
            storage.update_page(book["id"], nxt)
            await render_reader_view()

        header_action.controls = [
            ft.OutlinedButton(content="A-", on_click=lambda e: page.run_task(change_font, -2)),
            ft.OutlinedButton(content="A+", on_click=lambda e: page.run_task(change_font, 2)),
        ]

        paragraphs = await asyncio.to_thread(
            pdf_engine.extract_paragraphs, book["file_path"], page_idx
        )

        para_controls = []
        if not paragraphs:
            para_controls.append(
                ft.Container(
                    padding=28,
                    content=ft.Text(
                        "本页未提取到可选中文字（可能是封面页或扫描版图片 PDF），请翻至下一页。",
                        color=ft.Colors.GREY_600,
                    ),
                )
            )
        else:
            for para in paragraphs:
                spans = []
                for m in TOKEN_RE.finditer(para):
                    word, other = m.group(1), m.group(2)
                    if word:
                        sent = extract_sentence(para, word)

                        def make_tap_handler(w=word, s=sent):
                            async def _handler(ev):
                                await open_word_sheet(w, s)
                            return _handler

                        spans.append(
                            ft.TextSpan(
                                text=word,
                                style=ft.TextStyle(
                                    size=state["font_size"],
                                    color="#1F2328",
                                    height=1.65,
                                ),
                                on_click=make_tap_handler(),
                            )
                        )
                    else:
                        spans.append(
                            ft.TextSpan(
                                text=other,
                                style=ft.TextStyle(
                                    size=state["font_size"],
                                    color="#1F2328",
                                    height=1.65,
                                ),
                            )
                        )
                para_controls.append(ft.Text(spans=spans))

        reader_scroll = ft.ListView(expand=True, spacing=14, controls=para_controls)
        pager_bar = ft.Container(
            padding=ft.Padding.only(top=8, bottom=4),
            border=ft.Border.only(top=ft.BorderSide(1, "#E5E0D5")),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                controls=[
                    ft.OutlinedButton(
                        content="上一页",
                        on_click=lambda e: page.run_task(turn_page, -1),
                    ),
                    ft.Text(f"第 {page_idx + 1} / {total_pages} 页", size=13, color=ft.Colors.GREY_700),
                    ft.Button(
                        content="下一页",
                        bgcolor=ft.Colors.BLUE_700,
                        color=ft.Colors.WHITE,
                        on_click=lambda e: page.run_task(turn_page, 1),
                    ),
                ],
            ),
        )
        content_host.content = ft.Column(expand=True, controls=[reader_scroll, pager_bar])
        page.update()

    # --- 视图 3：个人单词本 ---
    async def render_vocab_view():
        state["tab"] = 2
        nav_bar.selected_index = 2
        vocab_list = storage.list_vocab(state["vocab_kw"])
        header_title.value = f"我的单词本 ({len(vocab_list)})"
        header_action.controls = []

        async def on_search_change(e):
            state["vocab_kw"] = e.control.value or ""
            await render_vocab_view()

        search_input = ft.TextField(
            value=state["vocab_kw"],
            hint_text="搜索单词、释义或书名...",
            prefix_icon=ft.Icons.SEARCH,
            bgcolor=ft.Colors.WHITE,
            border_radius=10,
            dense=True,
            on_submit=on_search_change,
        )

        items = []
        if not vocab_list:
            items.append(
                ft.Container(
                    padding=32,
                    alignment=ft.Alignment(0, 0),
                    content=ft.Text("暂无生词记录，阅读时点中单词即可加入。", color=ft.Colors.GREY_600),
                )
            )
        else:
            for v in vocab_list:
                async def on_remove(ev, w=v["word"]):
                    storage.remove_word(w)
                    toast(f"已移出 {w}")
                    await render_vocab_view()

                card_body = [
                    ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.Row(
                                spacing=8,
                                controls=[
                                    ft.Text(v["word"], size=18, weight=ft.FontWeight.BOLD, color=ft.Colors.BLUE_800),
                                    ft.Text(
                                        f"/{v['phonetic']}/" if v.get("phonetic") else "",
                                        size=13,
                                        color=ft.Colors.GREY_600,
                                    ),
                                ],
                            ),
                            ft.IconButton(
                                icon=ft.Icons.DELETE_OUTLINE,
                                icon_color=ft.Colors.RED_600,
                                on_click=on_remove,
                            ),
                        ],
                    ),
                    ft.Text(v.get("translation") or "", size=14),
                ]
                if v.get("sentence"):
                    card_body.append(
                        ft.Container(
                            bgcolor="#F6F4EE",
                            border_radius=8,
                            padding=8,
                            content=ft.Text(f"“{v['sentence']}”", size=12, italic=True, color=ft.Colors.GREY_700),
                        )
                    )
                card_body.append(
                    ft.Text(
                        f"来源：{v.get('book_title') or '未知'} · {v['created_at']}",
                        size=11,
                        color=ft.Colors.GREY_500,
                    )
                )
                items.append(
                    ft.Container(
                        bgcolor=ft.Colors.WHITE,
                        border=ft.Border.all(1, "#E5E0D5"),
                        border_radius=12,
                        padding=14,
                        content=ft.Column(spacing=6, controls=card_body),
                    )
                )

        content_host.content = ft.Column(
            expand=True,
            spacing=10,
            controls=[search_input, ft.ListView(expand=True, spacing=10, controls=items)],
        )
        page.update()

    # --- 底部导航栏 ---
    async def on_nav_change(e):
        idx = e.control.selected_index
        if idx == 0:
            await render_books_view()
        elif idx == 1:
            await render_reader_view()
        else:
            await render_vocab_view()

    nav_bar = ft.NavigationBar(
        bgcolor=ft.Colors.WHITE,
        selected_index=0,
        on_change=on_nav_change,
        destinations=[
            ft.NavigationBarDestination(icon=ft.Icons.MENU_BOOK, label="书架"),
            ft.NavigationBarDestination(icon=ft.Icons.CHROME_READER_MODE, label="阅读"),
            ft.NavigationBarDestination(icon=ft.Icons.BOOKMARK_BORDER, label="单词本"),
        ],
    )

    top_bar = ft.Container(
        bgcolor=ft.Colors.WHITE,
        padding=ft.Padding.symmetric(horizontal=14, vertical=10),
        border=ft.Border.only(bottom=ft.BorderSide(1, "#E5E0D5")),
        content=ft.Row(controls=[header_title, header_action]),
    )

    page.add(
        ft.SafeArea(
            expand=True,
            content=ft.Column(
                expand=True,
                spacing=0,
                controls=[top_bar, content_host],
            ),
        )
    )
    page.navigation_bar = nav_bar

    if not dictionary.has_offline_db():
        toast("未检测到 dict.db，当前启用在线测试查词")
    await render_books_view()


if __name__ == "__main__":
    ft.run(main)