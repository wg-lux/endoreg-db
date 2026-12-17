# Activation energy and timing analysis

## Reproduction

Run from the repository root with the backend dependencies, native extension and
Matplotlib installed in the analysis environment. Matplotlib 3.11.2 was used for
the reference render. The web service needs no plotting dependency.

```sh
MPLBACKEND=Agg python -m scripts.activation_figure "$SOURCE" "$NEW_DIRECTORY" --timezone Etc/GMT-1
```

Choose the IANA timezone from device records. The supplied generator uses fixed
UTC+01:00 as documented in [the alignment contract](electrosurgical_video_alignment.md).
Day boundaries use the local start time. The command accepts CSV or XLSX, rejects
existing output directories, and writes PDF, SVG, PNG and analysis.json. The
vector panels use a 183 mm width and editable text following the
[Nature figure guide](https://research-figure-guide.nature.com/figures/building-and-exporting-figure-panels/).
Keep outputs local for disclosure review. Mode strings come from the source.
Small groups, exact energy ranks and digests can be identifying in combination.
Do not publish internal source hashes or unreviewed labels.

## Common contract

The command calls the same bounded parser as the encrypted import service.
For an already authorized stored log, pass the verified result to the same
analysis function inside the backend.

```python
from endoreg_db.services.electrical.activation_storage import load_activation_export
from endoreg_db.services.electrical.activation_science import analyze_activations

verified = load_activation_export(record)
study = analyze_activations(verified.log)
```

The lx-dtypes log preserves exact decimals and activation starts. Each source
must be counted once. The result describes the entire log, which may span
multiple procedures. It must never be attached wholesale to a single recording.
The lx-annotate ElectricalActivationLane uses center-authorized generation-bound
pages. Match the activation source hash to the log, retain coverage statuses and
verify the complete frame ancestry before any linked analysis. Use raw recording
presentation timestamps (PTS) and independent synchronization anchors. A copied
MP4, matching frame count or nominal frame rate cannot supply those anchors.
Reject stale generations and leave unmapped events unassigned. The viewer's
bounded pages omit out-of-recording summaries and cannot estimate whole-log totals.

## Statistical methods

Use one row per activation. Sum reported energy in joules and displayed
duration in seconds. Retain zero values. Group by exact mode name, pooling
settings descriptively. For ordered energy values use linear quantiles at
zero-based index (n−1)p. Return per-mode shares by event count and total energy.
For each start date in turn, remove that date from both numerator and denominator,
including dates where the mode is absent. Omit undefined zero denominators.
The resulting extrema measure influence. The equal-date estimand averages the
within-date share across all positive-energy dates, including zeros for absent
modes. Neither sensitivity analysis establishes independent replication.

For concentration, rank energies from largest to smallest and accumulate their
share of the total. The top decile uses ceil(n/10) rows. Ties at the cutoff
contribute identical energy. The diagonal represents equal energy per activation.

For the precision diagnostic, test the hypothetical identity E = P × d for
the same averaging window. Vary the center of the displayed duration interval
by −50 to +50 ms in 5 ms increments. At each shift s, expressed in seconds,
compare the interval product with the reported energy interval.

```text
power     [max(0, P − 0.05), P + 0.05] W
duration  [max(0, d + s − 0.05), d + s + 0.05] s
energy    [max(0, E − 0.5), E + 0.5] J
```

Disjoint intervals count as incompatible. Endpoints are inclusive to avoid
assuming a tie rule. Zero shift models nearest rounding and +50 ms models
truncation of nonnegative duration. These scenarios test display sensitivity.
They cannot identify the device algorithm, validate calibration or determine
instantaneous waveforms. The profile rejects unsupported increments, more than
14 modes and undefined energy shares.

For confirmatory comparisons, define the target population, estimand and outcome
before seeing results. Obtain independently verified procedure and patient keys,
device calibration, operator and setting metadata, exposure windows and exclusions.
Assess within-procedure overlap before modelling mode differences. Account for
repeated procedures within patients and report uncertainty at the independent
sampling level. Report unmapped fractions and repeat analyses over admissible
clock errors. Do not equate reported generator energy with absorbed tissue dose.
