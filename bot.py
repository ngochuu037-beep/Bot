import asyncio
import os
import random
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from telegram import (InlineKeyboardButton as B, InlineKeyboardMarkup as M, LinkPreviewOptions,
                      MessageEntity, Update)
from telegram.error import TelegramError
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

# ================== CẤU HÌNH ==================
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.environ.get("DB_PATH", "bot.db")
SUPPORT_URL = os.environ.get("SUPPORT_URL", "")  # link chat trực tiếp với admin (tuỳ chọn)

# Giá trị mặc định, admin chỉnh được trong Admin Panel > Cài đặt
DEFAULTS = {"min_withdraw": 20000, "checkin_min": 100, "checkin_max": 500, "ref_reward": 3000}
SPIN_PRIZES = [(0, 40), (200, 30), (500, 15), (1000, 10), (3000, 4), (10000, 1)]  # (tiền, tỉ lệ)
VN = timezone(timedelta(hours=7))
NOPREVIEW = LinkPreviewOptions(is_disabled=True)

# ================== DATABASE ==================
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, name TEXT, balance INTEGER DEFAULT 0,
  last_checkin TEXT, streak INTEGER DEFAULT 0, last_spin TEXT,
  ref_by INTEGER, ref_paid INTEGER DEFAULT 0, created TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS codes(
  code TEXT PRIMARY KEY, amount INTEGER, max_uses INTEGER, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS code_uses(code TEXT, user_id INTEGER, PRIMARY KEY(code, user_id));
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, url TEXT, reward INTEGER, chat TEXT,
  active INTEGER DEFAULT 1, secret TEXT, min_seconds INTEGER DEFAULT 20);
CREATE TABLE IF NOT EXISTS task_start(
  task_id INTEGER, user_id INTEGER, started REAL, PRIMARY KEY(task_id, user_id));
CREATE TABLE IF NOT EXISTS task_done(task_id INTEGER, user_id INTEGER, PRIMARY KEY(task_id, user_id));
CREATE TABLE IF NOT EXISTS withdraws(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER, info TEXT,
  status TEXT DEFAULT 'pending', created TEXT);
CREATE TABLE IF NOT EXISTS support_msgs(
  admin_chat INTEGER, msg_id INTEGER, user_id INTEGER, PRIMARY KEY(admin_chat, msg_id));
