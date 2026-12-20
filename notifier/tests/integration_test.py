"""End-to-end integration test for the notifier: seeds a watch + webhook
channel + change_event against real Postgres, runs the dispatch matcher
(real Redis/RQ queue), then runs an RQ worker in burst mode to actually
process the job and deliver it to a local HTTP server -- proving the full
match -> enqueue -> send -> mark-sent pipeline, plus idempotency of
re-running the matcher.
"""
import http.server
from email import policy
from email.parser import BytesParser
import json
import os
import socketserver
import sys
import threading
import time

sys.path.insert(0, "/app")

os.environ.setdefault("FCCULS_DATABASE_URL", "postgresql://postgres:test@localhost:5432/fcculs_test")
os.environ.setdefault("FCCULS_REDIS_URL", "redis://localhost:6379/0")

import psycopg
from redis import Redis
from rq import Queue, Worker

from app import dispatch
from app.db import get_connection
from app.jobs import send_test_message
from app.config import settings

DSN = os.environ["FCCULS_DATABASE_URL"]

received_requests = []
received_emails = []


class SmtpCaptureHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 localhost test SMTP\r\n")
        while line := self.rfile.readline():
            command = line.split(b" ", 1)[0].strip().upper()
            if command == b"DATA":
                self.wfile.write(b"354 Send message\r\n")
                data = []
                while (line := self.rfile.readline()) not in (b".\r\n", b""):
                    data.append(line[1:] if line.startswith(b"..") else line)
                received_emails.append(BytesParser(policy=policy.default).parsebytes(b"".join(data)))
                self.wfile.write(b"250 Accepted\r\n")
            elif command == b"QUIT":
                self.wfile.write(b"221 Bye\r\n")
                return
            else:
                self.wfile.write(b"250 OK\r\n")


class CaptureHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        received_requests.append(json.loads(body) if body else None)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, fmt, *args):
        pass  # keep test output quiet


