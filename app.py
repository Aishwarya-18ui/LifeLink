import os
import re
import time

import psycopg2
from psycopg2 import errors
from psycopg2.extras import RealDictCursor
from psycopg2.extensions import connection as PgConnection

from flask import (
    Flask, render_template, request,
    session, redirect, url_for
)

from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

from dotenv import load_dotenv


# =====================================================
# CONFIGURATION
# =====================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

load_dotenv(
    dotenv_path=os.path.join(BASE_DIR, ".env"),
    override=True
)

app = Flask(__name__)

app.secret_key = (
    os.environ.get("LIFELINK_SECRET_KEY")
    or os.urandom(32)
)

DATABASE_URL = os.environ.get("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is missing from the .env file!"
    )


# =====================================================
# POSTGRESQL CONNECTION
# =====================================================

class DatabaseConnection(PgConnection):

    def execute(self, query, params=None):

        cursor = self.cursor()
        cursor.execute(query, params or ())
        return cursor


def get_db():

    conn = psycopg2.connect(
        DATABASE_URL,
        connection_factory=DatabaseConnection,
        cursor_factory=RealDictCursor,
        connect_timeout=15
    )

    return conn


# =====================================================
# BLOOD GROUP COMPATIBILITY
# =====================================================

COMPATIBLE_DONORS = {
    "A+": ["A+", "A-", "O+", "O-"],
    "A-": ["A-", "O-"],
    "B+": ["B+", "B-", "O+", "O-"],
    "B-": ["B-", "O-"],
    "AB+": ["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"],
    "AB-": ["A-", "B-", "AB-", "O-"],
    "O+": ["O+", "O-"],
    "O-": ["O-"]
}

ACTIVE_STATUSES = (
    "pending",
    "open",
    "pending admin approval",
    "accepted"
)

PENDING_STATUSES = (
    "pending",
    "open",
    "pending admin approval"
)


# =====================================================
# LOCATION NORMALIZATION
# =====================================================

def normalize_location(location):

    location = (location or "").strip().lower()

    location = re.sub(r"[^a-z0-9\s]", " ", location)
    location = re.sub(r"\s+", " ", location).strip()

    replacements = {
        "banglore": "bengaluru",
        "bangalore": "bengaluru",
        "blr": "bengaluru",
        "andhra": "andhra pradesh",
        "ap": "andhra pradesh"
    }

    words = location.split()

    return " ".join(
        replacements.get(word, word)
        for word in words
    )


def location_match_score(donor_location, request_location):

    donor_location = normalize_location(donor_location)
    request_location = normalize_location(request_location)

    if not donor_location or not request_location:
        return 2

    if donor_location == request_location:
        return 0

    if (
        donor_location in request_location
        or request_location in donor_location
    ):
        return 1

    donor_words = set(donor_location.split())
    request_words = set(request_location.split())

    if donor_words.intersection(request_words):
        return 1

    return 2


# =====================================================
# DATABASE INITIALIZATION
# =====================================================

