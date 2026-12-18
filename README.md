# 🎟️ RegalCinema Booking Service

Seat reservation, temporary seat-locking, and ticket booking microservice for the **RegalCinema** 🎬 vintage singleplex platform. Built with **FastAPI** and **PostgreSQL**, coordinating atomic seat locks and wallet payments.

## 🏗️ Architecture & Responsibilities

- 💺 Real-time auditorium seat map status (`available`, `locked`, `booked`)
- ⏱️ 7-minute temporary seat locking (`LOCK_MINUTES = 7`) to prevent double-booking
- ✅ Ticket confirmation with internal debit calls to `wallet-service`
- 🧾 Ticket retrieval and booking cancellation with automated wallet refunds

## 📡 API Endpoints

| Method | Path | Description | Auth |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | Service metadata & theatre identifier | Public |
| `GET` | `/api/bookings/health` | Service health status | Public |
| `GET` | `/api/bookings/showtimes/{showtime_id}/seats` | Get seat availability for a showtime | Public |
| `POST` | `/api/bookings/lock` | Temporarily lock selected seats | Bearer JWT |
| `DELETE` | `/api/bookings/lock/{showtime_id}` | Release user seat locks for a showtime | Bearer JWT |
| `POST` | `/api/bookings/confirm` | Confirm booking and debit wallet | Bearer JWT |
| `GET` | `/api/bookings/my-tickets` | List authenticated user's bookings | Bearer JWT |
| `GET` | `/api/bookings/{booking_id}` | Get booking details by ID | Bearer JWT |
| `POST` | `/api/bookings/{booking_id}/cancel` | Cancel booking and trigger refund | Bearer JWT |

## ⚙️ Environment Variables

| Variable | Description | Default |
| :--- | :--- | :--- |
| `DATABASE_URL` | PostgreSQL connection string | `postgresql://regalcinema_user:regalcinema_password@postgres:5432/regal_cinema` |
| `JWT_SECRET` | Secret key for verifying JWT tokens | `regalcinema-super-secret-jwt-key-2026` |
| `WALLET_SERVICE_URL` | Base URL for internal wallet service | `http://wallet-service:8003` |
| `INTERNAL_SERVICE_KEY` | Shared key for service-to-service calls | `regalcinema-internal-service-secret` |

## 🚀 Running Locally & with Docker

### 🐳 Docker
```bash
docker build -t regalcinema-booking-service .
docker run -p 8004:8004 \
  -e DATABASE_URL="postgresql://regalcinema_user:regalcinema_password@postgres:5432/regal_cinema" \
  -e WALLET_SERVICE_URL="http://wallet-service:8003" \
  regalcinema-booking-service
```

### 💻 Local Development
```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8004 --reload
```
