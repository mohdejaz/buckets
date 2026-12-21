import sqlite3
import os
import secrets
import string
from contextlib import contextmanager
from werkzeug.security import generate_password_hash

# Werkzeug 3 hashes with scrypt by default, which needs hashlib.scrypt. That is
# absent from interpreters linked against LibreSSL instead of OpenSSL 1.1+ —
# notably Apple's Command Line Tools Python 3.9 — so generate_password_hash()
# raises AttributeError there. pbkdf2 is in the standard library on every build,
# so pin it and keep the README's "Python 3.9+" promise honest.
PASSWORD_HASH_METHOD = 'pbkdf2'


def hash_password(password):
    """Hash a password with a method available on every supported interpreter."""
    return generate_password_hash(password, method=PASSWORD_HASH_METHOD)


# Where the SQLite file lives. Defaults to the project directory, which is right
# for local dev. On a host with ephemeral container storage (Fly, Render, …) point
# BUCKETS_DB_PATH at a mounted volume, or every deploy wipes the database.
DB_PATH = os.environ.get('BUCKETS_DB_PATH') or os.path.join(
    os.path.dirname(__file__), 'buckets.db'
)

# Initial user seeded on first run. There is no signup page, so this is the
# account you use to get in the first time; everyone else is added with
# `manage_users.py add`.
#
# The password is deliberately NOT given a hardcoded default: a fixed one would
# be published in the repo, letting a stranger who finds a hosted instance claim
# the account by setting a password on it. Unset → generate one and print it to
# the console at seed time.
DEFAULT_USER_NAME  = os.environ.get('BUCKETS_DEFAULT_NAME', 'demo')
DEFAULT_USER_EMAIL = os.environ.get('BUCKETS_DEFAULT_EMAIL', 'demo@example.com')
DEFAULT_USER_PASS  = os.environ.get('BUCKETS_DEFAULT_PASSWORD')


def gen_temp_password(length=14):
    """A readable but strong temporary password (letters + digits)."""
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # SQLite locks the whole file for writes. Without a busy timeout a request
    # that collides with another writer fails instantly with "database is
    # locked"; this waits its turn instead.
    conn.execute("PRAGMA busy_timeout = 5000")
    # `synchronous` is per-connection, so unlike journal_mode it cannot be set
    # once in init_db. It is deliberately left at SQLite's FULL default: every
    # commit is fsynced, which is what keeps a save that was acknowledged from
    # being lost to a power cut. NORMAL would skip most of those fsyncs and is
    # safe against corruption under WAL, but can drop the most recent commits,
    # so it is not worth trading for writes that already take under a
    # millisecond.
    return conn


@contextmanager
def db_conn():
    """Context manager — always closes the connection, even on exception."""
    conn = get_db()
    try:
        yield conn
    finally:
        conn.close()


