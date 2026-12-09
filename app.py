import streamlit as st
import json
import random
import time
import os
import io
import re
import base64
import zipfile
import xml.etree.ElementTree as ET
from PIL import Image
import google.generativeai as genai

try:
    import pypdf
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

# ================= 0. Turso 雲端 SQLite 極速連線與快取設定 =================
TURSO_DB_URL = "libsql://quiz-db-tony080830-coder.aws-ap-northeast-1.turso.io"
TURSO_AUTH_TOKEN = "eyJhbGciOiJFZERTQSIsInR5cCI6IkpXVCJ9.eyJhIjoicnciLCJpYXQiOjE3OTE4NzkzMDksImlkIjoiMDFhMGRiYTUtYmIwMS03MDkwLTgxM2UtNDUwODgwZGQ5MDdhIiwia2lkIjoiRG5HUXMycy13c0VfNkc5Szlnbms4cENlYWJ0NjZRcF9yUUhNYVU1aUhLSSIsInJpZCI6ImM0ZDI0Mjc1LTVmNzQtNGZkMi05M2Y5LTk1ZjRjMWExNWQ4MCJ9.6jTw0MrLdAEMzRubZj0lqOaZwS3X3oDzbgP707x6qEXXbuCXgxdgA9MmEjQfxYomwujYU5oW41kTUSKvE3e0Bw"

class RowDict(dict):
    def __getitem__(self, item):
        if isinstance(item, int): return list(self.values())[item]
        return super().__getitem__(item)

class CursorWrapper:
    def __init__(self, db_wrapper):
        self.db_wrapper = db_wrapper
        self.cursor = db_wrapper.conn.cursor()

    @property
    def description(self):
        return getattr(self.cursor, 'description', None)

    def execute(self, sql, params=None):
        if params is not None and isinstance(params, list):
            params = tuple(params)
        try:
            if params is not None:
                self.cursor.execute(sql, params)
            else:
                self.cursor.execute(sql)
            return self
        except Exception as e:
            err_msg = str(e).lower()
            if "duplicate column" in err_msg or "already exists" in err_msg:
                raise e
            self.db_wrapper.reconnect()
            self.cursor = self.db_wrapper.conn.cursor()
            if params is not None:
                self.cursor.execute(sql, params)
            else:
                self.cursor.execute(sql)
            return self

    def executemany(self, sql, seq_of_params):
        clean_seq = [tuple(item) if isinstance(item, list) else item for item in seq_of_params]
        try:
            self.cursor.executemany(sql, clean_seq)
            return self
        except Exception:
            self.db_wrapper.reconnect()
            self.cursor = self.db_wrapper.conn.cursor()
            self.cursor.executemany(sql, clean_seq)
            return self

    def fetchone(self):
        try:
            row = self.cursor.fetchone()
        except Exception:
            return None
        if row is None: return None
        if hasattr(row, 'keys') or isinstance(row, dict): return row
        if self.description:
            cols = [col[0] for col in self.description]
            return RowDict(zip(cols, row))
        return row

    def fetchall(self):
        try:
            rows = self.cursor.fetchall()
        except Exception:
            return []
        if not rows: return []
        if hasattr(rows[0], 'keys') or isinstance(rows[0], dict): return rows
        if self.description:
            cols = [col[0] for col in self.description]
            return [RowDict(zip(cols, r)) for r in rows]
        return rows

