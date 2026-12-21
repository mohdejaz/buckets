import csv
import io
import os
import re
import secrets
from datetime import date
from functools import wraps

from flask import (Flask, abort, jsonify, redirect, render_template,
                   request, make_response, send_from_directory, session,
                   url_for)
from werkzeug.security import check_password_hash

import ai
from database import db_conn, hash_password, init_db

app = Flask(__name__)

# Session cookies are signed with this key. It MUST stay stable across restarts
# (a new key logs everyone out) and secret. Set BUCKETS_SECRET_KEY in the VM's
# environment in production; the random fallback is dev-only.
app.secret_key = os.environ.get('BUCKETS_SECRET_KEY')
if not app.secret_key:
    print("[WARN] BUCKETS_SECRET_KEY not set — using a random key. "
          "Sessions will reset on restart. Set it in production.")
    app.secret_key = secrets.token_hex(32)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    # Only send the cookie over HTTPS. Enable in production (behind TLS/Cloudflare)
    # via BUCKETS_SECURE_COOKIES=1; leave off for plain-HTTP local dev.
    SESSION_COOKIE_SECURE=os.environ.get('BUCKETS_SECURE_COOKIES', '').lower()
        in ('1', 'true', 'yes'),
)


# Shown on the sign-in page so an invitee has somewhere to write. Kept in the
# environment rather than the template: it's the one address that changes
# without the code changing, and it stays out of a public repo.
ADMIN_EMAIL = os.environ.get('BUCKETS_ADMIN_EMAIL', '').strip()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Unauthorized'}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def current_user_id():
    return session['user_id']


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user_id' in session:
        return redirect(url_for('index'))

    error = None
    if request.method == 'POST':
        email  = (request.form.get('email') or '').strip().lower()
        passwd = request.form.get('password') or ''
        try:
            with db_conn() as conn:
                user = conn.execute(
                    "SELECT id, name, email, passwd, must_change_password "
                    "FROM users WHERE LOWER(email)=?",
                    (email,)
                ).fetchone()
            if user and check_password_hash(user['passwd'], passwd):
                session.clear()
                session['user_id']    = user['id']
                session['user_name']  = user['name']
                session['user_email'] = user['email']
                session['must_change_password'] = bool(user['must_change_password'])
                return redirect(url_for('index'))
            error = 'Invalid email or password.'
        except Exception as e:
            error = f'Login failed: {e}'

    return render_template('login.html', error=error, admin_email=ADMIN_EMAIL,
                           has_intro=_has_intro())


# Signup is intentionally disabled — this is an invite-only deployment.
# Accounts are provisioned from the VM with `python manage_users.py add …`,
# which also handles password resets. There is no public self-service path.


@app.route('/change-password')
@login_required
def change_password_page():
    """Standalone page used to force a password change on first login."""
    return render_template(
        'change_password.html',
        forced=bool(session.get('must_change_password')),
        user_name=session.get('user_name', ''),
    )


@app.before_request
def enforce_password_change():
    """While a user's password change is pending, confine them to that page."""
    if not session.get('must_change_password'):
        return
    # Endpoints that must stay reachable so the user can actually change it.
    if request.endpoint in ('change_password_page', 'change_password', 'logout', 'static'):
        return
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Password change required'}), 403
    return redirect(url_for('change_password_page'))


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


# ---------------------------------------------------------------------------
# Main page
# ---------------------------------------------------------------------------

MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media')
INTRO_VIDEO = 'buckets-intro-small.mp4'


def _has_intro():
    """Whether a walkthrough recording is actually present.

    The tour is optional: with no file in media/, every control that would open
    it is left out rather than offered and then failing. Checked per request
    rather than at import, so dropping a new recording in re-enables the tour
    without a restart."""
    return os.path.isfile(os.path.join(MEDIA_DIR, INTRO_VIDEO))


@app.route('/')
@login_required
def index():
    with db_conn() as conn:
        row = conn.execute(
            "SELECT intro_seen FROM users WHERE id=?", (current_user_id(),)
        ).fetchone()
    has_intro = _has_intro()
    return render_template('index.html',
                           user_name=session.get('user_name', ''),
                           user_email=session.get('user_email', ''),
                           has_intro=has_intro,
                           # Never auto-open a tour that cannot play.
                           show_intro=has_intro and not (row and row['intro_seen']))


@app.route('/media/intro.mp4')
def intro_video():
    """The walkthrough recording — deliberately public, so the sign-in page can
    show it to invitees who don't have a password yet. It's a tour of the demo
    account, not of anyone's real balances. conditional=True keeps Range
    requests working, so the player can seek.

    With no recording present the route still answers 404, but nothing links to
    it: the templates leave every tour control out."""
    if not _has_intro():
        abort(404)
    return send_from_directory(MEDIA_DIR, INTRO_VIDEO,
                               mimetype='video/mp4', conditional=True)


@app.route('/api/intro-seen', methods=['POST'])
@login_required
def intro_seen():
    """Remember that this user has watched the tour, so it stops auto-opening."""
    try:
        with db_conn() as conn:
            conn.execute("UPDATE users SET intro_seen=1 WHERE id=?",
                         (current_user_id(),))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Change password
# ---------------------------------------------------------------------------

@app.route('/api/change-password', methods=['POST'])
@login_required
def change_password():
    data    = request.json
    current = data.get('current_password') or ''
    new_pwd = data.get('new_password') or ''
    confirm = data.get('confirm_password') or ''

    if not current or not new_pwd or not confirm:
        return jsonify({'error': 'All fields are required.'}), 400
    if len(new_pwd) < 10:
        return jsonify({'error': 'New password must be at least 10 characters.'}), 400
    if new_pwd != confirm:
        return jsonify({'error': 'New passwords do not match.'}), 400

    try:
        with db_conn() as conn:
            user = conn.execute(
                "SELECT passwd FROM users WHERE id=?", (current_user_id(),)
            ).fetchone()
            if not user or not check_password_hash(user['passwd'], current):
                return jsonify({'error': 'Current password is incorrect.'}), 400
            conn.execute(
                "UPDATE users SET passwd=?, must_change_password=0 WHERE id=?",
                (hash_password(new_pwd), current_user_id()),
            )
            conn.commit()
        session['must_change_password'] = False
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt(value):
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


def _refill_factor(value, default=1.0):
    """A factor of 0 is a real choice: a bucket that keeps a budget on paper
    but is never topped up automatically. So only a missing or unparseable
    value falls back to the default — 0 is passed straight through."""
    if value is None or value == '':
        return default
    try:
        return max(0.0, round(float(value), 2))
    except (TypeError, ValueError):
        return default


def _auto_refill(value, default=True):
    """Whether "Refill All" includes this bucket. A missing value keeps the
    default — an older client that doesn't send the field leaves the bucket as
    it was, rather than silently opting it out."""
    if value is None or value == '':
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ('0', 'false', 'no', 'off', '')
    return bool(value)


REFILL_MODES = ('scheduled', 'adhoc')


def _refill_mode(value, default='scheduled'):
    """'scheduled' (budget x factor) or 'adhoc' (amount typed per refill).
    Anything unrecognised keeps the default, so an older client that doesn't
    send the field — or sends a mode a future version added — cannot quietly
    change how a bucket is funded."""
    if value is None or value == '':
        return default
    mode = str(value).strip().lower()
    return mode if mode in REFILL_MODES else default


def _tx_date(value):
    """The date a transaction is booked on. The client sends ISO from a date
    picker; anything missing or malformed falls back to today."""
    try:
        return date.fromisoformat((value or '').strip()).isoformat()
    except (TypeError, ValueError):
        return date.today().isoformat()


# Rows are addressed by bare id throughout this API, and @login_required only
# proves that *someone* is logged in. These helpers prove the row belongs to the
# caller: each returns None when it does not, which callers turn into a 404.
# `columns` is only ever passed internally — never from request data.

def _own_account(conn, acct_id):
    return conn.execute(
        "SELECT id FROM accounts WHERE id=? AND user_id=?",
        (acct_id, current_user_id()),
    ).fetchone()


# A bucket's display name, qualified by its group when it has one, so a ledger
# row reads "Auto \u203a Gas" rather than a bare "Gas" that could belong to any
# of several groups. Both halves are used together. This is not cosmetic: an
# account can hold a grouped and an ungrouped bucket of the same name, and a
# bare name would make the two ledger rows indistinguishable.
_QUALIFIED_NAME = "COALESCE(g.name || ' \u203a ', '') || b.name"
_QUALIFY_JOIN   = "LEFT JOIN bucket_groups g ON g.id = b.group_id"


def _own_bucket(conn, bkt_id, columns="b.id"):
    return conn.execute(
        f"""SELECT {columns} FROM buckets b
            JOIN accounts a ON a.id = b.acct_id
            WHERE b.id=? AND a.user_id=?""",
        (bkt_id, current_user_id()),
    ).fetchone()


def _own_tx(conn, tx_id, columns="t.id"):
    return conn.execute(
        f"""SELECT {columns} FROM transactions t
            JOIN buckets b ON b.id = t.bucket_id
            JOIN accounts a ON a.id = b.acct_id
            WHERE t.id=? AND a.user_id=?""",
        (tx_id, current_user_id()),
    ).fetchone()


def _own_split(conn, split_id, columns="s.id"):
    """A split the signed-in user owns. Splits hang off the user, like tags."""
    return conn.execute(
        f"SELECT {columns} FROM tx_splits s WHERE s.id=? AND s.user_id=?",
        (split_id, current_user_id()),
    ).fetchone()


def _own_batch(conn, batch_id, columns="rb.id"):
    """A refill batch the signed-in user owns. Hangs off the user, like a split."""
    return conn.execute(
        f"SELECT {columns} FROM refill_batches rb WHERE rb.id=? AND rb.user_id=?",
        (batch_id, current_user_id()),
    ).fetchone()


def _check_split_lines(conn, lines):
    """Validate submitted split legs → (prepared, acct_id, error).

    prepared is a list of (tx_id or None, bucket_id, amount, note).
    """
    if len(lines) < 2:
        return None, None, 'A split needs at least two lines.'
    owned = {
        r['id']: r for r in conn.execute(
            """SELECT b.id, b.name, b.archived, b.acct_id FROM buckets b
               JOIN accounts a ON a.id = b.acct_id WHERE a.user_id=?""",
            (current_user_id(),),
        ).fetchall()
    }
    prepared, acct_id = [], None
    for i, line in enumerate(lines, 1):
        bucket = owned.get(line.get('bucket_id'))
        amount = _fmt(line.get('amount', 0))
        if not bucket:
            return None, None, f'Line {i}: pick a bucket.'
        if bucket['archived']:
            return None, None, f'Line {i}: "{bucket["name"]}" is archived.'
        if amount == 0:
            return None, None, f'Line {i}: amount cannot be zero.'
        # Legs must share one account or the ledger line would be summing
        # money that never left the account the row is listed under.
        if acct_id is None:
            acct_id = bucket['acct_id']
        elif bucket['acct_id'] != acct_id:
            return None, None, 'Every line must be in the same account.'
        prepared.append((line.get('tx_id'), bucket['id'], amount,
                         (line.get('note') or '').strip()))
    return prepared, acct_id, None


def _check_split_overdraft(conn, prepared, exclude_ids):
    """Would this set of legs overdraw a bucket? Returns an error or None.

    The balance is read with the split's current legs excluded, so an edit is
    checked against what the bucket holds *without* the old allocation —
    otherwise moving money between two legs of the same split would look like
    spending it twice.
    """
    need = {}
    for _tx, bucket_id, amount, _note in prepared:
        need[bucket_id] = _fmt(need.get(bucket_id, 0) + amount)
    for bucket_id, amount in need.items():
        if amount >= 0:
            continue
        sql = ("SELECT COALESCE(SUM(amount),0) FROM transactions"
               " WHERE bucket_id=? AND deleted=0")
        args = [bucket_id]
        if exclude_ids:
            sql += f" AND id NOT IN ({','.join('?' * len(exclude_ids))})"
            args += list(exclude_ids)
        balance = _fmt(conn.execute(sql, args).fetchone()[0])
        if balance + amount < 0:
            name = conn.execute(
                "SELECT name FROM buckets WHERE id=?", (bucket_id,)
            ).fetchone()['name']
            return (f'"{name}" only holds ${balance:.2f} but ${-amount:.2f} is '
                    f'allocated to it — refill or reassign first.')
    return None


def _own_group(conn, group_id, columns="bg.id"):
    """A bucket group the signed-in user owns, via the account it belongs to."""
    return conn.execute(
        f"""SELECT {columns} FROM bucket_groups bg
            JOIN accounts a ON a.id = bg.acct_id
            WHERE bg.id=? AND a.user_id=?""",
        (group_id, current_user_id()),
    ).fetchone()


def _prune_group(conn, group_id):
    """Drop a group once its last bucket leaves.

    A group is only a name for a set of buckets, so an empty one has nothing
    left to mean — and keeping it would put a header row with no rows under it
    in the table. Nothing references a group but the buckets in it, so this
    moves no money and touches no ledger."""
    if not group_id:
        return False
    if conn.execute(
        "SELECT 1 FROM buckets WHERE group_id=? LIMIT 1", (group_id,)
    ).fetchone():
        return False
    conn.execute("DELETE FROM bucket_groups WHERE id=?", (group_id,))
    return True


def _resolve_group(conn, data, acct_id, current=None):
    """The group a create/update should file a bucket under.

    Accepts an existing `group_id`, or a `new_group` name to create one with —
    the inline "new group" path, so naming a group and joining it is a single
    request. A `group_id` key the client did not send at all means "leave it
    where it is", matching how the other bucket fields work; an explicit null
    takes the bucket out of its group. Returns (group_id, error)."""
    name = (data.get('new_group') or '').strip()
    if name:
        if len(name) > 100:
            return None, 'A group name is limited to 100 characters'
        # Re-use a group of that name in this account rather than making a
        # second one the user cannot tell apart in the dropdown.
        existing = conn.execute(
            "SELECT id FROM bucket_groups WHERE acct_id=? AND name=? COLLATE NOCASE",
            (acct_id, name),
        ).fetchone()
        if existing:
            return existing['id'], None
        cur = conn.execute(
            "INSERT INTO bucket_groups (name, acct_id) VALUES (?,?)", (name, acct_id))
        return cur.lastrowid, None

    if 'group_id' not in data:
        return current, None

    group_id = data.get('group_id') or None
    if group_id is None:
        return None, None
    row = _own_group(conn, group_id, "bg.acct_id")
    if not row:
        return None, 'Group not found'
    # A group belongs to one account; filing a bucket from another account
    # under it would put two accounts' money under one header row.
    if row['acct_id'] != acct_id:
        return None, 'That group belongs to a different account'
    return group_id, None