""")


def _ensure_col(table, col, ddl):  # nâng cấp DB cũ nếu có
    cols = [r["name"] for r in db.execute(f"PRAGMA table_info({table})")]
    if col not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


_ensure_col("users", "name", "TEXT")
_ensure_col("tasks", "secret", "TEXT")
_ensure_col("tasks", "min_seconds", "INTEGER DEFAULT 20")
_ensure_col("users", "banned", "INTEGER DEFAULT 0")
db.execute("CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, chat TEXT, url TEXT)")
for _r in db.execute("SELECT id FROM tasks WHERE secret IS NULL OR secret=''").fetchall():
    db.execute("UPDATE tasks SET secret=? WHERE id=?", (secrets.token_hex(4), _r["id"]))
db.commit()


def q(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def today():
    return datetime.now(VN).date().isoformat()


def yesterday():
    return (datetime.now(VN).date() - timedelta(days=1)).isoformat()


def get_user(uid):
    return q("SELECT * FROM users WHERE id=?", uid).fetchone()


def ensure_user(u, ref=None):
    if not get_user(u.id):
        q("INSERT INTO users(id, username, name, ref_by, created) VALUES(?,?,?,?,?)",
          u.id, u.username or "", u.full_name, ref, datetime.now(VN).isoformat())


def add_money(uid, amount):
    q("UPDATE users SET balance=balance+? WHERE id=?", amount, uid)


def setting(key):
    r = q("SELECT value FROM settings WHERE key=?", key).fetchone()
    return int(r["value"]) if r else DEFAULTS[key]


def set_setting(key, val):
    q("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", key, str(int(val)))


def get_str(key, default=""):
    r = q("SELECT value FROM settings WHERE key=?", key).fetchone()
    return r["value"] if r else default


def set_str(key, val):
    q("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", key, str(val))


def support_url():
    v = get_str("support_url", SUPPORT_URL)
    return "" if v in ("", "0") else v


def spin_prizes():
    raw = get_str("spin_prizes", "")
    try:
        pr = [(int(a), int(b)) for a, b in (x.split(":") for x in raw.split(",") if x.strip())]
    except ValueError:
        pr = []
    return pr or SPIN_PRIZES


def fmt(n):
    return f"{n:,}đ".replace(",", ".")


# ================== NÚT BẤM ==================
ICON_LABELS = {"checkin": "Đăng nhập nhận thưởng", "spin": "Quay thưởng", "tasks": "Nhiệm vụ",
               "code": "Nhập code", "ref": "Mời bạn bè", "acc": "Tài khoản", "wd": "Rút tiền",
               "support": "Hỗ trợ"}


def btn(text, style=None, icon_key=None, **kw):
    """style: 'success' (xanh lá), 'danger' (đỏ), 'primary' (xanh dương).
    icon_key: nếu admin đã đặt icon động Premium cho nút này thì gắn vào."""
    icon = get_str("icon_" + icon_key) if icon_key else ""
    if icon:
        text = text.split(" ", 1)[1] if " " in text else text  # bỏ emoji thường để khỏi bị trùng
        kw["icon_custom_emoji_id"] = icon
    return B(text, style=style, **kw)


def menu(uid=None):
    rows = [
        [btn("📅 Đăng nhập nhận thưởng", "success", "checkin", callback_data="checkin")],
        [btn("🎰 Quay thưởng", "success", "spin", callback_data="spin"),
         btn("📋 Nhiệm vụ", "success", "tasks", callback_data="tasks")],
        [btn("🎁 Nhập code", "success", "code", callback_data="code"),
         btn("👥 Mời bạn bè", "success", "ref", callback_data="ref")],
        [btn("👤 Tài khoản", "success", "acc", callback_data="acc"),
         btn("💸 Rút tiền", "primary", "wd", callback_data="wd")],
        [btn("💬 Hỗ trợ", "danger", "support", callback_data="support")],
    ]
    if uid in ADMINS:
        rows.append([btn("🛠 Admin Panel", "primary", callback_data="adm")])
    return M(rows)


def back():
    return M([[B("⬅️ Menu", callback_data="menu")]])


def admin_kb():
    return M([
        [btn("📊 Thống kê", "success", callback_data="adm_stats"),
         btn("💸 Yêu cầu rút", "success", callback_data="adm_wd")],
        [btn("➕ Tạo nhiệm vụ web", "success", callback_data="adm_newtask")],
        [btn("📋 Quản lý nhiệm vụ", "success", callback_data="adm_tasks"),
         btn("🎁 Quản lý code", "success", callback_data="adm_codes")],
        [btn("📢 Kênh bắt buộc", "primary", callback_data="adm_chans"),
         btn("👤 Quản lý user", "primary", callback_data="adm_user")],
        [btn("🚫 DS bị chặn", "danger", callback_data="adm_banned"),
         btn("⚙️ Cài đặt", "primary", callback_data="adm_set")],
        [btn("➕ Cộng/trừ tiền", "primary", callback_data="adm_money"),
         btn("🎨 Icon động", "primary", callback_data="adm_icons")],
        [btn("📢 Thông báo tất cả", "danger", callback_data="adm_bc"),
         btn("📩 Thông báo riêng", "danger", callback_data="adm_pm")],
        [B("⬅️ Menu", callback_data="menu")],
    ])


def admin_back():
    return M([[B("⬅️ Admin Panel", callback_data="adm")]])


def wd_admin_kb(wid):
    return M([[btn("✅ Duyệt", "success", callback_data=f"wd_ok_{wid}"),
               btn("❌ Từ chối", "danger", callback_data=f"wd_no_{wid}")]])


# ================== LOGIC CHUNG ==================
async def process_withdraw(bot, wid, status):
    """status: 'paid' hoặc 'rejected'."""
    w = q("SELECT * FROM withdraws WHERE id=? AND status='pending'", wid).fetchone()
    if not w:
        return "⚠️ Yêu cầu không còn ở trạng thái chờ (đã xử lý rồi)."
    q("UPDATE withdraws SET status=? WHERE id=?", status, wid)
    if status == "rejected":
        add_money(w["user_id"], w["amount"])
    msg = "✅ Yêu cầu rút đã được duyệt." if status == "paid" else "❌ Yêu cầu rút bị từ chối, tiền đã hoàn lại."
    try:
        await bot.send_message(w["user_id"], f"#{wid}: {msg}")
    except TelegramError:
        pass
    return f"{'✅ ĐÃ DUYỆT' if status == 'paid' else '❌ ĐÃ TỪ CHỐI'} yêu cầu #{wid} ({fmt(w['amount'])})"


def claim_task(uid, tid, secret):
    """Người dùng quay lại bot từ link nhiệm vụ web -> cộng tiền."""
    t = q("SELECT * FROM tasks WHERE id=? AND active=1", tid).fetchone()
    if not t or t["secret"] != secret:
        return "❌ Link nhiệm vụ không hợp lệ hoặc nhiệm vụ đã tắt."
    if q("SELECT 1 FROM task_done WHERE task_id=? AND user_id=?", tid, uid).fetchone():
        return "⚠️ Bạn đã nhận thưởng nhiệm vụ này rồi."
    st = q("SELECT started FROM task_start WHERE task_id=? AND user_id=?", tid, uid).fetchone()
    if not st:
        return "❌ Bạn cần vào mục 📋 Nhiệm vụ và bấm làm nhiệm vụ trong bot trước."
    elapsed = time.time() - st["started"]
    if elapsed < t["min_seconds"]:
        return f"❌ Bạn hoàn thành quá nhanh ({int(elapsed)}s). Hãy làm đúng nhiệm vụ rồi quay lại."
    q("INSERT INTO task_done VALUES(?,?)", tid, uid)
    add_money(uid, t["reward"])
    return f"✅ Hoàn thành nhiệm vụ “{t['title']}”: +{fmt(t['reward'])}"


async def broadcast_all(bot, text):
    ok = 0
    for r in q("SELECT id FROM users").fetchall():
        try:
            await bot.send_message(r["id"], text)
            ok += 1
        except TelegramError:
            pass
        await asyncio.sleep(0.05)  # tránh bị giới hạn tốc độ
    return ok


def stats_text():
    n = q("SELECT COUNT(*) c FROM users").fetchone()["c"]
    new = q("SELECT COUNT(*) c FROM users WHERE created LIKE ?", today() + "%").fetchone()["c"]
    total = q("SELECT COALESCE(SUM(balance),0) s FROM users").fetchone()["s"]
    paid = q("SELECT COALESCE(SUM(amount),0) s FROM withdraws WHERE status='paid'").fetchone()["s"]
    p = q("SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM withdraws WHERE status='pending'").fetchone()
    return (f"📊 THỐNG KÊ\n👥 Tổng user: {n} (hôm nay +{new})\n💰 Tổng số dư user: {fmt(total)}\n"
            f"✅ Đã trả: {fmt(paid)}\n⏳ Chờ rút: {p['c']} yêu cầu ({fmt(p['s'])})")


def settings_text():
    pz = ", ".join(f"{a}:{b}" for a, b in spin_prizes())
    return (f"⚙️ CÀI ĐẶT\n💸 Rút tối thiểu: {fmt(setting('min_withdraw'))}\n"
            f"   (số dư phải đạt mức này mới được rút)\n"
            f"📅 Thưởng đăng nhập: {fmt(setting('checkin_min'))} – {fmt(setting('checkin_max'))}\n"
            f"👥 Thưởng mời bạn: {fmt(setting('ref_reward'))}\n"
            f"🎰 Giải quay thưởng (tiền:tỉ lệ): {pz}\n"
            f"💬 Link liên hệ admin: {support_url() or '(chưa đặt)'}")


def settings_kb():
    return M([
        [btn("💸 Đổi mức rút tối thiểu", "primary", callback_data="adm_set_min")],
        [btn("📅 Đổi thưởng đăng nhập", "primary", callback_data="adm_set_chk")],
        [btn("👥 Đổi thưởng mời bạn", "primary", callback_data="adm_set_ref")],
        [btn("🎰 Đổi giải quay thưởng", "primary", callback_data="adm_set_spin")],
        [btn("💬 Đổi link liên hệ admin", "primary", callback_data="adm_set_sup")],
        [B("⬅️ Admin Panel", callback_data="adm")],
    ])


# ----- chặn người dùng + bắt buộc tham gia kênh -----
def banned_view():
    kb = [[btn("✉️ Liên hệ admin để gỡ chặn", "danger", callback_data="ban_contact")]]
    if support_url():
        kb.append([btn("🔗 Chat trực tiếp với admin", "primary", url=support_url())])
    return "🚫 Tài khoản của bạn đã bị chặn.\nVui lòng liên hệ admin để được gỡ chặn.", M(kb)


def join_view(missing):
    kb = [[B(f"📢 {c['title']}", url=c["url"])] for c in missing]
    kb.append([btn("✅ Tôi đã tham gia", "success", callback_data="chk_join")])
    return ("📢 Vui lòng tham gia các kênh/nhóm bên dưới rồi bấm “Tôi đã tham gia” để sử dụng bot.",
            M(kb))


async def missing_channels(bot, uid):
    miss = []
    for c in q("SELECT * FROM channels ORDER BY id").fetchall():
        try:
            m = await bot.get_chat_member(c["chat"], uid)
            ok = m.status in ("member", "administrator", "creator") or \
                (m.status == "restricted" and getattr(m, "is_member", False))
            if not ok:
                miss.append(c)
        except TelegramError:
            pass  # bot không kiểm tra được kênh này -> bỏ qua để không chặn oan người dùng
    return miss


async def gate(bot, uid):
    """Trả về None nếu được dùng bot, hoặc (loại, text, markup) nếu bị chặn / chưa tham gia kênh."""
    if uid in ADMINS:
        return None
    u = get_user(uid)
    if u and u["banned"]:
        t, kb = banned_view()
        return ("banned", t, kb)
    miss = await missing_channels(bot, uid)
    if miss:
        t, kb = join_view(miss)
        return ("join", t, kb)
    return None


async def set_ban(bot, uid, banned):
    q("UPDATE users SET banned=? WHERE id=?", 1 if banned else 0, uid)
    try:
        if banned:
            t, kb = banned_view()
            await bot.send_message(uid, t, reply_markup=kb)
        else:
            await bot.send_message(uid, "✅ Tài khoản của bạn đã được gỡ chặn. Gõ /start để tiếp tục.")
    except TelegramError:
        pass


# ----- các màn hình quản trị -----
def admin_tasks_view(bot_username):
    rows = q("SELECT * FROM tasks WHERE active=1 ORDER BY id").fetchall()
    new_row = [btn("➕ Tạo nhiệm vụ web", "success", callback_data="adm_newtask")]
    if not rows:
        return "📋 Chưa có nhiệm vụ nào.", M([new_row, [B("⬅️ Admin Panel", callback_data="adm")]])
    lines, kb = ["📋 NHIỆM VỤ\n"], []
    for t in rows:
        if t["chat"]:
            lines.append(f"#{t['id']} [Tham gia {t['chat']}] {t['title']} +{fmt(t['reward'])}")
        else:
            link = f"https://t.me/{bot_username}?start=task_{t['id']}_{t['secret']}"
            lines.append(f"#{t['id']} [Web, chờ ≥{t['min_seconds']}s] {t['title']} +{fmt(t['reward'])}\n↪ Link trả về bot: {link}")
        kb.append([btn(f"✏️ Sửa #{t['id']}", "primary", callback_data=f"adm_tedit_{t['id']}"),
                   btn(f"🗑 Xoá #{t['id']}", "danger", callback_data=f"adm_deltask_{t['id']}")])
    kb.append(new_row)
    kb.append([B("⬅️ Admin Panel", callback_data="adm")])
    return "\n".join(lines), M(kb)


def task_edit_view(tid, bot_username):
    t = q("SELECT * FROM tasks WHERE id=?", tid).fetchone()
    if not t:
        return "Nhiệm vụ không tồn tại.", admin_back()
    text = f"✏️ NHIỆM VỤ #{tid}\n📝 Tên: {t['title']}\n🔗 Link: {t['url']}\n💰 Thưởng: {fmt(t['reward'])}\n"
    rows = [[btn("📝 Đổi tên", "primary", callback_data=f"adm_tf_title_{tid}"),
             btn("🔗 Đổi link", "primary", callback_data=f"adm_tf_url_{tid}")],
            [btn("💰 Đổi thưởng", "primary", callback_data=f"adm_tf_reward_{tid}")]]
    if t["chat"]:
        text += f"📢 Kênh xác minh: {t['chat']}\n"
        rows.append([btn("📢 Đổi kênh xác minh", "primary", callback_data=f"adm_tf_chat_{tid}")])
    else:
        text += (f"⏱ Chờ tối thiểu: {t['min_seconds']}s\n"
                 f"↪ Link trả về bot: https://t.me/{bot_username}?start=task_{tid}_{t['secret']}\n")
        rows[-1].append(btn("⏱ Đổi giây chờ", "primary", callback_data=f"adm_tf_secs_{tid}"))
    rows.append([btn("🗑 Xoá nhiệm vụ", "danger", callback_data=f"adm_deltask_{tid}")])
    rows.append([B("⬅️ Danh sách nhiệm vụ", callback_data="adm_tasks")])
    return text, M(rows)


def admin_codes_view():
    rows = q("SELECT * FROM codes ORDER BY rowid DESC LIMIT 20").fetchall()
    new_row = [btn("➕ Tạo code", "success", callback_data="adm_code")]
    if not rows:
        return "🎁 Chưa có code nào.", M([new_row, [B("⬅️ Admin Panel", callback_data="adm")]])
    lines, kb = ["🎁 CODE (20 mới nhất)\n"], []
    for c in rows:
        lines.append(f"{c['code']}: {fmt(c['amount'])} | đã dùng {c['used']}/{c['max_uses']}")
        if len(c["code"]) <= 40:
            kb.append([btn(f"✏️ {c['code']}", "primary", callback_data=f"adm_codeedit_{c['code']}"),
                       btn(f"🗑 {c['code']}", "danger", callback_data=f"adm_codedel_{c['code']}")])
    kb.append(new_row)
    kb.append([B("⬅️ Admin Panel", callback_data="adm")])
    return "\n".join(lines), M(kb)


def admin_chans_view():
    rows = q("SELECT * FROM channels ORDER BY id").fetchall()
    body = "\n".join(f"#{c['id']} {c['title']} — {c['chat']}" for c in rows) if rows \
        else "Chưa có kênh nào (không bắt buộc tham gia)."
    text = f"📢 KÊNH BẮT BUỘC THAM GIA\n(user phải tham gia đủ các kênh này mới dùng được bot)\n\n{body}"
    kb = []
    for c in rows:
        kb.append([btn(f"✏️ Sửa #{c['id']}", "primary", callback_data=f"adm_chedit_{c['id']}"),
                   btn(f"🗑 Xoá #{c['id']}", "danger", callback_data=f"adm_chdel_{c['id']}")])
    kb.append([btn("➕ Thêm kênh bắt buộc", "success", callback_data="adm_chadd")])
    kb.append([B("⬅️ Admin Panel", callback_data="adm")])
    return text, M(kb)


CHAN_FORMAT = ("Gửi theo dạng: Tên|@kênh|link\n"
               "Ví dụ kênh công khai: Kênh chính|@kenhcuatoi\n"
               "Kênh riêng: Kênh VIP|-1001234567890|https://t.me/+abcDEF\n"
               "(bot phải là admin của kênh để kiểm tra thành viên)")


async def parse_channel(bot, text):
    p = [x.strip() for x in text.split("|")]
    if len(p) < 2 or not p[0] or not p[1]:
        raise ValueError
    title, chat = p[0], p[1]
    url = p[2] if len(p) > 2 and p[2] else ""
    if not url:
        if not chat.startswith("@"):
            raise ValueError
        url = f"https://t.me/{chat[1:]}"
    if not url.startswith("http"):
        raise ValueError
    warn = ""
    try:
        me = await bot.get_chat_member(chat, bot.id)
        if me.status not in ("administrator", "creator"):
            warn = "\n⚠️ Bot chưa là admin của kênh này nên không kiểm tra được thành viên. Hãy thêm bot làm admin."
    except TelegramError:
        warn = "\n⚠️ Bot không truy cập được kênh này (sai @kênh/ID hoặc bot chưa vào kênh). Hãy kiểm tra lại."
    return title, chat, url, warn


def user_view(u):
    invited = q("SELECT COUNT(*) c FROM users WHERE ref_by=?", u["id"]).fetchone()["c"]
    banned = bool(u["banned"])
    text = (f"👤 USER {u['id']}\n📛 {u['name'] or '—'} (@{u['username'] or '—'})\n"
            f"💰 Số dư: {fmt(u['balance'])}\n👥 Đã mời: {invited}\n📅 Tham gia: {(u['created'] or '')[:10]}\n"
            f"🚦 Trạng thái: {'🚫 ĐANG BỊ CHẶN' if banned else '✅ Bình thường'}")
    first = (btn("✅ Gỡ chặn", "success", callback_data=f"adm_unban_{u['id']}") if banned
             else btn("🚫 Chặn user này", "danger", callback_data=f"adm_ban_{u['id']}"))
    return text, M([[first],
                    [btn("💰 Cộng/trừ tiền", "primary", callback_data=f"adm_um_{u['id']}"),
                     btn("📩 Nhắn riêng", "primary", callback_data=f"adm_up_{u['id']}")],
                    [B("⬅️ Admin Panel", callback_data="adm")]])


def admin_icons_view():
    kb = []
    for k, label in ICON_LABELS.items():
        has = bool(get_str("icon_" + k))
        row = [btn(f"{'✅' if has else '➕'} {label}", "primary", callback_data=f"adm_icon_{k}")]
        if has:
            row.append(btn("🗑 Bỏ icon", "danger", callback_data=f"adm_icondel_{k}"))
        kb.append(row)
    kb.append([B("⬅️ Admin Panel", callback_data="adm")])
    return ("🎨 ICON ĐỘNG PREMIUM CHO NÚT MENU\n✅ = đã đặt icon. Chọn nút để đặt icon mới.\n\n"
            "Lưu ý: Telegram chỉ cho gắn icon động vào nút khi tài khoản chủ bot có Telegram Premium "
            "(hoặc bot có username mua trên Fragment)."), M(kb)


TF_PROMPTS = {"title": "📝 Gửi TÊN mới:", "url": "🔗 Gửi LINK mới (bắt đầu bằng https://):",
              "reward": "💰 Gửi số tiền thưởng mới (ví dụ: 1500):",
              "secs": "⏱ Gửi số giây chờ tối thiểu mới (ví dụ: 20):",
              "chat": "📢 Gửi @kênh hoặc ID kênh xác minh mới:"}


ADMIN_PROMPTS = {
    "adm_code": ("adm_code", "🎁 Gửi: CODE SỐ_TIỀN SỐ_LƯỢT\nVí dụ: TET2026 5000 100"),
    "adm_money": ("adm_money", "➕ Gửi: USER_ID SỐ_TIỀN (số âm để trừ)\nVí dụ: 123456789 5000"),
    "adm_bc": ("adm_bc", "📢 Gửi nội dung thông báo cho TẤT CẢ user:"),
    "adm_pm": ("adm_pm", "📩 Gửi: USER_ID nội dung\nVí dụ: 123456789 Yêu cầu rút của bạn đã được xử lý"),
    "adm_set_min": ("adm_min", "💸 Gửi mức rút tối thiểu mới (số, đơn vị đ). Ví dụ: 50000"),
    "adm_set_chk": ("adm_chk", "📅 Gửi: MIN MAX thưởng đăng nhập. Ví dụ: 100 500"),
    "adm_set_ref": ("adm_ref", "👥 Gửi số tiền thưởng mời bạn. Ví dụ: 3000"),
    "adm_set_spin": ("adm_spin", "🎰 Gửi các giải theo dạng tiền:tỉ_lệ, cách nhau dấu phẩy.\nTỉ lệ càng lớn càng dễ trúng; tiền = 0 là không trúng.\nVí dụ: 0:40,200:30,500:15,1000:10,3000:4,10000:1"),
    "adm_set_sup": ("adm_sup", "💬 Gửi link liên hệ admin (https://t.me/...) hoặc gửi 0 để tắt nút chat trực tiếp:"),
    "adm_user": ("adm_uid", "👤 Gửi ID (hoặc @username) của user cần quản lý:"),
}


# ================== USER ==================
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    ref, claim = None, None
    if ctx.args:
        a = ctx.args[0]
        if a.startswith("ref_"):
            try:
                r = int(a[4:])
                if r != u.id and get_user(r):
                    ref = r
            except ValueError:
                pass
        elif a.startswith("task_"):
            try:
                _, tid, sec = a.split("_", 2)
                claim = (int(tid), sec)
            except ValueError:
                pass
    ensure_user(u, ref)
    ctx.user_data.clear()
    g = await gate(ctx.bot, u.id)
    if g:
        return await update.message.reply_text(g[1], reply_markup=g[2])
    if claim:
        return await update.message.reply_text(claim_task(u.id, *claim), reply_markup=menu(u.id))
    await update.message.reply_text(
        f"👋 Chào {u.first_name}!\nĐăng nhập nhận thưởng, quay thưởng, làm nhiệm vụ, nhập code và mời bạn để nhận tiền.",
        reply_markup=menu(u.id))


async def admin_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id in ADMINS:
        await update.message.reply_text("🛠 ADMIN PANEL", reply_markup=admin_kb())


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cq = update.callback_query
    uid = cq.from_user.id
    data = cq.data
    ensure_user(cq.from_user)
    user = get_user(uid)

    if uid not in ADMINS:
        g = await gate(ctx.bot, uid)
        if g and not (g[0] == "banned" and data == "ban_contact"):
            if data == "chk_join":
                await cq.answer("Bạn chưa tham gia đủ các kênh!" if g[0] == "join"
                                else "Tài khoản đã bị chặn.", show_alert=True)
            else:
                await cq.answer()
            try:
                await cq.edit_message_text(g[1], reply_markup=g[2])
            except TelegramError:
                pass
            return

    if data.startswith("adm") and uid not in ADMINS:
        return await cq.answer("Bạn không có quyền.", show_alert=True)

    # ---------- MENU / TÀI KHOẢN ----------
    if data == "menu":
        ctx.user_data.clear()
        await cq.answer()
        await cq.edit_message_text("Chọn chức năng:", reply_markup=menu(uid))

    elif data == "chk_join":
        await cq.answer("✅ Cảm ơn bạn!")
        await cq.edit_message_text("Chọn chức năng:", reply_markup=menu(uid))

    elif data == "ban_contact":
        ctx.user_data["state"] = "support"
        await cq.answer()
        await cq.edit_message_text("✉️ Nhập nội dung bạn muốn gửi admin để xin gỡ chặn:")

    elif data == "acc":
        invited = q("SELECT COUNT(*) c FROM users WHERE ref_by=?", uid).fetchone()["c"]
        paid = q("SELECT COALESCE(SUM(amount),0) s FROM withdraws WHERE user_id=? AND status='paid'", uid).fetchone()["s"]
        pend = q("SELECT COALESCE(SUM(amount),0) s FROM withdraws WHERE user_id=? AND status='pending'", uid).fetchone()["s"]
        await cq.answer()
        await cq.edit_message_text(
            f"👤 TÀI KHOẢN\n🆔 ID: {uid}\n📛 Tên: {user['name'] or cq.from_user.full_name}\n"
            f"💰 Số dư: {fmt(user['balance'])}\n📅 Tham gia: {(user['created'] or '')[:10]}\n"
            f"🔥 Chuỗi đăng nhập: {user['streak']} ngày\n👥 Đã mời: {invited} người\n"
            f"✅ Đã rút: {fmt(paid)}\n⏳ Đang chờ rút: {fmt(pend)}", reply_markup=back())

    # ---------- ĐĂNG NHẬP NHẬN THƯỞNG ----------
    elif data == "checkin":
        if user["last_checkin"] == today():
            return await cq.answer("Hôm nay bạn đã nhận thưởng rồi, mai quay lại nhé!", show_alert=True)
        streak = user["streak"] + 1 if user["last_checkin"] == yesterday() else 1
        lo, hi = setting("checkin_min"), setting("checkin_max")
        reward = random.randint(min(lo, hi), max(lo, hi))
        q("UPDATE users SET last_checkin=?, streak=?, balance=balance+? WHERE id=?", today(), streak, reward, uid)
        if user["ref_by"] and not user["ref_paid"]:
            rr = setting("ref_reward")
            add_money(user["ref_by"], rr)
            q("UPDATE users SET ref_paid=1 WHERE id=?", uid)
            try:
                await ctx.bot.send_message(user["ref_by"], f"🎉 Bạn bè bạn mời vừa hoạt động, +{fmt(rr)}!")
            except TelegramError:
                pass
        await cq.answer()
        await cq.edit_message_text(f"✅ Đăng nhập nhận thưởng: +{fmt(reward)}\n🔥 Chuỗi {streak} ngày liên tiếp",
                                   reply_markup=back())

    elif data == "spin":
        if user["last_spin"] == today():
            return await cq.answer("Hôm nay bạn đã quay rồi, mai quay tiếp!", show_alert=True)
        pz = spin_prizes()
        prize = random.choices([p for p, _ in pz], weights=[w for _, w in pz])[0]
        q("UPDATE users SET last_spin=?, balance=balance+? WHERE id=?", today(), prize, uid)
        await cq.answer()
        await cq.edit_message_text(f"🎰 Trúng {fmt(prize)}!" if prize else "🎰 Chúc bạn may mắn lần sau!",
                                   reply_markup=back())

    elif data == "code":
        ctx.user_data["state"] = "code"
        await cq.answer()
        await cq.edit_message_text("🎁 Gửi code của bạn vào đây:", reply_markup=back())

    elif data == "ref":
        n = q("SELECT COUNT(*) c FROM users WHERE ref_by=?", uid).fetchone()["c"]
        link = f"https://t.me/{ctx.bot.username}?start=ref_{uid}"
        await cq.answer()
        await cq.edit_message_text(
            f"👥 Mời bạn bè nhận {fmt(setting('ref_reward'))}/người (khi bạn đó nhận thưởng đăng nhập lần đầu).\n\n"
            f"Link của bạn:\n{link}\n\nĐã mời: {n} người", reply_markup=back())

    # ---------- NHIỆM VỤ ----------
    elif data == "tasks":
        rows = q("""SELECT * FROM tasks WHERE active=1 AND id NOT IN
                    (SELECT task_id FROM task_done WHERE user_id=?)""", uid).fetchall()
        await cq.answer()
        if not rows:
            return await cq.edit_message_text("📋 Hiện chưa có nhiệm vụ mới.", reply_markup=back())
        kb = []
        for t in rows:
            if t["chat"]:  # nhiệm vụ tham gia kênh/nhóm
                kb.append([B(f"🔗 {t['title']} (+{fmt(t['reward'])})", url=t["url"])])
                kb.append([btn("✅ Đã làm xong", "success", callback_data=f"done_{t['id']}")])
            else:  # nhiệm vụ web
                kb.append([btn(f"🌐 {t['title']} (+{fmt(t['reward'])})", "success", callback_data=f"tstart_{t['id']}")])
        kb.append([B("⬅️ Menu", callback_data="menu")])
        await cq.edit_message_text("📋 Chọn nhiệm vụ để làm:", reply_markup=M(kb))

    elif data.startswith("tstart_"):
        t = q("SELECT * FROM tasks WHERE id=? AND active=1", int(data[7:])).fetchone()
        if not t or t["chat"]:
            return await cq.answer("Nhiệm vụ không tồn tại.", show_alert=True)
        if q("SELECT 1 FROM task_done WHERE task_id=? AND user_id=?", t["id"], uid).fetchone():
            return await cq.answer("Bạn đã nhận thưởng nhiệm vụ này.", show_alert=True)
        q("INSERT OR REPLACE INTO task_start VALUES(?,?,?)", t["id"], uid, time.time())
        url = t["url"].replace("{uid}", str(uid))
        await cq.answer()
        await cq.edit_message_text(
            f"🌐 {t['title']} (+{fmt(t['reward'])})\n\n1️⃣ Bấm nút bên dưới để mở trang web\n"
            f"2️⃣ Làm theo hướng dẫn trên trang\n3️⃣ Cuối cùng bấm link quay lại bot để nhận tiền",
            reply_markup=M([[btn("🌐 Mở web làm nhiệm vụ", "primary", url=url)],
                            [B("⬅️ Nhiệm vụ", callback_data="tasks")]]))

    elif data.startswith("done_"):
        t = q("SELECT * FROM tasks WHERE id=? AND active=1", int(data[5:])).fetchone()
        if not t or not t["chat"]:
            return await cq.answer("Nhiệm vụ không tồn tại.", show_alert=True)
        if q("SELECT 1 FROM task_done WHERE task_id=? AND user_id=?", t["id"], uid).fetchone():
            return await cq.answer("Bạn đã nhận thưởng nhiệm vụ này.", show_alert=True)
        try:
            m = await ctx.bot.get_chat_member(t["chat"], uid)
            ok = m.status in ("member", "administrator", "creator")
        except TelegramError:
            ok = False
        if not ok:
            return await cq.answer("Bạn chưa hoàn thành nhiệm vụ (chưa tham gia).", show_alert=True)
        q("INSERT INTO task_done VALUES(?,?)", t["id"], uid)
        add_money(uid, t["reward"])
        await cq.answer(f"+{fmt(t['reward'])}", show_alert=True)

    # ---------- HỖ TRỢ ----------
    elif data == "support":
        kb = [[btn("✉️ Gửi tin cho admin", "success", callback_data="support_send")]]
        if support_url():
            kb.append([btn("🔗 Chat trực tiếp với admin", "primary", url=support_url())])
        kb.append([B("⬅️ Menu", callback_data="menu")])
        await cq.answer()
        await cq.edit_message_text("💬 HỖ TRỢ\nGửi tin nhắn cho admin, admin sẽ trả lời ngay trong bot này.",
                                   reply_markup=M(kb))

    elif data == "support_send":
        ctx.user_data["state"] = "support"
        await cq.answer()
        await cq.edit_message_text("✉️ Nhập nội dung bạn cần hỗ trợ và gửi vào đây:", reply_markup=back())

    # ---------- RÚT TIỀN ----------
    elif data == "wd":
        min_wd = setting("min_withdraw")
        if user["balance"] < min_wd:
            return await cq.answer(
                f"Cần tối thiểu {fmt(min_wd)} để rút. Bạn đang có {fmt(user['balance'])}.", show_alert=True)
        ctx.user_data["state"] = "wd"
        await cq.answer()
        await cq.edit_message_text(
            f"💸 Số dư: {fmt(user['balance'])}\nGửi theo mẫu:\nSỐ_TIỀN NGÂN_HÀNG STK TÊN_CHỦ_TK\n"
            f"Ví dụ: {min_wd} MB 0123456789 NGUYEN VAN A", reply_markup=back())

    elif data.startswith("wd_ok_") or data.startswith("wd_no_"):
        if uid not in ADMINS:
            return await cq.answer("Bạn không có quyền.", show_alert=True)
        wid = int(data.split("_")[2])
        result = await process_withdraw(ctx.bot, wid, "paid" if data.startswith("wd_ok_") else "rejected")
        await cq.answer()
        await cq.edit_message_text(f"{cq.message.text}\n\n{result}")

    # ---------- ADMIN PANEL ----------
    elif data == "adm":
        ctx.user_data.clear()
        await cq.answer()
        await cq.edit_message_text("🛠 ADMIN PANEL", reply_markup=admin_kb())

    elif data == "adm_stats":
        await cq.answer()
        await cq.edit_message_text(stats_text(), reply_markup=admin_back())

    elif data == "adm_wd":
        rows = q("SELECT * FROM withdraws WHERE status='pending' ORDER BY id").fetchall()
        await cq.answer()
        if not rows:
            return await cq.edit_message_text("Không có yêu cầu rút nào đang chờ.", reply_markup=admin_back())
        await cq.edit_message_text(f"💸 Có {len(rows)} yêu cầu đang chờ (xem bên dưới):", reply_markup=admin_back())
        for w in rows:
            await ctx.bot.send_message(
                uid, f"💸 Yêu cầu rút #{w['id']}\nUser: {w['user_id']}\nSố tiền: {fmt(w['amount'])}\nTT: {w['info']}",
                reply_markup=wd_admin_kb(w["id"]))

    elif data == "adm_tasks":
        text, kb = admin_tasks_view(ctx.bot.username)
        await cq.answer()
        await cq.edit_message_text(text, reply_markup=kb, link_preview_options=NOPREVIEW)

    elif data.startswith("adm_deltask_"):
        tid = int(data.split("_")[2])
        q("DELETE FROM tasks WHERE id=?", tid)
        q("DELETE FROM task_start WHERE task_id=?", tid)
        q("DELETE FROM task_done WHERE task_id=?", tid)
        text, kb = admin_tasks_view(ctx.bot.username)
        await cq.answer("Đã xoá nhiệm vụ")
        await cq.edit_message_text(text, reply_markup=kb, link_preview_options=NOPREVIEW)

    elif data == "adm_newtask":
        ctx.user_data.clear()
        ctx.user_data["state"] = "adm_t_title"
        await cq.answer()
        await cq.edit_message_text("➕ TẠO NHIỆM VỤ WEB\n\nBước 1/4: Gửi TÊN nhiệm vụ\n(ví dụ: Vượt link kiếm tiền)",
                                   reply_markup=admin_back())

    elif data.startswith("adm_tedit_"):
        text, kb = task_edit_view(int(data.split("_")[2]), ctx.bot.username)
        await cq.answer()
        await cq.edit_message_text(text, reply_markup=kb, link_preview_options=NOPREVIEW)

    elif data.startswith("adm_tf_"):
        _, _, field, tid = data.split("_")
        ctx.user_data.clear()
        ctx.user_data.update(state="adm_tfield", field=field, task_id=int(tid))
        await cq.answer()
        await cq.edit_message_text(f"✏️ Nhiệm vụ #{tid}\n{TF_PROMPTS[field]}", reply_markup=admin_back())

    elif data == "adm_codes":
        text, kb = admin_codes_view()
        await cq.answer()
        await cq.edit_message_text(text, reply_markup=kb)

    elif data.startswith("adm_codedel_"):
        code = data.split("_", 2)[2]
        q("DELETE FROM codes WHERE code=?", code)
        q("DELETE FROM code_uses WHERE code=?", code)
        text, kb = admin_codes_view()
        await cq.answer("Đã xoá code")
        await cq.edit_message_text(text, reply_markup=kb)

    elif data.startswith("adm_codeedit_"):
        code = data.split("_", 2)[2]
        ctx.user_data.clear()
        ctx.user_data.update(state="adm_codeedit", code=code)
        await cq.answer()
        await cq.edit_message_text(f"✏️ Code {code}\nGửi: SỐ_TIỀN SỐ_LƯỢT mới\nVí dụ: 5000 100", reply_markup=admin_back())

    elif data == "adm_chans":
        text, kb = admin_chans_view()
        await cq.answer()
        await cq.edit_message_text(text, reply_markup=kb)

    elif data == "adm_chadd":
        ctx.user_data.clear()
        ctx.user_data["state"] = "adm_chadd"
        await cq.answer()
        await cq.edit_message_text("➕ THÊM KÊNH BẮT BUỘC\n\n" + CHAN_FORMAT, reply_markup=admin_back())

    elif data.startswith("adm_chedit_"):
        ctx.user_data.clear()
        ctx.user_data.update(state="adm_chedit", chan_id=int(data.split("_")[2]))
        await cq.answer()
        await cq.edit_message_text("✏️ SỬA KÊNH\n\n" + CHAN_FORMAT, reply_markup=admin_back())

    elif data.startswith("adm_chdel_"):
        q("DELETE FROM channels WHERE id=?", int(data.split("_")[2]))
        text, kb = admin_chans_view()
        await cq.answer("Đã xoá kênh")
        await cq.edit_message_text(text, reply_markup=kb)

    elif data == "adm_banned":
        rows = q("SELECT * FROM users WHERE banned=1 ORDER BY id").fetchall()
        await cq.answer()
        if not rows:
            return await cq.edit_message_text("🚫 Không có user nào đang bị chặn.", reply_markup=admin_back())
        kb = [[btn(f"✅ Gỡ chặn {r['id']} ({r['name'] or '—'})"[:60], "success", callback_data=f"adm_unban_{r['id']}")]
              for r in rows[:30]]
        kb.append([B("⬅️ Admin Panel", callback_data="adm")])
        await cq.edit_message_text(f"🚫 {len(rows)} user đang bị chặn:", reply_markup=M(kb))

    elif data.startswith("adm_ban_") or data.startswith("adm_unban_"):
        target = int(data.split("_")[2])
        if target in ADMINS:
            return await cq.answer("Không thể chặn admin.", show_alert=True)
        tu = get_user(target)
        if not tu:
            return await cq.answer("Không tìm thấy user.", show_alert=True)
        await set_ban(ctx.bot, target, data.startswith("adm_ban_"))
        text, kb = user_view(get_user(target))
        await cq.answer("Đã chặn" if data.startswith("adm_ban_") else "Đã gỡ chặn")
        await cq.edit_message_text(text, reply_markup=kb)

    elif data.startswith("adm_um_") or data.startswith("adm_up_"):
        ctx.user_data.clear()
        is_money = data.startswith("adm_um_")
        ctx.user_data.update(state="adm_umoney" if is_money else "adm_upm", target=int(data.split("_")[2]))
        await cq.answer()
        await cq.edit_message_text(
            "💰 Gửi số tiền cộng cho user này (số âm để trừ):" if is_money else "📩 Gửi nội dung nhắn riêng cho user này:",
            reply_markup=admin_back())

    elif data == "noop":
        await cq.answer("Nút thử nghiệm")

    elif data == "adm_icons":
        ctx.user_data.clear()
        text, kb = admin_icons_view()
        await cq.answer()
        await cq.edit_message_text(text, reply_markup=kb)

    elif data.startswith("adm_icon_"):
        key = data[len("adm_icon_"):]
        if key not in ICON_LABELS:
            return await cq.answer()
        ctx.user_data.clear()
        ctx.user_data.update(state="adm_icon", icon_key=key)
        await cq.answer()
        await cq.edit_message_text(
            f"🎨 Nút “{ICON_LABELS[key]}”\n\nGửi cho bot 1 tin nhắn chứa emoji động Premium bạn muốn dùng.\n"
            f"(Nếu bạn không có Premium để gửi, hãy chuyển tiếp (forward) tin nhắn có emoji đó từ nơi khác vào đây.)",
            reply_markup=M([[B("⬅️ Danh sách icon", callback_data="adm_icons")]]))

    elif data.startswith("adm_icondel_"):
        key = data[len("adm_icondel_"):]
        q("DELETE FROM settings WHERE key=?", "icon_" + key)
        text, kb = admin_icons_view()
        await cq.answer("Đã bỏ icon")
        await cq.edit_message_text(text, reply_markup=kb)

    elif data == "adm_set":
        await cq.answer()
        await cq.edit_message_text(settings_text(), reply_markup=settings_kb())

    elif data in ADMIN_PROMPTS:
        state, prompt = ADMIN_PROMPTS[data]
        ctx.user_data["state"] = state
        await cq.answer()
        await cq.edit_message_text(prompt, reply_markup=admin_back())


async def admin_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE, state, text):
    msg = update.message

    # ----- tạo nhiệm vụ web từng bước -----
    if state == "adm_t_title":
        ctx.user_data["draft"] = {"title": text}
        ctx.user_data["state"] = "adm_t_url"
        return await msg.reply_text("Bước 2/4: Gửi LINK WEB của nhiệm vụ (bắt đầu bằng https://)",
                                    reply_markup=admin_back())
    if state == "adm_t_url":
        if not text.startswith("http"):
            return await msg.reply_text("❌ Link phải bắt đầu bằng http hoặc https, gửi lại:")
        ctx.user_data["draft"]["url"] = text
        ctx.user_data["state"] = "adm_t_reward"
        return await msg.reply_text("Bước 3/4: Gửi SỐ TIỀN được cộng khi hoàn thành (ví dụ: 1000)",
                                    reply_markup=admin_back())
    if state == "adm_t_reward":
        try:
            reward = int(text)
            assert reward > 0
        except (ValueError, AssertionError):
            return await msg.reply_text("❌ Gửi một số lớn hơn 0 (ví dụ: 1000):")
        ctx.user_data["draft"]["reward"] = reward
        ctx.user_data["state"] = "adm_t_secs"
        return await msg.reply_text("Bước 4/4: Gửi số GIÂY CHỜ tối thiểu (thời gian làm thật ít nhất, ví dụ: 20)",
                                    reply_markup=admin_back())
    if state == "adm_t_secs":
        try:
            secs = int(text)
            assert secs >= 0
        except (ValueError, AssertionError):
            return await msg.reply_text("❌ Gửi một số giây hợp lệ (ví dụ: 20):")
        d = ctx.user_data.pop("draft")
        ctx.user_data.clear()
        secret = secrets.token_hex(4)
        tid = q("INSERT INTO tasks(title, url, reward, secret, min_seconds) VALUES(?,?,?,?,?)",
                d["title"], d["url"], d["reward"], secret, secs).lastrowid
        link = f"https://t.me/{ctx.bot.username}?start=task_{tid}_{secret}"
        return await msg.reply_text(
            f"✅ Đã tạo nhiệm vụ #{tid}: {d['title']}\n💰 Thưởng: {fmt(d['reward'])} | ⏱ Chờ ≥ {secs}s\n\n"
            f"🔗 LINK QUAY LẠI BOT (gắn vào TRANG CUỐI của web):\n{link}",
            reply_markup=admin_back(), link_preview_options=NOPREVIEW)
    if state == "adm_tfield":
        field, tid = ctx.user_data.get("field"), ctx.user_data.get("task_id")
        try:
            if field == "reward":
                val, col = int(text), "reward"
                assert val > 0
            elif field == "secs":
                val, col = int(text), "min_seconds"
                assert val >= 0
            elif field == "url":
                assert text.startswith("http")
                val, col = text, "url"
            elif field == "title":
                val, col = text, "title"
            elif field == "chat":
                val, col = text, "chat"
            else:
                raise ValueError
        except (ValueError, AssertionError):
            return await msg.reply_text("❌ Giá trị không hợp lệ, gửi lại:")
        ctx.user_data.clear()
        q(f"UPDATE tasks SET {col}=? WHERE id=?", val, tid)
        t, kb = task_edit_view(tid, ctx.bot.username)
        return await msg.reply_text("✅ Đã cập nhật.\n\n" + t, reply_markup=kb, link_preview_options=NOPREVIEW)

    if state == "adm_codeedit":
        code = ctx.user_data.get("code")
        try:
            amount, uses = (int(x) for x in text.split()[:2])
            assert amount >= 0 and uses >= 0
        except (ValueError, AssertionError):
            return await msg.reply_text("❌ Gửi: SỐ_TIỀN SỐ_LƯỢT (ví dụ: 5000 100):")
        ctx.user_data.clear()
        q("UPDATE codes SET amount=?, max_uses=? WHERE code=?", amount, uses, code)
        text2, kb = admin_codes_view()
        return await msg.reply_text(f"✅ Đã sửa code {code}\n\n{text2}", reply_markup=kb)

    if state in ("adm_chadd", "adm_chedit"):
        try:
            title, chat, url, warn = await parse_channel(ctx.bot, text)
        except ValueError:
            return await msg.reply_text("❌ Sai định dạng.\n\n" + CHAN_FORMAT)
        if state == "adm_chadd":
            q("INSERT INTO channels(title, chat, url) VALUES(?,?,?)", title, chat, url)
            out = f"✅ Đã thêm kênh bắt buộc: {title} ({chat}){warn}"
        else:
            q("UPDATE channels SET title=?, chat=?, url=? WHERE id=?", title, chat, url, ctx.user_data.get("chan_id"))
            out = f"✅ Đã sửa kênh: {title} ({chat}){warn}"
        ctx.user_data.clear()
        return await msg.reply_text(out, reply_markup=M([[B("⬅️ Danh sách kênh", callback_data="adm_chans")]]))

    if state == "adm_umoney":
        target = ctx.user_data.get("target")
        try:
            amount = int(text)
        except ValueError:
            return await msg.reply_text("❌ Gửi một số nguyên (âm để trừ):")
        ctx.user_data.clear()
        add_money(target, amount)
        t, kb = user_view(get_user(target))
        return await msg.reply_text(f"✅ Đã {'cộng' if amount >= 0 else 'trừ'} {fmt(abs(amount))}\n\n{t}", reply_markup=kb)

    if state == "adm_upm":
        target = ctx.user_data.get("target")
        ctx.user_data.clear()
        try:
            await ctx.bot.send_message(target, f"📩 Thông báo từ admin:\n\n{text}")
            out = "✅ Đã gửi."
        except TelegramError:
            out = "❌ Không gửi được (user đã chặn bot)."
        return await msg.reply_text(out, reply_markup=admin_back())

    ctx.user_data.clear()
    try:
        if state == "adm_code":
            code, amount, uses = text.split()[:3]
            q("INSERT OR REPLACE INTO codes(code, amount, max_uses, used) VALUES(?,?,?,0)",
              code.upper(), int(amount), int(uses))
            out = f"✅ Code {code.upper()}: {fmt(int(amount))} x {int(uses)} lượt"
        elif state == "adm_money":
            target, amount = text.split()[:2]
            if not get_user(int(target)):
                out = "❌ Không tìm thấy user này."
            else:
                add_money(int(target), int(amount))
                out = f"✅ Đã {'cộng' if int(amount) >= 0 else 'trừ'} {fmt(abs(int(amount)))} cho {target}"
        elif state == "adm_bc":
            n = await broadcast_all(ctx.bot, f"📢 THÔNG BÁO\n\n{text}")
            out = f"✅ Đã gửi cho {n} người."
        elif state == "adm_pm":
            target, content = text.split(maxsplit=1)
            await ctx.bot.send_message(int(target), f"📩 Thông báo từ admin:\n\n{content}")
            out = f"✅ Đã gửi cho {target}."
        elif state == "adm_min":
            set_setting("min_withdraw", int(text))
            out = f"✅ Mức rút tối thiểu mới: {fmt(int(text))}"
        elif state == "adm_chk":
            lo, hi = (int(x) for x in text.split()[:2])
            if lo > hi:
                lo, hi = hi, lo
            set_setting("checkin_min", lo)
            set_setting("checkin_max", hi)
            out = f"✅ Thưởng đăng nhập mới: {fmt(lo)} – {fmt(hi)}"
        elif state == "adm_ref":
            set_setting("ref_reward", int(text))
            out = f"✅ Thưởng mời bạn mới: {fmt(int(text))}"
        elif state == "adm_spin":
            pr = [(int(a), int(b)) for a, b in (x.strip().split(":") for x in text.split(","))]
            assert pr and all(a >= 0 and b > 0 for a, b in pr)
            set_str("spin_prizes", ",".join(f"{a}:{b}" for a, b in pr))
            out = "✅ Đã cập nhật giải quay thưởng:\n" + ", ".join(f"{fmt(a)} (tỉ lệ {b})" for a, b in pr)
        elif state == "adm_sup":
            v = text.strip()
            assert v == "0" or v.startswith("http")
            set_str("support_url", v)
            out = "✅ Đã tắt nút chat trực tiếp." if v == "0" else f"✅ Link liên hệ admin: {v}"
        elif state == "adm_uid":
            key = text.strip().lstrip("@")
            tu = get_user(int(key)) if key.isdigit() else \
                q("SELECT * FROM users WHERE LOWER(username)=?", key.lower()).fetchone()
            if not tu:
                out = "❌ Không tìm thấy user (user phải từng dùng bot)."
            else:
                t, kb = user_view(tu)
                return await msg.reply_text(t, reply_markup=kb)
        else:
            return
    except (ValueError, IndexError, AssertionError):
        out = "❌ Sai định dạng, vào lại Admin Panel và thử lại."
    except TelegramError:
        out = "❌ Không gửi được (user chưa từng dùng bot hoặc đã chặn bot)."
    await msg.reply_text(out, reply_markup=admin_back())


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    msg = update.message
    text = (msg.text or "").strip()

    # Admin reply vào tin nhắn hỗ trợ -> gửi trả lời cho user
    if uid in ADMINS and msg.reply_to_message:
        r = q("SELECT user_id FROM support_msgs WHERE admin_chat=? AND msg_id=?",
              update.effective_chat.id, msg.reply_to_message.message_id).fetchone()
        if r:
            try:
                await ctx.bot.send_message(r["user_id"], f"💬 Admin trả lời:\n\n{text}")
                return await msg.reply_text("✅ Đã gửi trả lời cho user.")
            except TelegramError:
                return await msg.reply_text("❌ Không gửi được cho user này.")

    ensure_user(update.effective_user)
    state = ctx.user_data.get("state")

    if uid not in ADMINS:
        g = await gate(ctx.bot, uid)
        if g and not (g[0] == "banned" and state == "support"):
            ctx.user_data.clear()
            return await msg.reply_text(g[1], reply_markup=g[2])

    if state and state.startswith("adm_"):
        if uid in ADMINS:
            return await admin_input(update, ctx, state, text)
        ctx.user_data.clear()
        return

    if state == "support":
        ctx.user_data.clear()
        if not ADMINS:
            return await msg.reply_text("Hiện chưa có admin nhận hỗ trợ.", reply_markup=back())
        u = update.effective_user
        tag = "🚫 [ĐANG BỊ CHẶN] " if get_user(uid)["banned"] else ""
        body = (f"{tag}📩 HỖ TRỢ từ {u.full_name} (@{u.username or '—'}) — ID {uid}\n\n{text}\n\n"
                f"↩️ Reply tin nhắn này để trả lời user.")
        for a in ADMINS:
            try:
                sent = await ctx.bot.send_message(a, body)
                q("INSERT OR REPLACE INTO support_msgs VALUES(?,?,?)", a, sent.message_id, uid)
            except TelegramError:
                pass
        await msg.reply_text("✅ Đã gửi tin cho admin, vui lòng chờ phản hồi.", reply_markup=back())

    elif state == "code":
        ctx.user_data.clear()
        c = q("SELECT * FROM codes WHERE code=?", text.upper()).fetchone()
        if not c or c["used"] >= c["max_uses"]:
            return await msg.reply_text("❌ Code sai hoặc đã hết lượt.", reply_markup=back())
        if q("SELECT 1 FROM code_uses WHERE code=? AND user_id=?", c["code"], uid).fetchone():
            return await msg.reply_text("❌ Bạn đã dùng code này rồi.", reply_markup=back())
        q("INSERT INTO code_uses VALUES(?,?)", c["code"], uid)
        q("UPDATE codes SET used=used+1 WHERE code=?", c["code"])
        add_money(uid, c["amount"])
        await msg.reply_text(f"🎁 Nhập code thành công: +{fmt(c['amount'])}", reply_markup=back())

    elif state == "wd":
        parts = text.split(maxsplit=1)
        try:
            amount = int(parts[0])
            info = parts[1]
        except (ValueError, IndexError):
            return await msg.reply_text("Sai mẫu, gửi lại theo ví dụ nhé.")
        user = get_user(uid)
        min_wd = setting("min_withdraw")
        if user["balance"] < min_wd:
            ctx.user_data.clear()
            return await msg.reply_text(f"Cần tối thiểu {fmt(min_wd)} mới được rút.", reply_markup=back())
        if amount < min_wd or amount > user["balance"]:
            return await msg.reply_text(f"Số tiền phải từ {fmt(min_wd)} đến {fmt(user['balance'])}.")
        ctx.user_data.clear()
        add_money(uid, -amount)
        wid = q("INSERT INTO withdraws(user_id, amount, info, created) VALUES(?,?,?,?)",
                uid, amount, info, datetime.now(VN).isoformat()).lastrowid
        await msg.reply_text(f"✅ Đã gửi yêu cầu rút #{wid}. Chờ admin duyệt.", reply_markup=back())
        for a in ADMINS:
            try:
                await ctx.bot.send_message(
                    a, f"💸 Yêu cầu rút #{wid}\nUser: {uid}\nSố tiền: {fmt(amount)}\nTT: {info}",
                    reply_markup=wd_admin_kb(wid))
            except TelegramError:
                pass
    else:
        await msg.reply_text("Chọn chức năng:", reply_markup=menu(uid))


async def on_emoji(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin gửi/forward tin có emoji động -> lấy ID, hoặc đặt icon cho nút."""
    uid = update.effective_user.id
    msg = update.message
    if uid not in ADMINS:
        return
    ids = [e.custom_emoji_id for e in (msg.entities or []) if e.type == "custom_emoji"]
    state = ctx.user_data.get("state")
    if state and state != "adm_icon":
        return await on_text(update, ctx)  # đang nhập liệu khác, xử lý như tin nhắn thường
    if not ids:
        return
    if state != "adm_icon":
        return await msg.reply_text("🆔 ID emoji động:\n" + "\n".join(ids))
    key = ctx.user_data.get("icon_key")
    try:  # thử gửi nút có icon để chắc chắn Telegram chấp nhận trước khi lưu
        await ctx.bot.send_message(
            uid, "Nút thử nghiệm icon:",
            reply_markup=M([[B("Thử", callback_data="noop", icon_custom_emoji_id=ids[0])]]))
    except TelegramError as e:
        return await msg.reply_text(
            "❌ Telegram không chấp nhận icon này.\nChủ bot cần có Telegram Premium (hoặc bot có username "
            f"mua trên Fragment) mới gắn được icon động vào nút.\n\nChi tiết: {e}")
    set_str("icon_" + key, ids[0])
    ctx.user_data.clear()
    await msg.reply_text(f"✅ Đã đặt icon cho nút “{ICON_LABELS[key]}”. Gõ /start để xem.",
                         reply_markup=M([[B("⬅️ Danh sách icon", callback_data="adm_icons")]]))