class DBWrapper:
    def __init__(self):
        self.conn = None
        self.is_cloud = False
        self.cloud_err = ""
        self.reconnect()
        self._init_schema_once()

    def reconnect(self):
        if TURSO_DB_URL.strip() and TURSO_AUTH_TOKEN.strip() and not TURSO_DB_URL.startswith("您的_"):
            try:
                import libsql_experimental as libsql
                self.conn = libsql.connect(TURSO_DB_URL.strip(), auth_token=TURSO_AUTH_TOKEN.strip())
                self.is_cloud = True
                self.cloud_err = ""
                return
            except Exception as e:
                self.cloud_err = str(e)
        
        import sqlite3
        self.conn = sqlite3.connect('quiz_database.db', check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.is_cloud = False

    def _init_schema_once(self):
        try:
            cur = self.conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS questions (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, text TEXT, opt1 TEXT, opt2 TEXT, opt3 TEXT, opt4 TEXT, answer TEXT, wrong_count INTEGER DEFAULT 0)")
            cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
            cur.execute("CREATE TABLE IF NOT EXISTS exam_history (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, wrong_ids TEXT, correct_ids TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)")
            cur.execute("PRAGMA table_info(questions)")
            raw_cols = cur.fetchall()
            existing_cols = set()
            for r in raw_cols:
                if isinstance(r, dict) and 'name' in r: existing_cols.add(r['name'])
                elif hasattr(r, 'keys'): existing_cols.add(r['name'])
                elif isinstance(r, (list, tuple)) and len(r) > 1: existing_cols.add(r[1])
            
            for col_name in ['explanation', 'folder', 'is_starred', 'pdf_starred', 'options', 'explanation_image', 'question_image', 'text_en', 'options_en', 'text_zh', 'options_zh']:
                if col_name not in existing_cols:
                    col_type = "INTEGER DEFAULT 0" if col_name in ['is_starred', 'pdf_starred'] else "TEXT DEFAULT ''"
                    try:
                        cur.execute(f"ALTER TABLE questions ADD COLUMN {col_name} {col_type}")
                    except Exception:
                        pass
            self.commit()
        except Exception:
            pass

    def cursor(self): 
        return CursorWrapper(self)

    def commit(self):
        try: 
            self.conn.commit()
        except Exception: 
            pass

@st.cache_resource
def get_db_instance():
    return DBWrapper()

db_instance = get_db_instance()
conn = db_instance
c = db_instance.cursor()
IS_CLOUD = db_instance.is_cloud
CLOUD_ERROR = db_instance.cloud_err

@st.cache_data(ttl=120)
def get_cached_folder_structure():
    try:
        cur = db_instance.cursor()
        cur.execute("SELECT folder, category, MAX(pdf_starred) as pdf_starred, COUNT(id) as q_cnt FROM questions WHERE folder IS NOT NULL AND folder != '' AND category IS NOT NULL AND category != '' GROUP BY folder, category")
        rows = cur.fetchall()
        folders = set()
        items = []
        for r in rows:
            f = str(r['folder']).strip()
            cat = str(r['category']).strip()
            st_val = bool(r['pdf_starred'])
            cnt = r['q_cnt']
            if f: folders.add(f)
            if f and cat:
                items.append({'folder': f, 'category': cat, 'pdf_starred': st_val, 'count': cnt})
        return sorted(list(folders)), items
    except Exception:
        return [], []

@st.cache_data(ttl=300)
def get_cached_api_key():
    try:
        cur = db_instance.cursor()
        cur.execute("SELECT value FROM settings WHERE key='gemini_api_key'")
        res = cur.fetchone()
        return res['value'].strip() if res and res['value'] else ""
    except Exception:
        return ""

def refresh_cache():
    get_cached_folder_structure.clear()
    get_cached_api_key.clear()

def get_all_folders():
    folders, _ = get_cached_folder_structure()
    return folders

def get_api_key():
    return get_cached_api_key()

def get_categories_by_folder(folder=None, only_star=False):
    _, items = get_cached_folder_structure()
    pdf_list, star_map = [], {}
    for it in items:
        if folder and folder != "全部資料夾" and it['folder'] != folder:
            continue
        if only_star and not it['pdf_starred']:
            continue
        cat = it['category']
        pdf_list.append(cat)
        star_map[cat] = star_map.get(cat, False) or it['pdf_starred']
    return sorted(list(set(pdf_list))), star_map

def get_question_images_lazy(qid):
    cache_key = f"_img_cache_{qid}"
    if cache_key in st.session_state:
        return st.session_state[cache_key]
    try:
        c.execute("SELECT question_image, explanation_image FROM questions WHERE id=?", (qid,))
        row = c.fetchone()
        res = (
            row['question_image'] if row and row.get('question_image') else "",
            row['explanation_image'] if row and row.get('explanation_image') else ""
        )
        st.session_state[cache_key] = res
        return res
    except Exception:
        return "", ""

def clear_image_cache(qid):
    st.session_state.pop(f"_img_cache_{qid}", None)

def compress_image_to_base64(uploaded_file, max_size=(800, 800), quality=70):
    try:
        img = Image.open(uploaded_file).convert("RGB")
        img.thumbnail(max_size, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode('utf-8')}"
    except Exception:
        return f"data:{uploaded_file.type};base64,{base64.b64encode(uploaded_file.getvalue()).decode('utf-8')}"

def get_question_options(q):
    if 'options' in q and q['options'] and str(q['options']).strip():
        try:
            opts = json.loads(q['options'])
            if isinstance(opts, list) and len(opts) > 0: return [str(o).strip() for o in opts if str(o).strip()]
        except Exception: pass
    opts = []
    for col in ['opt1', 'opt2', 'opt3', 'opt4']:
        if col in q and q[col] and str(q[col]).strip(): opts.append(str(q[col]).strip())
    return opts if opts else ["A", "B"]

def is_primarily_english(text):
    zh_chars = len(re.findall(r'[\u4e00-\u9fff]', str(text)))
    en_words = len(re.findall(r'[a-zA-Z]{2,}', str(text)))
    return en_words > zh_chars * 1.5 if zh_chars > 0 else True

def strip_option_prefix(text):
    if not text:
        return ""
    s = str(text).strip()
    pattern = r'^\s*(?:[\(（\[]\s*[A-Ea-e1-5]\s*[\)）\]]|[A-Ea-e1-5]\s*[.、:):–\-]|(?:(?<=\s)|^)[A-Ea-e1-5]\s+)\s*'
    while True:
        new_s = re.sub(pattern, '', s, count=1).strip()
        if new_s == s:
            break
        s = new_s
    return s

def format_clean_option(opt_text, opt_idx=0):
    clean_content = strip_option_prefix(opt_text)
    letter = chr(65 + opt_idx) if opt_idx < 26 else str(opt_idx + 1)
    return f"({letter}) {clean_content}"

def clean_file_artifacts(text):
    if not text: return ""
    cleaned = re.sub(r'\s*\b(?:PDF\s*\+\s*\d+|PDF|JPG|PNG|Pdf)\b\s*', ' ', text, flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*[A-Za-z0-9]+_\s*[^\n\(\)（），。！？\?]*?(?:\.\.\.+|…+)\s*', ' ', cleaned)
    return cleaned.strip()

def check_is_correct(chosen_idx, q_item):
    orig_opts = get_question_options(q_item)
    if chosen_idx is None or chosen_idx < 0 or chosen_idx >= len(orig_opts):
        return False

    chosen_str = orig_opts[chosen_idx].strip()
    raw_ans = str(q_item.get('answer', '')).strip()

    m_single = re.search(r'^[oO○◦•●\-\*\s【\[（\(]*([A-Ea-e1-5])[】\]）\).、:\s]*$', raw_ans)
    clean_ans_letter = m_single.group(1).upper() if m_single else ""

    opt_letter = chr(65 + chosen_idx) if chosen_idx < 26 else str(chosen_idx + 1)

    if clean_ans_letter:
        return opt_letter == clean_ans_letter

    m_head = re.search(r'^[oO○◦•●\-\*\s【\[（\(]*([A-Ea-e1-5])[\)）\].、:\s]', raw_ans)
    if m_head:
        return opt_letter == m_head.group(1).upper()

    clean_choice = strip_option_prefix(chosen_str)
    clean_target = strip_option_prefix(raw_ans)
    if clean_choice and clean_target and clean_choice.lower() == clean_target.lower():
        return True

    return False

def batch_insert_questions(target_folder, category_name, question_list):
    if not question_list:
        return 0
    rows_to_insert = []
    for nq in question_list:
        opts_clean = [str(o).strip() for o in nq.get('options', []) if str(o).strip()]
        opts_json = json.dumps(opts_clean, ensure_ascii=False)
        rows_to_insert.append((
            target_folder,
            category_name,
            nq.get('text', ''),
            opts_clean[0] if len(opts_clean) > 0 else "",
            opts_clean[1] if len(opts_clean) > 1 else "",
            opts_clean[2] if len(opts_clean) > 2 else "",
            opts_clean[3] if len(opts_clean) > 3 else "",
            opts_json,
            str(nq.get('answer', 'A')).strip().upper(),
            nq.get('explanation', ''),
            nq.get('question_image', '')
        ))
    
    chunk_size = 20
    for i in range(0, len(rows_to_insert), chunk_size):
        chunk = rows_to_insert[i:i+chunk_size]
        placeholders = ",".join(["(?,?,?,?,?,?,?,?,?,?,0,0,?)"] * len(chunk))
        flat_params = [val for row in chunk for val in row]
        c.execute(
            f"INSERT INTO questions (folder, category, text, opt1, opt2, opt3, opt4, options, answer, explanation, is_starred, pdf_starred, question_image) VALUES {placeholders}",
            tuple(flat_params)
        )
    conn.commit()
    refresh_cache()
    return len(rows_to_insert)

def find_option_markers(text, letter):
    u_let = letter.upper()
    l_let = letter.lower()
    pat = (
        r'[\(（\[]\s*[' + u_let + l_let + r']\s*[\)）\]]\s*'
        r'|(?:^|(?<=[\s\n\roO○◦•●▪▫\)）\]；，。]))[' + u_let + l_let + r'][\)）.、:：]\s*'
        r'|(?<=[a-zA-Z0-9\-_\)])' + u_let + r'[\)）.、]\s*'
    )
    return list(re.finditer(pat, text))

# 🌟 清理詳解末端可能附帶的分隔線與下一章/單元標題（如 ===、___、Chapter 12...、12.10 ... (共 11 題)）
def strip_trailing_section_headers(text):
    if not text:
        return ""
    s = text.strip()
    # 若出現獨立行的長分隔線（====、____、----、────），連同其後的章節標題一併截除
    s = re.sub(r'\n[ \t]*[=＝_＿\-─═]{5,}[ \t]*(?:\n[\s\S]*)?$', '', s).strip()
    # 若無分隔線，也逐行剝除末端殘留的章節或單元標題
    trailing_header_pat = r'(?:\n[ \t]*)+(?:Chapter\s*\d+[^\n]*|第\s*\d+\s*章[^\n]*|[一二三四五六七八九十]+[、.]\s*[^\n]*|\d+\.\d+\s+[^\n]*(?:共\s*\d+\s*題|\))[^\n]*|[=＝_＿\-─═]{5,}[ \t]*)$'
    while True:
        new_s = re.sub(trailing_header_pat, '', s, flags=re.IGNORECASE).strip()
        if new_s == s:
            break
        s = new_s
    return s

# 🌟 單題專用深度剖析器（全面支援 [8.3-Q10]、[12.10-Q1]、跨單元保留、考古出處與詳解整合）
def parse_single_question_block(b):
    if not b or len(b.strip()) < 10:
        return None

    # 1. 抓取答案
    ans = ""
    ans_patterns = [
        r'【\s*(?:正確答案|參考答案|答案|解答|正解|Ans|Key)\s*】\s*[:：\s]*[\(（]?([A-Ea-e])[\)）]?',
        r'(?:Correct\s*Answer|Answer|參考答案|解答|答案|正解|Ans|Key)\s*[:：\s]*[\(（]?([A-Ea-e])[\)）]?(?=[\s.、:\)]|$)'
    ]
    for ap in ans_patterns:
        m = re.search(ap, b, re.IGNORECASE)
        if m:
            ans = m.group(1).upper()
            break

    # 2. 抓取詳解主文
    exp = ""
    m_exp = None
    exp_patterns = [
        r'(?:^|[\n\s])[ \t]*[oO○◦•●▪▫\-\*]?\s*【\s*(?:(?:中文)?(?:解析|簡析|詳解|說明)|Explanation)\s*】\s*[:：\s]*([\s\S]*)$',
        r'(?:^|\n)[ \t]*[oO○◦•●▪▫\-\*]?\s*(?:(?:中文)?(?:簡析|解析|詳解|說明)|Explanation)\s*[:：]\s*([\s\S]*)$',
        r'(?:(?:中文)?(?:簡析|解析|詳解|說明)|Explanation)\s*[:：]\s*([\s\S]*)$'
    ]
    for ep in exp_patterns:
        m = re.search(ep, b, re.IGNORECASE)
        if m:
            exp = strip_trailing_section_headers(clean_file_artifacts(m.group(1).strip()))
            m_exp = m
            break

    # 3. 抓取中繼補充標籤（【跨章節】、跨單元保留：...、考古出處：...），僅於詳解前搜尋避免誤抓內文
    meta_scope = b[:m_exp.start()] if m_exp else b
    tags_text = []
    # 3a. 括號型標籤（如【跨章節】第 3 章）
    for tm in re.finditer(r'(?:^[ \t]*[oO○◦•●\-\*]?\s*)?(【(?:跨章節|跨單元|跨單元保留|考古出處|出處)[^】]*】[^\n]*)', meta_scope, re.MULTILINE):
        val = clean_file_artifacts(tm.group(1).strip())
        if val and val not in tags_text:
            tags_text.append(val)
    # 3b. 冒號型標籤（如 跨單元保留：...、考古出處：M116-2 #43，支援跨行）
    colon_tag_pat = (
        r'(?:^|\n)[ \t]*[oO○◦•●\-\*]?\s*'
        r'((?:跨單元保留|跨單元|跨章節|考古出處|出處)\s*[:：][\s\S]*?)'
        r'(?=(?:\n[ \t]*[oO○◦•●\-\*]?\s*(?:【|(?:跨單元保留|跨單元|跨章節|考古出處|出處|答案|解答|參考答案)\s*[:：])|\n[ \t]*[=＝_＿\-─═]{5,}|$))'
    )
    for tm in re.finditer(colon_tag_pat, meta_scope):
        val = strip_trailing_section_headers(clean_file_artifacts(tm.group(1).strip()))
        if val and val not in tags_text:
            tags_text.append(val)

    if tags_text:
        all_tags = "\n".join(tags_text)
        exp = f"{all_tags}\n\n{exp}" if exp else all_tags

    # 4. 截除答案、標籤與解析區塊，保留題幹與選項主體
    end_markers = [
        r'【\s*(?:正確答案|參考答案|答案|解答|正解|Ans|Key|解析|簡析|詳解|跨章節|跨單元|跨單元保留|考古出處)\s*】',
        r'(?:Correct\s*Answer|Answer|參考答案|解答|答案|正解|解析|簡析|詳解)\s*[:：]',
        r'(?:^|\n)[ \t]*[oO○◦•●\-\*]?\s*(?:跨單元保留|跨單元|跨章節|考古出處|出處)\s*[:：]'
    ]
    all_end_pos = [m.start() for pat in end_markers for m in re.finditer(pat, b)]
    pos_end = min(all_end_pos) if all_end_pos else len(b)
    q_opts_part = b[:pos_end].strip()

    # 5. 尋找選項 A~E
    A_matches = find_option_markers(q_opts_part, 'A')
    B_matches = find_option_markers(q_opts_part, 'B')
    C_matches = find_option_markers(q_opts_part, 'C')
    D_matches = find_option_markers(q_opts_part, 'D')
    E_matches = find_option_markers(q_opts_part, 'E')

    chosen_A = chosen_B = chosen_C = chosen_D = chosen_E = None

    for ma in A_matches:
        mb_cand = [mb for mb in B_matches if mb.start() > ma.end()]
        if not mb_cand: continue
        mb = mb_cand[0]

        mc_cand = [mc for mc in C_matches if mc.start() > mb.end()]
        if not mc_cand: continue
        mc = mc_cand[0]

        chosen_A, chosen_B, chosen_C = ma, mb, mc

        md_cand = [md for md in D_matches if md.start() > mc.end()]
        if md_cand:
            chosen_D = md_cand[0]
            me_cand = [me for me in E_matches if me.start() > chosen_D.end()]
            if me_cand:
                chosen_E = me_cand[0]
        break

    if not chosen_A or not chosen_B or not chosen_C:
        return None

    # 6. 提取並清理題幹（保留 [8.3-Q10]、[12.10-Q1]、【M108-5】等出處編號）
    stem = q_opts_part[:chosen_A.start()].strip()
    # 移除開頭可能夾帶的分隔線與章節標題
    stem = re.sub(r'^(?:\s*[=＝_＿\-─═]{5,}[ \t]*\n+)+', '', stem).strip()
    stem = re.sub(r'^\s*Chapter\s*\d+[^\n]+\n+\s*', '', stem, flags=re.IGNORECASE).strip()
    stem = re.sub(r'^(?:\s*[=＝_＿\-─═]{5,}[ \t]*\n+)+', '', stem).strip()
    stem = re.sub(r'^\s*\d+\.\d+\s+[^\n]*共\s*\d+\s*題[^\n]*\n+\s*', '', stem).strip()
    stem = re.sub(r'^(?:\s*[=＝_＿\-─═]{5,}[ \t]*\n+)+', '', stem).strip()
    stem = re.sub(r'^\s*[一二三四五六七八九十]+[、.\s]+[^\n]+\n+\s*', '', stem).strip()
    stem = re.sub(r'^\s*第\s*\d+\s*章[^\n]+\n+\s*', '', stem).strip()
    stem = re.sub(r'^[ \t]*[oO○◦•●▪▫\-\*]\s*', '', stem)
    stem = re.sub(r'^第\s*\d+\s*題\s*', '', stem).strip()
    stem = re.sub(r'^題目\s*[\(（][^\n\)]*\d+\s*題[\)）]\s*[:：]?', '', stem).strip()
    stem = re.sub(r'^題目\s*[:：]\s*', '', stem).strip()
    stem = re.sub(r'^(?:(?:Question|question|Q|q)\s*\d+|\d+(?:[-_.]\d+)?\s*[.、:\)）]|[\(（\[]\d+(?:[-_.]\d+)?[\)）\]])\s*(?!【)', '', stem).strip()
    stem = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(stem)).strip()

    opt_A = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(q_opts_part[chosen_A.end() : chosen_B.start()].strip()))
    opt_B = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(q_opts_part[chosen_B.end() : chosen_C.start()].strip()))
    options = [f"(A) {opt_A}", f"(B) {opt_B}"]

    if chosen_D:
        opt_C = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(q_opts_part[chosen_C.end() : chosen_D.start()].strip()))
        options.append(f"(C) {opt_C}")
        if chosen_E:
            opt_D = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(q_opts_part[chosen_D.end() : chosen_E.start()].strip()))
            opt_E = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(q_opts_part[chosen_E.end():].strip()))
            options.append(f"(D) {opt_D}")
            options.append(f"(E) {opt_E}")
        else:
            opt_D = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(q_opts_part[chosen_D.end():].strip()))
            options.append(f"(D) {opt_D}")
    else:
        opt_C = re.sub(r'\s*[oO○◦•●▪▫\-\*]\s*$', '', clean_file_artifacts(q_opts_part[chosen_C.end():].strip()))
        options.append(f"(C) {opt_C}")

    if not ans:
        ans = "A"

    return {
        "text": stem,
        "options": options,
        "answer": ans,
        "explanation": exp
    }

# 🌟 當區塊內仍包含多組 (A)(B)(C)(D) 時自動拆分（同時保護詳解內討論選項時不被誤拆）
def split_block_by_option_cycles(block):
    exp_m = re.search(
        r'(?:【\s*(?:(?:中文)?(?:解析|簡析|詳解|說明)|Explanation)\s*】|(?:^|\n)[ \t]*[oO○◦•●\-\*]?\s*(?:(?:中文)?(?:簡析|解析|詳解|說明)|Explanation)\s*[:：])',
        block,
        re.IGNORECASE
    )

    A_matches = find_option_markers(block, 'A')
    B_matches = find_option_markers(block, 'B')
    C_matches = find_option_markers(block, 'C')
    D_matches = find_option_markers(block, 'D')
    E_matches = find_option_markers(block, 'E')

    cycles = []
    last_end = -1
    for ma in A_matches:
        if ma.start() < last_end:
            continue
        mb_cand = [mb for mb in B_matches if mb.start() > ma.end()]
        if not mb_cand: continue
        mb = mb_cand[0]
        mc_cand = [mc for mc in C_matches if mc.start() > mb.end()]
        if not mc_cand: continue
        mc = mc_cand[0]
        
        md_cand = [md for md in D_matches if md.start() > mc.end() and (not [a for a in A_matches if mc.end() < a.start() < md.start()])]
        md = md_cand[0] if md_cand else None
        me = None
        if md:
            me_cand = [me_it for me_it in E_matches if me_it.start() > md.end() and (not [a for a in A_matches if md.end() < a.start() < me_it.start()])]
            me = me_cand[0] if me_cand else None

        last_opt_marker = me or md or mc
        last_end = last_opt_marker.end()
        cycles.append((ma, last_opt_marker))

    if len(cycles) <= 1:
        return [block]

    sub_blocks = []
    prev_cut = 0
    for idx in range(len(cycles) - 1):
        curr_last_opt = cycles[idx][1]
        next_A = cycles[idx + 1][0]
        next_last_opt = cycles[idx + 1][1]

        # 若第二組 (A)(B)(C) 位於詳解之後且後方沒有新答案標記，視為詳解內文討論選項，不拆分
        if exp_m and next_A.start() > exp_m.start():
            tail_after_next = block[next_last_opt.end():]
            if not re.search(r'(?:Correct\s*Answer|Answer|參考答案|解答|答案|正解|【\s*(?:正確答案|參考答案|答案|解答|正解)\s*】)', tail_after_next, re.IGNORECASE):
                continue

        between = block[curr_last_opt.end() : next_A.start()]
        
        lines = between.split('\n')
        if len(lines) >= 2:
            non_empty_indices = [
                i for i, l in enumerate(lines)
                if l.strip() and not re.match(r'^[oO○◦•●\-\*\s]*(?:參考答案|答案|解答|正解|【答案】|【解答】|跨單元|考古出處|詳解|解析)', l.strip())
            ]
            if non_empty_indices:
                stem_line_idx = non_empty_indices[-1]
                offset = sum(len(l) + 1 for l in lines[:stem_line_idx])
                cut_pos = curr_last_opt.end() + offset
                sub_blocks.append(block[prev_cut:cut_pos].strip())
                prev_cut = cut_pos
                continue

        last_period = between.rfind('。')
        if last_period != -1:
            cut_pos = curr_last_opt.end() + last_period + 1
            sub_blocks.append(block[prev_cut:cut_pos].strip())
            prev_cut = cut_pos

    sub_blocks.append(block[prev_cut:].strip())
    return [sb for sb in sub_blocks if sb]

