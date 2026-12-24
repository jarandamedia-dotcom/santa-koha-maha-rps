import io
import os
import random
import secrets
import sqlite3
import time
from flask import Flask, jsonify, make_response, render_template, request, send_file

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False

MAX_SLOTS = 20
COUNTDOWN_MS = 3200
HANDS = ("scissors", "rock", "paper")
WIN_AGAINST = {"scissors": "paper", "rock": "scissors", "paper": "rock"}
LOSE_AGAINST = {"scissors": "rock", "rock": "paper", "paper": "scissors"}

# Set ADMIN_PIN env var in production (default: 1225 for Christmas demo)
ADMIN_PIN = os.environ.get("ADMIN_PIN", "1225")
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.getcwd(), "santa_rps.db"))
PLAYER_COOKIE = "santa_rps_uid"


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = get_conn()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS players (
                slot INTEGER PRIMARY KEY CHECK(slot >= 1 AND slot <= 20),
                user_id TEXT NOT NULL,
                display_id TEXT NOT NULL,
                char TEXT NOT NULL CHECK(char IN ('koha', 'maha')),
                hand TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'alive' CHECK(status IN ('alive', 'out', 'winner')),
                last_result TEXT NOT NULL DEFAULT '',
                ready_next INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # Migration: upgrade old CHECK(slot <= 10) table to CHECK(slot <= 20) safely
        tbl_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='players'"
        ).fetchone()
        if tbl_row and tbl_row["sql"] and "slot <= 10" in tbl_row["sql"]:
            conn.execute("ALTER TABLE players RENAME TO players_old_10")
            conn.execute(
                """
                CREATE TABLE players (
                    slot INTEGER PRIMARY KEY CHECK(slot >= 1 AND slot <= 20),
                    user_id TEXT NOT NULL,
                    display_id TEXT NOT NULL,
                    char TEXT NOT NULL CHECK(char IN ('koha', 'maha')),
                    hand TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'alive' CHECK(status IN ('alive', 'out', 'winner')),
                    last_result TEXT NOT NULL DEFAULT '',
                    ready_next INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            old_cols = {r["name"] for r in conn.execute("PRAGMA table_info(players_old_10)").fetchall()}
            lr_expr = "last_result" if "last_result" in old_cols else "''"
            rn_expr = "ready_next" if "ready_next" in old_cols else "0"
            conn.execute(
                f"""
                INSERT INTO players (slot, user_id, display_id, char, hand, status, last_result, ready_next)
                SELECT slot, user_id, display_id, char, hand, status, {lr_expr}, {rn_expr}
                FROM players_old_10
                """
            )
            conn.execute("DROP TABLE players_old_10")

        # Migration-safe column additions for existing DBs
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(players)").fetchall()}
        if "last_result" not in cols:
            conn.execute("ALTER TABLE players ADD COLUMN last_result TEXT NOT NULL DEFAULT ''")
        if "ready_next" not in cols:
            conn.execute("ALTER TABLE players ADD COLUMN ready_next INTEGER NOT NULL DEFAULT 0")

        defaults = {
            "round": "1",
            "phase": "playing",
            "challenger": "koha",
            "santa_hand": "",
            "chal_hand": "",
            "verdict": "가위·바위·보 선택 중",
            "center_text": "VS",
            "winner_id": "",
            "reveal_id": "0",
            "reveal_at": "0",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES (?, ?)", (k, v))
    finally:
        conn.close()


init_db()


def read_snapshot(conn):
    meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta").fetchall()}
    rows = conn.execute(
        "SELECT slot, display_id, char, hand, status, last_result, ready_next FROM players ORDER BY slot ASC"
    ).fetchall()
    return {
        "max_slots": MAX_SLOTS,
        "server_time": int(time.time() * 1000),
        "reveal_id": int(meta.get("reveal_id", "0")),
        "reveal_at": int(meta.get("reveal_at", "0")),
        "round": int(meta.get("round", "1")),
        "phase": meta.get("phase", "playing"),
        "challenger": meta.get("challenger", "koha"),
        "santa_hand": meta.get("santa_hand", ""),
        "chal_hand": meta.get("chal_hand", ""),
        "verdict": meta.get("verdict", "라운드 대기 중"),
        "center_text": meta.get("center_text", "VS"),
        "winner_id": meta.get("winner_id", ""),
        "players": [dict(r) for r in rows],
    }


def get_uid():
    return request.cookies.get(PLAYER_COOKIE, "")


def read_me(conn, uid):
    if not uid:
        return None
    row = conn.execute(
        "SELECT slot, display_id, char, hand, status, last_result, ready_next FROM players WHERE user_id = ? LIMIT 1",
        (uid,),
    ).fetchone()
    return dict(row) if row else None


def check_admin():
    pin = request.headers.get("X-Admin-Pin") or request.args.get("pin") or ""
    return secrets.compare_digest(pin, ADMIN_PIN)


def set_meta(conn, updates):
    for k, v in updates.items():
        conn.execute(
            "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (k, str(v)),
        )


def judge(mine, santa):
    if mine == santa:
        return "draw"
    return "win" if WIN_AGAINST.get(mine) == santa else "lose"


def crown_if_single_survivor(conn):
    """If exactly 1 alive/winner remains (and at least 2 total players or game already started), crown them."""
    all_count = conn.execute("SELECT COUNT(*) AS c FROM players").fetchone()["c"]
    active = conn.execute(
        "SELECT slot, display_id FROM players WHERE status IN ('alive', 'winner') ORDER BY slot ASC"
    ).fetchall()
    if all_count >= 1 and len(active) == 1:
        w = active[0]
        conn.execute(
            "UPDATE players SET status = 'winner', last_result = 'winner', ready_next = 0 WHERE slot = ?",
            (w["slot"],),
        )
        set_meta(conn, {
            "phase": "finished",
            "center_text": "🏆",
            "winner_id": w["display_id"],
            "verdict": f"최후의 1인 당첨! {w['display_id']} 축하합니다!",
        })
        return w["display_id"]
    return None


# ==================== PAGES ====================
@app.get("/")
def player_page():
    resp = make_response(render_template("player.html"))
    if not get_uid():
        resp.set_cookie(
            PLAYER_COOKIE,
            secrets.token_hex(12),
            max_age=60 * 60 * 24,
            httponly=True,
            samesite="Lax",
        )
    return resp


@app.get("/admin")
def admin_page():
    return render_template("admin.html")


@app.get("/qr.png")
def qr_png():
    import qrcode

    public_base = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    target = (public_base + "/") if public_base else request.url_root
    img = qrcode.make(target)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", download_name="santa_rps_entry_qr.png")


# ==================== PUBLIC API ====================
@app.get("/api/state")
def api_state():
    uid = get_uid()
    conn = get_conn()
    try:
        snap = read_snapshot(conn)
        snap["me"] = read_me(conn, uid)
        return jsonify(snap)
    finally:
        conn.close()


@app.post("/api/join")
def api_join():
    uid = get_uid() or secrets.token_hex(12)
    body = request.get_json(silent=True) or {}
    display_id = str(body.get("display_id", "")).strip()
    char = str(body.get("char", "koha")).strip()
    if char not in ("koha", "maha"):
        char = "koha"
    if len(display_id) < 2 or len(display_id) > 12:
        return jsonify(ok=False, error="참가자 ID는 2~12자로 직접 입력해 주세요."), 400

    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT slot FROM players WHERE user_id = ? LIMIT 1", (uid,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE players SET display_id = ?, char = ? WHERE slot = ?",
                (display_id, char, existing["slot"]),
            )
            conn.execute("COMMIT")
        else:
            dup = conn.execute(
                "SELECT 1 FROM players WHERE lower(display_id) = lower(?) LIMIT 1",
                (display_id,),
            ).fetchone()
            if dup:
                conn.execute("ROLLBACK")
                return jsonify(ok=False, error="이미 등록된 ID입니다. 다른 ID를 입력해 주세요."), 409
            used = {r["slot"] for r in conn.execute("SELECT slot FROM players").fetchall()}
            seat = next((s for s in range(1, MAX_SLOTS + 1) if s not in used), None)
            if seat is None:
                conn.execute("ROLLBACK")
                return jsonify(ok=False, error=f"선착순 {MAX_SLOTS}명 정원이 마감되었습니다."), 409
            conn.execute(
                "INSERT INTO players (slot, user_id, display_id, char, hand, status, last_result, ready_next) VALUES (?, ?, ?, ?, '', 'alive', '', 0)",
                (seat, uid, display_id, char),
            )
            conn.execute("COMMIT")

        snap = read_snapshot(conn)
        snap["me"] = read_me(conn, uid)
        resp = make_response(jsonify(ok=True, **snap))
        resp.set_cookie(PLAYER_COOKIE, uid, max_age=60 * 60 * 24, httponly=True, samesite="Lax")
        return resp
    finally:
        conn.close()


@app.post("/api/play")
def api_play():
    uid = get_uid()
    body = request.get_json(silent=True) or {}
    hand = str(body.get("hand", "")).strip()
    if hand not in HANDS:
        return jsonify(ok=False, error="가위·바위·보 중 하나를 선택해 주세요."), 400
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        phase_row = conn.execute("SELECT v FROM meta WHERE k = 'phase'").fetchone()
        phase = phase_row["v"] if phase_row else "playing"
        row = conn.execute(
            "SELECT slot, status FROM players WHERE user_id = ? LIMIT 1", (uid,)
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="먼저 참가자 ID를 등록해 주세요."), 400
        if row["status"] != "alive":
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="탈락하여 더 이상 참여할 수 없습니다."), 400
        if phase != "playing":
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="다음 라운드가 시작되면 선택할 수 있습니다."), 400
        conn.execute("UPDATE players SET hand = ? WHERE slot = ?", (hand, row["slot"]))
        conn.execute("COMMIT")
        snap = read_snapshot(conn)
        snap["me"] = read_me(conn, uid)
        return jsonify(ok=True, **snap)
    finally:
        conn.close()


@app.post("/api/ready_next")
def api_ready_next():
    uid = get_uid()
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT slot, status FROM players WHERE user_id = ? LIMIT 1", (uid,)
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="먼저 참가자 ID를 등록해 주세요."), 400
        if row["status"] != "alive":
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="탈락한 상태에서는 다음 라운드에 참여할 수 없습니다."), 400
        conn.execute("UPDATE players SET ready_next = 1 WHERE slot = ?", (row["slot"],))
        conn.execute("COMMIT")
        snap = read_snapshot(conn)
        snap["me"] = read_me(conn, uid)
        return jsonify(ok=True, **snap)
    finally:
        conn.close()


# ==================== ADMIN API ====================
@app.post("/api/admin/challenger")
def admin_challenger():
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    body = request.get_json(silent=True) or {}
    char = str(body.get("challenger", "koha"))
    if char not in ("koha", "maha"):
        char = "koha"
    conn = get_conn()
    try:
        set_meta(conn, {"challenger": char})
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


@app.post("/api/admin/add_slot")
def admin_add_slot():
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    body = request.get_json(silent=True) or {}
    display_id = str(body.get("display_id", "")).strip()
    char = str(body.get("char", "koha"))
    if char not in ("koha", "maha"):
        char = "koha"
    if len(display_id) < 2 or len(display_id) > 12:
        return jsonify(ok=False, error="참가자 ID는 2~12자로 입력해 주세요."), 400
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute(
            "SELECT 1 FROM players WHERE lower(display_id) = lower(?) LIMIT 1", (display_id,)
        ).fetchone()
        if dup:
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="이미 등록된 ID입니다."), 409
        used = {r["slot"] for r in conn.execute("SELECT slot FROM players").fetchall()}
        seat = next((s for s in range(1, MAX_SLOTS + 1) if s not in used), None)
        if seat is None:
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error=f"최대 {MAX_SLOTS}명 슬롯이 모두 찼습니다."), 409
        conn.execute(
            "INSERT INTO players (slot, user_id, display_id, char, hand, status, last_result, ready_next) VALUES (?, ?, ?, ?, '', 'alive', '', 0)",
            (seat, f"manual-{seat}-{secrets.token_hex(4)}", display_id, char),
        )
        conn.execute("COMMIT")
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


@app.post("/api/admin/toggle_slot")
def admin_toggle_slot():
    """Manually mark a player win (alive) or lose (out). Auto-crowns if 1 survivor left."""
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    slot = int((request.get_json(silent=True) or {}).get("slot", 0))
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status, display_id FROM players WHERE slot = ?", (slot,)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="빈 슬롯입니다."), 404

        if row["status"] in ("alive", "winner"):
            # Mark as defeated (locked, grey ID remains visible)
            conn.execute(
                "UPDATE players SET status = 'out', last_result = 'lose', ready_next = 0 WHERE slot = ?",
                (slot,),
            )
            winner_id = crown_if_single_survivor(conn)
            if not winner_id:
                set_meta(conn, {"verdict": f"{row['display_id']} 탈락 처리됨"})
        else:
            # Revive as alive/winner
            conn.execute(
                "UPDATE players SET status = 'alive', last_result = 'win', ready_next = 0 WHERE slot = ?",
                (slot,),
            )
            # If someone else was crowned, return them to alive since 2+ players are now active
            conn.execute(
                "UPDATE players SET status = 'alive', last_result = 'win' WHERE status = 'winner'"
            )
            alive_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM players WHERE status = 'alive'"
            ).fetchone()["c"]
            set_meta(conn, {
                "phase": "playing",
                "center_text": "VS",
                "winner_id": "",
                "verdict": f"{row['display_id']} 생존 · {alive_cnt}명 진행 중",
            })
        conn.execute("COMMIT")
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


@app.post("/api/admin/round")
def admin_round():
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    mode = str((request.get_json(silent=True) or {}).get("mode", "random"))
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta").fetchall()}
        chal = meta.get("challenger", "koha")
        alive_rows = conn.execute(
            "SELECT slot, char, hand, display_id FROM players WHERE status = 'alive' ORDER BY slot ASC"
        ).fetchall()
        if not alive_rows:
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="먼저 참가자를 등록해 주세요."), 400
        if len(alive_rows) == 1:
            crown_if_single_survivor(conn)
            conn.execute("COMMIT")
            return jsonify(ok=True, **read_snapshot(conn))

        chal_hand = random.choice(HANDS)
        if mode == "santa_win":
            santa_hand = LOSE_AGAINST[chal_hand]
        elif mode == "chal_win":
            santa_hand = WIN_AGAINST[chal_hand]
        else:
            santa_hand = random.choice(HANDS)

        next_rev_id = int(meta.get("reveal_id", "0")) + 1
        reveal_at = int(time.time() * 1000) + COUNTDOWN_MS

        out = judge(chal_hand, santa_hand)
        if out == "draw":
            conn.execute(
                "UPDATE players SET last_result = 'draw', ready_next = 0 WHERE status = 'alive'"
            )
            set_meta(conn, {
                "phase": "result",
                "reveal_id": str(next_rev_id),
                "reveal_at": str(reveal_at),
                "santa_hand": santa_hand,
                "chal_hand": chal_hand,
                "center_text": "DRAW",
                "verdict": "무승부! [다음 라운드] 버튼을 눌러 재대결하세요",
            })
            conn.execute("COMMIT")
            return jsonify(ok=True, **read_snapshot(conn))

        for idx, r in enumerate(alive_rows):
            p_hand = r["hand"]
            if p_hand not in HANDS:
                p_hand = chal_hand if (out == "win" and r["char"] == chal) else (
                    WIN_AGAINST[santa_hand] if idx % 2 == 0 else LOSE_AGAINST[santa_hand]
                )
            res = judge(p_hand, santa_hand)
            if res == "lose":
                conn.execute(
                    "UPDATE players SET hand = ?, status = 'out', last_result = 'lose', ready_next = 0 WHERE slot = ?",
                    (p_hand, r["slot"]),
                )
            else:
                conn.execute(
                    "UPDATE players SET hand = ?, status = 'alive', last_result = ?, ready_next = 0 WHERE slot = ?",
                    (p_hand, "win" if res == "win" else "draw", r["slot"]),
                )

        survivors = conn.execute(
            "SELECT slot, display_id FROM players WHERE status = 'alive' ORDER BY slot ASC"
        ).fetchall()
        if not survivors:
            # Keep at least one survivor if everyone lost simultaneously
            conn.execute(
                "UPDATE players SET status = 'alive', last_result = 'win', ready_next = 0 WHERE slot = ?",
                (alive_rows[0]["slot"],),
            )
            survivors = [alive_rows[0]]

        winner_id = crown_if_single_survivor(conn)
        if winner_id:
            set_meta(conn, {
                "reveal_id": str(next_rev_id),
                "reveal_at": str(reveal_at),
                "santa_hand": santa_hand,
                "chal_hand": chal_hand,
            })
        else:
            lbl = "코하" if chal == "koha" else "마하"
            set_meta(conn, {
                "phase": "result",
                "reveal_id": str(next_rev_id),
                "reveal_at": str(reveal_at),
                "santa_hand": santa_hand,
                "chal_hand": chal_hand,
                "center_text": "승!" if out == "win" else "패!",
                "winner_id": "",
                "verdict": (
                    f"{lbl} 승리 · {len(survivors)}명 생존! [다음 라운드] 대기 중"
                    if out == "win"
                    else f"산타 승리 · {len(survivors)}명 생존! [다음 라운드] 대기 중"
                ),
            })
        conn.execute("COMMIT")
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


@app.post("/api/admin/next_round")
def admin_next_round():
    """Start the next round: ONLY alive players are re-enabled; eliminated (out) stay locked."""
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta").fetchall()}
        round_num = int(meta.get("round", "1"))
        alive_rows = conn.execute(
            "SELECT slot FROM players WHERE status = 'alive'"
        ).fetchall()
        if not alive_rows:
            w = conn.execute("SELECT slot FROM players WHERE status = 'winner'").fetchone()
            if w:
                conn.execute("COMMIT")
                return jsonify(ok=False, error="이미 최후의 1인이 확정되었습니다. 새 게임을 시작해 주세요."), 400
            conn.execute("ROLLBACK")
            return jsonify(ok=False, error="생존자가 없습니다."), 400
        if len(alive_rows) == 1:
            crown_if_single_survivor(conn)
            conn.execute("COMMIT")
            return jsonify(ok=True, **read_snapshot(conn))

        next_r = round_num + 1
        # Reset ONLY alive players; out players keep status='out', last_result='lose' (grey & locked)
        conn.execute(
            "UPDATE players SET hand = '', last_result = '', ready_next = 0 WHERE status = 'alive'"
        )
        set_meta(conn, {
            "round": str(next_r),
            "phase": "playing",
            "reveal_at": "0",
            "santa_hand": "",
            "chal_hand": "",
            "center_text": "VS",
            "winner_id": "",
            "verdict": f"ROUND {next_r} · {len(alive_rows)}명 가위·바위·보 선택 중",
        })
        conn.execute("COMMIT")
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


@app.post("/api/admin/fill_demo")
def admin_fill_demo():
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    names = [
        "두산팬77", "인천_19", "선학_25", "코하사랑", "마하최고",
        "민수", "지연_04", "산타킹", "핸드볼팬", "크리스마스",
        "영종러버", "H리그짱", "루돌프", "겨울왕국", "승리요정",
        "슈퍼세이브", "골키퍼1", "윙플레이", "피봇킹", "산타도전자",
    ]
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM players")
        for idx, nm in enumerate(names[:MAX_SLOTS], start=1):
            conn.execute(
                "INSERT INTO players (slot, user_id, display_id, char, hand, status, last_result, ready_next) VALUES (?, ?, ?, ?, '', 'alive', '', 0)",
                (idx, f"demo-{idx}", nm, "koha" if idx % 2 == 1 else "maha"),
            )
        set_meta(conn, {
            "round": "1",
            "phase": "playing",
            "reveal_at": "0",
            "santa_hand": "",
            "chal_hand": "",
            "center_text": "VS",
            "winner_id": "",
            "verdict": "ROUND 1 · 가위·바위·보 선택 중",
        })
        conn.execute("COMMIT")
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


@app.post("/api/admin/reset_match")
def admin_reset_match():
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    conn = get_conn()
    try:
        conn.execute("UPDATE players SET status = 'alive', hand = '', last_result = '', ready_next = 0")
        set_meta(conn, {
            "round": "1",
            "phase": "playing",
            "reveal_at": "0",
            "santa_hand": "",
            "chal_hand": "",
            "center_text": "VS",
            "winner_id": "",
            "verdict": "ROUND 1 · 새 게임 시작!",
        })
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


@app.post("/api/admin/clear")
def admin_clear():
    if not check_admin():
        return jsonify(ok=False, error="관리자 PIN이 올바르지 않습니다."), 403
    conn = get_conn()
    try:
        conn.execute("DELETE FROM players")
        set_meta(conn, {
            "round": "1",
            "phase": "playing",
            "reveal_at": "0",
            "santa_hand": "",
            "chal_hand": "",
            "center_text": "VS",
            "winner_id": "",
            "verdict": "참가자 대기 중",
        })
        return jsonify(ok=True, **read_snapshot(conn))
    finally:
        conn.close()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