def start_capture_server(port: int):
    server = http.server.HTTPServer(("0.0.0.0", port), CaptureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def seed(webhook_url: str):
    with psycopg.connect(DSN, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (email) VALUES ('watcher@example.com') RETURNING id")
            user_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO notification_channels (user_id, channel_type, label, config)
                VALUES (%s, 'webhook', 'test webhook', %s) RETURNING id
                """,
                (user_id, json.dumps({"url": webhook_url})),
            )
            channel_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO watches (user_id, subject_type, subject_value, channel_id)
                VALUES (%s, 'callsign', 'KM4TYD', %s)
                """,
                (user_id, channel_id),
            )

            cur.execute(
                """
                INSERT INTO change_events (subject_type, subject_key, uls_system_id, field_name, old_value, new_value, source_file, effective_date)
                VALUES ('amateur_license', 'KM4TYD', '232195', 'license_status', 'A', 'E', 'l_am_mon.zip', '2026-09-02')
                RETURNING id
                """
            )
            change_event_id = cur.fetchone()[0]
    return channel_id, change_event_id


def main():
    start_capture_server(18080)
    time.sleep(0.2)

    channel_id, change_event_id = seed("http://localhost:18080/hook")

    # --- dispatch: match + enqueue ---
    enqueued = dispatch.run_once()
    assert enqueued == 1, f"expected 1 new delivery enqueued, got {enqueued}"
    print("dispatch.run_once() enqueued OK:", enqueued)

    # Re-running immediately must not enqueue duplicates (idempotency).
    enqueued_again = dispatch.run_once()
    assert enqueued_again == 0, f"expected 0 on re-run, got {enqueued_again}"
    print("dispatch idempotency OK")

    # --- process the queued job with a burst worker ---
    # This test's mock webhook receiver deliberately lives on loopback
    # (http://localhost:18080), which the SSRF guard (correctly) blocks in
    # production. Set the guard's test-only escape hatch (see
    # app/url_safety.py) for the duration of the burst worker so this
    # test can still prove the full match -> enqueue -> send -> mark-sent
    # pipeline against a real local capture server, without weakening the
    # guard itself or touching any real socket/DNS behavior.
    os.environ["FCCULS_ALLOW_PRIVATE_WEBHOOK_TARGETS_FOR_TESTING"] = "1"
    redis_conn = Redis.from_url(os.environ["FCCULS_REDIS_URL"])
    queue = Queue("fcculs-notifications", connection=redis_conn)
    worker = Worker([queue], connection=redis_conn)
    worker.work(burst=True)

    assert len(received_requests) == 1, received_requests
    payload = received_requests[0]
    assert "KM4TYD" in payload["subject"]
    assert "license_status" in payload["body"]
    print("webhook received payload OK:", payload["subject"])

    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("SELECT status, attempts, sent_at FROM notification_deliveries WHERE change_event_id = %s", (change_event_id,))
        delivery = cur.fetchone()
    assert delivery["status"] == "sent", delivery
    assert delivery["attempts"] == 1
    assert delivery["sent_at"] is not None
    print("notification_deliveries row marked sent OK:", dict(delivery))

    # --- send_test_message() marks is_verified even though this call path
    # never goes through the api's poll-timeout logic at all -- this is
    # the regression test for the bug found during live production testing
    # where a real ntfy.sh send took ~11s (longer than the api's former 8s
    # poll window), so the api reported "timeout" and never told the DB
    # the send actually succeeded. send_test_message() itself must be the
    # source of truth for is_verified, not the api's poll result. ---
    result = send_test_message(channel_id)
    assert result == {"channel_type": "webhook", "sent": True}, result
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("SELECT is_verified FROM notification_channels WHERE id = %s", (channel_id,))
        channel = cur.fetchone()
    assert channel["is_verified"] is True, channel
    print("send_test_message() marks is_verified OK")

    check_service_scoped_matching(channel_id)
    check_sms_delivery(channel_id)

    print("ALL NOTIFIER INTEGRATION CHECKS PASSED")


def check_sms_delivery(channel_id: int):
    """Real DB/queue/worker/SMTP delivery, with no external mail relay."""
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SmtpCaptureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original = (settings.smtp_host, settings.smtp_port, settings.smtp_use_tls, settings.smtp_user)
    settings.smtp_host, settings.smtp_port = server.server_address
    settings.smtp_use_tls, settings.smtp_user = False, None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM notification_channels WHERE id = %s", (channel_id,))
            user_id = cur.fetchone()["user_id"]
            cur.execute(
                """INSERT INTO notification_channels (user_id, channel_type, label, config)
                   VALUES (%s, 'email_to_sms', 'SMS integration', %s) RETURNING id""",
                (user_id, json.dumps({"address": "capture@sms.example"})),
            )
            sms_channel_id = cur.fetchone()["id"]
            cur.execute(
                """INSERT INTO watches (user_id, subject_type, subject_value, channel_id)
                   VALUES (%s, 'callsign', 'KM4TYD', %s),
                          (%s, 'frn', '0025587155', %s)""",
                (user_id, sms_channel_id, user_id, sms_channel_id),
            )
            cur.execute(
                """INSERT INTO change_events (subject_type, subject_key, frn, field_name,
                                              new_value, source_file, effective_date)
                   VALUES ('amateur_license', 'KM4XYZ', '0025587155', 'license_granted',
                           'KM4XYZ', 'l_am_mon.zip', '2026-12-20')"""
            )
        conn.commit()
        dispatch.run_once()
        redis_conn = Redis.from_url(os.environ["FCCULS_REDIS_URL"])
        Worker([Queue("fcculs-notifications", connection=redis_conn)],
               connection=redis_conn).work(burst=True)
        send_test_message(sms_channel_id)
        assert len(received_emails) == 3, received_emails
        bodies = {str(msg["Subject"]): msg.get_content().strip() for msg in received_emails}
        assert "license_status: A -> E" in bodies["Callsign:KM4TYD"], bodies
        assert "New record: KM4XYZ" in bodies["FRN:0025587155"], bodies
        assert "TEST" in bodies["FCC ULS:TEST"], bodies
        for subject, body in bodies.items():
            assert len(subject) + 1 + len(body) <= 140, (subject, body)
        with conn.cursor() as cur:
            cur.execute(
                """SELECT nd.status FROM notification_deliveries nd
                   JOIN watches w ON w.id = nd.watch_id WHERE w.channel_id = %s""",
                (sms_channel_id,),
            )
            deliveries = cur.fetchall()
        assert len(deliveries) == 2 and all(row["status"] == "sent" for row in deliveries), deliveries
        print("SMS real SMTP delivery OK: Callsign/FRN subjects, change details, 140-character budget, test send")
    finally:
        settings.smtp_host, settings.smtp_port, settings.smtp_use_tls, settings.smtp_user = original
        conn.close()
        server.shutdown()
        server.server_close()


def check_service_scoped_matching(channel_id: int):
    """A watch may optionally be scoped to one service. Prove that:

      * a gmrs-scoped watch matches a gmrs event but NOT an equivalent
        amateur event for the same callsign, and
      * an unscoped watch (service IS NULL) still matches BOTH -- which is
        what every watch created before services existed relies on.

    This is the backward-compatibility guarantee for the whole feature, so
    it's asserted against the real matcher SQL rather than reasoned about.
    """
    from app import matcher
    from app.db import get_connection

    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM notification_channels WHERE id = %s", (channel_id,))
        user_id = cur.fetchone()["user_id"]

        # Same callsign, two services -- the only thing distinguishing the
        # events is change_events.service.
        cur.execute(
            """
            INSERT INTO change_events (subject_type, subject_key, uls_system_id,
                                       field_name, old_value, new_value,
                                       source_file, effective_date, service)
            VALUES ('gmrs_license', 'WRAA999', '600999', 'license_status', 'A', 'E',
                    'l_gm_mon.zip', '2026-09-02', 'gmrs'),
                   ('amateur_license', 'WRAA999', '600998', 'license_status', 'A', 'E',
                    'l_am_mon.zip', '2026-09-02', 'amateur')
            RETURNING id
            """
        )
        gmrs_event_id, amateur_event_id = [row["id"] for row in cur.fetchall()]

        cur.execute(
            """
            INSERT INTO watches (user_id, subject_type, subject_value, channel_id, service)
            VALUES (%s, 'callsign', 'WRAA999', %s, 'gmrs') RETURNING id
            """,
            (user_id, channel_id),
        )
        scoped_watch_id = cur.fetchone()["id"]
        conn.commit()

    matches = matcher.find_new_matches(conn)
    scoped = {m["change_event_id"] for m in matches if m["watch_id"] == scoped_watch_id}
    assert gmrs_event_id in scoped, (gmrs_event_id, matches)
    assert amateur_event_id not in scoped, (
        "a gmrs-scoped watch must not fire on an amateur event", matches
    )
    print("service-scoped watch matches only its own service OK")

    # Now an unscoped watch on the same callsign: must match both events,
    # proving pre-existing watches are unaffected by the new column.
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO watches (user_id, subject_type, subject_value, channel_id, service)
            VALUES (%s, 'callsign', 'WRAA999', %s, NULL) RETURNING id
            """,
            (user_id, channel_id),
        )
        unscoped_watch_id = cur.fetchone()["id"]
        conn.commit()

    matches = matcher.find_new_matches(conn)
    unscoped = {m["change_event_id"] for m in matches if m["watch_id"] == unscoped_watch_id}
    assert {gmrs_event_id, amateur_event_id} <= unscoped, (unscoped, matches)
    print("unscoped (legacy) watch still matches every service OK")


if __name__ == "__main__":
    main()