# 🌟 三層防漏全文切題引擎（支援 [8.3-Q10]、[12.10-Q1]、跨單元保留、考古出處與所有既有題型）
def parse_questions_locally(raw_text):
    if not raw_text or not raw_text.strip():
        return []

    text = raw_text.replace('\r\n', '\n').replace('\r', '\n')

    # 第一層：若答案後方未緊接「跨單元保留 / 考古出處 / 詳解 / 解析」，自動在答案後插入切題標記
    ans_end_split_pattern = (
        r'((?:【\s*(?:正確答案|參考答案|答案|解答|正解|Ans|Key)\s*】|(?:Correct\s*Answer|Answer|參考答案|解答|答案|正解|Ans|Key))\s*[:：\s]*[\(（]?[A-Ea-e][\)）]?'
        r'(?:\s*\b(?:PDF\s*\+\s*\d+|PDF|JPG|PNG|Pdf)\b)?'
        r'(?:\s*[A-Za-z0-9]+_\s*[^\n\(\)（），。！？\?]*?(?:\.\.\.+|…+))?)'
        r'(?=\s*(?:\n|$|\d|\bQuestion|第\s*\d|題目|【|\[|[^\s\n解析詳解簡析說明]))'
    )
    
    def insert_split_after_ans(match):
        full_str = match.string
        end_idx = match.end()
        rest = full_str[end_idx:].lstrip()
        if re.match(
            r'^(?:[oO○◦•●▪▫\-\*]\s*)?(?:【\s*(?:(?:中文)?(?:解析|簡析|詳解|說明)|跨章節|跨單元|跨單元保留|考古出處|出處)|(?:(?:中文)?(?:解析|簡析|詳解|說明)|跨單元保留|跨單元|跨章節|考古出處|出處|Explanation)\s*[:：])',
            rest,
            re.IGNORECASE
        ):
            return match.group(0)
        return match.group(0) + "\n<Q_SPLIT>\n"

    text = re.sub(ans_end_split_pattern, insert_split_after_ans, text, flags=re.IGNORECASE)

    # 第二層：在所有明確題號前插入 "<Q_SPLIT>"（新增 [8.3-Q10]、[12.10-Q1] 匹配，保護 [14C]/[32P]）
    q_start_regex = (
        r'(?:'
        r'\[(?:[A-Za-z0-9.]+[-_])?[Qq]\s*\d+\]'
        r'|(?:^|\n)\s*\[[A-Za-z]\d+[-_]\d+\]\s+'
        r'|(?:^|\n)\s*第\s*\d+\s*題(?:\s*\n*\s*題目\s*[:：])?'
        r'|(?:^|\n)\s*題目\s*[\(（][^\n\)]*第?\s*\d+\s*題[\)）]'
        r'|(?:^|\n)\s*題目\s*[:：]'
        r'|(?:[oO○◦•●\-\*]\s*)?【(?!答案|解答|正解|解析|簡析|說明|跨章節|跨單元|跨單元保留|考古出處|出處|正確答案|參考答案|中文解析)[A-Za-z0-9\-_]{2,}】'
        r'|(?:Question|question)\s*\d+'
        r'|(?:^|\n)\s*(?:[Qq]\s*)?\d+(?:[-_.]\d+)?\s*(?:[.、:\)）]|(?=\s*【))'
        r'|(?<=[\n\r。！？；!?;」』\)）])\s*(?:第\s*\d+\s*題|[Qq]\s*\d+|\b\d+(?:[-_]\d+)?\s*[.、:\)）]\s*(?=[^\d\s]))'
        r')'
    )
    splits = list(re.finditer(q_start_regex, text))
    if splits:
        parts = []
        last_idx = 0
        for m in splits:
            parts.append(text[last_idx:m.start()])
            parts.append("\n<Q_SPLIT>\n")
            last_idx = m.start()
        parts.append(text[last_idx:])
        text = "".join(parts)

    raw_blocks = [b.strip() for b in text.split("<Q_SPLIT>") if len(b.strip()) > 10]

    # 第三層：若區塊內仍有多組 (A)(B)(C)(D)，自動依選項週期拆分
    final_blocks = []
    for rb in raw_blocks:
        final_blocks.extend(split_block_by_option_cycles(rb))

    parsed_questions = []
    for b in final_blocks:
        item = parse_single_question_block(b)
        if item and item['text'] and len(item['options']) >= 2:
            parsed_questions.append(item)

    return parsed_questions

def extract_json_questions(raw_text):
    raw = raw_text.strip()
    try:
        data = json.loads(raw)
        return [data] if isinstance(data, dict) else data
    except Exception: pass
    
    match_arr = re.search(r'\[\s*\{.*\}\s*\]', raw, re.DOTALL)
    if match_arr:
        try: return json.loads(match_arr.group(0))
        except Exception: pass
            
    match_obj = re.search(r'\{.*\}', raw, re.DOTALL)
    if match_obj:
        try:
            data = json.loads(match_obj.group(0))
            return [data] if isinstance(data, dict) else data
        except Exception: pass

    clean = re.sub(r'```(?:json)?', '', raw)
    clean = re.sub(r'```', '', clean).strip()
    try:
        data = json.loads(clean)
        return [data] if isinstance(data, dict) else data
    except Exception: pass
        
    return []

def get_valid_model_list(api_key):
    clean_key = api_key.strip()
    genai.configure(api_key=clean_key)
    supported_models = []
    try:
        for m in genai.list_models():
            if 'generateContent' in m.supported_generation_methods:
                model_pure_name = m.name.replace('models/', '')
                supported_models.append(model_pure_name)
    except Exception as e:
        return [], f"API 連線失敗：{str(e)}"
    
    if not supported_models:
        return [], "您的 API Key 無法存取任何生成模型，請確認是否為有效金鑰。"
        
    ordered_models = []
    preferred = ['gemini-2.0-flash', 'gemini-1.5-flash-8b', 'gemini-1.5-flash', 'gemini-1.5-flash-latest', 'gemini-pro']
    for p in preferred:
        if p in supported_models and p not in ordered_models:
            ordered_models.append(p)
    for m in supported_models:
        if m not in ordered_models:
            ordered_models.append(m)
            
    return ordered_models, None

def call_gemini_guaranteed(content, api_key, status_box=None):
    clean_key = api_key.strip()
    candidate_models, err = get_valid_model_list(clean_key)
    if not candidate_models:
        return [], err

    last_error = ""
    for model_name in candidate_models:
        try:
            model = genai.GenerativeModel(model_name)
            resp = model.generate_content(content, request_options={"timeout": 90})
            if resp and resp.text:
                res = extract_json_questions(resp.text.strip())
                if res: return res, None
        except Exception as e:
            err_str = str(e)
            last_error = err_str
            if "429" in err_str or "quota" in err_str.lower():
                if status_box:
                    status_box.info(f"🔄 模型 {model_name} 額度受限，自動切換備援模型...")
                continue
            else:
                time.sleep(1)

    return [], f"此帳號所有可用模型今日額度均已滿，錯誤：{last_error}"

def call_gemini_text_fallback(prompt, api_key):
    clean_key = api_key.strip()
    models, _ = get_valid_model_list(clean_key)
    if not models: return None
    for m_name in models:
        try:
            m = genai.GenerativeModel(m_name)
            resp = m.generate_content(prompt, request_options={"timeout": 60})
            if resp and resp.text: return resp.text.strip()
        except Exception: continue
    return None

# ================= 🌟 智慧雙語快取與按需翻譯核心引擎 =================
def get_question_lang_state(q, pref_mode="orig"):
    qid = q['id']
    orig_text = q.get('text', '')
    orig_opts = get_question_options(q)
    orig_lang = "en" if is_primarily_english(orig_text) else "zh"

    has_en_cache = (orig_lang == "en") or bool(q.get('text_en') and str(q['text_en']).strip())
    has_zh_cache = (orig_lang == "zh") or bool(q.get('text_zh') and str(q['text_zh']).strip())

    override_lang = st.session_state.exam_lang_overrides.get(qid, None)
    if override_lang:
        desired_lang = override_lang
    elif pref_mode == "en" and has_en_cache:
        desired_lang = "en"
    elif pref_mode == "zh" and has_zh_cache:
        desired_lang = "zh"
    else:
        desired_lang = orig_lang

    if desired_lang == orig_lang:
        disp_text, disp_opts, actual_lang = orig_text, orig_opts, orig_lang
    elif desired_lang == "en" and has_en_cache:
        try:
            opts_en = json.loads(q['options_en']) if q.get('options_en') else orig_opts
        except Exception:
            opts_en = orig_opts
        disp_text, disp_opts, actual_lang = q['text_en'], opts_en, "en"
    elif desired_lang == "zh" and has_zh_cache:
        try:
            opts_zh = json.loads(q['options_zh']) if q.get('options_zh') else orig_opts
        except Exception:
            opts_zh = orig_opts
        disp_text, disp_opts, actual_lang = q['text_zh'], opts_zh, "zh"
    else:
        disp_text, disp_opts, actual_lang = orig_text, orig_opts, orig_lang

    target_flip_lang = "zh" if actual_lang == "en" else "en"
    target_is_cached = has_zh_cache if target_flip_lang == "zh" else has_en_cache

    return disp_text, disp_opts, actual_lang, target_flip_lang, target_is_cached

def translate_question_on_demand(q, target_lang, api_key):
    orig_text = q.get('text', '')
    orig_opts = get_question_options(q)
    clean_orig_opts = [strip_option_prefix(o) for o in orig_opts]
    col_t = "text_en" if target_lang == "en" else "text_zh"
    col_o = "options_en" if target_lang == "en" else "options_zh"

    lang_target_desc = (
        "專業醫學英文 (USMLE Step 1 style English)" 
        if target_lang == "en" 
        else "繁體中文（台灣醫學國考常用術語，專有名詞可括號保留英文）"
    )
    prompt = (
        f"請將以下醫學選擇題的題幹與 {len(clean_orig_opts)} 個選項完整翻譯為【{lang_target_desc}】。\n"
        f"題目：{orig_text}\n"
        f"選項清單：{json.dumps(clean_orig_opts, ensure_ascii=False)}\n\n"
        f"請嚴格只輸出 JSON 物件格式（選項數量必須為 {len(clean_orig_opts)} 個）：\n"
        '{"text": "翻譯後的題幹...", "options": ["選項A內容", "選項B內容", ...]}'
    )
    parsed_list, err = call_gemini_guaranteed(prompt, api_key)
    if not parsed_list or not isinstance(parsed_list[0], dict):
        return False, err or "翻譯解析失敗"

    parsed = parsed_list[0]
    trans_text = str(parsed.get('text', '')).strip() or orig_text
    raw_trans_opts = parsed.get('options', [])
    if not isinstance(raw_trans_opts, list) or len(raw_trans_opts) == 0:
        formatted_opts = orig_opts
    else:
        formatted_opts = [format_clean_option(o, i) for i, o in enumerate(raw_trans_opts)]

    opts_json = json.dumps(formatted_opts, ensure_ascii=False)
    c.execute(f"UPDATE questions SET {col_t}=?, {col_o}=? WHERE id=?", (trans_text, opts_json, q['id']))
    conn.commit()
    q[col_t] = trans_text
    q[col_o] = opts_json
    return True, None

