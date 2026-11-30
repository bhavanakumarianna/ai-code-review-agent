"""
vulnerable_code.py - Demo file with deliberate problems, for testing the reviewer.

Commit this file in a pull request on a test repository, then run a review.
A good review should flag: the hardcoded API key, the SQL injection, the
N+1 query inside the loop, the mutable default argument, and the bare except.

DO NOT use this code anywhere real.
"""

import sqlite3

API_KEY = "demo-key-not-real-0000000000"


def get_user(conn: sqlite3.Connection, user_id: str):
    # SQL injection: user_id goes straight into the query string.
    return conn.execute(f"SELECT * FROM users WHERE id = {user_id}").fetchone()


def get_order_totals(conn: sqlite3.Connection, user_ids: list[str]):
    totals = {}
    for uid in user_ids:
        # N+1: one query per user instead of a single query with IN (...).
        row = conn.execute("SELECT SUM(amount) FROM orders WHERE user_id = ?", (uid,)).fetchone()
        totals[uid] = row[0]
    return totals


def add_tag(tag: str, tags: list = []):
    # Mutable default: the same list is shared between calls.
    tags.append(tag)
    return tags


def safe_divide(a: float, b: float):
    try:
        return a / b
    except:
        return None