def init_db():

    conn = get_db()

    try:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS donors (
                id SERIAL PRIMARY KEY,
                full_name TEXT NOT NULL,
                age INTEGER NOT NULL,
                blood_group TEXT NOT NULL,
                location TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS blood_requests (
                id SERIAL PRIMARY KEY,
                patient_name TEXT NOT NULL,
                blood_group TEXT NOT NULL,
                hospital TEXT NOT NULL,
                location TEXT NOT NULL,
                phone TEXT NOT NULL,
                status TEXT DEFAULT 'Pending',
                assigned_donor_id INTEGER
                    REFERENCES donors(id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS login_attempts (
                email TEXT PRIMARY KEY,
                attempts INTEGER DEFAULT 0,
                locked_until DOUBLE PRECISION DEFAULT 0
            )
        """)

        # Safe migrations for existing PostgreSQL tables.

        conn.execute("""
            ALTER TABLE blood_requests
            ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'Pending'
        """)

        conn.execute("""
            ALTER TABLE blood_requests
            ADD COLUMN IF NOT EXISTS assigned_donor_id INTEGER
            REFERENCES donors(id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_requests_assigned_donor
            ON blood_requests(assigned_donor_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_requests_status
            ON blood_requests(status)
        """)

        conn.commit()

    except psycopg2.Error:

        conn.rollback()
        raise

    finally:
        conn.close()

    backfill_existing_requests()


# =====================================================
# FIND AVAILABLE COMPATIBLE DONOR
# =====================================================

def find_matching_donor_in_transaction(
    conn,
    blood_group,
    location
):

    # Serialize donor allocation to prevent double assignment.
    conn.execute(
        "SELECT pg_advisory_xact_lock(458701)"
    )

    blood_group = (blood_group or "").strip().upper()

    compatible_groups = COMPATIBLE_DONORS.get(
        blood_group,
        []
    )

    if not compatible_groups:
        return None

    group_placeholders = ",".join(
        ["%s"] * len(compatible_groups)
    )

    status_placeholders = ",".join(
        ["%s"] * len(ACTIVE_STATUSES)
    )

    donors = conn.execute(
        f"""
        SELECT donors.*

        FROM donors

        WHERE UPPER(TRIM(donors.blood_group))
        IN ({group_placeholders})

        AND NOT EXISTS (

            SELECT 1
            FROM blood_requests

            WHERE blood_requests.assigned_donor_id = donors.id

            AND LOWER(TRIM(
                COALESCE(blood_requests.status, '')
            )) IN ({status_placeholders})

        )

        ORDER BY donors.id ASC
        """,
        (*compatible_groups, *ACTIVE_STATUSES)
    ).fetchall()

    if not donors:
        return None

    donors = sorted(
        donors,
        key=lambda donor: (
            location_match_score(
                donor["location"],
                location
            ),
            donor["id"]
        )
    )

    return donors[0]


# =====================================================
# RE-MATCH EXISTING REQUESTS
# =====================================================

def backfill_existing_requests():

    conn = get_db()

    try:

        conn.execute("BEGIN")

        old_requests = conn.execute("""
            SELECT *
            FROM blood_requests

            WHERE assigned_donor_id IS NULL

            AND LOWER(TRIM(
                COALESCE(status, '')
            )) NOT IN ('accepted', 'rejected')

            ORDER BY id ASC
        """).fetchall()

        for req in old_requests:

            donor = find_matching_donor_in_transaction(
                conn,
                req["blood_group"],
                req["location"]
            )

            if donor:

                conn.execute("""
                    UPDATE blood_requests

                    SET assigned_donor_id = %s,
                        status = 'Pending Admin Approval'

                    WHERE id = %s
                    AND assigned_donor_id IS NULL
                """, (
                    donor["id"],
                    req["id"]
                ))

            else:

                conn.execute("""
                    UPDATE blood_requests

                    SET status = 'No Matching Donor'

                    WHERE id = %s
                    AND assigned_donor_id IS NULL
                """, (req["id"],))

        conn.execute("""
            UPDATE blood_requests

            SET status = 'Pending Admin Approval'

            WHERE assigned_donor_id IS NOT NULL

            AND LOWER(TRIM(
                COALESCE(status, '')
            )) IN ('pending', 'open')
        """)

        conn.commit()

    except psycopg2.Error:

        conn.rollback()
        raise

    finally:
        conn.close()


# =====================================================
# HOME
# =====================================================

@app.route("/")
def home():

    return render_template("index.html")


# =====================================================
# DONOR REGISTRATION
# =====================================================

@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        full_name = request.form.get(
            "full_name", ""
        ).strip()

        age = request.form.get("age", "")

        blood_group = request.form.get(
            "blood_group", ""
        ).strip().upper()

        location = request.form.get(
            "location", ""
        ).strip()

        phone = request.form.get(
            "phone", ""
        ).strip()

        email = request.form.get(
            "email", ""
        ).strip().lower()

        password = request.form.get(
            "password", ""
        )

        try:
            age = int(age)
        except (ValueError, TypeError):
            return "Please enter a valid age!"

        if age < 18 or age > 100:
            return "Please enter a valid donor age!"

        if len(password) < 8:
            return "Password must contain at least 8 characters!"

        if blood_group not in COMPATIBLE_DONORS:
            return "Invalid blood group!"

        if not all([
            full_name, location, phone, email, password
        ]):
            return "Please fill in all fields!"

        conn = get_db()

        try:

            hashed_password = generate_password_hash(password)

            conn.execute("""
                INSERT INTO donors (
                    full_name,
                    age,
                    blood_group,
                    location,
                    phone,
                    email,
                    password
                )

                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                full_name,
                age,
                blood_group,
                location,
                phone,
                email,
                hashed_password
            ))

            conn.commit()

        except errors.UniqueViolation:

            conn.rollback()
            return "This email is already registered!"

        except psycopg2.Error:

            conn.rollback()
            app.logger.exception("Donor registration failed")
            return "Unable to register. Please try again.", 500

        finally:
            conn.close()

        return redirect(url_for("login"))

    return render_template("register.html")


# =====================================================
# DONOR LOGIN
# =====================================================

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        email = request.form.get(
            "email", ""
        ).strip().lower()

        password = request.form.get(
            "password", ""
        )

        conn = get_db()

        try:

            now = time.time()

            record = conn.execute("""
                SELECT *
                FROM login_attempts
                WHERE email = %s
            """, (email,)).fetchone()

            attempts = record["attempts"] if record else 0

            locked_until = (
                record["locked_until"] if record else 0
            )

            if locked_until > now:
                return (
                    "Too many failed attempts. "
                    "Try again after 5 minutes."
                )

            if locked_until and locked_until <= now:
                attempts = 0

            donor = conn.execute("""
                SELECT *
                FROM donors
                WHERE email = %s
            """, (email,)).fetchone()

            if donor and check_password_hash(
                donor["password"],
                password
            ):

                conn.execute("""
                    DELETE FROM login_attempts
                    WHERE email = %s
                """, (email,))

                conn.commit()

                session.clear()
                session["donor_id"] = donor["id"]

                return redirect(url_for("dashboard"))

            attempts += 1

            new_lock = now + 300 if attempts >= 5 else 0

            conn.execute("""
                INSERT INTO login_attempts (
                    email,
                    attempts,
                    locked_until
                )

                VALUES (%s, %s, %s)

                ON CONFLICT(email) DO UPDATE SET
                    attempts = EXCLUDED.attempts,
                    locked_until = EXCLUDED.locked_until
            """, (email, attempts, new_lock))

            conn.commit()

            if attempts >= 5:
                return (
                    "Too many failed attempts. "
                    "Try again after 5 minutes."
                )

            return "Invalid email or password!"

        except psycopg2.Error:

            conn.rollback()
            app.logger.exception("Login database error")
            return "Unable to log in. Please try again.", 500

        finally:
            conn.close()

    return render_template("login.html")


# =====================================================
# DONOR DASHBOARD
# =====================================================

@app.route("/dashboard")
def dashboard():

    if "donor_id" not in session:
        return redirect(url_for("login"))

    conn = get_db()

    try:

        donor = conn.execute("""
            SELECT *
            FROM donors
            WHERE id = %s
        """, (session["donor_id"],)).fetchone()

    finally:
        conn.close()

    if donor is None:
        session.clear()
        return redirect(url_for("login"))

    return render_template(
        "dashboard.html",
        donor=donor
    )


# =====================================================
# DONOR LOGOUT
# =====================================================

@app.route("/logout")
def logout():

    session.pop("donor_id", None)

    return redirect(url_for("login"))


# =====================================================
# FIND DONORS
# =====================================================

@app.route("/find-donors")
def find_donors():

    blood_group = request.args.get(
        "blood_group", ""
    ).strip().upper()

    location = request.args.get(
        "location", ""
    ).strip()

    donors = []

    if blood_group and location:

        compatible_groups = COMPATIBLE_DONORS.get(
            blood_group,
            []
        )

        if compatible_groups:

            conn = get_db()

            try:

                placeholders = ",".join(
                    ["%s"] * len(compatible_groups)
                )

                candidates = conn.execute(
                    f"""
                    SELECT
                        full_name,
                        blood_group,
                        location

                    FROM donors

                    WHERE UPPER(TRIM(blood_group))
                    IN ({placeholders})

                    ORDER BY id ASC
                    """,
                    tuple(compatible_groups)
                ).fetchall()

            finally:
                conn.close()

            donors = sorted(
                candidates,
                key=lambda donor: location_match_score(
                    donor["location"],
                    location
                )
            )

    return render_template(
        "find_donors.html",
        donors=donors,
        searched=bool(blood_group and location)
    )


# =====================================================
# SUBMIT BLOOD REQUEST
# =====================================================

@app.route("/request-blood", methods=["GET", "POST"])
def request_blood():

    if request.method == "POST":

        patient_name = request.form.get(
            "patient_name", ""
        ).strip()

        blood_group = request.form.get(
            "blood_group", ""
        ).strip().upper()

        hospital = request.form.get(
            "hospital", ""
        ).strip()

        location = request.form.get(
            "location", ""
        ).strip()

        phone = request.form.get(
            "phone", ""
        ).strip()

        if not all([
            patient_name, blood_group,
            hospital, location, phone
        ]):
            return "Please fill in all required fields!"

        if blood_group not in COMPATIBLE_DONORS:
            return "Please select a valid blood group!"

        conn = get_db()

        try:

            conn.execute("BEGIN")

            donor = find_matching_donor_in_transaction(
                conn,
                blood_group,
                location
            )

            donor_id = donor["id"] if donor else None

            status = (
                "Pending Admin Approval"
                if donor
                else "No Matching Donor"
            )

            conn.execute("""
                INSERT INTO blood_requests (
                    patient_name,
                    blood_group,
                    hospital,
                    location,
                    phone,
                    status,
                    assigned_donor_id
                )

                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                patient_name,
                blood_group,
                hospital,
                location,
                phone,
                status,
                donor_id
            ))

            conn.commit()

        except psycopg2.Error:

            conn.rollback()
            app.logger.exception("Blood request failed")

            return (
                "Unable to submit your request. "
                "Please try again."
            ), 500

        finally:
            conn.close()

        return render_template(
            "request_result.html",
            donor=donor,
            status=status
        )

    return render_template("request_blood.html")


# =====================================================
# ADMIN LOGIN
# =====================================================

@app.route("/admin-login", methods=["GET", "POST"])
def admin_login():

    if request.method == "POST":

        username = request.form.get(
            "username", ""
        ).strip()

        password = request.form.get(
            "password", ""
        )

        admin_username = os.environ.get(
            "LIFELINK_ADMIN_USERNAME", ""
        ).strip()

        admin_password = os.environ.get(
            "LIFELINK_ADMIN_PASSWORD", ""
        )

        if (
            admin_username
            and admin_password
            and username == admin_username
            and password == admin_password
        ):

            session.clear()
            session["is_admin"] = True

            return redirect(url_for("admin_dashboard"))

        return "Invalid admin username or password!"

    return render_template("admin_login.html")


# =====================================================
# ADMIN DASHBOARD
# =====================================================

@app.route("/admin-dashboard")
def admin_dashboard():

    if not session.get("is_admin"):
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        requests = conn.execute("""
            SELECT
                blood_requests.*,

                donors.full_name AS donor_name,
                donors.blood_group AS donor_blood_group,
                donors.location AS donor_location,
                donors.phone AS donor_phone,
                donors.email AS donor_email

            FROM blood_requests

            LEFT JOIN donors
                ON blood_requests.assigned_donor_id = donors.id

            ORDER BY blood_requests.id DESC
        """).fetchall()

        total_requests = conn.execute("""
            SELECT COUNT(*) AS total
            FROM blood_requests
        """).fetchone()["total"]

        total_donors = conn.execute("""
            SELECT COUNT(*) AS total
            FROM donors
        """).fetchone()["total"]

        pending_count = conn.execute("""
            SELECT COUNT(*) AS total
            FROM blood_requests

            WHERE LOWER(TRIM(COALESCE(status, '')))
            IN (
                'pending',
                'open',
                'pending admin approval'
            )
        """).fetchone()["total"]

        accepted_count = conn.execute("""
            SELECT COUNT(*) AS total
            FROM blood_requests

            WHERE LOWER(TRIM(COALESCE(status, '')))
            = 'accepted'
        """).fetchone()["total"]

        rejected_count = conn.execute("""
            SELECT COUNT(*) AS total
            FROM blood_requests

            WHERE LOWER(TRIM(COALESCE(status, '')))
            = 'rejected'
        """).fetchone()["total"]

        unmatched_count = conn.execute("""
            SELECT COUNT(*) AS total
            FROM blood_requests

            WHERE assigned_donor_id IS NULL
        """).fetchone()["total"]

    finally:
        conn.close()

    return render_template(
        "admin_dashboard.html",
        requests=requests,
        total_donors=total_donors,
        total_requests=total_requests,
        pending_count=pending_count,
        accepted_count=accepted_count,
        rejected_count=rejected_count,
        unmatched_count=unmatched_count
    )


# =====================================================
# ADMIN ACCEPT
# =====================================================

@app.route(
    "/admin-accept/<int:request_id>",
    methods=["POST"]
)
def admin_accept(request_id):

    if not session.get("is_admin"):
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        conn.execute("BEGIN")

        # Use the same lock as donor allocation.
        conn.execute(
            "SELECT pg_advisory_xact_lock(458701)"
        )

        blood_request = conn.execute("""
            SELECT *
            FROM blood_requests
            WHERE id = %s
            FOR UPDATE
        """, (request_id,)).fetchone()

        if blood_request is None:
            conn.rollback()
            return "Blood request not found!", 404

        current_status = (
            blood_request["status"] or ""
        ).strip().lower()

        if current_status not in PENDING_STATUSES:
            conn.rollback()
            return "This request is not awaiting approval!", 400

        donor_id = blood_request["assigned_donor_id"]

        if donor_id is None:
            conn.rollback()
            return (
                "Cannot accept a request without a matched donor!"
            ), 400

        donor = conn.execute("""
            SELECT *
            FROM donors
            WHERE id = %s
            FOR UPDATE
        """, (donor_id,)).fetchone()

        if donor is None:
            conn.rollback()
            return "The assigned donor no longer exists!", 400

        compatible_groups = COMPATIBLE_DONORS.get(
            (blood_request["blood_group"] or "").strip().upper(),
            []
        )

        if (
            donor["blood_group"].strip().upper()
            not in compatible_groups
        ):
            conn.rollback()
            return (
                "The assigned donor's blood group is incompatible!"
            ), 400

        status_placeholders = ",".join(
            ["%s"] * len(ACTIVE_STATUSES)
        )

        other_reservation = conn.execute(
            f"""
            SELECT id
            FROM blood_requests

            WHERE assigned_donor_id = %s
            AND id != %s

            AND LOWER(TRIM(
                COALESCE(status, '')
            )) IN ({status_placeholders})

            LIMIT 1
            """,
            (donor_id, request_id, *ACTIVE_STATUSES)
        ).fetchone()

        if other_reservation:
            conn.rollback()
            return (
                "This donor is already assigned to another active request."
            ), 409

        conn.execute("""
            UPDATE blood_requests
            SET status = 'Accepted'
            WHERE id = %s
        """, (request_id,))

        conn.commit()

    except psycopg2.Error:

        conn.rollback()
        app.logger.exception("Admin accept failed")

        return (
            "Unable to accept this request. Please try again."
        ), 500

    finally:
        conn.close()

    return redirect(url_for("admin_dashboard"))


# =====================================================
# ADMIN REJECT
# =====================================================

@app.route(
    "/admin-reject/<int:request_id>",
    methods=["POST"]
)
def admin_reject(request_id):

    if not session.get("is_admin"):
        return redirect(url_for("admin_login"))

    conn = get_db()

    try:

        conn.execute("BEGIN")

        conn.execute(
            "SELECT pg_advisory_xact_lock(458701)"
        )

        blood_request = conn.execute("""
            SELECT *
            FROM blood_requests
            WHERE id = %s
            FOR UPDATE
        """, (request_id,)).fetchone()

        if blood_request is None:
            conn.rollback()
            return "Blood request not found!", 404

        current_status = (
            blood_request["status"] or ""
        ).strip().lower()

        if current_status not in PENDING_STATUSES:
            conn.rollback()
            return "This request is not awaiting approval!", 400

        # Retain donor ID as historical information.

        conn.execute("""
            UPDATE blood_requests
            SET status = 'Rejected'
            WHERE id = %s
        """, (request_id,))

        conn.commit()

    except psycopg2.Error:

        conn.rollback()
        app.logger.exception("Admin rejection failed")

        return (
            "Unable to reject this request. Please try again."
        ), 500

    finally:
        conn.close()

    return redirect(url_for("admin_dashboard"))


# =====================================================
# ADMIN LOGOUT
# =====================================================

@app.route("/admin-logout")
def admin_logout():

    session.pop("is_admin", None)

    return redirect(url_for("admin_login"))


# =====================================================
# INITIALIZE DATABASE
# =====================================================

init_db()


# =====================================================
# RUN APPLICATION
# =====================================================

if __name__ == "__main__":

    app.run(
        debug=False,
        use_reloader=False
    )