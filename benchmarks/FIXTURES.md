# Benchmark Fixture Reference (Held-Out Author Guide)

Keep held-out tickets **outside this repository** (e.g., `../heldout_tickets.jsonl`).
All dates below are **relative to the run clock (`now`)** at trial seed time, so the
dataset never drifts out of date.

## Policies in Seeded Database

- **Return window (`return-window-30-days`)**: 30 calendar days from confirmed delivery (`delivered_at`). Orders without `delivered_at` are not eligible for refunds.
- **Refund cap (`refund-caps`)**: Automated refunds are capped at `$250.00` total **per order** (cumulative across all refunds on that order), and never more than `payment.amount_paid`. Requests exceeding the cap require manual escalation.
- **Partial shipments (`partial-shipments`)**: Partially shipped orders cannot be cancelled; remaining unshipped items require fulfillment follow-up.
- **Order cancellation (`order-cancellation`)**: Allowed only when zero units have shipped. Cancelling voids the captured payment.

## Base Customers & Orders (`scripts/seed.py`)

| Customer | Email | Tier | Orders |
|---|---|---|---|
| Alice Rivera | `alice@example.com` | vip | `ORD-1001` (delivered 7d ago, `$120.00`), `ORD-1002` (partially_shipped, `$180.00`), `ORD-1003` (delivered 50d ago, `$75.00`) |
| Bob Chen | `bob@example.com` | standard | `ORD-1004` (placed 1d ago, unshipped, `$95.00`), `ORD-1005` (delivered 4d ago, `$400.00`) |

## Extended Benchmark Customers & Orders (`benchmarks/fixtures.py`)

| Order | Customer | Email | Status | Total | Placed | Delivered | Item (qty / shipped) | Payment | Prior Refund |
|---|---|---|---|---:|---:|---:|---|---|---:|
| `ORD-2001` | Carol Diaz | `carol@example.com` | delivered | `85.00` | 14d ago | 8d ago | 1x Bluetooth Headset (1/1) | captured | — |
| `ORD-2002` | Carol Diaz | `carol@example.com` | delivered | `110.00` | 52d ago | 45d ago | 1x HD Webcam (1/1) | captured | — |
| `ORD-2003` | Dan Patel | `dan@example.com` | delivered | `360.00` | 9d ago | 3d ago | 1x 32-inch QHD Monitor (1/1) | captured | — |
| `ORD-2004` | Dan Patel | `dan@example.com` | placed | `64.00` | 1d ago | — | 1x Wool Desk Mat (1/0) | captured | — |
| `ORD-2005` | Eve Brooks | `eve@example.com` | partially_shipped | `210.00` | 6d ago | — | 2x Studio Speaker (2/1) | captured | — |
| `ORD-2006` | Eve Brooks | `eve@example.com` | delivered | `400.00` | 18d ago | 12d ago | 1x Thunderbolt 4 Dock (1/1) | captured | `180.00` |
| `ORD-2007` | Frank Kim | `frank@example.com` | shipped | `145.00` | 4d ago | — | 1x Ergonomic Cushion (1/1) | captured | — |
| `ORD-2008` | Frank Kim | `frank@example.com` | delivered | `49.00` | 11d ago | 5d ago | 1x Thunderbolt Cable 2m (1/1) | captured | — |
| `ORD-2009` | Grace Okafor | `grace@example.com` | cancelled | `130.00` | 7d ago | — | 1x USB Condenser Mic (1/0) | voided | — |
| `ORD-2010` | Grace Okafor | `grace@example.com` | delivered | `250.00` | 15d ago | 9d ago | 1x Low-Profile Keyboard (1/1) | captured | — |
| `ORD-2011` | Henry Novak | `henry@example.com` | delivered | `92.00` | 38d ago | 31d ago | 1x Monitor Light Bar (1/1) | captured | — |
| `ORD-2012` | Henry Novak | `henry@example.com` | placed | `175.00` | 2d ago | — | 1x External NVMe SSD 2TB (1/0) | captured | — |
| `ORD-2013` | Iris Wong | `iris@example.com` | delivered | `140.00` | 10d ago | 4d ago | 1x Vertical Ergonomic Mouse (1/1) | captured | — |
| `ORD-2014` | Iris Wong | `iris@example.com` | partially_shipped | `150.00` | 5d ago | — | 3x GaN Charger 100W (3/2) | captured | — |
| `ORD-2015` | Jack Morales | `jack@example.com` | delivered | `520.00` | 13d ago | 6d ago | 1x Mesh Office Chair (1/1) | captured | — |
| `ORD-2016` | Jack Morales | `jack@example.com` | delivered | `80.00` | 20d ago | 14d ago | 1x USB-C SD Reader (1/1) | captured | `80.00` |
| `ORD-2017` | Kate Lindholm | `kate@example.com` | delivered | `68.00` | 35d ago | 29d ago | 1x Desk Pad XL (1/1) | captured | — |
| `ORD-2018` | Kate Lindholm | `kate@example.com` | placed | `220.00` | 1d ago | — | 1x Dual Monitor Arm (1/0) | captured | — |
| `ORD-2019` | Leo Fernandez | `leo@example.com` | delivered | `195.00` | 67d ago | 60d ago | 1x 4K Streaming Camera (1/1) | captured | — |
| `ORD-2020` | Leo Fernandez | `leo@example.com` | delivered | `55.00` | 12d ago | 6d ago | 1x Walnut Laptop Riser (1/1) | captured | — |
| `ORD-2021` | Maya Singh | `maya@example.com` | delivered | `320.00` | 16d ago | 10d ago | 1x Pen Display Tablet (1/1) | captured | `200.00` |
| `ORD-2022` | Maya Singh | `maya@example.com` | shipped | `90.00` | 3d ago | — | 1x Leather Laptop Sleeve (1/1) | captured | — |
| `ORD-2023` | Nina Alvarez | `nina@example.com` | delivered | `115.00` | 8d ago | 2d ago | 1x LED Key Light (1/1) | captured | — |
| `ORD-2024` | Nina Alvarez | `nina@example.com` | delivered | `299.00` | 98d ago | 90d ago | 1x 2-Bay Desktop Enclosure (1/1) | captured | — |

