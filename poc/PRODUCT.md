# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Static HTML/CSS/JS, no framework (set by the approved POC build plan). Served by the Booking service at `/demo`; calls the POC services on localhost:8001-8004 directly.

## Users

Confirmed: the evaluation panel (course professor and classmates) watching a projected screen during the YB Rental POC presentation / Go/No-Go meeting, while one team member clicks through the scenarios. Secondary: the 5-person student team using it to sanity-check the stack.

## Product Purpose

YB Rental Modernization POC (PUP-QC INTE 301, BSIT 3-1): proves the riskiest To-Be microservices assumptions for a 3-branch Metro Manila vehicle rental before Phase 1. The demo page runs those proofs live: book a car, attempt double-booking (H1), pay via a mock GCash/card gateway with signed webhooks, replay a duplicate and a forged webhook (H3), and show notification delivery, retries and DLQ counts (H4). Success: the panel sees each guarantee hold, with evidence.

## Operating Context

Projected on a classroom/meeting screen; read from a distance; driven by mouse. Services run in Docker Compose on a student laptop.

## Capabilities and Constraints

- Every step must show real responses from the running services (status code, timing); raw request/response JSON available in collapsible form (confirmed).
- Never show fabricated outcomes; a failure shows as a failure.
- Hypotheses H1-H6 and test cases TC-01..TC-13 are defined in Deliverable 5 Section 9; the page uses those IDs.

## Evidence on Hand

Live service responses only. Measured numbers live in `RESULTS.md`; the page must not hard-code results.

## Product Principles

- Evidence over assertion: show the HTTP status and data that prove the claim.
- One scenario at a time, legible from the back of the room.
- Honest failure: red means the service actually returned the wrong thing.