def render_lang_toggle_button(q, key_prefix, pref_mode="orig"):
    qid = q['id']
    _, _, actual_lang, target_flip, target_is_cached = get_question_lang_state(q, pref_mode)

    if target_flip == "zh":
        btn_label = "🔄 切回中文 (免API)" if target_is_cached else "🇹🇼 AI 翻成中文"
    else:
        btn_label = "🔄 切回英文 (免API)" if target_is_cached else "🇺🇸 AI 翻成英文"

    if st.button(btn_label, key=f"{key_prefix}_{qid}", use_container_width=True):
        if target_is_cached:
            st.session_state.exam_lang_overrides[qid] = target_flip
            st.rerun()
        else:
            api_key = get_api_key()
            if not api_key:
                st.error("請先至「⚙️ 設定」輸入 Gemini API Key！")
            else:
                with st.spinner("✨ AI 正在翻譯此題並寫入雲端快取（只耗 1 次額度，永久有效）..."):
                    ok, err = translate_question_on_demand(q, target_flip, api_key)
                    if ok:
                        st.session_state.exam_lang_overrides[qid] = target_flip
                        st.rerun()
                    else:
                        st.error(f"翻譯失敗：{err}")

def extract_text_from_docx(file_bytes):
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
            if 'word/document.xml' not in z.namelist(): return ""
            xml_content = z.read('word/document.xml')
            tree = ET.fromstring(xml_content)
            paragraphs = []
            for node in tree.iter():
                if node.tag.endswith('p'):
                    texts = [child.text for child in node.iter() if child.tag.endswith('t') and child.text]
                    if texts: paragraphs.append("".join(texts))
            return "\n".join(paragraphs)
    except Exception as e: return f"[Word 提取錯誤: {e}]"

def extract_text_from_pptx(file_bytes):
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
            slide_files = [f for f in z.namelist() if 'ppt/slides/slide' in f and f.endswith('.xml')]
            def get_slide_num(s):
                m = re.search(r'slide(\d+)\.xml', s)
                return int(m.group(1)) if m else 0
            slide_files.sort(key=get_slide_num)
            slides_text = []
            for idx, sfile in enumerate(slide_files, start=1):
                xml_content = z.read(sfile)
                tree = ET.fromstring(xml_content)
                slide_paragraphs = []
                for node in tree.iter():
                    if node.tag.endswith('p'):
                        texts = [child.text for child in node.iter() if child.tag.endswith('t') and child.text]
                        if texts: slide_paragraphs.append("".join(texts))
                if slide_paragraphs:
                    slides_text.append(f"--- Slide {idx} ---\n" + "\n".join(slide_paragraphs))
            return "\n\n".join(slides_text)
    except Exception as e: return f"[PPT 提取錯誤: {e}]"

# ================= 1. 測驗與練習狀態管理 =================
if 'exam_active' not in st.session_state: st.session_state.exam_active = False
if 'exam_finished' not in st.session_state: st.session_state.exam_finished = False
if 'exam_mode' not in st.session_state: st.session_state.exam_mode = "practice"
if 'exam_questions_cache' not in st.session_state: st.session_state.exam_questions_cache = []
if 'exam_index' not in st.session_state: st.session_state.exam_index = 0
if 'exam_user_answers' not in st.session_state: st.session_state.exam_user_answers = {}
if 'exam_tested_pdfs' not in st.session_state: st.session_state.exam_tested_pdfs = []
if 'exam_start_time' not in st.session_state: st.session_state.exam_start_time = 0.0
if 'exam_time_limit_sec' not in st.session_state: st.session_state.exam_time_limit_sec = 0
if 'exam_total_time_str' not in st.session_state: st.session_state.exam_total_time_str = ""
if 'exam_wrong_ids' not in st.session_state: st.session_state.exam_wrong_ids = []
if 'exam_correct_ids' not in st.session_state: st.session_state.exam_correct_ids = []
if 'exam_lang_mode' not in st.session_state: st.session_state.exam_lang_mode = "orig"
if 'exam_lang_overrides' not in st.session_state: st.session_state.exam_lang_overrides = {}
if 'practice_answered' not in st.session_state: st.session_state.practice_answered = False
if 'pending_db_updates' not in st.session_state: st.session_state.pending_db_updates = {}
if 'ai_generated_temp' not in st.session_state: st.session_state.ai_generated_temp = []

def flush_pending_updates():
    if st.session_state.pending_db_updates:
        for qid, delta in st.session_state.pending_db_updates.items():
            if delta < 0: c.execute("UPDATE questions SET wrong_count = MAX(0, wrong_count - 1) WHERE id=?", (qid,))
            else: c.execute("UPDATE questions SET wrong_count = wrong_count + 1 WHERE id=?", (qid,))
        conn.commit()
        st.session_state.pending_db_updates = {}

# ================= 2. 網頁介面開始 =================
st.set_page_config(page_title="AI 錯題本", page_icon="📝", layout="centered")
st.title("📝 AI 專屬錯題本系統")

if IS_CLOUD: st.success("☁️ 已極速連線至 Turso 雲端資料庫！(重開機資料永不丟失)")
else: st.caption("🖥️ 本地暫存模式")

tab_practice, tab_test, tab_review, tab_ai_gen, tab_import, tab_settings = st.tabs([
    "🎓 刷題練習", "📝 模擬測驗", "📖 錯題總覽", "🧠 AI 仿題出題", "📥 匯入題庫", "⚙️ 設定"
])

# ---------- 【🎓 分頁一：刷題練習】 ----------
with tab_practice:
    if st.session_state.exam_active and st.session_state.exam_mode == "test":
        st.info("⚠️ 正在進行模擬測驗，請前往「📝 模擬測驗」分頁繼續。")
    elif not st.session_state.exam_active:
        st.markdown("### 🎓 刷題練習模式（做一題、對一題、看詳解）")
        folders = get_all_folders()
        if not folders: 
            st.warning("題庫空空如也，請先到「📥 匯入題庫」上傳考卷或講義！")
            if st.button("🔄 重新整理 / 喚醒雲端資料庫", use_container_width=True, key="wake_p"):
                db_instance.reconnect()
                refresh_cache()
                st.rerun()
        else:
            col_f, col_st = st.columns([2, 1])
            with col_f: selected_folder = st.selectbox("📁 篩選資料夾：", ["全部資料夾"] + folders, key="p_fold")
            with col_st:
                st.write("")
                only_star_q = st.checkbox("⭐ 只刷星號題目", value=False, key="p_star")

            all_available_pdfs, pdf_star_map = get_categories_by_folder(selected_folder)
            selected_pdfs = st.multiselect("📄 勾選要練習的考卷 / 講義：", options=all_available_pdfs, format_func=lambda x: f"⭐ {x}" if pdf_star_map.get(x) else x, key="p_pdfs")

            col_order, col_cnt, col_lang = st.columns([1.3, 1.1, 1.6])
            with col_order: q_order = st.selectbox("🔀 出題順序：", ["照考卷順序", "隨機挑題"], key="p_ord")
            with col_cnt: q_count_option = st.selectbox("⏱️ 練習題數：", ["10 題", "20 題", "40 題", "全部題目"], index=1, key="p_cnt")
            with col_lang: 
                default_lang_choice = st.selectbox(
                    "🌐 預設顯示語言（0 API 消耗）：", 
                    ["📄 原文顯示（最推薦）", "🇹🇼 優先顯示已快取中文", "🇺🇸 優先顯示已快取英文"], 
                    key="p_lang"
                )

            start_q_num = 1
            if q_order == "照考卷順序": start_q_num = st.number_input("📍 從第幾題開始做？", min_value=1, value=1, step=1, key="p_start")

            if st.button("🚀 開始刷題", type="primary", use_container_width=True, key="p_start_btn"):
                if not selected_pdfs: st.error("請勾選考卷！")
                else:
                    placeholders = ','.join(['?'] * len(selected_pdfs))
                    query = f"""
                        SELECT id, category, text, opt1, opt2, opt3, opt4, options, answer, explanation, is_starred, pdf_starred, 
                               (CASE WHEN question_image IS NOT NULL AND question_image != '' THEN 1 ELSE 0 END) as has_q_img,
                               (CASE WHEN explanation_image IS NOT NULL AND explanation_image != '' THEN 1 ELSE 0 END) as has_exp_img,
                               text_en, options_en, text_zh, options_zh 
                        FROM questions 
                        WHERE category IN ({placeholders})
                    """ + (" AND is_starred=1" if only_star_q else "") + (" ORDER BY category ASC, id ASC" if q_order == "照考卷順序" else "")
                    c.execute(query, tuple(list(selected_pdfs)))
                    q_pool = c.fetchall()
                    if not q_pool: st.warning("無符合題目！")
                    else:
                        q_pool_dicts = [dict(q) for q in q_pool]
                        tot_f = len(q_pool_dicts)
                        pick_amt = tot_f if q_count_option == "全部題目" else int(q_count_option.replace(" 題", ""))
                        if q_order == "隨機挑題":
                            random.shuffle(q_pool_dicts)
                            st.session_state.exam_questions_cache = q_pool_dicts[:min(pick_amt, tot_f)]
                        else:
                            s_idx = max(0, min(int(start_q_num) - 1, tot_f - 1))
                            st.session_state.exam_questions_cache = q_pool_dicts[s_idx : s_idx + pick_amt]

                        st.session_state.exam_index = 0
                        st.session_state.exam_mode = "practice"
                        st.session_state.exam_user_answers = {}
                        st.session_state.practice_answered = False
                        st.session_state.pending_db_updates = {}
                        if default_lang_choice.startswith("🇹🇼"): st.session_state.exam_lang_mode = "zh"
                        elif default_lang_choice.startswith("🇺🇸"): st.session_state.exam_lang_mode = "en"
                        else: st.session_state.exam_lang_mode = "orig"
                        st.session_state.exam_lang_overrides = {}
                        st.session_state.exam_active = True
                        st.session_state.exam_start_time = time.time()
                        st.rerun()

    elif st.session_state.exam_active and st.session_state.exam_mode == "practice":
        total_q = len(st.session_state.exam_questions_cache)
        if total_q == 0:
            st.session_state.exam_active = False
            st.rerun()
            
        st.session_state.exam_index = max(0, min(st.session_state.exam_index, total_q - 1))
        idx = st.session_state.exam_index
        curr_q = st.session_state.exam_questions_cache[idx]
        curr_q_id = curr_q['id']

        disp_text, disp_options, _, _, _ = get_question_lang_state(curr_q, st.session_state.exam_lang_mode)

        st.progress((idx + 1) / total_q)
        c_hdr1, c_hdr2 = st.columns([3, 1])
        c_hdr1.markdown(f"**第 {idx + 1} / {total_q} 題** (練習模式)")
        with c_hdr2:
            if st.button("⏹️ 結束練習", type="primary", use_container_width=True, key="p_end"):
                flush_pending_updates()
                st.session_state.exam_active = False
                st.rerun()

        st.divider()
        col_t, col_lang_btn, col_s = st.columns([3.4, 1.6, 1])
        with col_t: 
            st.subheader(f"Q{idx + 1}. {disp_text}")
            if curr_q.get('has_q_img'):
                q_img, _ = get_question_images_lazy(curr_q_id)
                if q_img: st.image(q_img, use_container_width=True)
        with col_lang_btn:
            render_lang_toggle_button(curr_q, "p_lang", st.session_state.exam_lang_mode)
        with col_s:
            is_q_st = bool(curr_q.get('is_starred', 0))
            if st.button("⭐ 已收藏" if is_q_st else "☆ 收藏", key=f"p_star_{curr_q_id}", use_container_width=True):
                new_star = 0 if is_q_st else 1
                c.execute("UPDATE questions SET is_starred=? WHERE id=?", (new_star, curr_q_id))
                conn.commit()
                curr_q['is_starred'] = new_star
                st.rerun()

        current_chosen_idx = st.session_state.exam_user_answers.get(curr_q_id, None)

        if not st.session_state.practice_answered and current_chosen_idx is None:
            st.write("請選擇你的答案：")
            for opt_idx, opt_text in enumerate(disp_options):
                opt_display = format_clean_option(opt_text, opt_idx)
                if st.button(f"  {opt_display}", key=f"p_opt_{curr_q_id}_{opt_idx}", use_container_width=True):
                    st.session_state.exam_user_answers[curr_q_id] = opt_idx
                    st.session_state.practice_answered = True
                    is_right = check_is_correct(opt_idx, curr_q)
                    st.session_state.pending_db_updates[curr_q_id] = -1 if is_right else 1
                    st.rerun()
        else:
            is_right = check_is_correct(current_chosen_idx, curr_q)
            if is_right: st.success("✅ 答對了！")
            else: st.error(f"❌ 答錯了！正確答案是：**{curr_q['answer']}**")

            st.markdown("#### 📋 題目選項完整對照：")
            for opt_idx, opt_text in enumerate(disp_options):
                opt_display = format_clean_option(opt_text, opt_idx)
                is_this_ans = check_is_correct(opt_idx, curr_q)
                is_this_user = (current_chosen_idx == opt_idx)
                if is_this_ans: st.markdown(f"- **:green[✅ {opt_display} （正解）]**")
                elif is_this_user: st.markdown(f"- **:red[❌ {opt_display} （你的選擇）]**")
                else: st.markdown(f"- <span style='color: gray;'>{opt_display}</span>", unsafe_allow_html=True)

            st.divider()
            exp = curr_q.get('explanation', '')
            if exp and exp.strip() and exp != '無提供詳解': st.info(f"💡 解析：{exp}")
            else:
                if st.button("🧠 AI 即時分析詳解", key=f"p_ai_exp_{curr_q_id}"):
                    api_key = get_api_key()
                    if not api_key: st.error("請先輸入 API Key！")
                    else:
                        with st.spinner("撰寫中..."):
                            exp_prompt = f"題目：{disp_text}\n選項：{disp_options}\n正確答案：{curr_q['answer']}\n請用繁體中文詳解原因與機轉。"
                            ai_res = call_gemini_text_fallback(exp_prompt, api_key)
                            if ai_res:
                                c.execute("UPDATE questions SET explanation=? WHERE id=?", (ai_res, curr_q_id))
                                conn.commit()
                                curr_q['explanation'] = ai_res
                                st.rerun()
                            else: st.error("生成失敗，API 額度可能已滿。")

            curr_img = ""
            if curr_q.get('has_exp_img'):
                _, curr_img = get_question_images_lazy(curr_q_id)
                if curr_img: st.image(curr_img, use_container_width=True)

            with st.expander("✏️ 編輯本題解析 / 上傳筆記截圖"):
                rev_exp_input = st.text_area("文字解析：", value=curr_q.get('explanation', ''), key=f"p_rev_txt_{curr_q_id}")
                rev_img_input = st.file_uploader("更換筆記截圖 (PNG, JPG)", type=["png", "jpg", "jpeg"], key=f"p_rev_img_{curr_q_id}")
                if st.button("💾 儲存筆記", key=f"p_save_note_{curr_q_id}", type="primary"):
                    new_img_b64 = curr_img
                    if rev_img_input: new_img_b64 = compress_image_to_base64(rev_img_input)
                    c.execute("UPDATE questions SET explanation=?, explanation_image=? WHERE id=?", (rev_exp_input.strip(), new_img_b64, curr_q_id))
                    conn.commit()
                    curr_q['explanation'] = rev_exp_input.strip()
                    curr_q['has_exp_img'] = 1 if new_img_b64 else 0
                    clear_image_cache(curr_q_id)
                    st.toast("✅ 筆記已極速存入雲端！"); st.rerun()

            col_prev, col_next = st.columns(2)
            with col_prev:
                if st.button("⬅️ 看上一題", disabled=(idx == 0), use_container_width=True, key="p_prev"):
                    flush_pending_updates()
                    st.session_state.exam_index -= 1
                    check_prev_id = st.session_state.exam_questions_cache[st.session_state.exam_index]['id']
                    st.session_state.practice_answered = (check_prev_id in st.session_state.exam_user_answers)
                    st.rerun()
            with col_next:
                if st.button("🏁 完成" if idx >= total_q - 1 else "➡️ 下一題", type="primary", use_container_width=True, key="p_next"):
                    flush_pending_updates()
                    if idx >= total_q - 1: st.session_state.exam_active = False
                    else:
                        st.session_state.exam_index += 1
                        check_next_id = st.session_state.exam_questions_cache[st.session_state.exam_index]['id']
                        st.session_state.practice_answered = (check_next_id in st.session_state.exam_user_answers)
                    st.rerun()