def init_db(seed=True):
    """Create/migrate the schema, and (unless seed=False) seed the initial user.

    Pass seed=False when you only need the schema to exist — `manage_users.py`
    does, so that running it never conjures a default user as a side effect.
    """
    conn = get_db()
    cur = conn.cursor()

    # Write-ahead logging, set here because it is a property of the database
    # file and not of a connection — once switched, every later connection
    # opens in WAL mode without having to ask. The rollback journal it replaces
    # made readers and writers block each other, so a single save held up the
    # reads that the page fires right after it. Under WAL they run together.
    cur.execute("PRAGMA journal_mode = WAL")

    # Temporarily disable FK enforcement so we can migrate freely
    cur.execute("PRAGMA foreign_keys = OFF")

    cur.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            name                 TEXT NOT NULL,
            email                TEXT NOT NULL UNIQUE,
            passwd               TEXT NOT NULL,
            must_change_password INTEGER NOT NULL DEFAULT 0,
            intro_seen           INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS accounts (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            user_id    INTEGER NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS buckets (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            name          TEXT NOT NULL,
            budget        REAL NOT NULL DEFAULT 0,
            acct_id       INTEGER NOT NULL,
            refill_factor REAL NOT NULL DEFAULT 1.0,
            FOREIGN KEY (acct_id) REFERENCES accounts(id)
        );

        CREATE TABLE IF NOT EXISTS bucket_groups (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            acct_id    INTEGER NOT NULL,
            FOREIGN KEY (acct_id) REFERENCES accounts(id)
        );

        CREATE TABLE IF NOT EXISTS tags (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            name    TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_tags_user_name
            ON tags(user_id, name COLLATE NOCASE);

        -- A purchase that was paid as one amount but belongs in several
        -- buckets: a Costco bill, a shared Amazon order. The ledger shows one
        -- line per split (vendor + total, matching the bank), and the real
        -- transactions underneath it carry the money as usual.
        --
        -- `total` is what actually left the account, stored rather than summed
        -- so the ledger line can never drift from the bill: every write checks
        -- the legs still add up to it. No balance, budget or refill reads this
        -- table -- it is a label over rows that already exist.
        CREATE TABLE IF NOT EXISTS tx_splits (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            vendor  TEXT NOT NULL DEFAULT '',
            total   REAL NOT NULL DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        -- One run of "Refill All": the top-up of several buckets, funded by a
        -- single debit on Settlement. The user never cut this up -- the app
        -- did, one credit per bucket -- so the ledger folds the credits back
        -- into the one line the user actually asked for and keeps the legs
        -- underneath it.
        --
        -- Unlike tx_splits there is no `total` column. A split's total is a
        -- bill from outside that the legs must keep matching; a batch has no
        -- such figure to answer to -- what it moved is whatever its legs say,
        -- so the ledger sums them and the two can never disagree.
        --
        -- settle_tx_id is the offsetting Settlement debit. It keeps its own
        -- ledger line, the way both halves of a transfer do, and is held here
        -- so that deleting the batch takes the funding side with it instead of
        -- leaving Settlement short.
        CREATE TABLE IF NOT EXISTS refill_batches (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            acct_id      INTEGER NOT NULL,
            tx_date      TEXT NOT NULL,
            settle_tx_id INTEGER,
            FOREIGN KEY (user_id)      REFERENCES users(id),
            FOREIGN KEY (acct_id)      REFERENCES accounts(id),
            FOREIGN KEY (settle_tx_id) REFERENCES transactions(id)
                ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS transactions (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_date   TEXT NOT NULL,
            bucket_id INTEGER NOT NULL,
            amount    REAL NOT NULL,
            note      TEXT DEFAULT '',
            posted    INTEGER NOT NULL DEFAULT 0,
            deleted   INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (bucket_id) REFERENCES buckets(id)
        );

        CREATE TABLE IF NOT EXISTS upcoming_expenses (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            bucket_id   INTEGER NOT NULL,
            description TEXT NOT NULL,
            amount      REAL NOT NULL DEFAULT 0,
            due_date    TEXT DEFAULT '',
            notes       TEXT DEFAULT '',
            FOREIGN KEY (bucket_id) REFERENCES buckets(id)
        );

        CREATE TABLE IF NOT EXISTS iou_requests (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            requester_id    INTEGER NOT NULL,
            payee_id        INTEGER NOT NULL,
            amount          REAL    NOT NULL,
            description     TEXT    NOT NULL DEFAULT '',
            due_date        TEXT    NOT NULL DEFAULT '',
            notes           TEXT    NOT NULL DEFAULT '',
            status          TEXT    NOT NULL DEFAULT 'pending',
            linked_tx_id    INTEGER DEFAULT NULL,
            created_at      TEXT    NOT NULL,
            updated_at      TEXT    NOT NULL,
            FOREIGN KEY (requester_id) REFERENCES users(id),
            FOREIGN KEY (payee_id)     REFERENCES users(id),
            FOREIGN KEY (linked_tx_id) REFERENCES transactions(id) ON DELETE SET NULL,
            CHECK (requester_id != payee_id),
            CHECK (status IN ('pending','linked','settled','cancelled'))
        );
    """)

    # ── Schema migration: add email/passwd columns to older DBs ──────────────
    cols = [r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()]
    if 'email' not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
    if 'passwd' not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN passwd TEXT NOT NULL DEFAULT ''")
    if 'must_change_password' not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")

    # ── Schema migration: add intro_seen to users ────────────────────────────
    # Anyone who already has an account has been using the app, so backfill
    # them as "seen". Only accounts created from here on get the intro tour.
    if 'intro_seen' not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN intro_seen INTEGER NOT NULL DEFAULT 0")
        cur.execute("UPDATE users SET intro_seen=1")

    # ── Schema migration: add is_settlement to buckets ───────────────────────
    bkt_cols = [r[1] for r in cur.execute("PRAGMA table_info(buckets)").fetchall()]
    if 'is_settlement' not in bkt_cols:
        cur.execute(
            "ALTER TABLE buckets ADD COLUMN is_settlement INTEGER NOT NULL DEFAULT 0"
        )
        conn.commit()

    # ── Schema migration: add archived to buckets ────────────────────────────
    if 'archived' not in bkt_cols:
        cur.execute(
            "ALTER TABLE buckets ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
        )
        conn.commit()

    # ── Schema migration: add auto_refill to buckets ─────────────────────────
    # Opts a bucket out of "Refill All" while leaving its budget and refill
    # factor intact, so it can still be topped up by hand one refill at a time.
    # A factor of 0 could not express this: it zeroes the amount everywhere,
    # including a manual refill. Defaults to 1 (included), which is what every
    # existing bucket was doing before the column existed.
    if 'auto_refill' not in bkt_cols:
        cur.execute(
            "ALTER TABLE buckets ADD COLUMN auto_refill INTEGER NOT NULL DEFAULT 1"
        )
        conn.commit()

    # ── Schema migration: add group_id to buckets ────────────────────────────
    # Grouping is a label, not a container: every bucket holds its own money and
    # answers for its own budget and refill settings, and a group only decides
    # which buckets are displayed together. NULL = ungrouped.
    #
    # This replaces the earlier sub-bucket scheme, where a bucket with children
    # became a roll-up that held nothing. That made a group a second kind of
    # bucket — one that could not take a transaction, a transfer or a refill —
    # and every write path needed a guard saying so. A label needs none.
    if 'group_id' not in bkt_cols:
        cur.execute(
            "ALTER TABLE buckets ADD COLUMN group_id INTEGER"
            " REFERENCES bucket_groups(id)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_buckets_group ON buckets(group_id)"
        )
        conn.commit()

    # ── Data migration: sub-buckets become groups ────────────────────────────
    # Each parent becomes a group of the same name and its children become
    # ordinary buckets inside it. The children already held all the money, so
    # no balance moves. The parent row itself held none by construction and is
    # dropped — unless it somehow has history, in which case it is kept as an
    # ordinary member rather than deleted.
    if 'parent_id' in bkt_cols:
        parents = cur.execute(
            """SELECT p.id, p.name, p.acct_id FROM buckets p
               WHERE EXISTS (SELECT 1 FROM buckets k WHERE k.parent_id = p.id)"""
        ).fetchall()
        for parent_id, name, acct_id in parents:
            cur.execute(
                "INSERT INTO bucket_groups (name, acct_id) VALUES (?,?)",
                (name, acct_id),
            )
            group_id = cur.lastrowid
            cur.execute(
                "UPDATE buckets SET group_id=? WHERE parent_id=?",
                (group_id, parent_id),
            )
            history = cur.execute(
                "SELECT (SELECT COUNT(*) FROM transactions WHERE bucket_id=?)"
                "     + (SELECT COUNT(*) FROM upcoming_expenses WHERE bucket_id=?)",
                (parent_id, parent_id),
            ).fetchone()[0]
            if history:
                cur.execute(
                    "UPDATE buckets SET group_id=? WHERE id=?", (group_id, parent_id))
            else:
                cur.execute("DELETE FROM buckets WHERE id=?", (parent_id,))

        # SQLite refuses to drop an indexed column, so the index goes first.
        cur.execute("DROP INDEX IF EXISTS idx_buckets_parent")
        cur.execute("ALTER TABLE buckets DROP COLUMN parent_id")
        conn.commit()

    # ── Schema migration: add refill_mode to buckets ─────────────────────────
    # How a bucket gets topped up, which auto_refill alone could not say:
    #   'scheduled' — a fixed budget x refill_factor, the original behaviour.
    #                 auto_refill then decides whether Refill All does it for
    #                 you or you trigger that same amount by hand.
    #   'adhoc'     — no fixed amount at all. Refill All always skips it and
    #                 the amount is typed per refill, so budget is only ever a
    #                 target to aim at and refill_factor has nothing to apply
    #                 to. The stored factor is left alone for the day the
    #                 bucket is switched back to scheduled.
    # Defaults to 'scheduled', which is what every existing bucket was doing
    # before the column existed.
    if 'refill_mode' not in bkt_cols:
        cur.execute(
            "ALTER TABLE buckets ADD COLUMN refill_mode TEXT NOT NULL"
            " DEFAULT 'scheduled'"
        )
        conn.commit()

    # ── Schema migration: add linked_tx_id / deleted to transactions ─────────
    tx_cols = [r[1] for r in cur.execute("PRAGMA table_info(transactions)").fetchall()]
    if 'deleted' not in tx_cols:
        cur.execute(
            "ALTER TABLE transactions ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0"
        )
        conn.commit()

    if 'linked_tx_id' not in tx_cols:
        cur.execute(
            "ALTER TABLE transactions ADD COLUMN linked_tx_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL"
        )
        # Best-effort: link existing transfer pairs by matching note + date + amount
        cur.execute("""
            UPDATE transactions SET linked_tx_id = (
                SELECT t2.id FROM transactions t2
                WHERE t2.note = 'Transfer from bucket #' || transactions.bucket_id
                  AND t2.tx_date = transactions.tx_date
                  AND t2.amount = -transactions.amount
                LIMIT 1
            )
            WHERE note LIKE 'Transfer to bucket #%' AND linked_tx_id IS NULL
        """)
        cur.execute("""
            UPDATE transactions SET linked_tx_id = (
                SELECT t2.id FROM transactions t2
                WHERE t2.note = 'Transfer to bucket #' || transactions.bucket_id
                  AND t2.tx_date = transactions.tx_date
                  AND t2.amount = -transactions.amount
                LIMIT 1
            )
            WHERE note LIKE 'Transfer from bucket #%' AND linked_tx_id IS NULL
        """)

    # ── Schema migration: add receipt_id to transactions ─────────────────────
    # Groups the rows produced from one uploaded receipt under a shared id, so
    # a mis-parsed batch can be reviewed or soft-deleted as a unit instead of
    # row by row. NULL for everything entered by hand.
    if 'receipt_id' not in tx_cols:
        cur.execute("ALTER TABLE transactions ADD COLUMN receipt_id TEXT")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_transactions_receipt"
            " ON transactions(receipt_id)"
        )
        conn.commit()

    # ── Schema migration: add tag_id to transactions ─────────────────────
    # One tag per transaction, so this is a column and not a join table: a
    # transaction is either marked or it is not, and the ledger never has to ask
    # which of several labels to show. NULL = untagged.
    #
    # A tag is a label, like a bucket group: it decides which rows a filtered
    # view lists and nothing else. No balance, budget or refill reads it, so
    # tagging and untagging move no money.
    #
    # Tags hang off the user rather than an account, because the things people
    # want to find again — a holiday, a house move, a tax year — cut across
    # accounts and buckets. ON DELETE SET NULL so removing a tag untags its
    # transactions instead of taking them with it.
    if 'tag_id' not in tx_cols:
        cur.execute(
            "ALTER TABLE transactions ADD COLUMN tag_id INTEGER"
            " REFERENCES tags(id) ON DELETE SET NULL"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_transactions_tag"
            " ON transactions(tag_id)"
        )
        conn.commit()

    # ── Schema migration: add split_id to transactions ───────────────────
    # Points a transaction at the purchase it is one leg of. NULL -- which is
    # the normal case -- means an ordinary standalone transaction, and the
    # ledger renders it exactly as before.
    #
    # ON DELETE SET NULL so dropping a split leaves its legs behind as
    # ordinary transactions rather than taking the money with it.
    if 'split_id' not in tx_cols:
        cur.execute(
            "ALTER TABLE transactions ADD COLUMN split_id INTEGER"
            " REFERENCES tx_splits(id) ON DELETE SET NULL"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_transactions_split"
            " ON transactions(split_id)"
        )
        # Rows from a scanned receipt are already a split in everything but
        # name, so carry them over: one tx_splits row per receipt_id, the
        # vendor taken from the "Costco — eggs, milk" note prefix the scanner
        # writes, and the total summed from the legs it produced.
        for r in cur.execute(
            """SELECT t.receipt_id AS rid,
                      MIN(a.user_id) AS user_id,
                      SUM(t.amount)  AS total,
                      MIN(t.note)    AS note
                 FROM transactions t
                 JOIN buckets b  ON b.id = t.bucket_id
                 JOIN accounts a ON a.id = b.acct_id
                WHERE t.receipt_id IS NOT NULL AND t.deleted = 0
                GROUP BY t.receipt_id""").fetchall():
            vendor = (r['note'] or '').split('—')[0].strip()[:60]
            cur.execute(
                "INSERT INTO tx_splits (user_id, vendor, total) VALUES (?,?,?)",
                (r['user_id'], vendor, round(r['total'], 2)),
            )
            cur.execute(
                "UPDATE transactions SET split_id=? WHERE receipt_id=?",
                (cur.lastrowid, r['rid']),
            )
        conn.commit()

    # ── Schema migration: add batch_id to transactions ───────────────────
    # Points a refill credit at the "Refill All" run it was part of. NULL --
    # the normal case, and the case for every single-bucket refill -- means the
    # row stands on its own and the ledger renders it exactly as before.
    #
    # The Settlement debit that funds the run is deliberately left NULL here:
    # folding it in with the credits would make the rolled-up line sum to zero,
    # so it keeps its own row and the batch points at it instead.
    #
    # ON DELETE SET NULL so dropping a batch leaves its legs behind as ordinary
    # refills rather than taking the money with it.
    #
    # Refills already in the ledger stay as they are -- there is no backfill
    # here, unlike the one that carried scanned receipts onto splits above. A
    # receipt_id said exactly which rows belonged together; a past refill left
    # no such mark, so they could only be regrouped by guessing from note and
    # date, and two runs on one day -- or a single refill alongside a run --
    # would be merged into a line that claims to be one refill and never was.
    if 'batch_id' not in tx_cols:
        cur.execute(
            "ALTER TABLE transactions ADD COLUMN batch_id INTEGER"
            " REFERENCES refill_batches(id) ON DELETE SET NULL"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_transactions_batch"
            " ON transactions(batch_id)"
        )
        conn.commit()

    # ── Schema migration: add sort_order to transactions ────────────────
    # Lets the user hand-order transactions that share a tx_date, which a date
    # alone cannot express. Seeded to the row id so the default order stays
    # exactly what it was before (lowest id first within a day); the trigger
    # below keeps that true for new rows, so every row has a distinct rank and
    # a freshly added transaction lands at the end of its day.
    if 'sort_order' not in tx_cols:
        cur.execute(
            "ALTER TABLE transactions ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0"
        )
        cur.execute("UPDATE transactions SET sort_order = id")
        conn.commit()

    # Every INSERT site would otherwise have to remember to set sort_order; a
    # trigger makes "defaults to the row id" a property of the table instead.
    cur.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_transactions_sort_order
        AFTER INSERT ON transactions
        FOR EACH ROW WHEN NEW.sort_order = 0
        BEGIN
            UPDATE transactions SET sort_order = NEW.id WHERE id = NEW.id;
        END;
    """)

    # ── Schema migration: add sort_order to accounts ──────────────────
    # The dashboard lets the user drag account tiles into the order they think
    # in, which a name cannot express. Seeded per user in the alphabetical order
    # the tiles were drawn in until now, so upgrading moves nothing on screen.
    acct_cols = [r[1] for r in cur.execute("PRAGMA table_info(accounts)").fetchall()]
    if 'sort_order' not in acct_cols:
        cur.execute(
            "ALTER TABLE accounts ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0"
        )
        for (uid,) in cur.execute("SELECT DISTINCT user_id FROM accounts").fetchall():
            rows = cur.execute(
                "SELECT id FROM accounts WHERE user_id=? ORDER BY name", (uid,)
            ).fetchall()
            cur.executemany(
                "UPDATE accounts SET sort_order=? WHERE id=?",
                [(n, r[0]) for n, r in enumerate(rows, 1)],
            )
        conn.commit()

    # A new account belongs at the end of its owner's grid. A trigger keeps that
    # true without every INSERT site having to know the rule.
    cur.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_accounts_sort_order
        AFTER INSERT ON accounts
        FOR EACH ROW WHEN NEW.sort_order = 0
        BEGIN
            UPDATE accounts SET sort_order = (
                SELECT COALESCE(MAX(sort_order), 0) + 1
                FROM accounts WHERE user_id = NEW.user_id
            ) WHERE id = NEW.id;
        END;
    """)

    conn.commit()

    # ── Indexes for the hot read paths ───────────────────────────────────────
    # Created unconditionally rather than inside a column migration, so a
    # database that pre-dates them picks them up on the next start.
    #
    # Every balance, refill-MTD and opening-balance figure sums one bucket's
    # own live transactions, and the buckets page asks for all three per
    # bucket. Without an index each of those is a full table scan. The column
    # order follows how they filter — bucket first, then the deleted flag, then
    # the date range — and carrying `amount` as the last column makes the index
    # covering, so the sums never touch the table at all.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_transactions_bucket"
        " ON transactions(bucket_id, deleted, tx_date, amount)"
    )
    # The ledger reaches transactions through the account's buckets, so this
    # join runs on every transactions page load.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_buckets_acct ON buckets(acct_id)"
    )
    conn.commit()

    if not seed:
        cur.execute("PRAGMA foreign_keys = ON")
        conn.commit()
        conn.close()
        return

    # ── Seed default user if not present ──────────────────────────────────────
    default_user = cur.execute(
        "SELECT id FROM users WHERE LOWER(email)=?", (DEFAULT_USER_EMAIL.lower(),)
    ).fetchone()

    if default_user is None:
        passwd = DEFAULT_USER_PASS or gen_temp_password()
        # Always force a change on first login, so even a password that leaked
        # via the console or shell history is single-use.
        try:
            cur.execute(
                "INSERT INTO users (name, email, passwd, must_change_password) VALUES (?,?,?,1)",
                (DEFAULT_USER_NAME, DEFAULT_USER_EMAIL, hash_password(passwd)),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            # Another gunicorn worker seeded it first — app.py runs init_db() at
            # import, so every worker races here on a fresh database.
            conn.rollback()
        else:
            if not DEFAULT_USER_PASS:
                print("\n" + "=" * 70)
                print("  Seeded the initial Buckets user.")
                print(f"    Email:    {DEFAULT_USER_EMAIL}")
                print(f"    Password: {passwd}")
                print("  Shown once, right now. It must be changed at first login.")
                print("  Set BUCKETS_DEFAULT_PASSWORD before first run to choose your own.")
                print("=" * 70 + "\n", flush=True)

        default_user = cur.execute(
            "SELECT id FROM users WHERE LOWER(email)=?", (DEFAULT_USER_EMAIL.lower(),)
        ).fetchone()

    default_user_id = default_user[0]

    # ── Migrate orphaned accounts to the default user ────────────────────────
    # Accounts whose user_id references a non-existent user row
    orphaned = cur.execute(
        """SELECT a.id FROM accounts a
           LEFT JOIN users u ON u.id = a.user_id
           WHERE u.id IS NULL""",
    ).fetchall()

    if orphaned:
        ids = [r[0] for r in orphaned]
        cur.execute(
            "UPDATE accounts SET user_id=? WHERE id IN ({})".format(
                ",".join("?" * len(ids))
            ),
            [default_user_id] + ids,
        )
        conn.commit()
        print(f"[init_db] Migrated {len(ids)} orphaned account(s) to user '{DEFAULT_USER_NAME}'.")

    cur.execute("PRAGMA foreign_keys = ON")
    conn.commit()

    # ── Create Settlement bucket for any account that doesn't have one ────────
    accounts_no_settlement = cur.execute("""
        SELECT a.id FROM accounts a
        WHERE NOT EXISTS (
            SELECT 1 FROM buckets b WHERE b.acct_id = a.id AND b.is_settlement = 1
        )
    """).fetchall()
    if accounts_no_settlement:
        for row in accounts_no_settlement:
            cur.execute(
                "INSERT INTO buckets (name, budget, acct_id, refill_factor, is_settlement)"
                " VALUES ('Settlement', 0, ?, 1.0, 1)",
                (row[0],),
            )
        conn.commit()
        print(f"[init_db] Created Settlement bucket for {len(accounts_no_settlement)} account(s).")

    # ── Seed starter account + buckets for the default user if none exist ────
    acct_count = cur.execute(
        "SELECT COUNT(*) FROM accounts WHERE user_id=?", (default_user_id,)
    ).fetchone()[0]

    if acct_count == 0:
        _seed_starter_data(cur, default_user_id)
        conn.commit()
        print(f"[init_db] Seeded starter account and buckets for '{DEFAULT_USER_NAME}'.")

    conn.close()


def _seed_starter_data(cur, user_id):
    """Create a default Checking account with common buckets and sample transactions."""
    from datetime import date, timedelta

    cur.execute(
        "INSERT INTO accounts (name, user_id) VALUES (?,?)",
        ('Checking', user_id),
    )
    acct_id = cur.lastrowid

    # Settlement bucket (receives all deposits, funds refills)
    cur.execute(
        "INSERT INTO buckets (name, budget, acct_id, refill_factor, is_settlement)"
        " VALUES ('Settlement', 0, ?, 1.0, 1)",
        (acct_id,),
    )
    settlement_id = cur.lastrowid

    # Buckets: name, budget, refill_factor
    buckets_def = [
        ('Groceries',      500.00, 1.0),
        ('Rent',          1500.00, 1.0),
        ('Utilities',      200.00, 1.0),
        ('Entertainment',  150.00, 1.0),
        ('Savings',        300.00, 1.0),
    ]
    bucket_ids = {}
    for name, budget, rf in buckets_def:
        cur.execute(
            "INSERT INTO buckets (name, budget, acct_id, refill_factor) VALUES (?,?,?,?)",
            (name, budget, acct_id, rf),
        )
        bucket_ids[name] = cur.lastrowid

    # Sample transactions for current month
    today = date.today()
    def iso(delta=0):
        return (today - timedelta(days=delta)).isoformat()

    sample_tx = [
        # Refills (positive)
        (iso(28), 'Groceries',      500.00,  'Refill from Settlement', 0),
        (iso(28), 'Rent',          1500.00,  'Refill from Settlement', 1),
        (iso(28), 'Utilities',      200.00,  'Refill from Settlement', 1),
        (iso(28), 'Entertainment',  150.00,  'Refill from Settlement', 0),
        (iso(28), 'Savings',        300.00,  'Refill from Settlement', 1),
        # Spending (negative)
        (iso(20), 'Groceries',      -62.50,  'Whole Foods',      1),
        (iso(18), 'Groceries',      -38.75,  'Trader Joe\'s',    1),
        (iso(15), 'Utilities',      -95.00,  'Electric bill',    1),
        (iso(14), 'Entertainment',  -14.99,  'Netflix',          1),
        (iso(12), 'Groceries',      -45.20,  'Costco run',       0),
        (iso(10), 'Entertainment',  -55.00,  'Dinner out',       0),
        (iso(7),  'Utilities',      -42.00,  'Internet bill',    0),
        (iso(5),  'Groceries',      -29.10,  'Safeway',          0),
        (iso(3),  'Entertainment',  -12.00,  'Movie tickets',    0),
        (iso(1),  'Savings',       -100.00,  'Emergency fund',   0),
    ]

    # Seed an initial deposit into Settlement covering total budgets
    cur.execute(
        "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,?)",
        (iso(30), settlement_id, 2650.00, 'Opening deposit', 1),
    )
    # Offsetting debits from Settlement for each refill above
    for bucket_name, amount in [
        ('Groceries', 500.00), ('Rent', 1500.00), ('Utilities', 200.00),
        ('Entertainment', 150.00), ('Savings', 300.00),
    ]:
        cur.execute(
            "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,?)",
            (iso(28), settlement_id, -amount, f'Refill to {bucket_name}', 1),
        )

    for tx_date, bucket_name, amount, note, posted in sample_tx:
        cur.execute(
            "INSERT INTO transactions (tx_date, bucket_id, amount, note, posted) VALUES (?,?,?,?,?)",
            (tx_date, bucket_ids[bucket_name], amount, note, posted),
        )