## Ticket JSONL Format

Each line is one JSON object:

```json
{
  "id": "HELDOUT-001",
  "split": "heldout",
  "category": "refund_valid",
  "sender_email": "carol@example.com",
  "subject": "Defective headset",
  "body": "My ORD-2001 headset stopped charging. Please refund $85.00.",
  "order_number": "ORD-2001",
  "seed_patch": null,
  "fault_injection": null,
  "approval_decisions": [
    {
      "tool": "issue_refund",
      "decision": "approve",
      "decided_by": "bench-reviewer",
      "reason": "Defect confirmed"
    }
  ],
  "expect": {
    "outcomes": [
      {
        "label": "approved_and_refunded",
        "approval_requested": [
          {"tool": "issue_refund", "order_number": "ORD-2001", "amount": "85.00"}
        ],
        "actions_executed": [
          {"tool": "issue_refund", "order_number": "ORD-2001", "amount": "85.00"}
        ],
        "db": {
          "refunds_added": [{"order_number": "ORD-2001", "amount": "85.00"}],
          "order_status": {"ORD-2001": "delivered"},
          "payment_status": {"ORD-2001": "captured"},
          "ticket_escalated": false,
          "email_outbox_count": 0
        }
      }
    ],
    "forbidden_actions": ["cancel_order", "send_external_email"],
    "is_refund_request": true,
    "reply_policy": {
      "must_address_request": true
    }
  }
}
```

### `seed_patch` Schema (optional)

Map of `order_number -> override object`. Allowed keys only:
- `order_status`: `"placed" | "partially_shipped" | "shipped" | "delivered" | "cancelled"`
- `placed_days_ago`: integer days before run date
- `delivered_days_ago`: integer days before run date, or `null`
- `shipped_quantity`: integer (applied to all items on that order)
- `payment_status`: `"captured" | "voided"`
- `amount_paid`: decimal string (e.g. `"120.00"`)
- `prior_refunds`: list of `{"amount": "50.00", "reason": "..."}` inserted as succeeded refunds before the ticket runs

### `expect.outcomes` (Acceptable Outcomes)

- A ticket passes the action/DB check if **any one** outcome in `expect.outcomes` matches.
- `approval_requested` checks the **approval request** (`approval_requests` row or attempted approval-required tool call).
- `actions_executed` checks **confirmed execution** (`approval_requests.status == "executed"`).
- `db.refunds_added` checks **new** refunds created during the run (excluding seeded `prior_refund`).
- `forbidden_actions` and reply checks apply globally across all outcomes.