def _own_tag(conn, tag_id, columns="tg.id"):
    """A tag the signed-in user owns. Tags hang off the user, not an account,
    so this needs no join — the same tag marks transactions anywhere."""
    return conn.execute(
        f"SELECT {columns} FROM tags tg WHERE tg.id=? AND tg.user_id=?",
        (tag_id, current_user_id()),
    ).fetchone()


def _resolve_tag(conn, data, current=None):
    """The tag a create/update should file a transaction under.

    Accepts an existing `tag_id`, or a `new_tag` name to create one with — the
    inline "new tag" path, so naming a tag and applying it is a single request.
    A `tag_id` key the client did not send at all means "leave it where it is",
    matching how the other transaction fields work; an explicit null takes the
    tag off. Returns (tag_id, error)."""
    name = (data.get('new_tag') or '').strip()
    if name:
        if len(name) > 50:
            return None, 'A tag name is limited to 50 characters'
        # Re-use a tag of that name rather than making a second one the user
        # cannot tell apart in the dropdown.
        existing = conn.execute(
            "SELECT id FROM tags WHERE user_id=? AND name=? COLLATE NOCASE",
            (current_user_id(), name),
        ).fetchone()
        if existing:
            return existing['id'], None
        cur = conn.execute(
            "INSERT INTO tags (name, user_id) VALUES (?,?)",
            (name, current_user_id()),
        )
        return cur.lastrowid, None

    if 'tag_id' not in data:
        return current, None

    tag_id = data.get('tag_id') or None
    if tag_id is None:
        return None, None
    if not _own_tag(conn, tag_id):
        return None, 'Tag not found'
    return tag_id, None


def _prune_orphan_tags(conn):
    """Drop the user's tags that no transaction carries any more.

    A tag is only a name for a set of transactions, so one with none left has
    nothing to mean — and keeping it would leave a dead entry in every tag
    dropdown. A soft-deleted transaction still counts, so restoring one from
    the trash brings its tag back with it. Nothing but transactions reference a
    tag, so this moves no money and touches no ledger."""
    conn.execute(
        """DELETE FROM tags WHERE user_id=? AND NOT EXISTS (
               SELECT 1 FROM transactions t WHERE t.tag_id = tags.id)""",
        (current_user_id(),),
    )


# ---------------------------------------------------------------------------
# CSV export helpers
# ---------------------------------------------------------------------------
# An export is opened in Excel, which decides three things for us:
#
#   * A UTF-8 BOM, or Excel reads the file in a legacy codepage and a grouped
#     bucket name like "Auto › Gas" arrives mangled.
#   * Amounts as bare numbers — no symbol, no thousands separator — so a
#     column of them can be summed instead of arriving as text. Dates stay
#     ISO, which Excel parses whatever the machine's locale is.
#   * CRLF line endings, which csv's default dialect already writes.

def _csv_amount(value):
    return f"{_fmt(value):.2f}"


def _csv_filename(label):
    """A download named after what is in it, so a folder of exports from
    several accounts and buckets can still be told apart."""
    slug = re.sub(r'[^A-Za-z0-9]+', '-', label or '').strip('-').lower()
    return f"{slug or 'transactions'}-{date.today().isoformat()}.csv"


def _csv_response(header, rows, filename):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    writer.writerows(rows)
    resp = make_response('﻿' + output.getvalue())
    resp.headers['Content-Type'] = 'text/csv; charset=utf-8'
    resp.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


def _own_upcoming(conn, item_id, columns="u.id"):
    return conn.execute(
        f"""SELECT {columns} FROM upcoming_expenses u
            JOIN buckets b ON b.id = u.bucket_id
            JOIN accounts a ON a.id = b.acct_id
            WHERE u.id=? AND a.user_id=?""",
        (item_id, current_user_id()),
    ).fetchone()


def _account_balance(conn, acct_id):
    row = conn.execute(
        """SELECT COALESCE(SUM(t.amount), 0) AS bal
           FROM transactions t
           JOIN buckets b ON b.id = t.bucket_id
           WHERE b.acct_id = ? AND t.deleted=0""",
        (acct_id,),
    ).fetchone()
    return _fmt(row['bal'])


def _bucket_stats(conn, bucket_id):
    """Balance, refill MTD and opening balance for a bucket.

    Every bucket holds its own money, so these are always one bucket's own
    transactions — a group is a label and has no numbers to roll up."""
    first_of_month = date.today().replace(day=1).isoformat()

    balance = conn.execute(
        "SELECT COALESCE(SUM(amount),0) FROM transactions"
        " WHERE bucket_id=? AND deleted=0",
        (bucket_id,),
    ).fetchone()[0]

    refill_mtd = conn.execute(
        """SELECT COALESCE(SUM(amount),0) FROM transactions
           WHERE bucket_id=? AND amount>=0 AND tx_date>=? AND deleted=0""",
        (bucket_id, first_of_month),
    ).fetchone()[0]

    prev_balance = conn.execute(
        """SELECT COALESCE(SUM(amount),0) FROM transactions
           WHERE bucket_id=? AND tx_date<? AND deleted=0""",
        (bucket_id, first_of_month),
    ).fetchone()[0]

    return _fmt(balance), _fmt(refill_mtd), _fmt(prev_balance)


# ---------------------------------------------------------------------------
# Accounts API
# ---------------------------------------------------------------------------

@app.route('/api/accounts')
@login_required
def get_accounts():
    try:
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT id, name FROM accounts WHERE user_id=?"
                " ORDER BY sort_order, id",
                (current_user_id(),),
            ).fetchall()
            accounts = [
                {'id': r['id'], 'name': r['name'],
                 'balance': _account_balance(conn, r['id'])}
                for r in rows
            ]
        return jsonify(accounts)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/accounts', methods=['POST'])