# ---------- 【📝 分頁二：模擬測驗】 ----------
with tab_test:
    if st.session_state.exam_active and st.session_state.exam_mode == "practice":
        st.info("⚠️ 正在進行刷題練習，請前往「🎓 刷題練習」分頁繼續。")
    elif not st.session_state.exam_active and not st.session_state.exam_finished:
        st.markdown("### 📝 模擬測驗模式（全卷作答，最後統一給分結算）")
        folders = get_all_folders()
        if not folders: 
            st.warning("請先匯入考卷！")
            if st.button("🔄 重新整理 / 喚醒雲端資料庫", use_container_width=True, key="wake_t"):
                db_instance.reconnect()
                refresh_cache()
                st.rerun()
        else:
            col_f, col_st = st.columns([2, 1])
            with col_f: selected_folder = st.selectbox("📁 篩選資料夾：", ["全部資料夾"] + folders, key="t_fold")
            with col_st:
                st.write("")
                only_star_q = st.checkbox("⭐ 只考星號題目", value=False, key="t_star")

            all_available_pdfs, pdf_star_map = get_categories_by_folder(selected_folder)
            selected_pdfs = st.multiselect("📄 勾選要測驗的考卷：", options=all_available_pdfs, format_func=lambda x: f"⭐ {x}" if pdf_star_map.get(x) else x, key="t_pdfs")

            col_order, col_cnt, col_lang = st.columns([1.3, 1.1, 1.6])
            with col_order: q_order = st.selectbox("🔀 出題順序：", ["隨機抽題（全真模擬）", "照考卷順序"], key="t_ord")
            with col_cnt: q_count_option = st.selectbox("⏱️ 測驗題數：", ["10 題", "20 題", "40 題", "50 題", "全部題目"], index=2, key="t_cnt")
            with col_lang: 
                default_lang_choice = st.selectbox(
                    "🌐 預設顯示語言（0 API 消耗）：", 
                    ["📄 原文顯示（最推薦）", "🇹🇼 優先顯示已快取中文", "🇺🇸 優先顯示已快取英文"], 
                    key="t_lang"
                )

            col_time_type, col_time_min = st.columns(2)
            with col_time_type: timer_type = st.selectbox("⏳ 計時方式：", ["倒數計時（限時考試）", "正數碼表"], key="t_time")
            with col_time_min:
                time_limit_min = st.selectbox("選擇時限：", [10, 20, 30, 40, 50, 60, 90], index=3, format_func=lambda x: f"{x} 分鐘", key="t_min") if timer_type.startswith("倒數") else 0

            if st.button("🚀 開始測驗", type="primary", use_container_width=True, key="t_start_btn"):
                if not selected_pdfs: st.error("請勾選考卷！")
                else:
                    placeholders = ','.join(['?'] * len(selected_pdfs))
                    query = f"""
                        SELECT id, category, text, opt1, opt2, opt3, opt4, options, answer, explanation, is_starred, pdf_starred,
                               (CASE WHEN question_image IS NOT NULL AND question_image != '' THEN 1 ELSE 0 END) as has_q_img,
                               (CASE WHEN explanation_image IS NOT NULL AND explanation_image != '' THEN 1 ELSE 0 END) as has_exp_img,
                               text_en, options_en, text_zh, options_zh 
                        FROM questions 
                        WHERE category IN ({placeholders})
                    """ + (" AND is_starred=1" if only_star_q else "")
                    c.execute(query, tuple(list(selected_pdfs)))
                    q_pool = c.fetchall()
                    if not q_pool: st.warning("無符合題目！")
                    else:
                        q_pool_dicts = [dict(q) for q in q_pool]
                        tot_f = len(q_pool_dicts)
                        pick_amt = tot_f if q_count_option == "全部題目" else int(q_count_option.replace(" 題", ""))
                        if q_order.startswith("隨機"): random.shuffle(q_pool_dicts)
                        st.session_state.exam_questions_cache = q_pool_dicts[:min(pick_amt, tot_f)]
                        st.session_state.exam_index = 0
                        st.session_state.exam_mode = "test"
                        st.session_state.exam_user_answers = {}
                        st.session_state.exam_tested_pdfs = selected_pdfs
                        st.session_state.exam_active = True
                        st.session_state.exam_finished = False
                        st.session_state.exam_start_time = time.time()
                        st.session_state.exam_time_limit_sec = time_limit_min * 60
                        if default_lang_choice.startswith("🇹🇼"): st.session_state.exam_lang_mode = "zh"
                        elif default_lang_choice.startswith("🇺🇸"): st.session_state.exam_lang_mode = "en"
                        else: st.session_state.exam_lang_mode = "orig"
                        st.session_state.exam_lang_overrides = {}
                        st.rerun()

    elif st.session_state.exam_active and st.session_state.exam_mode == "test":
        total_q = len(st.session_state.exam_questions_cache)
        if total_q == 0:
            st.session_state.exam_active = False
            st.rerun()
            
        st.session_state.exam_index = max(0, min(st.session_state.exam_index, total_q - 1))
        idx = st.session_state.exam_index
        curr_q = st.session_state.exam_questions_cache[idx]
        curr_q_id = curr_q['id']

        disp_text, disp_options, _, _, _ = get_question_lang_state(curr_q, st.session_state.exam_lang_mode)

        elapsed_sec = int(time.time() - st.session_state.exam_start_time)
        m, s = divmod(elapsed_sec, 60)
        time_display = f"⏱️ 已用時：{m:02d}:{s:02d}"
        if st.session_state.exam_time_limit_sec > 0:
            rem = st.session_state.exam_time_limit_sec - elapsed_sec
            time_display = "🚨 時間到！" if rem <= 0 else f"⏳ 剩餘：{rem//60:02d}:{rem%60:02d}"

        answered_count = len(st.session_state.exam_user_answers)
        st.progress((idx + 1) / total_q)
        
        c_hdr1, c_hdr2, c_hdr3 = st.columns([1.8, 1.2, 1.2])
        c_hdr1.markdown(f"**第 {idx + 1} / {total_q} 題**（已答：{answered_count}/{total_q}）")
        c_hdr2.caption(time_display)
        with c_hdr3:
            if st.button("🏁 交卷並結算", type="primary", use_container_width=True, key="t_submit"):
                st.session_state.exam_total_time_str = f"{elapsed_sec//60} 分 {elapsed_sec%60} 秒"
                curr_wrong, curr_correct = [], []
                for q_item in st.session_state.exam_questions_cache:
                    qid = q_item['id']
                    u_idx = st.session_state.exam_user_answers.get(qid, None)
                    if u_idx is not None and check_is_correct(u_idx, q_item): curr_correct.append(qid)
                    else: curr_wrong.append(qid)
                
                st.session_state.exam_wrong_ids, st.session_state.exam_correct_ids = curr_wrong, curr_correct
                try:
                    c.execute("INSERT INTO exam_history (category, wrong_ids, correct_ids) VALUES (?, ?, ?)", (", ".join(st.session_state.exam_tested_pdfs), json.dumps(curr_wrong), json.dumps(curr_correct)))
                    for qid in curr_wrong: c.execute("UPDATE questions SET wrong_count = wrong_count + 1 WHERE id=?", (qid,))
                    for qid in curr_correct: c.execute("UPDATE questions SET wrong_count = MAX(0, wrong_count - 1) WHERE id=?", (qid,))
                    conn.commit()
                except Exception: pass
                st.session_state.exam_active, st.session_state.exam_finished = False, True
                st.rerun()

        with st.expander("📋 題目導航盤（點擊快速跳至該題）", expanded=False):
            cols = st.columns(10)
            for i, q_it in enumerate(st.session_state.exam_questions_cache):
                has_ans = q_it['id'] in st.session_state.exam_user_answers
                if cols[i % 10].button(f"{'🟢' if has_ans else '⚪'} {i+1}", key=f"t_nav_{i}", use_container_width=True):
                    st.session_state.exam_index = i
                    st.rerun()

        st.divider()
        col_t, col_lang_btn, col_s = st.columns([3.4, 1.6, 1])
        with col_t: 
            st.subheader(f"Q{idx + 1}. {disp_text}")
            if curr_q.get('has_q_img'):
                q_img, _ = get_question_images_lazy(curr_q_id)
                if q_img: st.image(q_img, use_container_width=True)
        with col_lang_btn:
            render_lang_toggle_button(curr_q, "t_lang", st.session_state.exam_lang_mode)
        with col_s:
            is_q_st = bool(curr_q.get('is_starred', 0))
            if st.button("⭐ 已收藏" if is_q_st else "☆ 收藏", key=f"t_star_{curr_q_id}", use_container_width=True):
                new_star = 0 if is_q_st else 1
                c.execute("UPDATE questions SET is_starred=? WHERE id=?", (new_star, curr_q_id))
                conn.commit()
                curr_q['is_starred'] = new_star
                st.rerun()

        current_chosen_idx = st.session_state.exam_user_answers.get(curr_q_id, None)
        st.write("請選擇你的答案：")
        for opt_idx, opt_text in enumerate(disp_options):
            opt_display = format_clean_option(opt_text, opt_idx)
            is_chosen = (current_chosen_idx == opt_idx)
            if st.button(f"👉 【已選】{opt_display}" if is_chosen else f"  {opt_display}", type="primary" if is_chosen else "secondary", key=f"t_opt_{curr_q_id}_{opt_idx}", use_container_width=True):
                st.session_state.exam_user_answers[curr_q_id] = opt_idx
                st.rerun()

        st.write("")
        col_prev, col_clear, col_next = st.columns([1.5, 1, 1.5])
        with col_prev:
            if st.button("⬅️ 上一題", disabled=(idx == 0), use_container_width=True, key="t_prev"):
                st.session_state.exam_index -= 1
                st.rerun()
        with col_clear:
            if current_chosen_idx is not None and st.button("🗑️ 取消選擇", use_container_width=True, key="t_clear"):
                st.session_state.exam_user_answers.pop(curr_q_id, None)
                st.rerun()
        with col_next:
            if st.button("➡️ 下一題", disabled=(idx >= total_q - 1), use_container_width=True, key="t_next"):
                st.session_state.exam_index += 1
                st.rerun()

    elif st.session_state.exam_finished and st.session_state.exam_mode == "test":
        st.balloons()
        st.success("🎉 測驗完成！成績統計如下：")
        curr_wrong = st.session_state.exam_wrong_ids
        curr_correct = st.session_state.exam_correct_ids
        total_questions = len(st.session_state.exam_questions_cache)
        answered_cnt = len(st.session_state.exam_user_answers)
        unanswered_cnt = total_questions - answered_cnt
        score = (len(curr_correct) / total_questions * 100) if total_questions > 0 else 0

        col_m1, col_m2, col_m3, col_m4, col_m5 = st.columns(5)
        col_m1.metric("最終得分", f"{score:.1f} 分")
        col_m2.metric("🟢 答對", f"{len(curr_correct)} 題")
        col_m3.metric("🔴 答錯", f"{len(curr_wrong) - unanswered_cnt} 題")
        col_m4.metric("⚪ 未作答", f"{unanswered_cnt} 題")
        col_m5.metric("⏱️ 總耗時", st.session_state.exam_total_time_str)

        st.divider()
        rev_filter = st.radio("檢討範圍：", ["只看錯題與未作答", "全部題目", "只看答對題目"], horizontal=True)

        if curr_wrong:
            if st.button("⭐ 一鍵將本次錯題加入星號", type="primary"):
                placeholders = ','.join(['?'] * len(curr_wrong))
                c.execute(f"UPDATE questions SET is_starred=1 WHERE id IN ({placeholders})", tuple(curr_wrong))
                conn.commit(); st.toast("✅ 本次錯題已加入星號！")

        for i, q_data in enumerate(st.session_state.exam_questions_cache, 1):
            qid = q_data['id']
            u_idx = st.session_state.exam_user_answers.get(qid, None)
            is_right = check_is_correct(u_idx, q_data)

            if rev_filter == "只看錯題與未作答" and is_right: continue
            if rev_filter == "只看答對題目" and not is_right: continue

            q_txt, q_opts, _, _, _ = get_question_lang_state(q_data, st.session_state.exam_lang_mode)

            status_icon = "🟢" if is_right else ("⚪ 未作答" if u_idx is None else "🔴")
            with st.expander(f"{status_icon} 第 {i} 題：{q_txt[:35]}..."):
                c_rt, c_rl = st.columns([3.5, 1.5])
                with c_rt:
                    st.markdown(f"**【完整題目】**：{q_txt}")
                with c_rl:
                    render_lang_toggle_button(q_data, "t_rev_lang", st.session_state.exam_lang_mode)

                if q_data.get('has_q_img'):
                    q_img, _ = get_question_images_lazy(qid)
                    if q_img: st.image(q_img, use_container_width=True)

                for opt_idx, opt_text in enumerate(q_opts):
                    opt_display = format_clean_option(opt_text, opt_idx)
                    is_this_ans = check_is_correct(opt_idx, q_data)
                    is_this_user = (u_idx == opt_idx)
                    if is_this_ans: st.markdown(f"- **:green[✅ {opt_display} （正確答案）]**")
                    elif is_this_user: st.markdown(f"- **:red[❌ {opt_display} （你的選擇）]**")
                    else: st.markdown(f"- {opt_display}")
                
                exp = q_data.get('explanation', '')
                st.info(f"💡 解析：{exp if exp else '尚未生成詳解'}")
                if q_data.get('has_exp_img'):
                    _, exp_img = get_question_images_lazy(qid)
                    if exp_img: st.image(exp_img, use_container_width=True)

        if st.button("🔄 回到首頁 / 重新開始", use_container_width=True):
            st.session_state.exam_active, st.session_state.exam_finished = False, False
            st.session_state.exam_questions_cache, st.session_state.exam_user_answers = [], {}
            st.rerun()

