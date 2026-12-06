# Emend offline evaluation

**SMALL SAMPLE: 2 cases. Treat all differences as exploratory.**

Cases: 2. Runs: 6. Bootstrap seed: 7.

## Results by configuration

| Config | Cases | Runs | Pass@1 | Pass@final | Mean attempts | Mean in | Mean out | Mean reasoning | Mean LLM ms | Cost USD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| window | 2 | 2 | 0.500 | 0.500 | 1.000 | 10.000 | 5.000 | 0.000 | 20.000 | 0.2000 |
| function | 2 | 2 | 1.000 | 1.000 | 1.000 | 10.000 | 5.000 | 0.000 | 20.000 | 0.2000 |
| function+usage | 2 | 2 | 0.500 | 0.500 | 1.000 | 10.000 | 5.000 | 0.000 | 20.000 | 0.2000 |

Pass rates use runs as the denominator; each row shows its case and run count.

## Outcome counts

| Config | passed | tests_failed |
|---|---:|---:|
| window | 1 | 1 |
| function | 2 | 0 |
| function+usage | 1 | 1 |

## Paired comparison with window

Per-case pass rates average repeats before comparing configurations. The interval resamples cases, not runs.

| Config | Paired cases | Wins | Losses | Ties | Mean Δ pass rate | 95% CI |
|---|---:|---:|---:|---:|---:|---:|
| function | 2 | 1 | 0 | 1 | 0.500 | [0.000, 1.000] (includes 0) |
| function+usage | 2 | 0 | 0 | 2 | 0.000 | [0.000, 0.000] (includes 0) |

## Cases where configurations disagree

beta

## Breakdown by tag

| Group | Config | Cases | Runs | Pass@final |
|---|---|---:|---:|---:|
| tiny | function | 2 | 2 | 1.000 |
| tiny | function+usage | 2 | 2 | 0.500 |
| tiny | window | 2 | 2 | 0.500 |

## Breakdown by contamination risk

| Group | Config | Cases | Runs | Pass@final |
|---|---|---:|---:|---:|
| low | function | 2 | 2 | 1.000 |
| low | function+usage | 2 | 2 | 0.500 |
| low | window | 2 | 2 | 0.500 |

Missing token usage leaves cost as n/a; output tokens already include reasoning for providers where that relationship is known.
