import csv
import re
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CSV_PATH = BASE / "tools" / "ecdict.csv"
DB_PATH = BASE / "src" / "assets" / "dict.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

WORD_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z'-]{0,30}$")

conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()
cur.execute("DROP TABLE IF EXISTS dictionary")
cur.execute("""
    CREATE TABLE dictionary (
        word TEXT PRIMARY KEY,
        phonetic TEXT,
        definition TEXT,
        translation TEXT,
        exchange TEXT
    )
""")

batch = []
count = 0
with open(CSV_PATH, "r", encoding="utf-8") as f:
    reader = csv.DictReader(f)
    for row in reader:
        w = (row.get("word") or "").strip().lower()
        trans = (row.get("translation") or "").strip()
        # 仅保留英文单词（过滤带空格的百科长词条）且有中文释义，控制体积在 80MB 内
        if not w or not trans or not WORD_PATTERN.match(w):
            continue
        batch.append((
            w,
            (row.get("phonetic") or "").strip(),
            (row.get("definition") or "").strip(),
            trans,
            (row.get("exchange") or "").strip(),
        ))
        count += 1
        if len(batch) >= 20000:
            cur.executemany("INSERT OR REPLACE INTO dictionary VALUES (?, ?, ?, ?, ?)", batch)
            batch.clear()

if batch:
    cur.executemany("INSERT OR REPLACE INTO dictionary VALUES (?, ?, ?, ?, ?)", batch)

cur.execute("CREATE INDEX idx_word ON dictionary(word)")
conn.commit()
cur.execute("VACUUM")
conn.close()

size_mb = DB_PATH.stat().st_size / (1024 * 1024)
print(f"生成成功！共收录 {count} 个单词，文件大小：{size_mb:.2f} MB -> {DB_PATH}")