@login_required
def create_account():
    name = (request.json.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Name is required'}), 400
    try:
        with db_conn() as conn:
            cur = conn.execute(
                "INSERT INTO accounts (name, user_id) VALUES (?,?)",
                (name, current_user_id()),
            )
            acct_id = cur.lastrowid
            # Every account needs a Settlement bucket — it funds all refills.
            conn.execute(
                "INSERT INTO buckets (name, budget, acct_id, refill_factor, is_settlement)"
                " VALUES ('Settlement', 0, ?, 1.0, 1)",
                (acct_id,),
            )
            conn.commit()
        return jsonify({'id': acct_id, 'name': name, 'balance': 0.0}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/accounts/<int:acct_id>', methods=['PUT'])
@login_required
def update_account(acct_id):
    name = (request.json.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Name is required'}), 400
    try:
        with db_conn() as conn:
            conn.execute(
                "UPDATE accounts SET name=? WHERE id=? AND user_id=?",
                (name, acct_id, current_user_id()),
            )
            conn.commit()
            balance = _account_balance(conn, acct_id)
        return jsonify({'id': acct_id, 'name': name, 'balance': balance})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/accounts/reorder', methods=['POST'])
@login_required
def reorder_accounts():
    """Store the dashboard's tile order.

    The client sends the full id list in its new order -- it already has every
    tile on screen, and a whole list is both simpler and safer than a sequence
    of swaps: a partial list could only ever mean a lost account, so it is
    rejected rather than guessed at. Ranks are renumbered 1..n, so the stored
    order never drifts no matter how often it is rearranged.
    """
    ids = (request.json or {}).get('ids')
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        return jsonify({'error': 'ids must be a list of account ids'}), 400
    try:
        with db_conn() as conn:
            owned = {
                r['id'] for r in conn.execute(
                    "SELECT id FROM accounts WHERE user_id=?", (current_user_id(),)
                ).fetchall()
            }
            if set(ids) != owned or len(ids) != len(owned):
                return jsonify({'error': 'ids must list each of your accounts once'}), 400
            conn.executemany(
                "UPDATE accounts SET sort_order=? WHERE id=? AND user_id=?",
                [(n, acct_id, current_user_id()) for n, acct_id in enumerate(ids, 1)],
            )
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/accounts/<int:acct_id>', methods=['DELETE'])
@login_required
def delete_account(acct_id):
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({'error': 'Account not found'}), 404
            # Every account is born with a Settlement bucket, so counting buckets
            # alone would make deletion impossible. What must be protected is real
            # content: any bucket the user made, or any transaction history.
            cnt = conn.execute(
                "SELECT COUNT(*) FROM buckets WHERE acct_id=? AND is_settlement=0",
                (acct_id,),
            ).fetchone()[0]
            if cnt > 0:
                return jsonify({'error': 'Cannot delete account with buckets'}), 400
            tx_cnt = conn.execute(
                """SELECT COUNT(*) FROM transactions t JOIN buckets b ON b.id=t.bucket_id
                   WHERE b.acct_id=?""",
                (acct_id,),
            ).fetchone()[0]
            if tx_cnt > 0:
                return jsonify({'error': 'Cannot delete account with transactions'}), 400
            # Only the empty Settlement bucket is left — it goes with the account.
            conn.execute("DELETE FROM buckets WHERE acct_id=?", (acct_id,))
            conn.execute(
                "DELETE FROM accounts WHERE id=? AND user_id=?",
                (acct_id, current_user_id()),
            )
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Buckets API
# ---------------------------------------------------------------------------

@app.route('/api/buckets')
@login_required
def get_buckets():
    acct_id = request.args.get('acct_id', type=int)
    include_archived = request.args.get('include_archived', type=int)
    if not acct_id:
        return jsonify([])
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify([])
            archived_filter = "" if include_archived else " AND b.archived=0"
            rows = conn.execute(
                """SELECT b.id, b.name, b.budget, b.acct_id, b.refill_factor,
                          b.auto_refill, b.refill_mode, b.is_settlement,
                          b.archived, b.group_id, bg.name AS group_name
                   FROM buckets b
                   LEFT JOIN bucket_groups bg ON bg.id = b.group_id
                   WHERE b.acct_id=?""" + archived_filter + """
                   -- Display order is the grouping: Settlement first, then each
                   -- group's buckets together under its name, then everything
                   -- ungrouped. The client renders a header row whenever the
                   -- group changes, so the ordering is what puts a group's
                   -- buckets side by side.
                   ORDER BY b.is_settlement DESC,
                            CASE WHEN b.group_id IS NULL THEN 1 ELSE 0 END,
                            bg.name COLLATE NOCASE,
                            b.name COLLATE NOCASE""",
                (acct_id,),
            ).fetchall()

            buckets = []
            for r in rows:
                balance, refill_mtd, prev_balance = _bucket_stats(conn, r['id'])
                mode = _refill_mode(r['refill_mode'])
                buckets.append({
                    'id': r['id'],
                    'name': r['name'],
                    'budget': _fmt(r['budget']),
                    'acct_id': r['acct_id'],
                    'refill_factor': _fmt(r['refill_factor']),
                    'refill_mode': mode,
                    # What a refill of this bucket would move. An ad-hoc bucket
                    # has no such number — the amount is typed at refill time —
                    # and null says that rather than implying $0.
                    'refill_amount': None if mode == 'adhoc'
                                     else _fmt(r['budget'] * r['refill_factor']),
                    'auto_refill': bool(r['auto_refill']),
                    'is_settlement': bool(r['is_settlement']),
                    'archived': bool(r['archived']),
                    # A group is a label: the id and name are all there is to
                    # say about it, because it holds nothing of its own.
                    'group_id': r['group_id'],
                    'group_name': r['group_name'],
                    'balance': balance,
                    'refill_mtd': refill_mtd,
                    'prev_balance': prev_balance,
                })
        return jsonify(buckets)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/bucket-groups')
@login_required
def get_bucket_groups():
    """The groups in an account, for the bucket modal's dropdown.

    `bucket_count` is there so the client can say what deleting one affects."""
    acct_id = request.args.get('acct_id', type=int)
    if not acct_id:
        return jsonify([])
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify([])
            rows = conn.execute(
                """SELECT bg.id, bg.name,
                          (SELECT COUNT(*) FROM buckets b
                           WHERE b.group_id = bg.id) AS bucket_count
                   FROM bucket_groups bg WHERE bg.acct_id=?
                   ORDER BY bg.name COLLATE NOCASE""",
                (acct_id,),
            ).fetchall()
        return jsonify([
            {'id': r['id'], 'name': r['name'], 'bucket_count': r['bucket_count']}
            for r in rows
        ])
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/bucket-groups', methods=['POST'])
@login_required
def create_bucket_group():
    data    = request.json or {}
    name    = (data.get('name') or '').strip()
    acct_id = data.get('acct_id')
    if not name or not acct_id:
        return jsonify({'error': 'Name and account are required'}), 400
    if len(name) > 100:
        return jsonify({'error': 'A group name is limited to 100 characters'}), 400
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({'error': 'Account not found'}), 404
            existing = conn.execute(
                "SELECT id FROM bucket_groups WHERE acct_id=? AND name=? COLLATE NOCASE",
                (acct_id, name),
            ).fetchone()
            if existing:
                return jsonify({'error': f'"{name}" already exists in this account'}), 400
            cur = conn.execute(
                "INSERT INTO bucket_groups (name, acct_id) VALUES (?,?)", (name, acct_id))
            conn.commit()
        return jsonify({'id': cur.lastrowid, 'name': name, 'bucket_count': 0}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/bucket-groups/<int:group_id>', methods=['PUT'])
@login_required
def rename_bucket_group(group_id):
    """A group's name is the only thing it has, so this is its only edit."""
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Name is required'}), 400
    if len(name) > 100:
        return jsonify({'error': 'A group name is limited to 100 characters'}), 400
    try:
        with db_conn() as conn:
            row = _own_group(conn, group_id, "bg.acct_id")
            if not row:
                return jsonify({'error': 'Group not found'}), 404
            clash = conn.execute(
                """SELECT id FROM bucket_groups
                   WHERE acct_id=? AND name=? COLLATE NOCASE AND id!=?""",
                (row['acct_id'], name, group_id),
            ).fetchone()
            if clash:
                return jsonify({'error': f'"{name}" already exists in this account'}), 400
            conn.execute("UPDATE bucket_groups SET name=? WHERE id=?", (name, group_id))
            conn.commit()
        return jsonify({'id': group_id, 'name': name})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/bucket-groups/<int:group_id>', methods=['DELETE'])
@login_required
def delete_bucket_group(group_id):
    """Ungroup, not delete: the buckets and their money stay exactly as they
    are and simply stop being displayed together."""
    try:
        with db_conn() as conn:
            if not _own_group(conn, group_id):
                return jsonify({'error': 'Group not found'}), 404
            freed = conn.execute(
                "SELECT COUNT(*) FROM buckets WHERE group_id=?", (group_id,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE buckets SET group_id=NULL WHERE group_id=?", (group_id,))
            conn.execute("DELETE FROM bucket_groups WHERE id=?", (group_id,))
            conn.commit()
        return jsonify({'ok': True, 'ungrouped': freed})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Tags API
# ---------------------------------------------------------------------------
# A tag is one label on a transaction — at most one, so the ledger never has to
# choose which of several to show, and filtering by one is an equality test.
# Tags are the user's, not an account's: a holiday or a house move is spent
# across accounts and buckets, and a tag that could not follow it there would
# not answer the question it exists for.
#
# There is no "create tag" route. A tag with no transaction on it has nothing
# to mean, so one is born naming it on a transaction (`new_tag`) and dies when
# its last transaction lets go of it (_prune_orphan_tags).

@app.route('/api/tags')
@login_required
def get_tags():
    """Every tag the signed-in user has, for the transaction modal's dropdown.

    Tags are the user's, not an account's, so the same one can be applied to a
    transaction in any account without being re-typed."""
    try:
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT id, name FROM tags WHERE user_id=?"
                " ORDER BY name COLLATE NOCASE",
                (current_user_id(),),
            ).fetchall()
        return jsonify([{'id': r['id'], 'name': r['name']} for r in rows])
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets', methods=['POST'])
@login_required
def create_bucket():
    data          = request.json
    name          = (data.get('name') or '').strip()
    budget        = _fmt(data.get('budget', 0))
    acct_id       = data.get('acct_id')
    refill_factor = _refill_factor(data.get('refill_factor'))
    auto_refill   = _auto_refill(data.get('auto_refill'))
    refill_mode   = _refill_mode(data.get('refill_mode'))
    if not name or not acct_id:
        return jsonify({'error': 'Name and account are required'}), 400
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({'error': 'Account not found'}), 404
            group_id, err = _resolve_group(conn, data, acct_id)
            if err:
                return jsonify({'error': err}), 400
            cur = conn.execute(
                "INSERT INTO buckets (name, budget, acct_id, refill_factor, auto_refill,"
                " refill_mode, group_id)"
                " VALUES (?,?,?,?,?,?,?)",
                (name, budget, acct_id, refill_factor, int(auto_refill),
                 refill_mode, group_id),
            )
            conn.commit()
            bkt_id = cur.lastrowid
            group_name = conn.execute(
                "SELECT name FROM bucket_groups WHERE id=?", (group_id,)
            ).fetchone() if group_id else None
        return jsonify({
            'id': bkt_id, 'name': name, 'budget': budget,
            'acct_id': acct_id, 'refill_factor': refill_factor,
            'auto_refill': auto_refill,
            'refill_mode': refill_mode,
            'group_id': group_id,
            'group_name': group_name['name'] if group_name else None,
            'refill_amount': None if refill_mode == 'adhoc'
                             else _fmt(budget * refill_factor),
            'balance': 0.0, 'refill_mtd': 0.0, 'prev_balance': 0.0,
        }), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>', methods=['PUT'])
@login_required
def update_bucket(bkt_id):
    data          = request.json
    name          = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Name is required'}), 400
    try:
        with db_conn() as conn:
            current = _own_bucket(
                conn, bkt_id,
                "b.auto_refill, b.acct_id, b.group_id, b.is_settlement,"
                " b.refill_factor, b.budget, b.refill_mode")
            if not current:
                return jsonify({'error': 'Bucket not found'}), 404
            auto_refill = _auto_refill(
                data.get('auto_refill'), default=bool(current['auto_refill']))
            refill_factor = _refill_factor(
                data.get('refill_factor'), default=current['refill_factor'])
            refill_mode = _refill_mode(
                data.get('refill_mode'), default=current['refill_mode'])
            # A field the client did not send is a field it is not changing.
            budget = (_fmt(data['budget']) if data.get('budget') is not None
                      else _fmt(current['budget']))

            was_group = current['group_id']
            group_id, err = _resolve_group(
                conn, data, current['acct_id'], current=was_group)
            if err:
                return jsonify({'error': err}), 400
            # Settlement funds every refill and is not part of any group's
            # story; grouping it would file the account's source of money under
            # a heading next to the buckets it fills.
            if group_id and current['is_settlement']:
                return jsonify({'error': 'Settlement cannot be put in a group'}), 400

            conn.execute(
                "UPDATE buckets SET name=?, budget=?, refill_factor=?, auto_refill=?,"
                " refill_mode=?, group_id=? WHERE id=?",
                (name, budget, refill_factor, int(auto_refill), refill_mode,
                 group_id, bkt_id),
            )
            # Leaving a group may have emptied it, and an empty group is just a
            # header row with nothing under it.
            pruned = _prune_group(conn, was_group) if was_group != group_id else False
            conn.commit()
            row = conn.execute(
                "SELECT acct_id FROM buckets WHERE id=?", (bkt_id,)
            ).fetchone()
            balance, refill_mtd, prev_balance = _bucket_stats(conn, bkt_id)
            group_name = conn.execute(
                "SELECT name FROM bucket_groups WHERE id=?", (group_id,)
            ).fetchone() if group_id else None
        return jsonify({
            'id': bkt_id, 'name': name, 'budget': budget,
            'refill_factor': refill_factor, 'auto_refill': auto_refill,
            'refill_mode': refill_mode,
            'acct_id': row['acct_id'],
            'group_id': group_id,
            'group_name': group_name['name'] if group_name else None,
            'group_pruned': pruned,
            'balance': balance, 'refill_mtd': refill_mtd, 'prev_balance': prev_balance,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>', methods=['DELETE'])
@login_required
def delete_bucket(bkt_id):
    try:
        with db_conn() as conn:
            if not _own_bucket(conn, bkt_id):
                return jsonify({'error': 'Bucket not found'}), 404
            cnt = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE bucket_id=?", (bkt_id,)
            ).fetchone()[0]
            if cnt > 0:
                return jsonify({'error': 'Cannot delete bucket with transactions'}), 400
            group_id = conn.execute(
                "SELECT group_id FROM buckets WHERE id=?", (bkt_id,)).fetchone()[0]
            conn.execute("DELETE FROM buckets WHERE id=?", (bkt_id,))
            _prune_group(conn, group_id)
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>/archive', methods=['POST'])
@login_required
def archive_bucket(bkt_id):
    try:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT b.id, b.is_settlement FROM buckets b
                   JOIN accounts a ON a.id = b.acct_id
                   WHERE b.id=? AND a.user_id=?""",
                (bkt_id, current_user_id()),
            ).fetchone()
            if not row:
                return jsonify({'error': 'Bucket not found'}), 404
            if row['is_settlement']:
                return jsonify({'error': 'The Settlement bucket cannot be archived'}), 400
            balance = _fmt(conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM transactions"
                " WHERE bucket_id=? AND deleted=0",
                (bkt_id,),
            ).fetchone()[0])
            if balance != 0:
                return jsonify({'error': f'Empty the bucket before archiving (balance ${balance:.2f})'}), 400
            # Membership survives archiving, so unarchiving puts the bucket back
            # where it was. But a group with no unarchived buckets left would be
            # a header row with nothing under it, so it is pruned.
            group_id = conn.execute(
                "SELECT group_id FROM buckets WHERE id=?", (bkt_id,)).fetchone()[0]
            conn.execute("UPDATE buckets SET archived=1 WHERE id=?", (bkt_id,))
            if group_id and not conn.execute(
                "SELECT 1 FROM buckets WHERE group_id=? AND archived=0 LIMIT 1",
                (group_id,),
            ).fetchone():
                conn.execute(
                    "UPDATE buckets SET group_id=NULL WHERE group_id=?", (group_id,))
                conn.execute("DELETE FROM bucket_groups WHERE id=?", (group_id,))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>/unarchive', methods=['POST'])
@login_required
def unarchive_bucket(bkt_id):
    try:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT b.id FROM buckets b
                   JOIN accounts a ON a.id = b.acct_id
                   WHERE b.id=? AND a.user_id=?""",
                (bkt_id, current_user_id()),
            ).fetchone()
            if not row:
                return jsonify({'error': 'Bucket not found'}), 404
            conn.execute(
                "UPDATE buckets SET archived=0 WHERE id=?", (bkt_id,))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>/transactions')
@login_required
def get_bucket_transactions(bkt_id):
    try:
        with db_conn() as conn:
            bucket = conn.execute(
                f"""SELECT b.id, {_QUALIFIED_NAME} AS name, b.budget,
                           b.refill_factor, b.auto_refill, b.is_settlement,
                           b.refill_mode, b.group_id, g.name AS group_name
                    FROM buckets b
                    JOIN accounts a ON a.id = b.acct_id
                    {_QUALIFY_JOIN}
                    WHERE b.id=? AND a.user_id=?""",
                (bkt_id, current_user_id()),
            ).fetchone()
            if not bucket:
                return jsonify({'error': 'Bucket not found'}), 404

            # Every row carries its tag, and the whole ledger comes back
            # unfiltered: the stats above it and the running balance on each
            # row are the bucket's own money and must count every transaction.
            # Filtering by tag only decides which of these rows are listed, so
            # the client does it on what it already has.
            rows = conn.execute(
                """SELECT t.id, t.tx_date, t.amount, t.note, t.posted,
                          t.linked_tx_id, t.tag_id, t.split_id, t.batch_id,
                          tg.name AS tag
                   FROM transactions t
                   LEFT JOIN tags tg ON tg.id = t.tag_id
                   WHERE t.bucket_id=? AND t.deleted=0
                   ORDER BY t.tx_date ASC, t.sort_order ASC, t.id ASC""",
                (bkt_id,),
            ).fetchall()

            running = 0.0
            transactions = []
            for r in rows:
                running = round(running + _fmt(r['amount']), 2)
                transactions.append({
                    'id':           r['id'],
                    # A bucket sees only its own line of a split, so the row
                    # needs to say which purchase it came from — editing it has
                    # to go to the split, where the lines still add up.
                    'split_id':     r['split_id'],
                    # Likewise for a refill: the bucket shows its own credit,
                    # and the badge says it was one bucket of a run.
                    'batch_id':     r['batch_id'],
                    'tx_date':      r['tx_date'],
                    'amount':       _fmt(r['amount']),
                    'note':         r['note'] or '',
                    'posted':       bool(r['posted']),
                    'running':      running,
                    'linked_tx_id': r['linked_tx_id'],
                    'tag_id':       r['tag_id'],
                    'tag':          r['tag'],
                })

        return jsonify({
            'bucket': {
                'id':            bucket['id'],
                'name':          bucket['name'],
                'budget':        _fmt(bucket['budget']),
                'refill_factor': _fmt(bucket['refill_factor']),
                'auto_refill':   bool(bucket['auto_refill']),
                'refill_mode':   _refill_mode(bucket['refill_mode']),
                'group_id':      bucket['group_id'],
                'group_name':    bucket['group_name'],
                'balance':       running,
                'is_settlement': bool(bucket['is_settlement']),
            },
            'transactions': transactions,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>/refill', methods=['POST'])
@login_required
def refill_bucket(bkt_id):
    data    = request.get_json(silent=True) or {}
    tx_date = _tx_date(data.get('tx_date'))
    # An explicit amount, for a bucket with no fixed one to compute. Absent
    # means "use budget x refill factor", which is the one-click path and is
    # only meaningful for a bucket refilled on a schedule.
    typed   = data.get('amount')
    try:
        with db_conn() as conn:
            row = _own_bucket(
                conn, bkt_id,
                "b.budget, b.refill_factor, b.acct_id, b.archived, b.refill_mode")
            if not row:
                return jsonify({'error': 'Bucket not found'}), 404
            if row['archived']:
                return jsonify({'error': 'Cannot refill an archived bucket'}), 400
            settlement = conn.execute(
                "SELECT id FROM buckets WHERE acct_id=? AND is_settlement=1", (row['acct_id'],)
            ).fetchone()

            if typed is None:
                # An ad-hoc bucket has no fixed amount to fall back on, so
                # there is nothing to compute here. Refusing beats quietly
                # moving budget x factor — a number the user never set and
                # which, for an ad-hoc bucket, is left over at best.
                if _refill_mode(row['refill_mode']) == 'adhoc':
                    return jsonify({
                        'error': 'This bucket is refilled ad hoc — send the amount'
                                 ' to move'}), 400
                amount = _fmt(row['budget'] * row['refill_factor'])
            else:
                amount = _fmt(typed)
                if amount < 0:
                    return jsonify({'error': 'A refill amount cannot be negative'}), 400
            if amount <= 0:
                return jsonify({'error': 'Nothing to refill — the amount is $0.00'
                                if typed is not None else
                                'Nothing to refill — budget x refill factor is $0.00'}), 400
            if settlement:
                s_balance = _fmt(conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE bucket_id=? AND deleted=0",
                    (settlement['id'],)
                ).fetchone()[0])
                if s_balance - amount < 0:
                    return jsonify({'error': f'Insufficient Settlement balance (${s_balance:.2f}) to refill ${amount:.2f}'}), 400
            conn.execute(
                "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,0)",
                (tx_date, bkt_id, amount, 'Refill'),
            )
            if settlement:
                conn.execute(
                    "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,0)",
                    (tx_date, settlement['id'], -amount, 'Refill'),
                )
            conn.commit()
        return jsonify({'ok': True, 'amount': amount, 'count': 1})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/refill-all', methods=['POST'])
@login_required
def refill_all_buckets():
    acct_id = request.json.get('acct_id')
    if not acct_id:
        return jsonify({'error': 'acct_id required'}), 400
    tx_date = _tx_date(request.json.get('tx_date'))
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({'error': 'Account not found'}), 404
            settlement = conn.execute(
                "SELECT id FROM buckets WHERE acct_id=? AND is_settlement=1", (acct_id,)
            ).fetchone()
            buckets = conn.execute(
                """SELECT id, budget, refill_factor FROM buckets b
                   WHERE acct_id=? AND budget > 0 AND refill_factor > 0
                     AND is_settlement=0 AND archived=0
                     -- Grouping is only a label, so every bucket answers for
                     -- itself here: its own switch, its own mode.
                     AND b.auto_refill = 1
                     -- An ad-hoc bucket has no fixed amount for Refill All to
                     -- move, so it is skipped structurally rather than by the
                     -- auto_refill switch — which stays free to mean what it
                     -- means for scheduled buckets.
                     AND b.refill_mode = 'scheduled'""",
                (acct_id,)
            ).fetchall()
            total = _fmt(sum(_fmt(b['budget'] * b['refill_factor']) for b in buckets))
            if settlement and total > 0:
                s_balance = _fmt(conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE bucket_id=? AND deleted=0",
                    (settlement['id'],)
                ).fetchone()[0])
                if s_balance - total < 0:
                    return jsonify({'error': f'Insufficient Settlement balance (${s_balance:.2f}) to refill ${total:.2f}'}), 400
            # One run of Refill All is one thing the user asked for, so the
            # ledger shows it as one line. The credits are tied to a batch and
            # folded under it; below two buckets there is nothing to fold, so
            # no batch is made and the rows stay exactly as they always were.
            batch_id = None
            if len(buckets) > 1:
                batch_id = conn.execute(
                    "INSERT INTO refill_batches (user_id, acct_id, tx_date)"
                    " VALUES (?,?,?)",
                    (current_user_id(), acct_id, tx_date),
                ).lastrowid
            count = 0
            for b in buckets:
                amount = _fmt(b['budget'] * b['refill_factor'])
                conn.execute(
                    "INSERT INTO transactions (tx_date, bucket_id, amount, note,"
                    " posted, batch_id) VALUES (?,?,?,?,0,?)",
                    (tx_date, b['id'], amount, 'Refill', batch_id),
                )
                count += 1
            if settlement and total > 0:
                settle_id = conn.execute(
                    "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,0)",
                    (tx_date, settlement['id'], -total, 'Refill'),
                ).lastrowid
                # Held on the batch, not folded into it: the debit keeps its own
                # ledger line, but deleting the batch has to take it along or
                # Settlement would stay paying for buckets that no longer show
                # the money.
                if batch_id:
                    conn.execute(
                        "UPDATE refill_batches SET settle_tx_id=? WHERE id=?",
                        (settle_id, batch_id),
                    )
            conn.commit()
        return jsonify({'ok': True, 'count': count, 'batch_id': batch_id})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/reset', methods=['POST'])
@login_required
def reset_buckets():
    acct_id = request.json.get('acct_id')
    if not acct_id:
        return jsonify({'error': 'acct_id required'}), 400
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({'error': 'Account not found'}), 404
            settlement = conn.execute(
                "SELECT id FROM buckets WHERE acct_id=? AND is_settlement=1", (acct_id,)
            ).fetchone()
            if not settlement:
                return jsonify({'error': 'No Settlement bucket for this account'}), 400
            settlement_id = settlement['id']
            buckets = conn.execute(
                """SELECT id FROM buckets b WHERE acct_id=? AND is_settlement=0 AND archived=0""",
                (acct_id,)
            ).fetchall()
            today = date.today().isoformat()
            swept = 0.0
            for b in buckets:
                balance = conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE bucket_id=? AND deleted=0",
                    (b['id'],),
                ).fetchone()[0]
                if balance > 0:
                    conn.execute(
                        "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted)"
                        " VALUES (?,?,?,?,0)",
                        (today, b['id'], -balance, 'Reset'),
                    )
                    swept += balance
            if swept != 0:
                conn.execute(
                    "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted)"
                    " VALUES (?,?,?,?,0)",
                    (today, settlement_id, _fmt(swept), 'Reset sweep'),
                )
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transfers', methods=['POST'])
@login_required
def transfer():
    data    = request.json
    from_id = data.get('from_bucket_id')
    to_id   = data.get('to_bucket_id')
    amount  = _fmt(data.get('amount', 0))
    note    = (data.get('note') or '').strip()
    tx_date = (data.get('tx_date') or '').strip() or date.today().isoformat()
    if not from_id or not to_id or amount <= 0:
        return jsonify({'error': 'from_bucket_id, to_bucket_id, and positive amount required'}), 400
    if from_id == to_id:
        return jsonify({'error': 'Cannot transfer to the same bucket'}), 400
    try:
        with db_conn() as conn:
            if not _own_bucket(conn, from_id) or not _own_bucket(conn, to_id):
                return jsonify({'error': 'Bucket not found'}), 404
            archived = conn.execute(
                "SELECT COUNT(*) FROM buckets WHERE id IN (?,?) AND archived=1", (from_id, to_id)
            ).fetchone()[0]
            if archived:
                return jsonify({'error': 'Cannot transfer to or from an archived bucket'}), 400
            from_balance = _fmt(conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE bucket_id=? AND deleted=0", (from_id,)
            ).fetchone()[0])
            if from_balance - amount < 0:
                return jsonify({'error': f'Insufficient balance (${from_balance:.2f}) — overdraft not allowed'}), 400
            cur1 = conn.execute(
                "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,1)",
                (tx_date, from_id, -amount, note or f'Transfer to bucket #{to_id}'),
            )
            id1 = cur1.lastrowid
            cur2 = conn.execute(
                "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,1)",
                (tx_date, to_id, amount, note or f'Transfer from bucket #{from_id}'),
            )
            id2 = cur2.lastrowid
            conn.execute("UPDATE transactions SET linked_tx_id=? WHERE id=?", (id2, id1))
            conn.execute("UPDATE transactions SET linked_tx_id=? WHERE id=?", (id1, id2))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/account-transfers', methods=['POST'])
@login_required
def account_transfer():
    data      = request.json
    from_acct = data.get('from_acct_id')
    to_acct   = data.get('to_acct_id')
    amount    = _fmt(data.get('amount', 0))
    note      = (data.get('note') or '').strip()
    tx_date   = (data.get('tx_date') or '').strip() or date.today().isoformat()
    if not from_acct or not to_acct or amount <= 0:
        return jsonify({'error': 'from_acct_id, to_acct_id, and positive amount required'}), 400
    if from_acct == to_acct:
        return jsonify({'error': 'Cannot transfer to the same account'}), 400
    try:
        with db_conn() as conn:
            # Resolve the Settlement bucket for each account, verifying ownership.
            def settlement_for(acct_id):
                return conn.execute(
                    """SELECT b.id FROM buckets b
                       JOIN accounts a ON a.id = b.acct_id
                       WHERE b.acct_id=? AND b.is_settlement=1 AND a.user_id=?""",
                    (acct_id, current_user_id()),
                ).fetchone()

            from_row = settlement_for(from_acct)
            to_row   = settlement_for(to_acct)
            if not from_row or not to_row:
                return jsonify({'error': 'Account not found'}), 404
            from_settlement = from_row['id']
            to_settlement   = to_row['id']

            from_balance = _fmt(conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE bucket_id=? AND deleted=0",
                (from_settlement,),
            ).fetchone()[0])
            if from_balance - amount < 0:
                return jsonify({'error': f'Insufficient Settlement balance (${from_balance:.2f}) — overdraft not allowed'}), 400

            cur1 = conn.execute(
                "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,1)",
                (tx_date, from_settlement, -amount, note or f'Transfer to account #{to_acct}'),
            )
            id1 = cur1.lastrowid
            cur2 = conn.execute(
                "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,1)",
                (tx_date, to_settlement, amount, note or f'Transfer from account #{from_acct}'),
            )
            id2 = cur2.lastrowid
            conn.execute("UPDATE transactions SET linked_tx_id=? WHERE id=?", (id2, id1))
            conn.execute("UPDATE transactions SET linked_tx_id=? WHERE id=?", (id1, id2))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Upcoming Expenses API
# ---------------------------------------------------------------------------

@app.route('/api/buckets/<int:bkt_id>/upcoming')
@login_required
def get_upcoming(bkt_id):
    try:
        with db_conn() as conn:
            bucket = conn.execute(
                """SELECT b.id FROM buckets b
                   JOIN accounts a ON a.id = b.acct_id
                   WHERE b.id=? AND a.user_id=?""",
                (bkt_id, current_user_id()),
            ).fetchone()
            if not bucket:
                return jsonify({'error': 'Bucket not found'}), 404
            rows = conn.execute(
                """SELECT id, description, amount, due_date, notes
                   FROM upcoming_expenses WHERE bucket_id=?
                   ORDER BY due_date ASC, id ASC""",
                (bkt_id,),
            ).fetchall()
            items = [
                {
                    'id':          r['id'],
                    'description': r['description'],
                    'amount':      _fmt(r['amount']),
                    'due_date':    r['due_date'] or '',
                    'notes':       r['notes'] or '',
                }
                for r in rows
            ]
        return jsonify(items)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>/upcoming', methods=['POST'])
@login_required
def create_upcoming(bkt_id):
    data        = request.json
    description = (data.get('description') or '').strip()
    amount      = _fmt(data.get('amount', 0))
    due_date    = (data.get('due_date') or '').strip()
    notes       = (data.get('notes') or '').strip()
    if not description:
        return jsonify({'error': 'Description is required'}), 400
    try:
        with db_conn() as conn:
            if not _own_bucket(conn, bkt_id):
                return jsonify({'error': 'Bucket not found'}), 404
            cur = conn.execute(
                "INSERT INTO upcoming_expenses (bucket_id, description, amount, due_date, notes) VALUES (?,?,?,?,?)",
                (bkt_id, description, amount, due_date, notes),
            )
            conn.commit()
            item_id = cur.lastrowid
        return jsonify({
            'id': item_id, 'description': description, 'amount': amount,
            'due_date': due_date, 'notes': notes,
        }), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/upcoming/<int:item_id>', methods=['PUT'])
@login_required
def update_upcoming(item_id):
    data        = request.json
    description = (data.get('description') or '').strip()
    amount      = _fmt(data.get('amount', 0))
    due_date    = (data.get('due_date') or '').strip()
    notes       = (data.get('notes') or '').strip()
    if not description:
        return jsonify({'error': 'Description is required'}), 400
    try:
        with db_conn() as conn:
            if not _own_upcoming(conn, item_id):
                return jsonify({'error': 'Item not found'}), 404
            conn.execute(
                "UPDATE upcoming_expenses SET description=?, amount=?, due_date=?, notes=? WHERE id=?",
                (description, amount, due_date, notes, item_id),
            )
            conn.commit()
        return jsonify({
            'id': item_id, 'description': description, 'amount': amount,
            'due_date': due_date, 'notes': notes,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/upcoming/<int:item_id>', methods=['DELETE'])
@login_required
def delete_upcoming(item_id):
    try:
        with db_conn() as conn:
            if not _own_upcoming(conn, item_id):
                return jsonify({'error': 'Item not found'}), 404
            conn.execute("DELETE FROM upcoming_expenses WHERE id=?", (item_id,))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Transactions API
# ---------------------------------------------------------------------------

@app.route('/api/transactions')
@login_required
def get_transactions():
    acct_id  = request.args.get('acct_id', type=int)
    page     = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 25, type=int)

    if not acct_id:
        return jsonify({'transactions': [], 'total': 0, 'page': 1, 'pages': 0})

    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({'transactions': [], 'total': 0, 'pending': 0,
                                'page': 1, 'pages': 0})

            # The ledger lists one line per purchase, not per transaction. A
            # split — a bill paid as one amount but filed across several
            # buckets — collapses to the single figure that left the account,
            # the way the bank statement shows it; its legs are fetched
            # separately when the row is expanded. A refill batch collapses the
            # same way: the user asked to refill once, so the per-bucket
            # credits fold back into the one line they asked for. An ordinary
            # transaction, the normal case, is a group of one and renders
            # exactly as before.
            #
            # The grouping has to happen in SQL and not in the browser because
            # the page is cut with LIMIT/OFFSET: collapsing rows after they
            # arrive would make every page a different length and leave
            # "Showing 20 of 200" lying.
            #
            # The balance shown against a row is the account's balance as of
            # that transaction, which is a running total over the ledger in
            # date order — so the window function works it out once, in the
            # order the rows are booked, and the page is taken from that. For a
            # split, the balance that matters is the one after its *last* leg,
            # which is what the bank shows once the whole bill has cleared;
            # rn=1 picks it out.
            ledger_cte = """
                WITH ledger AS (
                    SELECT t.id, t.tx_date, t.bucket_id, t.amount, t.note,
                           t.posted, t.linked_tx_id, t.tag_id, t.sort_order,
                           t.split_id, t.batch_id,
                           COALESCE('s' || t.split_id, 'r' || t.batch_id,
                                    't' || t.id) AS group_key,
                           SUM(t.amount) OVER (
                             ORDER BY t.tx_date, t.sort_order, t.id
                           ) AS running
                      FROM transactions t
                      JOIN buckets ab ON ab.id = t.bucket_id
                     WHERE ab.acct_id = ? AND t.deleted = 0
                )
            """
            params = [acct_id]

            total = conn.execute(
                ledger_cte
                + " SELECT COUNT(*) FROM (SELECT 1 FROM ledger GROUP BY group_key)",
                params,
            ).fetchone()[0]
            # Drives the "Post All" button: it labels itself with this and
            # stays hidden once the ledger is fully posted. Counted in
            # transactions rather than groups, because that is what it posts.
            pending = conn.execute(
                ledger_cte + " SELECT COUNT(*) FROM ledger WHERE posted = 0",
                params,
            ).fetchone()[0]
            offset = (page - 1) * per_page
            rows   = conn.execute(
                ledger_cte + f"""
                , ranked AS (
                    SELECT *, ROW_NUMBER() OVER (
                               PARTITION BY group_key
                               ORDER BY tx_date DESC, sort_order DESC, id DESC
                             ) AS rn
                      FROM ledger
                ), grouped AS (
                    SELECT group_key,
                           MAX(tx_date)                          AS tx_date,
                           SUM(amount)                           AS amount,
                           COUNT(*)                              AS legs,
                           MIN(posted)                           AS all_posted,
                           MAX(posted)                           AS any_posted,
                           MAX(split_id)                         AS split_id,
                           MAX(batch_id)                         AS batch_id,
                           MAX(sort_order)                       AS sort_order,
                           MAX(CASE WHEN rn=1 THEN running      END) AS running,
                           MAX(CASE WHEN rn=1 THEN id           END) AS anchor_id,
                           MAX(CASE WHEN rn=1 THEN bucket_id    END) AS bucket_id,
                           MAX(CASE WHEN rn=1 THEN note         END) AS note,
                           MAX(CASE WHEN rn=1 THEN tag_id       END) AS tag_id,
                           MAX(CASE WHEN rn=1 THEN linked_tx_id END) AS linked_tx_id
                      FROM ranked
                     GROUP BY group_key
                     ORDER BY tx_date DESC, sort_order DESC, anchor_id DESC
                     LIMIT ? OFFSET ?
                )
                SELECT gr.*, {_QUALIFIED_NAME} AS bucket, tg.name AS tag,
                       s.vendor AS vendor, s.total AS split_total
                  FROM grouped gr
                  LEFT JOIN buckets b ON b.id = gr.bucket_id
                  """ + _QUALIFY_JOIN + """
                  LEFT JOIN tags tg ON tg.id = gr.tag_id
                  LEFT JOIN tx_splits s ON s.id = gr.split_id
                 ORDER BY gr.tx_date DESC, gr.sort_order DESC, gr.anchor_id DESC
                """,
                params + [per_page, offset],
            ).fetchall()

            transactions = []
            for r in rows:
                legs = r['legs']
                amount = _fmt(r['amount'])
                tx = {
                    'id':           r['anchor_id'],
                    'tx_date':      r['tx_date'],
                    'bucket':       r['bucket'],
                    'bucket_id':    r['bucket_id'],
                    'amount':       amount,
                    'note':         r['note'] or '',
                    'posted':       bool(r['all_posted']),
                    'linked_tx_id': r['linked_tx_id'],
                    'tag_id':       r['tag_id'],
                    'tag':          r['tag'],
                    'balance':      _fmt(r['running']),
                }
                if r['split_id']:
                    # The vendor replaces the leading leg's note, and the leg
                    # count replaces its bucket, because neither stands for the
                    # purchase as a whole.
                    tx.update({
                        'split_id':    r['split_id'],
                        'legs':        legs,
                        'vendor':      r['vendor'] or '',
                        'note':        r['vendor'] or (r['note'] or ''),
                        'part_posted': bool(r['any_posted']) and not bool(r['all_posted']),
                    })
                    # Can't happen while every write checks it, so surface it
                    # rather than quietly showing a figure that isn't the bill.
                    declared = _fmt(r['split_total'])
                    if declared != amount:
                        tx['total_mismatch'] = declared
                elif r['batch_id'] and legs > 1:
                    # What the run moved is the sum of its legs — there is no
                    # declared total it could disagree with — and the bucket it
                    # fell in belongs to the leading leg, not to the run, so the
                    # leg count stands in for it.
                    tx.update({
                        'batch_id':    r['batch_id'],
                        'legs':        legs,
                        'part_posted': bool(r['any_posted']) and not bool(r['all_posted']),
                    })
                transactions.append(tx)

        pages = max(1, (total + per_page - 1) // per_page)
        return jsonify({
            'transactions': transactions,
            'total': total,
            'pending': pending,
            'page': page,
            'pages': pages,
            'per_page': per_page,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions', methods=['POST'])
@login_required
def create_transaction():
    data      = request.json
    tx_date   = (data.get('tx_date') or date.today().isoformat()).strip()
    bucket_id = data.get('bucket_id')
    amount    = _fmt(data.get('amount', 0))
    note      = (data.get('note') or '').strip()
    if not bucket_id:
        return jsonify({'error': 'bucket_id is required'}), 400
    try:
        with db_conn() as conn:
            if amount == 0:
                return jsonify({'error': 'Amount cannot be zero.'}), 400
            bucket = _own_bucket(conn, bucket_id, "b.name, b.archived")
            if not bucket:
                return jsonify({'error': 'Bucket not found'}), 404
            if bucket['archived']:
                return jsonify({'error': 'Cannot add a transaction to an archived bucket'}), 400
            if amount < 0:
                balance = _fmt(conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE bucket_id=? AND deleted=0", (bucket_id,)
                ).fetchone()[0])
                if balance + amount < 0:
                    return jsonify({'error': f'Insufficient balance (${balance:.2f}) — overdraft not allowed'}), 400
            tag_id, tag_err = _resolve_tag(conn, data)
            if tag_err:
                return jsonify({'error': tag_err}), 400
            cur = conn.execute(
                "INSERT INTO transactions (tx_date, bucket_id, amount, note,"
                " posted, tag_id) VALUES (?,?,?,?,0,?)",
                (tx_date, bucket_id, amount, note, tag_id),
            )
            conn.commit()
            tx_id  = cur.lastrowid
        return jsonify({
            'id': tx_id, 'tx_date': tx_date, 'bucket_id': bucket_id,
            'bucket': bucket['name'],
            'amount': amount, 'note': note, 'posted': False,
            'tag_id': tag_id,
        }), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>', methods=['PUT'])
@login_required
def update_transaction(tx_id):
    data      = request.json
    tx_date   = (data.get('tx_date') or date.today().isoformat()).strip()
    bucket_id = data.get('bucket_id')
    amount    = _fmt(data.get('amount', 0))
    note      = (data.get('note') or '').strip()
    try:
        with db_conn() as conn:
            if amount == 0:
                return jsonify({'error': 'Amount cannot be zero.'}), 400
            existing = _own_tx(conn, tx_id, "t.tag_id, t.split_id, t.amount, t.tx_date")
            if not existing:
                return jsonify({'error': 'Transaction not found'}), 404
            # A leg's note, bucket and tag are its own business, but its amount
            # and date are the split's: let either move here and the legs would
            # stop adding up to the bill, or drift onto another day and be
            # listed apart from the rest.
            if existing['split_id'] and (amount != _fmt(existing['amount'])
                                         or tx_date != existing['tx_date']):
                return jsonify({
                    'error': 'This is one line of a split — change its amount or '
                             'date in the split editor, so the lines keep adding '
                             'up to the bill.'
                }), 400
            bucket = _own_bucket(conn, bucket_id, "b.name, b.archived")
            if not bucket:
                return jsonify({'error': 'Bucket not found'}), 404
            if bucket['archived']:
                return jsonify({'error': 'Cannot add a transaction to an archived bucket'}), 400
            if amount < 0:
                balance = _fmt(conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM transactions WHERE bucket_id=? AND id!=? AND deleted=0",
                    (bucket_id, tx_id)
                ).fetchone()[0])
                if balance + amount < 0:
                    return jsonify({'error': f'Insufficient balance (${balance:.2f}) — overdraft not allowed'}), 400
            tag_id, tag_err = _resolve_tag(conn, data, existing['tag_id'])
            if tag_err:
                return jsonify({'error': tag_err}), 400
            conn.execute(
                "UPDATE transactions SET tx_date=?, bucket_id=?, amount=?,"
                " note=?, tag_id=? WHERE id=?",
                (tx_date, bucket_id, amount, note, tag_id, tx_id),
            )
            # The transaction this edit moved off a tag may have been its last.
            if existing['tag_id'] and existing['tag_id'] != tag_id:
                _prune_orphan_tags(conn)
            conn.commit()
        return jsonify({
            'id': tx_id, 'tx_date': tx_date, 'bucket_id': bucket_id,
            'bucket': bucket['name'],
            'amount': amount, 'note': note, 'tag_id': tag_id,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>', methods=['DELETE'])
@login_required
def delete_transaction(tx_id):
    try:
        with db_conn() as conn:
            row = _own_tx(conn, tx_id, "t.linked_tx_id, t.split_id, t.batch_id")
            if not row:
                return jsonify({'error': 'Transaction not found'}), 404
            # Dropping one leg on its own would leave the others adding up to
            # less than the bill, so the ledger line would stop matching the
            # bank. Both ways out of that go through the split.
            if row['split_id']:
                return jsonify({
                    'error': 'This is one line of a split — remove the line in the '
                             'split editor, or unsplit the transaction first.'
                }), 400
            linked_id = row['linked_tx_id']
            if linked_id:
                conn.execute("UPDATE transactions SET deleted=1 WHERE id IN (?,?)", (tx_id, linked_id))
            else:
                conn.execute("UPDATE transactions SET deleted=1 WHERE id=?", (tx_id,))
            # A refill leg, unlike a split line, goes on its own: the run it
            # belonged to has no total to stop adding up, it just moved less.
            # Deleting the last one leaves nothing for the batch to label, so
            # the batch goes with it.
            if row['batch_id'] and not conn.execute(
                "SELECT 1 FROM transactions WHERE batch_id=? AND deleted=0 LIMIT 1",
                (row['batch_id'],),
            ).fetchone():
                # Including the rows already in the trash: restoring one must
                # bring back an ordinary refill, not a leg of a run that no
                # longer exists for the expander to fetch.
                conn.execute("UPDATE transactions SET batch_id=NULL WHERE batch_id=?",
                             (row['batch_id'],))
                conn.execute("DELETE FROM refill_batches WHERE id=?",
                             (row['batch_id'],))
            conn.commit()
        return jsonify({'ok': True, 'deleted_linked': bool(linked_id)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/deleted')
@login_required
def get_deleted_transactions():
    acct_id = request.args.get('acct_id', type=int)
    if not acct_id:
        return jsonify([])
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify([])
            rows = conn.execute(
                f"""SELECT t.id, t.tx_date, {_QUALIFIED_NAME} AS bucket, t.bucket_id,
                           t.amount, t.note, t.posted, t.linked_tx_id
                    FROM transactions t
                    JOIN buckets b ON b.id = t.bucket_id
                    {_QUALIFY_JOIN}
                    WHERE b.acct_id = ? AND t.deleted=1
                   ORDER BY t.tx_date DESC, t.sort_order DESC, t.id DESC""",
                (acct_id,),
            ).fetchall()
            transactions = [
                {
                    'id':           r['id'],
                    'tx_date':      r['tx_date'],
                    'bucket':       r['bucket'],
                    'bucket_id':    r['bucket_id'],
                    'amount':       _fmt(r['amount']),
                    'note':         r['note'] or '',
                    'posted':       bool(r['posted']),
                    'linked_tx_id': r['linked_tx_id'],
                }
                for r in rows
            ]
        return jsonify(transactions)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/deleted', methods=['DELETE'])
@login_required
def purge_deleted_transactions():
    acct_id = request.args.get('acct_id', type=int)
    if not acct_id:
        return jsonify({'error': 'acct_id required'}), 400
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({'error': 'Account not found'}), 404
            result = conn.execute(
                """DELETE FROM transactions
                   WHERE deleted=1 AND bucket_id IN (
                       SELECT id FROM buckets WHERE acct_id=?
                   )""",
                (acct_id,),
            )
            _prune_orphan_tags(conn)
            conn.commit()
        return jsonify({'ok': True, 'purged': result.rowcount})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>/restore', methods=['POST'])
@login_required
def restore_transaction(tx_id):
    try:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT t.linked_tx_id
                   FROM transactions t
                   JOIN buckets b ON b.id = t.bucket_id
                   JOIN accounts a ON a.id = b.acct_id
                   WHERE t.id=? AND a.user_id=? AND t.deleted=1""",
                (tx_id, current_user_id()),
            ).fetchone()
            if not row:
                return jsonify({'error': 'Transaction not found or not deleted'}), 404
            linked_id = row['linked_tx_id']
            if linked_id:
                conn.execute("UPDATE transactions SET deleted=0 WHERE id IN (?,?)", (tx_id, linked_id))
            else:
                conn.execute("UPDATE transactions SET deleted=0 WHERE id=?", (tx_id,))
            conn.commit()
        return jsonify({'ok': True, 'restored_linked': bool(linked_id)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/purge-batch', methods=['POST'])
@login_required
def purge_batch_transactions():
    ids = request.json.get('ids', [])
    if not ids:
        return jsonify({'ok': True, 'purged': 0})
    try:
        with db_conn() as conn:
            to_delete = set()
            for tx_id in ids:
                row = conn.execute(
                    """SELECT t.id, t.linked_tx_id
                       FROM transactions t
                       JOIN buckets b ON b.id = t.bucket_id
                       JOIN accounts a ON a.id = b.acct_id
                       WHERE t.id=? AND a.user_id=? AND t.deleted=1""",
                    (tx_id, current_user_id()),
                ).fetchone()
                if row:
                    to_delete.add(row['id'])
                    if row['linked_tx_id']:
                        to_delete.add(row['linked_tx_id'])
            if to_delete:
                placeholders = ','.join('?' * len(to_delete))
                conn.execute(f"DELETE FROM transactions WHERE id IN ({placeholders})", list(to_delete))
                _prune_orphan_tags(conn)
                conn.commit()
        return jsonify({'ok': True, 'purged': len(to_delete)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>/purge', methods=['DELETE'])
@login_required
def purge_transaction(tx_id):
    try:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT t.linked_tx_id
                   FROM transactions t
                   JOIN buckets b ON b.id = t.bucket_id
                   JOIN accounts a ON a.id = b.acct_id
                   WHERE t.id=? AND a.user_id=? AND t.deleted=1""",
                (tx_id, current_user_id()),
            ).fetchone()
            if not row:
                return jsonify({'ok': True})
            linked_id = row['linked_tx_id']
            if linked_id:
                conn.execute("DELETE FROM transactions WHERE id IN (?,?)", (tx_id, linked_id))
            else:
                conn.execute("DELETE FROM transactions WHERE id=?", (tx_id,))
            _prune_orphan_tags(conn)
            conn.commit()
        return jsonify({'ok': True, 'purged_linked': bool(linked_id)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>/post', methods=['POST'])
@login_required
def post_transaction(tx_id):
    try:
        with db_conn() as conn:
            if not _own_tx(conn, tx_id):
                return jsonify({'error': 'Transaction not found'}), 404
            conn.execute("UPDATE transactions SET posted=1 WHERE id=?", (tx_id,))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>/unpost', methods=['POST'])
@login_required
def unpost_transaction(tx_id):
    try:
        with db_conn() as conn:
            if not _own_tx(conn, tx_id):
                return jsonify({'error': 'Transaction not found'}), 404
            conn.execute("UPDATE transactions SET posted=0 WHERE id=?", (tx_id,))
            conn.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/post-all', methods=['POST'])
@login_required
def post_all_transactions():
    """Post every pending transaction in one account.

    Posting only flips a bookkeeping flag — no money moves and no balance can
    go short — so this needs none of the solvency checks a refill does.
    """
    acct_id = request.json.get('acct_id')
    if not acct_id:
        return jsonify({'error': 'acct_id required'}), 400
    try:
        with db_conn() as conn:
            owned = conn.execute(
                "SELECT 1 FROM accounts WHERE id=? AND user_id=?",
                (acct_id, current_user_id()),
            ).fetchone()
            if not owned:
                return jsonify({'error': 'Account not found'}), 404
            cur = conn.execute(
                """UPDATE transactions SET posted=1
                   WHERE posted=0 AND deleted=0
                     AND bucket_id IN (SELECT id FROM buckets WHERE acct_id=?)""",
                (acct_id,),
            )
            conn.commit()
        return jsonify({'ok': True, 'count': cur.rowcount})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>/move', methods=['POST'])
@login_required
def move_transaction(tx_id):
    """Swap a transaction with its neighbour on the same date.

    Two transactions on one day have no natural order, so this lets the user
    impose one. 'up'/'down' are the directions as the row is *displayed* --
    both the account list and the bucket detail list run newest-first -- and
    neighbours are found across the whole account, matching the list the
    buttons live in. Moving never crosses a date boundary: a date change is a
    different operation (edit the transaction).
    """
    direction = (request.json or {}).get('direction')
    if direction not in ('up', 'down'):
        return jsonify({'error': "direction must be 'up' or 'down'"}), 400

    try:
        with db_conn() as conn:
            tx = conn.execute(
                """SELECT t.tx_date, b.acct_id
                   FROM transactions t
                   JOIN buckets b ON b.id = t.bucket_id
                   JOIN accounts a ON a.id = b.acct_id
                   WHERE t.id=? AND t.deleted=0 AND a.user_id=?""",
                (tx_id, current_user_id()),
            ).fetchone()
            if not tx:
                return jsonify({'error': 'Transaction not found'}), 404

            # The whole day, oldest first -- the reverse of how it is drawn.
            rows = conn.execute(
                """SELECT t.id, t.sort_order
                   FROM transactions t
                   JOIN buckets b ON b.id = t.bucket_id
                   WHERE b.acct_id=? AND t.tx_date=? AND t.deleted=0
                   ORDER BY t.sort_order ASC, t.id ASC""",
                (tx['acct_id'], tx['tx_date']),
            ).fetchall()

            ids = [r['id'] for r in rows]
            i = ids.index(tx_id)
            # Displayed newest-first, so moving a row up the screen moves it
            # one step later in this chronological list.
            j = i + 1 if direction == 'up' else i - 1
            if j < 0 or j >= len(ids):
                # Already the first or last transaction of its day.
                return jsonify({'ok': True, 'moved': False})
            ids[i], ids[j] = ids[j], ids[i]

            # Renumber the day over a contiguous run starting at its own
            # lowest rank. Collisions with other dates do not matter -- rows
            # are grouped by tx_date first, so sort_order only ever has to
            # separate rows *within* one day.
            base = min(r['sort_order'] for r in rows)
            conn.executemany(
                "UPDATE transactions SET sort_order=? WHERE id=?",
                [(base + n, row_id) for n, row_id in enumerate(ids)],
            )
            conn.commit()
        return jsonify({'ok': True, 'moved': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/<int:tx_id>/split', methods=['POST'])
@login_required
def split_transaction(tx_id):
    """Break one transaction into several lines under a single ledger line.

    The original row becomes the first leg instead of being replaced, so its
    posted flag, tag and place in the day's order all survive — and unsplit
    can put it back as it was. New legs inherit the original's posted state,
    because the bill cleared the bank as one amount.
    """
    data   = request.json or {}
    vendor = (data.get('vendor') or '').strip()[:60]
    lines  = data.get('lines') or []
    try:
        with db_conn() as conn:
            tx = _own_tx(conn, tx_id, "t.id, t.amount, t.tx_date, t.posted,"
                                      " t.split_id, t.linked_tx_id, t.bucket_id,"
                                      " t.sort_order, t.batch_id")
            if not tx:
                return jsonify({'error': 'Transaction not found'}), 404
            if tx['split_id']:
                return jsonify({'error': 'That transaction is already split.'}), 400
            # A transfer is already a pair of rows standing for one movement;
            # splitting one half would leave the two sides disagreeing.
            if tx['linked_tx_id']:
                return jsonify({'error': 'A transfer cannot be split.'}), 400
            # A refill credit is already one leg of a run that is shown as one
            # line. Splitting it would move the money out of the bucket whose
            # budget set the amount, and take the leg out of the run it is
            # counted in.
            if tx['batch_id']:
                return jsonify({
                    'error': 'This is one bucket of a refill — refills are not '
                             'split. Move the money with a transfer instead.'
                }), 400

            prepared, acct_id, err = _check_split_lines(conn, lines)
            if err:
                return jsonify({'error': err}), 400

            total = _fmt(tx['amount'])
            if _fmt(sum(a for _i, _b, a, _n in prepared)) != total:
                return jsonify({
                    'error': f'The lines have to add up to ${total:.2f}, '
                             f'the amount that left the account.'
                }), 400

            home = conn.execute("SELECT acct_id FROM buckets WHERE id=?",
                                (tx['bucket_id'],)).fetchone()['acct_id']
            if acct_id != home:
                return jsonify({
                    'error': 'Every line must be in the same account as the '
                             'transaction.'
                }), 400

            err = _check_split_overdraft(conn, prepared, [tx_id])
            if err:
                return jsonify({'error': err}), 400

            cur = conn.execute(
                "INSERT INTO tx_splits (user_id, vendor, total) VALUES (?,?,?)",
                (current_user_id(), vendor, total),
            )
            split_id = cur.lastrowid
            first, rest = prepared[0], prepared[1:]
            conn.execute(
                "UPDATE transactions SET bucket_id=?, amount=?, note=?, split_id=?"
                " WHERE id=?",
                (first[1], first[2], first[3], split_id, tx_id),
            )
            # The extra legs take the original row's rank in its day, so the
            # ledger line stays exactly where it was: splitting a transaction
            # should not shuffle it to the end of its day. A shared rank is
            # fine — the ledger breaks ties on id.
            for _tx, bucket_id, amount, note in rest:
                conn.execute(
                    "INSERT INTO transactions"
                    " (tx_date, bucket_id, amount, note, posted, split_id, sort_order)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (tx['tx_date'], bucket_id, amount, note, tx['posted'],
                     split_id, tx['sort_order']),
                )
            conn.commit()
        return jsonify({'split_id': split_id, 'legs': len(prepared)}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/splits/<int:split_id>')
@login_required
def get_split(split_id):
    """The lines behind one ledger row — what the expander asks for."""
    try:
        with db_conn() as conn:
            sp = _own_split(conn, split_id, "s.id, s.vendor, s.total")
            if not sp:
                return jsonify({'error': 'Split not found'}), 404
            legs = conn.execute(
                f"""SELECT t.id, t.tx_date, t.bucket_id, {_QUALIFIED_NAME} AS bucket,
                           t.amount, t.note, t.posted, t.tag_id, tg.name AS tag
                      FROM transactions t
                      JOIN buckets b ON b.id = t.bucket_id
                      {_QUALIFY_JOIN}
                      LEFT JOIN tags tg ON tg.id = t.tag_id
                     WHERE t.split_id=? AND t.deleted=0
                     ORDER BY t.sort_order, t.id""",
                (split_id,),
            ).fetchall()
        return jsonify({
            'id':     sp['id'],
            'vendor': sp['vendor'] or '',
            'total':  _fmt(sp['total']),
            'legs': [{
                'id':        r['id'],
                'tx_date':   r['tx_date'],
                'bucket_id': r['bucket_id'],
                'bucket':    r['bucket'],
                'amount':    _fmt(r['amount']),
                'note':      r['note'] or '',
                'posted':    bool(r['posted']),
                'tag_id':    r['tag_id'],
                'tag':       r['tag'],
            } for r in legs],
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/splits/<int:split_id>', methods=['PUT'])
@login_required
def update_split(split_id):
    """Re-cut a split.

    Lines carrying a tx_id are updated in place, lines without one are
    inserted, and any existing leg the client left out is soft-deleted.
    Matching on tx_id rather than rebuilding from scratch is what carries a
    leg's posted flag, tag and ordering through an edit.
    """
    data  = request.json or {}
    lines = data.get('lines') or []
    try:
        with db_conn() as conn:
            sp = _own_split(conn, split_id, "s.id, s.vendor, s.total")
            if not sp:
                return jsonify({'error': 'Split not found'}), 404

            vendor = (data.get('vendor', sp['vendor']) or '').strip()[:60]
            total  = _fmt(data.get('total', sp['total']))
            if total == 0:
                return jsonify({'error': 'A split total cannot be zero.'}), 400

            existing = {
                r['id']: r for r in conn.execute(
                    "SELECT id, tx_date, posted, sort_order FROM transactions"
                    " WHERE split_id=? AND deleted=0", (split_id,)
                ).fetchall()
            }
            if not existing:
                return jsonify({'error': 'Split not found'}), 404

            prepared, _acct, err = _check_split_lines(conn, lines)
            if err:
                return jsonify({'error': err}), 400
            if _fmt(sum(a for _i, _b, a, _n in prepared)) != total:
                return jsonify({
                    'error': f'The lines have to add up to ${total:.2f}.'
                }), 400
            for tx_id, *_rest in prepared:
                if tx_id is not None and tx_id not in existing:
                    return jsonify({'error': 'That line is not part of this split.'}), 400

            err = _check_split_overdraft(conn, prepared, list(existing))
            if err:
                return jsonify({'error': err}), 400

            # A new leg joins the day and posted state the split already has,
            # so an edit never scatters one bill across two dates.
            tx_date = min(r['tx_date'] for r in existing.values())
            posted  = min(r['posted'] for r in existing.values())
            rank    = min(r['sort_order'] for r in existing.values())

            kept = set()
            for tx_id, bucket_id, amount, note in prepared:
                if tx_id is None:
                    cur = conn.execute(
                        "INSERT INTO transactions"
                        " (tx_date, bucket_id, amount, note, posted, split_id,"
                        "  sort_order) VALUES (?,?,?,?,?,?,?)",
                        (tx_date, bucket_id, amount, note, posted, split_id, rank),
                    )
                    kept.add(cur.lastrowid)
                else:
                    conn.execute(
                        "UPDATE transactions SET bucket_id=?, amount=?, note=?"
                        " WHERE id=?", (bucket_id, amount, note, tx_id),
                    )
                    kept.add(tx_id)

            # A dropped leg leaves the split as it goes: restoring it from the
            # trash later must not quietly put the bill over its total.
            gone = [i for i in existing if i not in kept]
            if gone:
                conn.execute(
                    "UPDATE transactions SET deleted=1, split_id=NULL"
                    f" WHERE id IN ({','.join('?' * len(gone))})", gone,
                )
            conn.execute("UPDATE tx_splits SET vendor=?, total=? WHERE id=?",
                         (vendor, total, split_id))
            conn.commit()
        return jsonify({'split_id': split_id, 'legs': len(prepared)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/splits/<int:split_id>', methods=['DELETE'])
@login_required
def delete_split(split_id):
    """Soft-delete the whole purchase — what the ledger's delete button means
    on a collapsed row, since that row stands for all of its lines."""
    try:
        with db_conn() as conn:
            if not _own_split(conn, split_id):
                return jsonify({'error': 'Split not found'}), 404
            cur = conn.execute(
                "UPDATE transactions SET deleted=1, split_id=NULL"
                " WHERE split_id=? AND deleted=0", (split_id,),
            )
            conn.execute("DELETE FROM tx_splits WHERE id=?", (split_id,))
            conn.commit()
        return jsonify({'deleted': cur.rowcount})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/splits/<int:split_id>/post', methods=['POST'])
@login_required
def post_split(split_id):
    """Post or unpost every line at once. The bill cleared the bank as one
    amount, so its lines clear together."""
    posted = 0 if (request.json or {}).get('posted') is False else 1
    try:
        with db_conn() as conn:
            if not _own_split(conn, split_id):
                return jsonify({'error': 'Split not found'}), 404
            cur = conn.execute(
                "UPDATE transactions SET posted=? WHERE split_id=? AND deleted=0",
                (posted, split_id),
            )
            conn.commit()
        return jsonify({'updated': cur.rowcount, 'posted': bool(posted)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/splits/<int:split_id>/unsplit', methods=['POST'])
@login_required
def unsplit_split(split_id):
    """Collapse a split back to the one transaction it was cut from.

    The lowest-id leg is the row the split was made from, so that is the one
    kept: it takes the whole total back and the rest are soft-deleted.
    """
    try:
        with db_conn() as conn:
            sp = _own_split(conn, split_id, "s.id, s.total, s.vendor")
            if not sp:
                return jsonify({'error': 'Split not found'}), 404
            legs = conn.execute(
                "SELECT id, bucket_id, note FROM transactions"
                " WHERE split_id=? AND deleted=0 ORDER BY id", (split_id,)
            ).fetchall()
            if not legs:
                return jsonify({'error': 'Split not found'}), 404

            keep  = legs[0]
            total = _fmt(sp['total'])
            # It all lands in one bucket now, so that bucket has to carry the
            # whole bill once the split's own legs are taken back out.
            err = _check_split_overdraft(
                conn, [(keep['id'], keep['bucket_id'], total, '')],
                [r['id'] for r in legs],
            )
            if err:
                return jsonify({'error': err}), 400

            drop = [r['id'] for r in legs[1:]]
            if drop:
                conn.execute(
                    "UPDATE transactions SET deleted=1, split_id=NULL"
                    f" WHERE id IN ({','.join('?' * len(drop))})", drop,
                )
            # The surviving leg's own note described one line of the bill, so
            # the vendor is the better label now that it stands for all of it.
            conn.execute(
                "UPDATE transactions SET amount=?, note=?, split_id=NULL WHERE id=?",
                (total, sp['vendor'] or keep['note'] or '', keep['id']),
            )
            conn.execute("DELETE FROM tx_splits WHERE id=?", (split_id,))
            conn.commit()
        return jsonify({'tx_id': keep['id'], 'amount': total, 'dropped': len(drop)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Refill batches API
#
# A batch is the app's own split: the user asked to refill once and the app
# wrote a credit per bucket, so the ledger folds them back into that one line.
# It is not re-cut the way a purchase is -- there is nothing to re-cut, the
# amounts came from each bucket's own budget -- so there is no edit here. What
# a batch does offer is the two things that act on the run as a whole: posting
# it and deleting it. A single leg stays an ordinary refill, editable and
# deletable from its bucket like any other row.
# ---------------------------------------------------------------------------

@app.route('/api/refill-batches/<int:batch_id>')
@login_required
def get_refill_batch(batch_id):
    """The lines behind one rolled-up refill — what the expander asks for."""
    try:
        with db_conn() as conn:
            rb = _own_batch(conn, batch_id, "rb.id, rb.tx_date, rb.acct_id")
            if not rb:
                return jsonify({'error': 'Refill not found'}), 404
            # Scoped to the account the run was made in, which is the ledger the
            # rolled-up line was summed in: a leg later edited into another
            # account has left that ledger, and listing it here would show
            # lines that do not add up to the row they opened.
            legs = conn.execute(
                f"""SELECT t.id, t.tx_date, t.bucket_id, {_QUALIFIED_NAME} AS bucket,
                           t.amount, t.note, t.posted, t.tag_id, tg.name AS tag
                      FROM transactions t
                      JOIN buckets b ON b.id = t.bucket_id
                      {_QUALIFY_JOIN}
                      LEFT JOIN tags tg ON tg.id = t.tag_id
                     WHERE t.batch_id=? AND t.deleted=0 AND b.acct_id=?
                     ORDER BY t.sort_order, t.id""",
                (batch_id, rb['acct_id']),
            ).fetchall()
        return jsonify({
            'id':      rb['id'],
            'tx_date': rb['tx_date'],
            # Summed, not stored: a batch has no bill from outside to match, so
            # its total is only ever what its legs currently say.
            'total':   _fmt(sum(r['amount'] for r in legs)),
            'legs': [{
                'id':        r['id'],
                'tx_date':   r['tx_date'],
                'bucket_id': r['bucket_id'],
                'bucket':    r['bucket'],
                'amount':    _fmt(r['amount']),
                'note':      r['note'] or '',
                'posted':    bool(r['posted']),
                'tag_id':    r['tag_id'],
                'tag':       r['tag'],
            } for r in legs],
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/refill-batches/<int:batch_id>/post', methods=['POST'])
@login_required
def post_refill_batch(batch_id):
    """Post or unpost every leg of a refill at once.

    The Settlement debit is left alone: it is its own ledger line with its own
    status icon, and this button sits on the credits' line.
    """
    posted = 1 if (request.get_json(silent=True) or {}).get('posted', True) else 0
    try:
        with db_conn() as conn:
            if not _own_batch(conn, batch_id):
                return jsonify({'error': 'Refill not found'}), 404
            cur = conn.execute(
                "UPDATE transactions SET posted=? WHERE batch_id=? AND deleted=0",
                (posted, batch_id),
            )
            conn.commit()
        return jsonify({'ok': True, 'posted': bool(posted), 'count': cur.rowcount})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/refill-batches/<int:batch_id>', methods=['DELETE'])
@login_required
def delete_refill_batch(batch_id):
    """Undo a whole refill run: the credits and the debit that funded them.

    Both sides go in one transaction. Dropping only the credits would leave
    Settlement paying for money no bucket shows any more, which is the one way
    this row could make the account's own balance wrong.
    """
    try:
        with db_conn() as conn:
            rb = _own_batch(conn, batch_id, "rb.id, rb.settle_tx_id")
            if not rb:
                return jsonify({'error': 'Refill not found'}), 404
            cur = conn.execute(
                "UPDATE transactions SET deleted=1, batch_id=NULL"
                " WHERE batch_id=? AND deleted=0", (batch_id,),
            )
            count = cur.rowcount
            # Legs already in the trash keep their pointer until now; clear it
            # too, so restoring one brings back an ordinary refill.
            conn.execute("UPDATE transactions SET batch_id=NULL WHERE batch_id=?",
                         (batch_id,))
            if rb['settle_tx_id']:
                conn.execute(
                    "UPDATE transactions SET deleted=1 WHERE id=? AND deleted=0",
                    (rb['settle_tx_id'],),
                )
            conn.execute("DELETE FROM refill_batches WHERE id=?", (batch_id,))
            conn.commit()
        return jsonify({'ok': True, 'count': count,
                        'deleted_settlement': bool(rb['settle_tx_id'])})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/export')
@login_required
def export_transactions():
    """One account's ledger, with the same columns the Transactions page shows.

    The whole ledger, every time: the Tag column is there so the slicing can
    be done in the spreadsheet, which is better at it than a dropdown here.

    Rows come back oldest-first, as this export always has: the Balance column
    then builds downwards the way a statement reads. Excel can re-sort it."""
    acct_id = request.args.get('acct_id', type=int)
    if not acct_id:
        return jsonify({'error': 'acct_id required'}), 400
    try:
        with db_conn() as conn:
            acct = conn.execute(
                "SELECT name FROM accounts WHERE id=? AND user_id=?",
                (acct_id, current_user_id()),
            ).fetchone()
            if not acct:
                return jsonify({'error': 'Account not found'}), 404
            # Same shape as the listing endpoint: the balance against a row
            # is a running total over the ledger in the order it is booked.
            rows = conn.execute(
                f"""SELECT t.tx_date, {_QUALIFIED_NAME} AS bucket, t.note,
                           tg.name AS tag, t.amount, t.running, t.posted
                   FROM (SELECT t.*, SUM(t.amount) OVER (
                                      ORDER BY t.tx_date, t.sort_order, t.id
                                    ) AS running
                           FROM transactions t
                           JOIN buckets ab ON ab.id = t.bucket_id
                          WHERE ab.acct_id = ? AND t.deleted=0) t
                   JOIN buckets b ON b.id = t.bucket_id
                   {_QUALIFY_JOIN}
                   LEFT JOIN tags tg ON tg.id = t.tag_id
                   ORDER BY t.tx_date ASC, t.sort_order ASC, t.id ASC""",
                (acct_id,),
            ).fetchall()

        return _csv_response(
            ['Date', 'Bucket', 'Note', 'Tag', 'Amount', 'Balance', 'Posted'],
            [[r['tx_date'], r['bucket'], r['note'] or '', r['tag'] or '',
              _csv_amount(r['amount']), _csv_amount(r['running']),
              'Yes' if r['posted'] else 'No'] for r in rows],
            _csv_filename(acct['name']),
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/buckets/<int:bkt_id>/transactions/export')
@login_required
def export_bucket_transactions(bkt_id):
    """One bucket's ledger, with the same columns its page shows. The whole
    ledger, every time, with the Tag column there to slice on in the
    spreadsheet. The bucket's name goes in the filename rather than down a
    column of its own, since every row shares it."""
    try:
        with db_conn() as conn:
            # Qualified by its group, so an export of "Gas" is filed under
            # "auto-gas" rather than a name three groups could claim. Spelt
            # out here because _own_bucket does not join the groups table.
            bucket = conn.execute(
                f"""SELECT {_QUALIFIED_NAME} AS name
                    FROM buckets b
                    JOIN accounts a ON a.id = b.acct_id
                    {_QUALIFY_JOIN}
                    WHERE b.id=? AND a.user_id=?""",
                (bkt_id, current_user_id()),
            ).fetchone()
            if not bucket:
                return jsonify({'error': 'Bucket not found'}), 404
            # The running balance is the bucket's own money, totalled over
            # its whole ledger in the order the rows are booked.
            rows = conn.execute(
                """SELECT t.tx_date, t.note, tg.name AS tag, t.amount,
                          t.running, t.posted
                   FROM (SELECT t.*, SUM(t.amount) OVER (
                                      ORDER BY t.tx_date, t.sort_order, t.id
                                    ) AS running
                           FROM transactions t
                          WHERE t.bucket_id = ? AND t.deleted=0) t
                   LEFT JOIN tags tg ON tg.id = t.tag_id
                   ORDER BY t.tx_date ASC, t.sort_order ASC, t.id ASC""",
                (bkt_id,),
            ).fetchall()

        return _csv_response(
            ['Date', 'Note', 'Tag', 'Amount', 'Balance', 'Posted'],
            [[r['tx_date'], r['note'] or '', r['tag'] or '',
              _csv_amount(r['amount']), _csv_amount(r['running']),
              'Yes' if r['posted'] else 'No'] for r in rows],
            _csv_filename(bucket['name']),
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Summary API
# ---------------------------------------------------------------------------

@app.route('/api/summary')
@login_required
def summary():
    acct_id = request.args.get('acct_id', type=int)
    if not acct_id:
        return jsonify({})
    try:
        with db_conn() as conn:
            if not _own_account(conn, acct_id):
                return jsonify({})
            total_balance = _account_balance(conn, acct_id)
            bucket_count  = conn.execute(
                """SELECT COUNT(*) FROM buckets b WHERE acct_id=? AND archived=0""",
                (acct_id,)
            ).fetchone()[0]
            tx_count = conn.execute(
                """SELECT COUNT(*) FROM transactions t
                   JOIN buckets b ON b.id = t.bucket_id WHERE b.acct_id=? AND t.deleted=0""",
                (acct_id,),
            ).fetchone()[0]
            first_of_month = date.today().replace(day=1).isoformat()
            month_spending = conn.execute(
                """SELECT COALESCE(SUM(t.amount),0)
                   FROM transactions t JOIN buckets b ON b.id=t.bucket_id
                   WHERE b.acct_id=? AND t.amount<0 AND t.tx_date>=? AND t.deleted=0""",
                (acct_id, first_of_month),
            ).fetchone()[0]
        return jsonify({
            'total_balance': _fmt(total_balance),
            'bucket_count':  bucket_count,
            'tx_count':      tx_count,
            'month_spending': _fmt(month_spending),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# IOU / Payment Requests API
# ---------------------------------------------------------------------------

@app.route('/api/users/lookup')
@login_required
def lookup_user():
    email = (request.args.get('email') or '').strip().lower()
    if not email:
        return jsonify({'error': 'email parameter required'}), 400
    try:
        with db_conn() as conn:
            me = conn.execute(
                "SELECT email FROM users WHERE id=?", (current_user_id(),)
            ).fetchone()
            if me and me['email'].lower() == email:
                return jsonify({'error': 'You cannot send an IOU to yourself.'}), 404
            user = conn.execute(
                "SELECT id, name FROM users WHERE LOWER(email)=?", (email,)
            ).fetchone()
        if not user:
            return jsonify({'error': 'No user found with that email.'}), 404
        return jsonify({'id': user['id'], 'name': user['name']})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/iou', methods=['POST'])
@login_required
def create_iou():
    data        = request.json
    payee_email = (data.get('payee_email') or '').strip().lower()
    amount      = _fmt(data.get('amount', 0))
    description = (data.get('description') or '').strip()
    due_date    = (data.get('due_date') or '').strip()
    notes       = (data.get('notes') or '').strip()

    if not payee_email:
        return jsonify({'error': 'payee_email is required'}), 400
    if not description or amount <= 0:
        return jsonify({'error': 'description and a positive amount are required'}), 400

    try:
        with db_conn() as conn:
            me = conn.execute(
                "SELECT email FROM users WHERE id=?", (current_user_id(),)
            ).fetchone()
            if me and me['email'].lower() == payee_email:
                return jsonify({'error': 'You cannot send an IOU to yourself.'}), 400
            payee = conn.execute(
                "SELECT id, name FROM users WHERE LOWER(email)=?", (payee_email,)
            ).fetchone()
            if not payee:
                return jsonify({'error': 'No user found with that email.'}), 404
            today = date.today().isoformat()
            cur = conn.execute(
                """INSERT INTO iou_requests
                   (requester_id, payee_id, amount, description, due_date, notes, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,'pending',?,?)""",
                (current_user_id(), payee['id'], amount, description, due_date, notes, today, today),
            )
            conn.commit()
            iou_id = cur.lastrowid
        return jsonify({
            'id': iou_id, 'payee_id': payee['id'], 'payee_name': payee['name'],
            'amount': amount, 'description': description, 'due_date': due_date,
            'notes': notes, 'status': 'pending', 'linked_tx_id': None, 'created_at': today,
        }), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/iou')
@login_required
def get_iou():
    uid = current_user_id()
    try:
        with db_conn() as conn:
            rows = conn.execute(
                """SELECT r.id, r.requester_id, r.payee_id,
                          r.amount, r.description, r.due_date, r.notes,
                          r.status, r.linked_tx_id, r.created_at, r.updated_at,
                          u_req.name  AS requester_name,  u_req.email  AS requester_email,
                          u_pay.name  AS payee_name,      u_pay.email  AS payee_email,
                          t.tx_date   AS linked_tx_date,  t.note       AS linked_tx_note,
                          t.amount    AS linked_tx_amount
                   FROM iou_requests r
                   JOIN users u_req ON u_req.id = r.requester_id
                   JOIN users u_pay ON u_pay.id = r.payee_id
                   LEFT JOIN transactions t ON t.id = r.linked_tx_id
                   WHERE r.requester_id = ? OR r.payee_id = ?
                   ORDER BY r.created_at DESC, r.id DESC""",
                (uid, uid),
            ).fetchall()

            items = []
            for r in rows:
                role = 'requester' if r['requester_id'] == uid else 'payee'
                other_name  = r['payee_name']   if role == 'requester' else r['requester_name']
                other_email = r['payee_email']  if role == 'requester' else r['requester_email']
                items.append({
                    'id':               r['id'],
                    'role':             role,
                    'other_user_name':  other_name,
                    'other_user_email': other_email,
                    'amount':           _fmt(r['amount']),
                    'description':      r['description'] or '',
                    'due_date':         r['due_date'] or '',
                    'notes':            r['notes'] or '',
                    'status':           r['status'],
                    'linked_tx_id':     r['linked_tx_id'],
                    'linked_tx_date':   r['linked_tx_date'],
                    'linked_tx_note':   r['linked_tx_note'],
                    'linked_tx_amount': _fmt(r['linked_tx_amount']) if r['linked_tx_amount'] is not None else None,
                    'created_at':       r['created_at'],
                    'updated_at':       r['updated_at'],
                })
        return jsonify(items)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/iou/<int:iou_id>/cancel', methods=['POST'])
@login_required
def cancel_iou(iou_id):
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT * FROM iou_requests WHERE id=?", (iou_id,)).fetchone()
            if not row:
                return jsonify({'error': 'IOU not found'}), 404
            if row['requester_id'] != current_user_id():
                return jsonify({'error': 'Only the requester can cancel.'}), 403
            if row['status'] == 'cancelled':
                return jsonify({'error': 'Already cancelled.'}), 400
            if row['status'] == 'settled':
                return jsonify({'error': 'Cannot cancel a settled IOU.'}), 400
            conn.execute(
                "UPDATE iou_requests SET status='cancelled', updated_at=? WHERE id=?",
                (date.today().isoformat(), iou_id),
            )
            conn.commit()
        return jsonify({'ok': True, 'status': 'cancelled'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/iou/<int:iou_id>/settle', methods=['POST'])
@login_required
def settle_iou(iou_id):
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT * FROM iou_requests WHERE id=?", (iou_id,)).fetchone()
            if not row:
                return jsonify({'error': 'IOU not found'}), 404
            if row['requester_id'] != current_user_id():
                return jsonify({'error': 'Only the requester can mark as settled.'}), 403
            if row['status'] == 'cancelled':
                return jsonify({'error': 'Cannot settle a cancelled IOU.'}), 400
            if row['status'] == 'settled':
                return jsonify({'error': 'Already settled.'}), 400
            conn.execute(
                "UPDATE iou_requests SET status='settled', updated_at=? WHERE id=?",
                (date.today().isoformat(), iou_id),
            )
            conn.commit()
        return jsonify({'ok': True, 'status': 'settled'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/iou/<int:iou_id>/link', methods=['POST'])
@login_required
def link_iou(iou_id):
    tx_id = request.json.get('tx_id')
    if not tx_id:
        return jsonify({'error': 'tx_id is required'}), 400
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT * FROM iou_requests WHERE id=?", (iou_id,)).fetchone()
            if not row:
                return jsonify({'error': 'IOU not found'}), 404
            if row['payee_id'] != current_user_id():
                return jsonify({'error': 'Only the payee can link a transaction.'}), 403
            if row['status'] in ('cancelled', 'settled'):
                return jsonify({'error': 'Cannot link to a cancelled or settled IOU.'}), 400
            tx = conn.execute(
                """SELECT t.id, t.tx_date, t.note, t.amount
                   FROM transactions t
                   JOIN buckets b ON b.id = t.bucket_id
                   JOIN accounts a ON a.id = b.acct_id
                   WHERE t.id = ? AND a.user_id = ?""",
                (tx_id, current_user_id()),
            ).fetchone()
            if not tx:
                return jsonify({'error': 'Transaction not found or does not belong to you.'}), 404
            conn.execute(
                "UPDATE iou_requests SET linked_tx_id=?, status='linked', updated_at=? WHERE id=?",
                (tx_id, date.today().isoformat(), iou_id),
            )
            conn.commit()
        return jsonify({
            'ok': True, 'status': 'linked', 'linked_tx_id': tx_id,
            'linked_tx_note': tx['note'], 'linked_tx_date': tx['tx_date'],
            'linked_tx_amount': _fmt(tx['amount']),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/iou/<int:iou_id>/unlink', methods=['POST'])
@login_required
def unlink_iou(iou_id):
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT * FROM iou_requests WHERE id=?", (iou_id,)).fetchone()
            if not row:
                return jsonify({'error': 'IOU not found'}), 404
            if row['payee_id'] != current_user_id():
                return jsonify({'error': 'Only the payee can unlink.'}), 403
            if row['status'] != 'linked':
                return jsonify({'error': 'IOU is not linked.'}), 400
            conn.execute(
                "UPDATE iou_requests SET linked_tx_id=NULL, status='pending', updated_at=? WHERE id=?",
                (date.today().isoformat(), iou_id),
            )
            conn.commit()
        return jsonify({'ok': True, 'status': 'pending'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/iou/transactions')
@login_required
def iou_transactions():
    page     = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    q        = (request.args.get('q') or '').strip()
    uid      = current_user_id()

    try:
        with db_conn() as conn:
            base_sql = """
                FROM transactions t
                JOIN buckets b ON b.id = t.bucket_id
                JOIN accounts a ON a.id = b.acct_id
                """ + _QUALIFY_JOIN + """
                WHERE a.user_id = ? AND t.deleted=0
            """
            params = [uid]
            if q:
                base_sql += " AND t.note LIKE ?"
                params.append(f'%{q}%')

            total  = conn.execute("SELECT COUNT(*) " + base_sql, params).fetchone()[0]
            offset = (page - 1) * per_page
            rows   = conn.execute(
                f"SELECT t.id, t.tx_date, t.amount, t.note,"
                f" {_QUALIFIED_NAME} AS bucket, t.bucket_id"
                + base_sql
                + " ORDER BY t.tx_date DESC, t.sort_order DESC, t.id DESC LIMIT ? OFFSET ?",
                params + [per_page, offset],
            ).fetchall()

            transactions = [
                {
                    'id':        r['id'],
                    'tx_date':   r['tx_date'],
                    'amount':    _fmt(r['amount']),
                    'note':      r['note'] or '',
                    'bucket':    r['bucket'],
                    'bucket_id': r['bucket_id'],
                }
                for r in rows
            ]

        pages = max(1, (total + per_page - 1) // per_page)
        return jsonify({
            'transactions': transactions,
            'total': total,
            'page': page,
            'pages': pages,
            'per_page': per_page,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500



# ---------------------------------------------------------------------------
# Receipt scanning (optional — inert unless OPENAI_API_KEY is set)
# ---------------------------------------------------------------------------

def _user_buckets(conn, acct_id, user_id):
    """Non-archived, spendable buckets for an account the user actually owns.

    Groups are left out — they hold no money — and the names come back
    qualified, because two groups may each have a "Gas" and the model is asked
    to answer with a name."""
    return conn.execute(
        f"""SELECT b.id, {_QUALIFIED_NAME} AS name, b.is_settlement
            FROM buckets b
            JOIN accounts a ON a.id = b.acct_id
            {_QUALIFY_JOIN}
            WHERE b.acct_id=? AND a.user_id=? AND b.archived=0
            ORDER BY name""",
        (acct_id, user_id),
    ).fetchall()


@app.route('/api/ai/status')
@login_required
def ai_status():
    """Lets the frontend decide whether to render the upload control."""
    return jsonify({'enabled': ai.enabled(), 'reason': ai.unavailable_reason()})


@app.route('/api/ai/parse-receipt', methods=['POST'])
@login_required
def parse_receipt():
    """Read receipt images and propose a per-bucket breakdown.

    Read-only by design: this returns a proposal for the user to correct. The
    commit is a separate, explicit call to /api/transactions/batch.
    """
    if not ai.enabled():
        return jsonify({'error': 'Receipt scanning is not configured.'}), 503

    acct_id = request.form.get('acct_id', type=int)
    if not acct_id:
        return jsonify({'error': 'acct_id is required'}), 400

    files = request.files.getlist('images')
    if not files:
        return jsonify({'error': 'Attach at least one image.'}), 400
    if len(files) > ai.MAX_IMAGES:
        return jsonify({'error': f'At most {ai.MAX_IMAGES} images per receipt.'}), 400

    try:
        with db_conn() as conn:
            rows = _user_buckets(conn, acct_id, current_user_id())
            if not rows:
                return jsonify({'error': 'No buckets found for this account.'}), 404
            # Settlement funds refills; it is not a spending target.
            spendable = [r for r in rows if not r['is_settlement']]
            if not spendable:
                return jsonify({'error': 'This account has no spending buckets yet.'}), 400

            # The user's own history is what teaches the model that a given
            # cryptic vendor string means Groceries *for them*.
            examples = conn.execute(
                f"""SELECT t.note, {_QUALIFIED_NAME} AS name FROM transactions t
                    JOIN buckets b ON b.id = t.bucket_id
                    JOIN accounts a ON a.id = b.acct_id
                    {_QUALIFY_JOIN}
                    WHERE a.user_id=? AND t.deleted=0 AND t.note != ''
                      AND b.is_settlement=0
                   ORDER BY t.id DESC LIMIT 40""",
                (current_user_id(),),
            ).fetchall()

        images = [(f.read(), f.filename or '') for f in files]
        parsed = ai.parse_receipt(
            images,
            [r['name'] for r in spendable],
            [(e['note'], e['name']) for e in examples],
        )
        lookup = {r['name'].lower(): {'id': r['id'], 'name': r['name']} for r in spendable}
        proposal = ai.build_proposal(parsed, lookup, date.today().isoformat())
        proposal['acct_id'] = acct_id
        return jsonify(proposal)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        # Network/API failures land here. Nothing was written either way.
        return jsonify({'error': f'Could not read the receipt: {e}'}), 502


@app.route('/api/transactions/batch', methods=['POST'])
@login_required
def create_transactions_batch():
    """Commit a reviewed receipt as one all-or-nothing batch.

    Validates every line before inserting any of them. Doing this per-row
    through the single-transaction route would leave a half-entered receipt
    the moment one bucket ran short, and would also miss the case where two
    lines share a bucket and only overdraw it together.
    """
    data = request.json or {}
    tx_date = (data.get('tx_date') or date.today().isoformat()).strip()
    lines = data.get('lines') or []
    if not lines:
        return jsonify({'error': 'No lines to add.'}), 400

    receipt_id = secrets.token_hex(8)
    try:
        with db_conn() as conn:
            owned = {
                r['id']: r['name']
                for r in conn.execute(
                    """SELECT b.id, b.name FROM buckets b
                       JOIN accounts a ON a.id = b.acct_id
                       WHERE a.user_id=? AND b.archived=0""",
                    (current_user_id(),),
                ).fetchall()
            }

            prepared, needed = [], {}
            for i, line in enumerate(lines):
                bucket_id = line.get('bucket_id')
                amount = _fmt(line.get('amount', 0))
                note = (line.get('note') or line.get('description') or '').strip()
                if bucket_id not in owned:
                    return jsonify({'error': f'Line {i + 1}: pick a bucket.'}), 400
                if amount == 0:
                    return jsonify({'error': f'Line {i + 1} ({note}): amount cannot be zero.'}), 400
                prepared.append((tx_date, bucket_id, amount, note))
                if amount < 0:
                    needed[bucket_id] = needed.get(bucket_id, 0) + amount

            # Overdraft check on the batch total per bucket, not per line.
            short = []
            for bucket_id, delta in needed.items():
                balance = _fmt(conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM transactions"
                    " WHERE bucket_id=? AND deleted=0", (bucket_id,)
                ).fetchone()[0])
                if balance + delta < 0:
                    short.append({
                        'bucket_id': bucket_id,
                        'bucket': owned[bucket_id],
                        'balance': balance,
                        'needed': _fmt(-delta),
                        'shortfall': _fmt(-(balance + delta)),
                    })
            if short:
                return jsonify({
                    'error': 'Not enough in some buckets — refill or reassign first.',
                    'short': short,
                }), 400

            conn.executemany(
                "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted, receipt_id)"
                " VALUES (?,?,?,?,0,?)",
                [(d, b, a, n, receipt_id) for d, b, a, n in prepared],
            )
            conn.commit()

        return jsonify({'receipt_id': receipt_id, 'count': len(prepared)}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/transactions/receipt/<receipt_id>', methods=['DELETE'])
@login_required
def delete_receipt_batch(receipt_id):
    """Soft-delete every row from one receipt — the undo for a bad scan."""
    try:
        with db_conn() as conn:
            cur = conn.execute(
                """UPDATE transactions SET deleted=1
                   WHERE receipt_id=? AND deleted=0 AND bucket_id IN (
                       SELECT b.id FROM buckets b JOIN accounts a ON a.id = b.acct_id
                       WHERE a.user_id=?
                   )""",
                (receipt_id, current_user_id()),
            )
            conn.commit()
        return jsonify({'deleted': cur.rowcount})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


init_db()

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=8080)