# ---------- 【📖 分頁三：錯題總覽區 (支援單題中英切換 + 分頁極速載入 + 按需編輯)】 ----------
with tab_review:
    if st.session_state.exam_active or st.session_state.exam_finished:
        st.info("⚡ 系統運作中，背景查詢已自動暫停。")
    else:
        st.markdown("### 📖 各考卷題目總覽與管理")
        folders = get_all_folders()
        if not folders: 
            st.info("目前沒有題庫資料。")
        else:
            col_f, col_p, col_st = st.columns([1.5, 1.5, 1])
            with col_f: rev_folder = st.selectbox("📂 選擇資料夾：", ["全部資料夾"] + folders)
            with col_p:
                rev_pdfs, rev_star_map = get_categories_by_folder(rev_folder)
                default_pdf_opts = rev_pdfs + ["全部考卷"] if rev_pdfs else ["全部考卷"]
                rev_pdf = st.selectbox("📄 選擇考卷 / 講義：", default_pdf_opts, format_func=lambda x: f"⭐ {x}" if rev_star_map.get(x) else x)
            with col_st:
                st.write("")
                rev_only_starred = st.checkbox("⭐ 僅看星號題目", value=False)
                
            search_kw = st.text_input("🔍 搜尋題目關鍵字（留空顯示全部）：", "")

            query = """
                SELECT id, folder, category, text, opt1, opt2, opt3, opt4, options, answer, explanation, wrong_count, is_starred,
                       (CASE WHEN question_image IS NOT NULL AND question_image != '' THEN 1 ELSE 0 END) as has_q_img,
                       (CASE WHEN explanation_image IS NOT NULL AND explanation_image != '' THEN 1 ELSE 0 END) as has_exp_img,
                       text_en, options_en, text_zh, options_zh
                FROM questions WHERE 1=1
            """
            params = []
            if rev_folder != "全部資料夾": query += " AND folder=?"; params.append(rev_folder)
            if rev_pdf != "全部考卷": query += " AND category=?"; params.append(rev_pdf)
            if rev_only_starred: query += " AND is_starred=1"
            if search_kw.strip(): query += " AND (text LIKE ? OR options LIKE ? OR explanation LIKE ?)"; kw = f"%{search_kw.strip()}%"; params.extend([kw, kw, kw])
            query += " ORDER BY id ASC"
                
            c.execute(query, tuple(params))
            questions_to_show = c.fetchall()
            
            if not questions_to_show: 
                st.warning("此分類下沒有找到題目。")
            else:
                total_found = len(questions_to_show)
                page_size = 15
                total_pages = max(1, (total_found + page_size - 1) // page_size)
                
                col_info, col_page = st.columns([2, 1])
                with col_info:
                    st.write(f"共找到 **{total_found}** 題（每頁顯示 {page_size} 題）：")
                with col_page:
                    curr_page = st.number_input(f"📄 頁碼 (共 {total_pages} 頁)：", min_value=1, max_value=total_pages, value=1, step=1) if total_pages > 1 else 1

                with st.expander("🧹 批次勾選刪除題目（一次刪多題）", expanded=False):
                    q_select_options = {f"ID {q['id']} - {q['text'][:35]}...": q['id'] for q in questions_to_show}
                    selected_q_to_delete = st.multiselect("勾選欲刪除的題目：", list(q_select_options.keys()))
                    if selected_q_to_delete:
                        if st.button("🚨 確認刪除選中的題目", type="primary", use_container_width=True):
                            delete_ids = [q_select_options[k] for k in selected_q_to_delete]
                            placeholders = ','.join(['?'] * len(delete_ids))
                            c.execute(f"DELETE FROM questions WHERE id IN ({placeholders})", tuple(delete_ids))
                            conn.commit()
                            refresh_cache()
                            st.success(f"✅ 成功刪除 {len(delete_ids)} 道題目！")
                            time.sleep(0.5)
                            st.rerun()

                st.divider()
                start_i = (curr_page - 1) * page_size
                end_i = min(start_i + page_size, total_found)
                page_questions = questions_to_show[start_i:end_i]

                for idx, q in enumerate(page_questions, start=start_i + 1):
                    qid = q['id']
                    is_st = bool(q.get('is_starred', 0))
                    disp_q_text, disp_q_opts, _, _, _ = get_question_lang_state(q, "orig")
                    orig_q_opts = get_question_options(q)

                    with st.expander(f"{'⭐ ' if is_st else ''}第 {idx} 題 (ID: {qid}): {disp_q_text[:35]}... (錯 {q['wrong_count']} 次)"):
                        c_rv1, c_rv2 = st.columns([3.4, 1.6])
                        with c_rv1:
                            st.markdown(f"**【題目】** {disp_q_text}")
                        with c_rv2:
                            render_lang_toggle_button(q, "rev_lang", "orig")
                        
                        if q.get('has_q_img'):
                            q_img, _ = get_question_images_lazy(qid)
                            if q_img: st.image(q_img, use_container_width=True)

                        for opt_i, opt_text in enumerate(disp_q_opts):
                            st.markdown(f"- {format_clean_option(opt_text, opt_i)}")
                        st.markdown(f"✅ **正確答案**：`{q['answer']}`")
                        exp_text = q.get('explanation', '') if q.get('explanation') and q['explanation'].strip() and q['explanation'] != '無提供詳解' else "尚未填寫詳解"
                        st.markdown(f"💡 **解析**：{exp_text}")
                        
                        if q.get('has_exp_img'):
                            _, exp_img = get_question_images_lazy(qid)
                            if exp_img: st.image(exp_img, use_container_width=True)
                        
                        col_edt_toggle, col_del_single = st.columns([3, 1])
                        with col_edt_toggle:
                            open_edit = st.checkbox("✏️ 開啟編輯模式（修改題目 / 選項 / 配圖 / 詳解）", key=f"open_edt_{qid}")
                        with col_del_single:
                            if st.button("🗑️ 刪除此題", key=f"del_single_q_{qid}", use_container_width=True):
                                c.execute("DELETE FROM questions WHERE id=?", (qid,))
                                conn.commit()
                                refresh_cache()
                                st.toast(f"✅ 已刪除題目 ID: {qid}")
                                time.sleep(0.3)
                                st.rerun()

                        if open_edit:
                            st.markdown("---")
                            rev_text_input = st.text_area("修改題目原文：", value=q['text'], key=f"rev_q_txt_{qid}", height=100)
                            
                            rev_q_img_input = st.file_uploader("更換/新增【題目配圖】(病理/圖表/心電圖)", type=["png", "jpg", "jpeg"], key=f"rev_q_img_{qid}")

                            st.markdown("**修改各選項文字：**")
                            new_q_options = []
                            for o_idx, o_txt in enumerate(orig_q_opts):
                                clean_o = strip_option_prefix(o_txt)
                                letter = chr(65 + o_idx) if o_idx < 26 else str(o_idx + 1)
                                val = st.text_input(f"選項 ({letter})", value=clean_o, key=f"rev_opt_{qid}_{o_idx}")
                                new_q_options.append(f"({letter}) {val.strip()}")
                                
                            add_more_opt = st.text_input("➕ 額外新增選項（例如新增 E）：", key=f"rev_opt_extra_{qid}")
                            if add_more_opt.strip():
                                next_letter = chr(65 + len(new_q_options)) if len(new_q_options) < 26 else str(len(new_q_options) + 1)
                                new_q_options.append(f"({next_letter}) {add_more_opt.strip()}")

                            col_ans_e, col_exp_e = st.columns([1, 2])
                            with col_ans_e:
                                rev_ans_input = st.text_input("正確答案代號（如 A、B、C 等）：", value=q['answer'], key=f"rev_ans_{qid}")
                            with col_exp_e:
                                rev_exp_input = st.text_area("修改解析說明：", value=q['explanation'] if q.get('explanation') and q['explanation'] != '無提供詳解' else "", key=f"rev_txt_{qid}")

                            rev_exp_img_input = st.file_uploader("更換【解析筆記截圖】", type=["png", "jpg", "jpeg"], key=f"rev_exp_img_{qid}")
                            
                            col_sv_b, col_rm_qimg, col_rm_expimg = st.columns([1.5, 1, 1])
                            with col_sv_b:
                                if st.button("💾 儲存所有修改", key=f"rev_save_btn_{qid}", use_container_width=True, type="primary"):
                                    old_q_img, old_exp_img = get_question_images_lazy(qid)
                                    new_q_img_b64 = compress_image_to_base64(rev_q_img_input) if rev_q_img_input else old_q_img
                                    new_exp_img_b64 = compress_image_to_base64(rev_exp_img_input) if rev_exp_img_input else old_exp_img

                                    clean_opts_json = json.dumps(new_q_options, ensure_ascii=False)
                                    opt1_val = new_q_options[0] if len(new_q_options) > 0 else ""
                                    opt2_val = new_q_options[1] if len(new_q_options) > 1 else ""
                                    opt3_val = new_q_options[2] if len(new_q_options) > 2 else ""
                                    opt4_val = new_q_options[3] if len(new_q_options) > 3 else ""
                                    c.execute("""
                                        UPDATE questions 
                                        SET text=?, opt1=?, opt2=?, opt3=?, opt4=?, options=?, answer=?, explanation=?, explanation_image=?, question_image=?, text_en='', options_en='', text_zh='', options_zh='' 
                                        WHERE id=?
                                    """, (rev_text_input.strip(), opt1_val, opt2_val, opt3_val, opt4_val, clean_opts_json, rev_ans_input.strip().upper(), rev_exp_input.strip(), new_exp_img_b64, new_q_img_b64, qid))
                                    conn.commit()
                                    clear_image_cache(qid)
                                    st.toast("✅ 題目內容與配圖已更新存入雲端！")
                                    time.sleep(0.3)
                                    st.rerun()
                            with col_rm_qimg:
                                if st.button("🗑️ 清除題目配圖", key=f"rev_rm_qimg_{qid}", use_container_width=True):
                                    c.execute("UPDATE questions SET question_image='' WHERE id=?", (qid,))
                                    conn.commit()
                                    clear_image_cache(qid)
                                    st.toast("✅ 題目圖片已清除！")
                                    time.sleep(0.3)
                                    st.rerun()
                            with col_rm_expimg:
                                if st.button("🗑️ 清除解析筆記", key=f"rev_rm_expimg_{qid}", use_container_width=True):
                                    c.execute("UPDATE questions SET explanation_image='' WHERE id=?", (qid,))
                                    conn.commit()
                                    clear_image_cache(qid)
                                    st.toast("✅ 解析截圖已移除！")
                                    time.sleep(0.3)
                                    st.rerun()

# ---------- 【🧠 分頁四：AI 仿題出題區】 ----------
with tab_ai_gen:
    if st.session_state.exam_active or st.session_state.exam_finished:
        st.info("⚡ 刷題進行中，此面板已自動休眠。")
    else:
        st.markdown("### 🧠 AI 模擬出題（從特定講義深度仿題）")
        all_gen_folders = get_all_folders()
        if not all_gen_folders: 
            st.info("題庫內目前尚無講義，請先前往「📥 匯入題庫」上傳題目！")
        else:
            col_g1, col_g2 = st.columns(2)
            with col_g1: gen_folder = st.selectbox("📂 選擇範本所屬資料夾：", all_gen_folders, key="ai_gen_folder")
            with col_g2:
                gen_pdfs, _ = get_categories_by_folder(gen_folder)
                gen_target_pdf = st.selectbox("📄 選擇模仿範本考卷：", gen_pdfs, key="ai_gen_pdf")

            col_g_n, col_g_diff = st.columns(2)
            with col_g_n: gen_q_count = st.selectbox("🎯 欲生成的題數：", [3, 5, 8, 10], index=1, format_func=lambda x: f"{x} 題", key="ai_gen_cnt")
            with col_g_diff: gen_diff = st.selectbox("🎓 題目風格難度：", ["USMLE Step 1 / 全英風格", "國考臨床結合概念題", "基礎生化代謝途徑專題"], key="ai_gen_diff")

            if st.button("✨ 分析講義並生成全新仿題", type="primary", use_container_width=True):
                api_key = get_api_key()
                if not api_key: st.error("請至「⚙️ 設定」輸入 Gemini API Key！")
                elif not gen_target_pdf: st.error("請選取模仿範本！")
                else:
                    c.execute("SELECT text, options, answer FROM questions WHERE category=? ORDER BY RANDOM() LIMIT 8", (gen_target_pdf,))
                    sample_rows = c.fetchall()
                    if not sample_rows: st.error("範本題目不足！")
                    else:
                        sample_context = "\n".join([f"Q: {s['text']} | Opts: {', '.join(get_question_options(s))} | Ans: {s['answer']}" for s in sample_rows])
                        with st.spinner(f"AI 正在構思並撰寫 {gen_q_count} 道高品質仿題..."):
                            try:
                                ai_prompt = (
                                    f"Analyze these sample questions from '{gen_target_pdf}':\n{sample_context}\n\n"
                                    f"TASK: Generate {gen_q_count} brand-new multiple-choice questions in English. Style: {gen_diff}.\n"
                                    "RULES:\n1. Options in English (4 or 5 choices).\n2. Provide correct answer letter.\n"
                                    "3. Explanation in Traditional Chinese (繁體中文).\n"
                                    "4. Output STRICT JSON array only:\n"
                                    '[{"text": "...", "options": ["A. ...", "B. ...", "C. ...", "D. ..."], "answer": "A", "explanation": "..."}]'
                                )
                                parsed_list, err_msg = call_gemini_guaranteed(ai_prompt, api_key)
                                if parsed_list:
                                    st.session_state.ai_generated_temp = parsed_list
                                    st.toast("🎉 仿題生成完畢！")
                                else:
                                    st.error(f"生成失敗：{err_msg}")
                            except Exception as e: st.error(f"失敗：{e}")

            if st.session_state.ai_generated_temp:
                st.divider()
                st.subheader("📋 仿題預覽清單")
                for g_i, g_q in enumerate(st.session_state.ai_generated_temp, 1):
                    with st.expander(f"仿題 {g_i}：{g_q.get('text', '')[:40]}...", expanded=True):
                        st.markdown(f"**【題幹】**：{g_q.get('text', '')}")
                        for o in g_q.get('options', []): st.markdown(f"- {o}")
                        st.markdown(f"✅ **正解**：`{g_q.get('answer', '')}`")
                        st.markdown(f"💡 **解析**：{g_q.get('explanation', '')}")
                
                save_cat_name = f"[AI仿題] {gen_target_pdf}"
                if st.button(f"📥 一鍵加入題庫（儲存至「{save_cat_name}」）", type="primary", use_container_width=True):
                    batch_insert_questions(gen_folder, save_cat_name, st.session_state.ai_generated_temp)
                    st.session_state.ai_generated_temp = []
                    st.success("🎉 成功將仿題存入雲端題庫！")
                    time.sleep(0.5)
                    st.rerun()

# ---------- 【📥 分頁五：匯入區 (支援批次極速寫入與單題圖文新增)】 ----------
with tab_import:
    if st.session_state.exam_active or st.session_state.exam_finished:
        st.info("⚡ 刷題進行中，此面板已自動休眠。")
    else:
        st.markdown("### 📥 題庫匯入區")
        existing_folders = get_all_folders()
        folder_choice = st.selectbox("📂 目標資料夾：", ["-- ➕ 新增資料夾 --"] + existing_folders)
        target_folder = st.text_input("輸入新資料夾名稱：", "大三/生化") if folder_choice == "-- ➕ 新增資料夾 --" else folder_choice

        import_mode = st.radio(
            "匯入方式：", 
            ["📁 模式一：檔案整份上傳 (PDF, Word, PPT)", "📋 模式二：純文字直接貼上 (分卷/多題自動切分)", "🖼️ 模式三：單題快速新增 (文字敘述 + 題目照片)"]
        )

        if import_mode.startswith("📁"):
            engine_type = st.radio("⚙️ 選擇匯入引擎：", ["⚡ 本地免 AI 極速解析（推薦！零額度消耗，不怕被鎖）", "🤖 AI 智慧解析（需 API 額度）"], key="eng_f")
            uploaded_file = st.file_uploader("上傳試卷檔案", type=["pdf", "docx", "pptx", "txt", "md"])
            custom_name = st.text_input("📄 考卷自訂名稱：", value=uploaded_file.name if uploaded_file else "")
            
            if st.button("🚀 開始匯入", type="primary") and uploaded_file:
                final_name = custom_name.strip() if custom_name else uploaded_file.name
                file_bytes = uploaded_file.getvalue()
                fname = uploaded_file.name.lower()

                full_text = ""
                if fname.endswith('.pdf'):
                    if HAS_PYPDF:
                        reader = pypdf.PdfReader(io.BytesIO(file_bytes))
                        full_text = "\n".join([(page.extract_text() or "") for page in reader.pages])
                elif fname.endswith('.docx'): full_text = extract_text_from_docx(file_bytes)
                elif fname.endswith('.pptx'): full_text = extract_text_from_pptx(file_bytes)
                else: full_text = file_bytes.decode('utf-8', errors='ignore')

                if not full_text.strip():
                    st.error("⚠️ 無法讀取文字，請確認檔案不是純掃描圖片。")
                else:
                    if engine_type.startswith("⚡ 本地"):
                        with st.spinner("正在執行本地正則極速分析切題..."):
                            questions = parse_questions_locally(full_text)
                            if questions:
                                cnt = batch_insert_questions(target_folder, final_name, questions)
                                st.success(f"🎉 本地免 AI 引擎成功切分並極速存入 {cnt} 題！")
                                time.sleep(0.5)
                                st.rerun()
                            else:
                                st.warning("⚠️ 本地規則未能切分出題目，請確認檔案是否包含題號與選項。")
                    else:
                        api_key = get_api_key()
                        if not api_key:
                            st.error("請先至「⚙️ 設定」輸入 Gemini API Key！")
                        else:
                            parse_prompt = "請從文本中提取所有選擇題，嚴格輸出 JSON 陣列：[{\"text\":\"...\",\"options\":[\"(A)...\",\"(B)...\"],\"answer\":\"A\",\"explanation\":\"\"}]"
                            with st.spinner("AI 解析中..."):
                                questions, err_msg = call_gemini_guaranteed([parse_prompt, full_text[:12000]], api_key)
                                if questions:
                                    cnt = batch_insert_questions(target_folder, final_name, questions)
                                    st.success(f"🎉 AI 成功存入 {cnt} 題！")
                                    time.sleep(0.5)
                                    st.rerun()
                                else: st.error(err_msg)

        elif import_mode.startswith("📋"):
            engine_type = st.radio("⚙️ 選擇匯入引擎：", ["⚡ 本地免 AI 極速解析（推薦！零額度消耗，不怕被鎖）", "🤖 AI 智慧解析（需 API 額度）"], key="eng_p")
            paste_category_name = st.text_input("📄 考卷/講義名稱：", value="未命名考卷")
            ptext = st.text_area("請在此貼上題目文字：", height=250)
            if st.button("🚀 開始匯入", type="primary") and ptext.strip():
                if engine_type.startswith("⚡ 本地"):
                    questions = parse_questions_locally(ptext)
                    if questions:
                        cnt = batch_insert_questions(target_folder, paste_category_name.strip(), questions)
                        st.success(f"🎉 本地免 AI 引擎成功切分並極速存入 {cnt} 題！")
                        time.sleep(0.5)
                        st.rerun()
                    else: st.warning("⚠️ 未能辨識題目格式，請確認是否包含題號與 (A)(B)(C)(D) 選項。")
                else:
                    api_key = get_api_key()
                    if not api_key: st.error("請先前往「⚙️ 設定」輸入 Gemini API Key！")
                    else:
                        parse_prompt = "請從文本中提取所有選擇題，嚴格輸出 JSON 陣列：[{\"text\":\"...\",\"options\":[\"(A)...\",\"(B)...\"],\"answer\":\"A\",\"explanation\":\"\"}]"
                        with st.spinner("AI 解析中..."):
                            questions, err_msg = call_gemini_guaranteed([parse_prompt, ptext], api_key)
                            if questions:
                                cnt = batch_insert_questions(target_folder, paste_category_name.strip(), questions)
                                st.success(f"🎉 AI 成功存入 {cnt} 題！")
                                time.sleep(0.5)
                                st.rerun()
                            else: st.error(err_msg)

        else:
            st.markdown("#### 🖼️ 新增【文字 ＋ 題目照片】單題")
            existing_pdfs, _ = get_categories_by_folder(target_folder)
            cat_choice = st.selectbox("📄 選擇所屬考卷 / 講義：", ["-- ➕ 輸入新考卷名稱 --"] + existing_pdfs)
            target_category = st.text_input("輸入新考卷名稱：", "生理學/心血管專題") if cat_choice == "-- ➕ 輸入新考卷名稱 --" else cat_choice

            m3_stem = st.text_area("✏️ 題目文字敘述：", placeholder="例如：下列何者為圖中標示箭頭處之細胞構造？", height=100)
            m3_qimg_file = st.file_uploader("📷 上傳題目照片 (如病理玻片、心電圖、代謝途徑圖等)", type=["png", "jpg", "jpeg"], key="m3_q_img")

            col_o1, col_o2 = st.columns(2)
            with col_o1:
                opt_a = st.text_input("選項 (A)：", placeholder="選項 A 內容")
                opt_c = st.text_input("選項 (C)：", placeholder="選項 C 內容")
                opt_e = st.text_input("選項 (E)（可選）：", placeholder="選項 E 內容 (若無可留空)")
            with col_o2:
                opt_b = st.text_input("選項 (B)：", placeholder="選項 B 內容")
                opt_d = st.text_input("選項 (D)：", placeholder="選項 D 內容")
                ans_choice = st.selectbox("✅ 正確答案：", ["A", "B", "C", "D", "E"])

            m3_exp = st.text_area("💡 解析說明（可選）：", placeholder="填寫該題詳解或機制說明")
            m3_exp_img_file = st.file_uploader("📝 上傳筆記截圖 / 解釋圖片（可選）", type=["png", "jpg", "jpeg"], key="m3_exp_img")

            if st.button("💾 儲存並加入題庫", type="primary", use_container_width=True):
                if not m3_stem.strip():
                    st.error("請輸入題目文字！")
                elif not opt_a.strip() or not opt_b.strip() or not opt_c.strip() or not opt_d.strip():
                    st.error("請至少完整填寫 A、B、C、D 四個選項！")
                else:
                    opts_list = [f"(A) {opt_a.strip()}", f"(B) {opt_b.strip()}", f"(C) {opt_c.strip()}", f"(D) {opt_d.strip()}"]
                    if opt_e.strip():
                        opts_list.append(f"(E) {opt_e.strip()}")
                    opts_json = json.dumps(opts_list, ensure_ascii=False)

                    q_img_b64 = compress_image_to_base64(m3_qimg_file) if m3_qimg_file else ""
                    exp_img_b64 = compress_image_to_base64(m3_exp_img_file) if m3_exp_img_file else ""

                    c.execute("""
                        INSERT INTO questions (folder, category, text, opt1, opt2, opt3, opt4, options, answer, explanation, is_starred, pdf_starred, question_image, explanation_image)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """, (target_folder, target_category, m3_stem.strip(), opts_list[0], opts_list[1], opts_list[2], opts_list[3], opts_json, ans_choice, m3_exp.strip(), q_img_b64, exp_img_b64))
                    conn.commit()
                    refresh_cache()
                    st.success("🎉 題目與照片已成功儲存至雲端題庫！")
                    time.sleep(0.5)
                    st.rerun()

# ---------- 【⚙️ 分頁六：設定與資料夾完整管理區】 ----------
with tab_settings:
    if st.session_state.exam_active or st.session_state.exam_finished:
        st.info("⚡ 刷題進行中，此面板已自動休眠。")
    else:
        st.subheader("🔑 API Key 狀態與設定")
        current_saved_key = get_api_key()
        if current_saved_key:
            st.info(f"當前生效中的 API Key 後四碼為：`...{current_saved_key[-4:]}`")
        else:
            st.warning("⚠️ 目前尚未設定 API Key")

        col_k1, col_k2 = st.columns([3, 1])
        with col_k1:
            new_key = st.text_input("輸入 Gemini API Key", value="", type="password", placeholder="貼上全新 Gmail 申請的 API Key")
        with col_k2:
            st.write("")
            st.write("")
            if st.button("💾 儲存 Key", type="primary", use_container_width=True):
                clean_k = new_key.strip()
                if clean_k:
                    c.execute("REPLACE INTO settings (key, value) VALUES ('gemini_api_key', ?)", (clean_k,))
                    conn.commit()
                    refresh_cache()
                    st.success("✅ 已儲存至雲端資料庫！")
                    time.sleep(0.5)
                    st.rerun()

        if current_saved_key and st.button("🧪 測試當前 API Key 能否正常通訊", use_container_width=True):
            with st.spinner("連線 Google 測試中..."):
                valid_models, test_err = get_valid_model_list(current_saved_key)
                if not valid_models:
                    st.error(f"❌ 驗證失敗：{test_err}")
                else:
                    try:
                        m = genai.GenerativeModel(valid_models[0])
                        res = m.generate_content("Ping")
                        st.success(f"✅ 連線成功！此 Key 完全正常，首選模型：`{valid_models[0]}`")
                    except Exception as e:
                        st.error(f"❌ 呼叫受限（此 Google 帳號今日額度可能已滿）：{e}")

        st.divider()

        all_folders, all_items = get_cached_folder_structure()

        # 批次管理考卷
        st.subheader("📦 批次管理考卷 (多選移動 / 刪除)")
        if all_items:
            item_options = [f"📂 {r['folder']} ＞ 📄 {r['category']}" for r in all_items]
            selected_batch = st.multiselect("✅ 勾選你要處理的考卷 (支援多選)：", item_options)
            
            if selected_batch:
                st.info(f"已選取 {len(selected_batch)} 份考卷，請選擇下方動作：")
                col_b1, col_b2 = st.columns(2)
                with col_b1:
                    batch_target = st.selectbox("🎯 批次移動至資料夾：", ["-- 手動輸入全新路徑 (自由建立上下層) --"] + all_folders, key="batch_move_sel")
                    batch_final_folder = batch_target
                    if batch_target == "-- 手動輸入全新路徑 (自由建立上下層) --":
                        batch_final_folder = st.text_input("✏️ 輸入全新路徑 (用 / 分隔，例如：大三/生化/期中)：", key="batch_move_txt")
                    
                    if st.button("🚀 執行批次移動", type="primary", use_container_width=True):
                        if batch_final_folder.strip():
                            clean_dst = batch_final_folder.strip().replace('//', '/')
                            for sel in selected_batch:
                                f_part, c_part = sel.split(" ＞ 📄 ")
                                orig_f = f_part.replace("📂 ", "")
                                orig_c = c_part
                                c.execute("UPDATE questions SET folder=? WHERE folder=? AND category=?", (clean_dst, orig_f, orig_c))
                            conn.commit()
                            refresh_cache()
                            st.success(f"✅ 成功將 {len(selected_batch)} 份考卷移動至「{clean_dst}」！")
                            time.sleep(0.5)
                            st.rerun()
                        else: st.error("請輸入目標資料夾名稱！")
                            
                with col_b2:
                    st.write("")
                    st.write("")
                    if st.button("🗑️ 批次刪除選取的考卷", use_container_width=True):
                        for sel in selected_batch:
                            f_part, c_part = sel.split(" ＞ 📄 ")
                            orig_f = f_part.replace("📂 ", "")
                            orig_c = c_part
                            c.execute("DELETE FROM questions WHERE folder=? AND category=?", (orig_f, orig_c))
                            c.execute("DELETE FROM exam_history WHERE category=?", (orig_c,))
                        conn.commit()
                        refresh_cache()
                        st.success(f"✅ 成功刪除 {len(selected_batch)} 份考卷！")
                        time.sleep(0.5)
                        st.rerun()

        st.divider()

        # 單一考卷詳細管理
        st.subheader("📄 單一考卷詳細管理 (更名 / 星號 / 移動 / 刪除)")
        st.caption("💡 選擇欲管理的考卷即可直接更名、標記星號或修改資料夾路徑。")
        if all_items:
            single_opts = {f"{'⭐ ' if r['pdf_starred'] else ''}📂 {r['folder']} ＞ 📄 {r['category']} ({r['count']} 題)": r for r in all_items}
            chosen_single_label = st.selectbox("📌 選擇要管理的考卷：", list(single_opts.keys()))
            if chosen_single_label:
                row = single_opts[chosen_single_label]
                f_name, p_name, is_p_star = row['folder'], row['category'], row['pdf_starred']
                new_p_name = st.text_input("📄 考卷名稱", value=p_name, key="single_p_rename")
                new_f_name = st.text_input("📂 所屬資料夾 (用 / 分隔建立多層級)", value=f_name, key="single_p_folder")

                col_save, col_star_pdf, col_del = st.columns(3)
                if col_save.button("💾 儲存變更", key="single_save", use_container_width=True, type="primary"):
                    clean_folder = new_f_name.strip().replace('//', '/')
                    c.execute("UPDATE questions SET category=?, folder=? WHERE folder=? AND category=?", (new_p_name.strip(), clean_folder, f_name, p_name))
                    c.execute("UPDATE exam_history SET category=? WHERE category=?", (new_p_name.strip(), p_name))
                    conn.commit()
                    refresh_cache()
                    st.toast("✅ 考卷資訊已更新！")
                    st.rerun()
                if col_star_pdf.button("⭐ 標記星號" if not is_p_star else "☆ 取消星號", key="single_star_pdf", use_container_width=True):
                    c.execute("UPDATE questions SET pdf_starred=? WHERE folder=? AND category=?", (0 if is_p_star else 1, f_name, p_name))
                    conn.commit()
                    refresh_cache()
                    st.rerun()
                if col_del.button("🗑️ 刪除此卷", key="single_del", use_container_width=True):
                    c.execute("DELETE FROM questions WHERE folder=? AND category=?", (f_name, p_name))
                    conn.commit()
                    refresh_cache()
                    st.toast("✅ 考卷已刪除！")
                    st.rerun()

        st.divider()

        # 整個資料夾階層更名與移動
        st.subheader("🗂️ 整個資料夾階層更名與移動")
        st.caption("💡 想要把整個 `生化` 移進 `大三` 變成 `大三/生化`？直接在下方修改完整路徑即可，所有子資料夾會自動跟隨！")
        if all_folders:
            old_folder_name = st.selectbox("📦 選擇要修改的資料夾：", all_folders, key="rename_folder_select")
            new_folder_name = st.text_input("✏️ 編輯完整路徑 (隨意增減上下層次)：", value=old_folder_name, key="rename_folder_input")
            if st.button("🚀 執行結構修改", use_container_width=True):
                if new_folder_name.strip() and new_folder_name.strip() != old_folder_name:
                    new_path_clean = new_folder_name.strip().replace('//', '/')
                    for f in all_folders:
                        if f == old_folder_name:
                            c.execute("UPDATE questions SET folder=? WHERE folder=?", (new_path_clean, f))
                        elif f.startswith(f"{old_folder_name}/"):
                            sub_path = f[len(old_folder_name):] 
                            c.execute("UPDATE questions SET folder=? WHERE folder=?", (new_path_clean + sub_path, f))
                    conn.commit()
                    refresh_cache()
                    st.success(f"✅ 整個資料夾結構已成功更新為「{new_path_clean}」！")
                    time.sleep(0.5)
                    st.rerun()
                elif new_folder_name.strip() == old_folder_name:
                    st.warning("路徑沒有變更喔！")
                else: st.warning("請輸入新路徑！")
