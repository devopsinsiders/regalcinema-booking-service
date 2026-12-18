import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://regalcinema_user:regalcinema_password@postgres:5432/regal_cinema")
JWT_SECRET = os.getenv("JWT_SECRET", "regalcinema-super-secret-jwt-key-2026")
WALLET_SERVICE_URL = os.getenv("WALLET_SERVICE_URL", "http://wallet-service:8003")
INTERNAL_SERVICE_KEY = os.getenv("INTERNAL_SERVICE_KEY", "regalcinema-internal-service-secret")
LOCK_MINUTES = 7

app = FastAPI(title="RegalCinema Booking Service", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@contextmanager
def get_db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def decode_user_id_optional(authorization: str | None = Header(default=None)) -> int | None:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        return int(payload["sub"])
    except jwt.InvalidTokenError:
        return None


def get_current_user_id(authorization: str | None = Header(default=None)) -> int:
    user_id = decode_user_id_optional(authorization)
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user_id


class SeatSelectionRequest(BaseModel):
    showtime_id: int
    seat_ids: list[int] = Field(min_length=1, max_length=10)


def serialize_booking(row: dict, seats: list[dict]) -> dict:
    item = dict(row)
    item["total_amount_inr"] = float(item["total_amount_inr"])
    item["show_date"] = item["show_date"].isoformat()
    item["show_time"] = item["show_time"].strftime("%H:%M")
    item["created_at"] = item["created_at"].isoformat()
    if item.get("cancelled_at"):
        item["cancelled_at"] = item["cancelled_at"].isoformat()
    item["seats"] = seats
    return item


@app.get("/")
def root():
    return {
        "theatre": "RegalCinema",
        "service": "booking-service",
        "status": "ok",
        "health": "/api/bookings/health",
        "docs": "/docs",
    }


@app.get("/api/bookings/health")
def health():
    return {"status": "ok", "service": "booking-service"}


@app.get("/api/bookings/showtimes/{showtime_id}/seats")
def get_showtime_seat_status(showtime_id: int, user_id: int | None = Depends(decode_user_id_optional)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM booking.seat_locks WHERE expires_at < NOW()")
            cur.execute(
                "SELECT seat_id FROM booking.booking_seats WHERE showtime_id = %s AND is_active = TRUE",
                (showtime_id,),
            )
            booked_ids = [r["seat_id"] for r in cur.fetchall()]

            cur.execute(
                "SELECT seat_id, user_id, expires_at FROM booking.seat_locks WHERE showtime_id = %s",
                (showtime_id,),
            )
            locked_by_me = []
            locked_by_others = []
            my_lock_expires_at = None
            for r in cur.fetchall():
                if user_id is not None and r["user_id"] == user_id:
                    locked_by_me.append(r["seat_id"])
                    my_lock_expires_at = r["expires_at"].isoformat()
                else:
                    locked_by_others.append(r["seat_id"])

    return {
        "showtime_id": showtime_id,
        "booked_seat_ids": booked_ids,
        "locked_by_me_ids": locked_by_me,
        "locked_by_others_ids": locked_by_others,
        "my_lock_expires_at": my_lock_expires_at,
    }


@app.post("/api/bookings/lock")
def lock_seats(req: SeatSelectionRequest, user_id: int = Depends(get_current_user_id)):
    seat_ids = sorted(set(req.seat_ids))
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=LOCK_MINUTES)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM booking.seat_locks WHERE expires_at < NOW()")

            # Verify seats exist
            cur.execute(
                "SELECT id, seat_label, tier, price_inr::float AS price_inr FROM catalog.seats WHERE id = ANY(%s)",
                (seat_ids,),
            )
            seats = cur.fetchall()
            if len(seats) != len(seat_ids):
                raise HTTPException(status_code=400, detail="One or more selected seats do not exist")

            # Check if any seat is already booked
            cur.execute(
                """
                SELECT seat_label FROM booking.booking_seats
                WHERE showtime_id = %s AND seat_id = ANY(%s) AND is_active = TRUE
                FOR UPDATE
                """,
                (req.showtime_id, seat_ids),
            )
            already_booked = [r["seat_label"] for r in cur.fetchall()]
            if already_booked:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Seats already booked: {', '.join(already_booked)}",
                )

            # Check if any seat is locked by another user
            cur.execute(
                """
                SELECT seat_id FROM booking.seat_locks
                WHERE showtime_id = %s AND seat_id = ANY(%s) AND user_id <> %s
                FOR UPDATE
                """,
                (req.showtime_id, seat_ids, user_id),
            )
            locked_others = cur.fetchall()
            if locked_others:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="One or more selected seats are currently held by another customer",
                )

            # Clear user's previous locks for this showtime and lock new selection
            cur.execute(
                "DELETE FROM booking.seat_locks WHERE showtime_id = %s AND user_id = %s",
                (req.showtime_id, user_id),
            )
            for sid in seat_ids:
                cur.execute(
                    """
                    INSERT INTO booking.seat_locks (showtime_id, seat_id, user_id, expires_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (req.showtime_id, sid, user_id, expires_at),
                )

    total = sum(s["price_inr"] for s in seats)
    return {
        "showtime_id": req.showtime_id,
        "seats": [dict(s) for s in seats],
        "total_amount_inr": total,
        "expires_at": expires_at.isoformat(),
    }


@app.delete("/api/bookings/lock/{showtime_id}")
def release_locks(showtime_id: int, user_id: int = Depends(get_current_user_id)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM booking.seat_locks WHERE showtime_id = %s AND user_id = %s",
                (showtime_id, user_id),
            )
    return {"status": "released"}


@app.post("/api/bookings/confirm", status_code=status.HTTP_201_CREATED)
def confirm_booking(req: SeatSelectionRequest, user_id: int = Depends(get_current_user_id)):
    seat_ids = sorted(set(req.seat_ids))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM booking.seat_locks WHERE expires_at < NOW()")

            # Fetch showtime & movie
            cur.execute(
                """
                SELECT s.id, s.show_date, s.show_time, m.title AS movie_title
                FROM catalog.showtimes s
                JOIN catalog.movies m ON m.id = s.movie_id
                WHERE s.id = %s AND s.is_active = TRUE
                """,
                (req.showtime_id,),
            )
            showtime = cur.fetchone()
            if not showtime:
                raise HTTPException(status_code=404, detail="Showtime not found")

            # Fetch seats
            cur.execute(
                "SELECT id, seat_label, tier, price_inr::float AS price_inr FROM catalog.seats WHERE id = ANY(%s) ORDER BY row_order, col_order",
                (seat_ids,),
            )
            seats = [dict(r) for r in cur.fetchall()]
            if len(seats) != len(seat_ids):
                raise HTTPException(status_code=400, detail="Invalid seat selection")

            # Ensure not already booked
            cur.execute(
                """
                SELECT seat_label FROM booking.booking_seats
                WHERE showtime_id = %s AND seat_id = ANY(%s) AND is_active = TRUE
                FOR UPDATE
                """,
                (req.showtime_id, seat_ids),
            )
            if cur.fetchall():
                raise HTTPException(status_code=409, detail="One or more seats were just booked by someone else")

            # Ensure not locked by another user
            cur.execute(
                """
                SELECT seat_id FROM booking.seat_locks
                WHERE showtime_id = %s AND seat_id = ANY(%s) AND user_id <> %s
                FOR UPDATE
                """,
                (req.showtime_id, seat_ids, user_id),
            )
            if cur.fetchall():
                raise HTTPException(status_code=409, detail="One or more seats are held by another customer")

            total_amount = sum(s["price_inr"] for s in seats)
            booking_code = f"NLM-{uuid.uuid4().hex[:6].upper()}"
            seat_labels = [s["seat_label"] for s in seats]
            qr_payload = json.dumps({
                "theatre": "RegalCinema",
                "booking_code": booking_code,
                "movie": showtime["movie_title"],
                "date": showtime["show_date"].isoformat(),
                "time": showtime["show_time"].strftime("%H:%M"),
                "seats": seat_labels,
            })

            # Debit customer wallet via wallet-service
            try:
                resp = httpx.post(
                    f"{WALLET_SERVICE_URL}/api/wallet/internal/debit",
                    headers={"X-Internal-Key": INTERNAL_SERVICE_KEY},
                    json={
                        "user_id": user_id,
                        "amount_inr": total_amount,
                        "reference_id": booking_code,
                        "description": f"Tickets for {showtime['movie_title']} ({', '.join(seat_labels)})",
                    },
                    timeout=10.0,
                )
            except httpx.RequestError as exc:
                raise HTTPException(status_code=503, detail=f"Wallet service unavailable: {exc}")

            if resp.status_code == 402:
                detail = resp.json().get("detail", "Insufficient wallet balance")
                raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=detail)
            if resp.status_code >= 400:
                raise HTTPException(status_code=502, detail="Failed to debit wallet")

            new_balance = resp.json().get("balance_inr")

            # Persist booking (with refund compensation on unexpected DB error)
            try:
                cur.execute(
                    """
                    INSERT INTO booking.bookings
                        (booking_code, user_id, showtime_id, movie_title, show_date, show_time, total_amount_inr, status, qr_payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'CONFIRMED', %s)
                    RETURNING *
                    """,
                    (
                        booking_code,
                        user_id,
                        req.showtime_id,
                        showtime["movie_title"],
                        showtime["show_date"],
                        showtime["show_time"],
                        total_amount,
                        qr_payload,
                    ),
                )
                booking_row = cur.fetchone()

                for s in seats:
                    cur.execute(
                        """
                        INSERT INTO booking.booking_seats (booking_id, showtime_id, seat_id, seat_label, tier, price_inr, is_active)
                        VALUES (%s, %s, %s, %s, %s, %s, TRUE)
                        """,
                        (booking_row["id"], req.showtime_id, s["id"], s["seat_label"], s["tier"], s["price_inr"]),
                    )

                cur.execute(
                    "DELETE FROM booking.seat_locks WHERE showtime_id = %s AND user_id = %s",
                    (req.showtime_id, user_id),
                )
            except Exception:
                # Compensate wallet debit
                httpx.post(
                    f"{WALLET_SERVICE_URL}/api/wallet/internal/refund",
                    headers={"X-Internal-Key": INTERNAL_SERVICE_KEY},
                    json={
                        "user_id": user_id,
                        "amount_inr": total_amount,
                        "reference_id": booking_code,
                        "description": f"Auto-refund for failed booking {booking_code}",
                    },
                    timeout=10.0,
                )
                raise

    return {
        "booking": serialize_booking(booking_row, seats),
        "wallet_balance_inr": new_balance,
    }


@app.get("/api/bookings/my-tickets")
def my_tickets(user_id: int = Depends(get_current_user_id)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM booking.bookings WHERE user_id = %s ORDER BY created_at DESC",
                (user_id,),
            )
            bookings = cur.fetchall()
            if not bookings:
                return {"bookings": []}

            booking_ids = [b["id"] for b in bookings]
            cur.execute(
                """
                SELECT booking_id, seat_id AS id, seat_label, tier, price_inr::float AS price_inr
                FROM booking.booking_seats
                WHERE booking_id = ANY(%s)
                ORDER BY id
                """,
                (booking_ids,),
            )
            seats_map: dict[int, list] = {}
            for s in cur.fetchall():
                seats_map.setdefault(s["booking_id"], []).append({
                    "id": s["id"],
                    "seat_label": s["seat_label"],
                    "tier": s["tier"],
                    "price_inr": s["price_inr"],
                })

    return {"bookings": [serialize_booking(b, seats_map.get(b["id"], [])) for b in bookings]}


@app.get("/api/bookings/{booking_id}")
def get_booking(booking_id: int, user_id: int = Depends(get_current_user_id)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM booking.bookings WHERE id = %s AND user_id = %s",
                (booking_id, user_id),
            )
            booking = cur.fetchone()
            if not booking:
                raise HTTPException(status_code=404, detail="Booking not found")
            cur.execute(
                """
                SELECT seat_id AS id, seat_label, tier, price_inr::float AS price_inr
                FROM booking.booking_seats
                WHERE booking_id = %s
                ORDER BY id
                """,
                (booking_id,),
            )
            seats = [dict(r) for r in cur.fetchall()]
    return {"booking": serialize_booking(booking, seats)}


@app.post("/api/bookings/{booking_id}/cancel")
def cancel_booking(booking_id: int, user_id: int = Depends(get_current_user_id)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM booking.bookings WHERE id = %s AND user_id = %s FOR UPDATE",
                (booking_id, user_id),
            )
            booking = cur.fetchone()
            if not booking:
                raise HTTPException(status_code=404, detail="Booking not found")
            if booking["status"] == "CANCELLED":
                raise HTTPException(status_code=400, detail="Booking is already cancelled")

            cur.execute(
                "UPDATE booking.bookings SET status = 'CANCELLED', cancelled_at = NOW() WHERE id = %s",
                (booking_id,),
            )
            cur.execute(
                "UPDATE booking.booking_seats SET is_active = FALSE WHERE booking_id = %s",
                (booking_id,),
            )

            refund_amount = float(booking["total_amount_inr"])
            resp = httpx.post(
                f"{WALLET_SERVICE_URL}/api/wallet/internal/refund",
                headers={"X-Internal-Key": INTERNAL_SERVICE_KEY},
                json={
                    "user_id": user_id,
                    "amount_inr": refund_amount,
                    "reference_id": booking["booking_code"],
                    "description": f"Refund for cancelled booking {booking['booking_code']} ({booking['movie_title']})",
                },
                timeout=10.0,
            )
            if resp.status_code >= 400:
                raise HTTPException(status_code=502, detail="Failed to process wallet refund")
            new_balance = resp.json().get("balance_inr")

    return {"status": "cancelled", "refunded_inr": refund_amount, "wallet_balance_inr": new_balance}
