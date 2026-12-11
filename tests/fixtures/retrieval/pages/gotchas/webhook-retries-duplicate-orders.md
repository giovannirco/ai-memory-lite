---
title: Webhook retries create duplicate orders
---

The payment provider retries a webhook when we answer slower than five seconds. Without the idempotency key check the retry creates a duplicate order.
