## Load test results

**Setup:** Flight Watch ran on GKE Autopilot with Cloud SQL (`db-f1-micro`, about 14 usable connections) and CPU-based autoscaling. Each run was Locust from a home connection: 150 users for 6 minutes.

| | Run 1 | Run 2 | Run 3 |
|---|---|---|---|
| Failed requests | 8.8% | 2.25% | **1.69%** |
| HTTP 500 / database connection errors | many | 1 / 0 | **0 / 0** |
| Pod restarts | 8 of 10 | 1 | **0** |
| Throughput | 25–35 req/s | 41 req/s | **46 req/s** |
| Max latency | – | 42 s | **12 s** |

**Run 1:** autoscaling to 10 pods used up the database's connections, so new pods crash-looped. We limited each pod to 2 connections and capped the autoscaler at 6 pods, returned 503 instead of 500 when the database is busy, created tables once instead of at every start, used gentler health checks, and fixed a race when deleting a watch.

**Run 2:** the database errors were gone. The remaining drops came from Autopilot moving 2 pods at once and from a busy pod being restarted. We added a PodDisruptionBudget, a graceful shutdown, and a TCP liveness check.

**Run 3:** the app returned no errors. The last 1.7% were dropped connections caused by gunicorn's 2-second keep-alive. Raising it to 75 s brought drops to 0 in local tests, but this hasn't been run on GKE yet.

**Conclusion:** failures fell from 8.8% to 1.69% with no app errors, and throughput rose by about 30%. The trade-off is that median latency went from 0.7 s to 1.5 s, because requests now wait for a database connection instead of failing. The database is now the bottleneck, so more capacity would need a larger Cloud SQL tier or a connection pooler.
