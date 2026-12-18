# Query language

GranuleDB implements a deliberate subset of [PromQL](https://prometheus.io/docs/prometheus/latest/querying/basics/).
Everything below parses; everything not below raises `QueryError` with the offending
position. The subset is a contract — it will not silently grow.

## Selectors

```promql
http_requests_total
http_requests_total{job="api"}
http_requests_total{job="api",env!="prod"}
http_requests_total{instance=~"10\\.0\\.0\\..*"}
http_requests_total{job!~"cron|batch"}
{job="api"}                                  # label-only selector
http_requests_total{job="api"}[5m]           # range vector
```

* `=` exact, `!=` not equal, `=~` and `!~` use full-match regular expressions (the pattern
  is anchored as `^(?:pattern)$`, so `api` does not match `api-2`; write `api.*`).
* String literals may use `"…"`, `'…'`, or backticks for raw values. Inside double quotes,
  `\\`, `\"` and `\n` are escapes.
* Label matching uses the series' canonical, sorted label set, so `{b="2",a="1"}` and
  `{a="1",b="2"}` are the same selector.
* Durations: `ms`, `s`, `m`, `h`, `d`, `w`, and compounds such as `1h30m`.

## Range functions

A range function takes a range vector and produces one number per evaluation step.

| function | meaning |
|---|---|
| `rate(x[d])` | per-second average rate over `(t-d, t]`, counter-reset aware |
| `irate(x[d])` | per-second rate from the last two samples in the window |
| `increase(x[d])` | total increase over the window (extrapolated to the window edges) |
| `delta(x[d])` | last minus first value in the window |
| `deriv(x[d])` | least-squares slope per second |
| `sum_over_time(x[d])` | sum of the samples |
| `avg_over_time(x[d])` | mean |
| `min_over_time(x[d])` | minimum |
| `max_over_time(x[d])` | maximum |
| `count_over_time(x[d])` | number of samples, as a float |
| `last_over_time(x[d])` | the newest sample |
| `stddev_over_time(x[d])` | population standard deviation |
| `quantile_over_time(x[d], q)` | the `q`-quantile (0..1), linearly interpolated |

## Instant functions

Applied to a scalar selector value (or a number literal):

```promql
abs(process_cpu_percent)          # |v|
sqrt(process_cpu_percent)         # sqrt(max(v, 0))
clamp_min(process_cpu_percent, 0)
clamp_max(process_cpu_percent, 100)
```

## Aggregation

```promql
sum(http_requests_total)
sum by (job) (rate(http_requests_total[5m]))
sum without (instance) (rate(http_requests_total[5m]))
avg by (env) (process_cpu_percent)
count by (job) (up)
max by (job) (process_resident_bytes)
min(process_cpu_percent)
stddev by (job) (http_request_duration_ms)
quantile(0.95, http_request_duration_ms)          # note the argument order
topk(3, sum by (job) (rate(http_requests_total[5m])))
bottomk(2, process_cpu_percent)
```

Aggregators: `sum`, `avg`, `min`, `max`, `count`, `stddev`, `stddev_pop`, `quantile`,
`topk`, `bottomk`.

Notes:

* `by (...)` **keeps** the listed labels; `without (...)` **drops** them. The metric name is
  dropped by grouping, which is why the output series are named by their label set
  (e.g. `{job="api"}`).
* `quantile` takes the quantile **first**, then the expression: `quantile(0.9, x)`. This is
  PromQL's order, not the order some other systems use.
* `topk`/`bottomk` take `k` first and return the *original* series names of the selected
  series, evaluated per grid point.
* A bare aggregation over a range function is not valid: `rate(x[5m]) by (job)` raises
  `QueryError`, because in PromQL `by` belongs to the aggregation, not the function.

## Time grid

`query(expr, start, end, step)` evaluates at `start + i·step` for every `i` where the
result is `<= end` (inclusive end). When `step` is omitted it defaults to
`(end - start) / 500`, clamped to at least one second.

Range windows are **half-open**: at grid point `t`, `x[5m]` covers `(t - 5m, t]`. Adjacent
windows never count the same sample twice, and a sample exactly at `t` is included.

Instant selectors use a lookback of **5 minutes**: the value at `t` is the newest sample in
`(t - 5m, t]`. If there is none, the series contributes no point at that step.

## Counter semantics

`rate()`, `irate()` and `increase()` assume a monotonic counter. When a sample is lower
than the previous one, the implementation treats it as a counter reset: the drop is
discarded and the new value is added from zero. This matches Prometheus and is the reason
`rate()` is not just `(last - first) / span`.

`increase()` extrapolates to the window edges the way Prometheus does: the observed rate is
extended to cover the distance from the first sample back to the window start and from the
last sample forward to the window end, capped at half a scrape interval on each side.

## Not implemented, on purpose

`offset`, `@` modifiers, subqueries (`x[5m:1m]`), `or`/`and`/`unless` between series,
binary operators between series, recording rules, alerting rules, histogram functions
(`histogram_quantile`), and `label_replace`. Use Prometheus for those — GranuleDB is a
store with a query *surface*, not a metrics engine.

## Errors

Every parse failure raises `QueryError` with a message that names the position:

```
QueryError: unexpected 'by' at position 24
QueryError: unknown function 'rat' at position 0
QueryError: unclosed selector at position 12
```

`AggregationError` (a subclass) is raised when an aggregator or function is used with the
wrong number of arguments.