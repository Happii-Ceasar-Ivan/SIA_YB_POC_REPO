-- YB Rental POC: one PostgreSQL instance, one schema per service.
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE SCHEMA booking;
CREATE SCHEMA billing;
CREATE SCHEMA notification;

-- ---------- booking ----------
CREATE TABLE booking.vehicles (
  id            serial PRIMARY KEY,
  plate         text NOT NULL UNIQUE,
  vehicle_class text NOT NULL CHECK (vehicle_class IN ('ECONOMY_SEDAN','FAMILY_SUV','PREMIUM_VAN')),
  branch        text NOT NULL,
  daily_rate    numeric(10,2) NOT NULL,
  odometer_km   integer NOT NULL DEFAULT 0
);

CREATE TABLE booking.reservations (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id  integer NOT NULL REFERENCES booking.vehicles(id),
  customer_id text NOT NULL,
  start_at    timestamptz NOT NULL,
  end_at      timestamptz NOT NULL,
  status      text NOT NULL DEFAULT 'PENDING_PAYMENT'
              CHECK (status IN ('PENDING_PAYMENT','CONFIRMED','CANCELLED')),
  amount      numeric(10,2) NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  CHECK (end_at > start_at),
  -- The real no-double-booking guarantee (BR1): no two active reservations
  -- for the same vehicle may have overlapping [start, end) ranges.
  CONSTRAINT no_double_booking EXCLUDE USING gist (
    vehicle_id WITH =,
    tstzrange(start_at, end_at, '[)') WITH &&
  ) WHERE (status <> 'CANCELLED')
);

CREATE TABLE booking.idempotency_keys (
  key             text PRIMARY KEY,
  request_hash    text NOT NULL,
  response_status integer NOT NULL,
  response_body   jsonb NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now()
);

-- ---------- billing ----------
CREATE TABLE billing.invoices (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  reservation_id uuid NOT NULL UNIQUE,
  amount         numeric(10,2) NOT NULL,
  status         text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','PAID')),
  created_at     timestamptz NOT NULL DEFAULT now(),
  paid_at        timestamptz
);

CREATE TABLE billing.payments (
  id          serial PRIMARY KEY,
  invoice_id  uuid NOT NULL REFERENCES billing.invoices(id),
  gateway_ref text NOT NULL UNIQUE,   -- idempotency for webhooks (BR5)
  amount      numeric(10,2) NOT NULL,
  provider    text NOT NULL,
  received_at timestamptz NOT NULL DEFAULT now()
);

-- ---------- notification ----------
CREATE TABLE notification.deliveries (
  id           serial PRIMARY KEY,
  message_id   text NOT NULL UNIQUE,
  routing_key  text NOT NULL,
  payload      jsonb NOT NULL,
  delivered_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE notification.failures (
  id          serial PRIMARY KEY,
  message_id  text NOT NULL,
  routing_key text NOT NULL,
  attempt     integer NOT NULL,
  error       text NOT NULL,
  failed_at   timestamptz NOT NULL DEFAULT now()
);

-- ---------- synthetic fleet: 3 branches x 20 vehicles ----------
INSERT INTO booking.vehicles (plate, vehicle_class, branch, daily_rate, odometer_km)
SELECT 'YB-' || lpad(g::text, 4, '0'),
       (ARRAY['ECONOMY_SEDAN','FAMILY_SUV','PREMIUM_VAN'])[1 + (g % 3)],
       (ARRAY['Quezon City','Makati','Pasig'])[1 + ((g - 1) / 20)],
       (ARRAY[1500, 2500, 3500])[1 + (g % 3)],
       (g * 517) % 32000
FROM generate_series(1, 60) g;

-- ~3,000 historical/future reservations on vehicles 11..60 (weekly 3-day rentals in 2026)
-- so the availability query runs against realistic data. Vehicles 1..10 stay free for tests.
INSERT INTO booking.reservations (vehicle_id, customer_id, start_at, end_at, status, amount)
SELECT v, 'seed-' || v || '-' || w,
       timestamptz '2026-01-01 08:00+08' + (w * interval '7 days'),
       timestamptz '2026-01-01 08:00+08' + (w * interval '7 days') + interval '3 days',
       'CONFIRMED', 4500
FROM generate_series(11, 60) v, generate_series(0, 59) w;