# ================== LỆNH ADMIN (gõ nhanh) ==================
def admin_only(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id not in ADMINS:
            return
        return await fn(update, ctx)
    return wrapper


@admin_only
async def addtask(update, ctx):  # /addtask Tên|link web|thưởng|giây_chờ
    try:
        p = [x.strip() for x in " ".join(ctx.args).split("|")]
        title, url, reward = p[0], p[1], int(p[2])
        secs = int(p[3]) if len(p) > 3 else 20
    except (IndexError, ValueError):
        return await update.message.reply_text("Dùng: /addtask Tên|link web|thưởng|giây_chờ (giây chờ mặc định 20)")
    secret = secrets.token_hex(4)
    tid = q("INSERT INTO tasks(title, url, reward, secret, min_seconds) VALUES(?,?,?,?,?)",
            title, url, reward, secret, secs).lastrowid
    link = f"https://t.me/{ctx.bot.username}?start=task_{tid}_{secret}"
    await update.message.reply_text(
        f"✅ Đã thêm nhiệm vụ web #{tid}\n\nĐặt link này làm TRANG ĐÍCH cuối cùng của web/link rút gọn "
        f"(user bấm vào sẽ quay lại bot và được cộng tiền):\n{link}", link_preview_options=NOPREVIEW)


@admin_only
async def addjoin(update, ctx):  # /addjoin Tên|link kênh|thưởng|@kênh
    try:
        p = [x.strip() for x in " ".join(ctx.args).split("|")]
        title, url, reward, chat = p[0], p[1], int(p[2]), p[3]
    except (IndexError, ValueError):
        return await update.message.reply_text("Dùng: /addjoin Tên|link kênh|thưởng|@kênh (bot phải là admin kênh)")
    tid = q("INSERT INTO tasks(title, url, reward, chat, secret) VALUES(?,?,?,?,?)",
            title, url, reward, chat, secrets.token_hex(4)).lastrowid
    await update.message.reply_text(f"✅ Đã thêm nhiệm vụ tham gia #{tid}")


@admin_only
async def deltask(update, ctx):
    q("UPDATE tasks SET active=0 WHERE id=?", int(ctx.args[0]))
    await update.message.reply_text("✅ Đã tắt nhiệm vụ")


@admin_only
async def addcode(update, ctx):  # /addcode CODE SỐ_TIỀN SỐ_LƯỢT
    try:
        code, amount, uses = ctx.args[0].upper(), int(ctx.args[1]), int(ctx.args[2])
    except (IndexError, ValueError):
        return await update.message.reply_text("Dùng: /addcode CODE SỐ_TIỀN SỐ_LƯỢT")
    q("INSERT OR REPLACE INTO codes(code, amount, max_uses, used) VALUES(?,?,?,0)", code, amount, uses)
    await update.message.reply_text(f"✅ Code {code}: {fmt(amount)} x {uses} lượt")


@admin_only
async def addmoney(update, ctx):  # /addmoney USER_ID SỐ_TIỀN
    try:
        target, amount = int(ctx.args[0]), int(ctx.args[1])
    except (IndexError, ValueError):
        return await update.message.reply_text("Dùng: /addmoney USER_ID SỐ_TIỀN (âm để trừ)")
    add_money(target, amount)
    await update.message.reply_text("✅ Xong")


@admin_only
async def setmin(update, ctx):  # /setmin SỐ_TIỀN
    try:
        set_setting("min_withdraw", int(ctx.args[0]))
    except (IndexError, ValueError):
        return await update.message.reply_text("Dùng: /setmin SỐ_TIỀN")
    await update.message.reply_text(f"✅ Rút tối thiểu: {fmt(setting('min_withdraw'))}")


@admin_only
async def ban(update, ctx):  # /ban USER_ID
    try:
        target = int(ctx.args[0])
    except (IndexError, ValueError):
        return await update.message.reply_text("Dùng: /ban USER_ID")
    if target in ADMINS or not get_user(target):
        return await update.message.reply_text("❌ Không thể chặn (là admin hoặc chưa có trong hệ thống).")
    await set_ban(ctx.bot, target, True)
    await update.message.reply_text("🚫 Đã chặn user.")


@admin_only
async def unban(update, ctx):  # /unban USER_ID
    try:
        target = int(ctx.args[0])
    except (IndexError, ValueError):
        return await update.message.reply_text("Dùng: /unban USER_ID")
    if not get_user(target):
        return await update.message.reply_text("❌ Không tìm thấy user.")
    await set_ban(ctx.bot, target, False)
    await update.message.reply_text("✅ Đã gỡ chặn user.")


@admin_only
async def stats(update, ctx):
    await update.message.reply_text(stats_text())


@admin_only
async def duyet(update, ctx):
    await update.message.reply_text(await process_withdraw(ctx.bot, int(ctx.args[0]), "paid"))


@admin_only
async def tuchoi(update, ctx):
    await update.message.reply_text(await process_withdraw(ctx.bot, int(ctx.args[0]), "rejected"))


@admin_only
async def pending(update, ctx):
    rows = q("SELECT * FROM withdraws WHERE status='pending' ORDER BY id").fetchall()
    if not rows:
        return await update.message.reply_text("Không có yêu cầu rút nào đang chờ.")
    for w in rows:
        await update.message.reply_text(
            f"💸 Yêu cầu rút #{w['id']}\nUser: {w['user_id']}\nSố tiền: {fmt(w['amount'])}\nTT: {w['info']}",
            reply_markup=wd_admin_kb(w["id"]))


@admin_only
async def broadcast(update, ctx):  # /broadcast nội dung
    n = await broadcast_all(ctx.bot, f"📢 THÔNG BÁO\n\n{' '.join(ctx.args)}")
    await update.message.reply_text(f"✅ Đã gửi {n} người.")


@admin_only
async def send(update, ctx):  # /send USER_ID nội dung
    try:
        await ctx.bot.send_message(int(ctx.args[0]), f"📩 Thông báo từ admin:\n\n{' '.join(ctx.args[1:])}")
        await update.message.reply_text("✅ Đã gửi.")
    except (IndexError, ValueError):
        await update.message.reply_text("Dùng: /send USER_ID nội dung")
    except TelegramError:
        await update.message.reply_text("❌ Không gửi được (user chưa dùng bot hoặc đã chặn).")


def main():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    for name, fn in [("admin", admin_cmd), ("addtask", addtask), ("addjoin", addjoin), ("deltask", deltask),
                     ("addcode", addcode), ("addmoney", addmoney), ("setmin", setmin), ("stats", stats), ("ban", ban), ("unban", unban),
                     ("duyet", duyet), ("tuchoi", tuchoi), ("pending", pending),
                     ("broadcast", broadcast), ("send", send)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_button))
    if ADMINS:
        app.add_handler(MessageHandler(filters.Entity(MessageEntity.CUSTOM_EMOJI) & filters.User(user_id=list(ADMINS)),
                                       on_emoji))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
