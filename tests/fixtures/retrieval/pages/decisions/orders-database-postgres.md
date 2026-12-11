---
title: Orders database is Postgres
---

We chose Postgres for the orders database because of transactional DDL and JSONB columns. MySQL was rejected after the replication lag tests.
