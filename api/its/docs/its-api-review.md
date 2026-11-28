# ITS (Long Beach) terminal API review

Updated 2026-10-12 from ITS's official REST API Integration Guide v2.0 (revised 08/19/2026). For now this is for Land Air Sea's own use only.

## Access
- Base URL: https://api.itslb.com/tms2. JSON only, TLS 1.2.
- Account: TMS 2.0 account (tms.itslb.com/tms2), then Your Name > API Terms of Use, accept and submit. ITS approves by email ("Enable Your Access to ITS APIs"); click the link.
- Login: POST /Account/Login with userName, password, optional terminalCd ("ITS"). Bearer token, 30 days. Husky removed in 2023; ITS Long Beach only.
- Inactivity: API access is disabled after 3 months unused. Resubmit API Terms of Use to restore it.

## Rate limits
- Login: 1 request per 30 seconds.
- Other calls: 10 requests per 10 seconds.
- 429 when over the limit OR the same request is repeated within 10 minutes.
- More than 100 429s in 24 hours and ITS may end access.
Design: cache the token, never repeat an identical request within 10 minutes, poll every 15+ minutes, back off on 429.

## Endpoints
- POST /Import/ContainerAvailability: containers (CN, ≤500 bytes) or B/Ls (BL, ≤80 bytes), optional pickupDate prices demurrage for that date. Returns availability, accessibility, spot, discharge/delivery times, LFD, demurrage (amount, paid-thru, guarantee-thru), exam fee, dwell fee and dwell LFD, B/L, vessel/voyage, chassis, trucker, DO remark, and holds (customs, freight, exam, spot, special, line fee, PierPass/TMF, port fee) each with an OK flag and note.
- GET /Vessel/VesselSchedule: -7 to +27 days; arrival, departure, status, discharge finished, ERD, booking close, full/late receive cutoffs, lines, quay.
- GET /Export/Booking: EXP (booked/received, TMF/port fee release, containers received) and MTY empty bookings (booked/delivered/pre-assigned, delivered containers and trucker). ≤80 bytes.
- GET /Gate/GateTransaction: every gate move for a SCAC on a shift date, with function, status, container, chassis, driver license, truck position and times.
- GET /Gate/GateTicket: full ticket (lane, driver, truck tag, clerk, messages).
- GET /Equipment/ContainerEventHistory and /Equipment/ChassisEventHistory: SIMPLE or FULL event history, ≤500 bytes.

## Not in the API
- Appointments: none. ITS appointments are made in eModal.
- Empty-return rules: not available.

## Uses in our TMS
1. ITS watchlist and alerts (availability, holds, LFD/dwell LFD, demurrage, unable to locate, delivered).
2. Gate tracking: pickups/returns and turn time per visit from GateTransaction.
3. Export cutoffs from vessel schedule and booking lookup.
4. Demurrage quote via pickupDate.
5. Gate ticket as proof of pickup/delivery.

## Terms notes (own use)
Own login for own loads is allowed. Respect rate limits, use it at least every 3 months, fail cleanly if ITS changes or cuts access. Before other companies subscribe: each needs its own ITS account and API approval, no ITS-lookup clone, a privacy policy, and a customer agreement passing ITS's terms on.
