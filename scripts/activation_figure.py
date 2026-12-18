"""Generate disclosure-review aggregates from an authorized local activation log."""

import argparse
import json
from dataclasses import asdict
from io import BytesIO
from pathlib import Path

import matplotlib as mpl
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter
from lx_dtypes.models.contracts.electrosurgical_activations import (
    MAX_ACTIVATION_CSV_BYTES,
)

from endoreg_db.services.electrical.activation_import import (
    ActivationSourceFormat,
    parse_activation_export,
)
from endoreg_db.services.electrical.activation_science import (
    ActivationStudy,
    analyze_activations,
)
from endoreg_db.utils.file_operations import atomic_create_file, staged_output_directory

INK, BLUE, ORANGE, GRID = "#162C40", "#11628A", "#BB4911", "#DDE5E9"


def figure(s: ActivationStudy) -> mpl.figure.Figure:
    if any(len(m.mode) > 20 for m in s.modes):
        raise ValueError("Review layout before rendering long mode labels")
    mpl.rcParams.update(
        {
            "font.size": 6.5,
            "axes.labelsize": 6.5,
            "axes.labelcolor": INK,
            "text.color": INK,
            "axes.edgecolor": INK,
            "xtick.color": INK,
            "ytick.color": INK,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.linewidth": 0.55,
            "pdf.fonttype": 42,
            "svg.fonttype": "none",
            "text.parse_math": False,
            "xtick.major.size": 2,
            "ytick.major.size": 2,
            "svg.hashsalt": "activation-science-v1",
        }
    )
    fig = plt.figure(figsize=(183 / 25.4, 151 / 25.4))
    a, b, c, d = [
        fig.add_axes(rect)
        for rect in [
            (0.18, 0.55, 0.31, 0.355),
            (0.602, 0.55, 0.356, 0.355),
            (0.093, 0.1, 0.397, 0.302),
            (0.602, 0.1, 0.356, 0.302),
        ]
    ]
    for ax, letter, title in zip(
        (a, b, c, d),
        "abcd",
        (
            "Activation frequency and energy",
            "Sensitivity to recording date",
            "Concentration of reported energy",
            "Display precision sensitivity",
        ),
    ):
        ax.text(
            0.018 if ax in (a, c) else 0.534,
            ax.get_position().y1 + 0.051,
            letter,
            transform=fig.transFigure,
            fontsize=8,
            weight="bold",
        )
        ax.text(
            0,
            1 + 0.051 / ax.get_position().height,
            title,
            transform=ax.transAxes,
            weight="bold",
            fontsize=7,
        )
        ax.set_axisbelow(True)
        ax.grid(axis="x" if ax in (a, b) else "y", color=GRID, linewidth=0.5)
    y = list(range(len(s.modes)))
    for ax in (a, b):
        ax.set_ylim(len(y) - 0.45, -0.58)
        ax.spines["left"].set_visible(False)
        ax.tick_params(axis="y", length=0)
        ax.xaxis.set_major_formatter(PercentFormatter(100, 0))
    a.set_yticks(y, [m.mode for m in s.modes])
    b.set_yticks(y, [f"{m.dates}/{s.dates}" for m in s.modes])
    for i, m in enumerate(s.modes):
        a.barh(
            i - 0.16,
            float(m.event_pct),
            height=0.28,
            color=BLUE,
            label="Activations" if not i else None,
        )
        a.barh(
            i + 0.16,
            float(m.energy_pct),
            height=0.28,
            color=ORANGE,
            label="Energy" if not i else None,
        )
        if m.omit_date_min_pct is not None:
            b.plot(
                [float(m.omit_date_min_pct), float(m.omit_date_max_pct)],
                [i, i],
                lw=1.6,
                color="#8FA3B2",
                solid_capstyle="round",
            )
        b.scatter(
            float(m.energy_pct),
            i,
            color=ORANGE,
            edgecolor="white",
            linewidth=0.4,
            s=16,
            zorder=3,
        )
    a.legend(
        loc="lower left",
        bbox_to_anchor=(0, 1.005),
        frameon=False,
        ncols=2,
        borderaxespad=0,
    )
    b.text(-0.18, 1.043, "Dates", transform=b.transAxes)
    b.text(
        0,
        1.043,
        "Point, pooled share     Line, leave-one-date-out range",
        transform=b.transAxes,
        fontsize=6,
    )
    a.set_xlabel("Share of all activations or reported energy")
    b.set_xlabel("Share of reported energy")
    b.set_xlim(left=-1)
    x = [100 * i / s.events for i in range(s.events + 1)]
    z = [0.0, *map(float, s.cumulative_energy_pct)]
    k = (s.events + 9) // 10
    c.plot([0, 100], [0, 100], linestyle="--", lw=0.8, color="#8599A8")
    c.plot(x, z, c=BLUE, lw=1.5)
    c.vlines(x[k], 0, z[k], color=ORANGE, lw=0.8, linestyle=":")
    c.scatter(x[k], z[k], s=15, color=ORANGE, zorder=4)
    c.annotate(
        f"Top {k} of {s.events}\n{z[k]:.1f}% of energy",
        (x[k], z[k]),
        xytext=(0.29, 0.55),
        textcoords="axes fraction",
        arrowprops={"arrowstyle": "-", "lw": 0.6, "color": INK},
    )
    c.set(
        xlim=(0, 100),
        ylim=(0, 103),
        xlabel="Activations ranked by decreasing energy (%)",
        ylabel="Cumulative energy (%)",
    )
    shifts = s.incompatible_by_shift_ms
    d.plot(
        list(shifts),
        [100 * n / s.events for n in shifts.values()],
        marker="o",
        ms=2.2,
        lw=1.25,
        color=BLUE,
    )
    d.set(
        xlim=(-53, 53),
        ylim=(0, 105),
        xticks=[-50, -25, 0, 25, 50],
        xlabel="Shift of duration interval (ms)",
        ylabel="Incompatible activations (%)",
    )
    for shift, label, offset in [(0, "Nearest", (6, 12)), (50, "Truncated", (-43, 41))]:
        pct = 100 * shifts[shift] / s.events
        d.scatter(shift, pct, color=ORANGE, s=15, zorder=4)
        d.annotate(
            f"{label}\n{shifts[shift]} of {s.events}",
            (shift, pct),
            xytext=offset,
            arrowprops={"arrowstyle": "-", "lw": 0.6, "color": INK},
            textcoords="offset points",
            fontsize=6,
        )
    return fig


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--timezone", required=True)
    args = parser.parse_args()
    with args.source.open("rb") as stream:
        parsed = parse_activation_export(
            stream.read(MAX_ACTIVATION_CSV_BYTES + 1),
            source_format=ActivationSourceFormat(args.source.suffix[1:].lower()),
            source_timezone=args.timezone,
        )
    study = analyze_activations(parsed.log)
    chart = figure(study)
    data = {
        "analysis": "activation_science_v1",
        "source_sha256": parsed.source_sha256,
        "normalized_sha256": parsed.log.source_sha256,
        "parser_version": parsed.log.parser_version,
        "source_timezone": parsed.log.source_timezone,
        "matplotlib": mpl.__version__,
        **asdict(study),
    }
    outputs = {
        "analysis.json": json.dumps(
            data, default=str, indent=2, allow_nan=False
        ).encode()
    }
    for fmt in ("pdf", "svg", "png"):
        buf = BytesIO()
        chart.savefig(
            buf,
            format=fmt,
            dpi=360,
            metadata={"CreationDate": None} if fmt == "pdf" else {"Date": None},
        )
        outputs[f"figure.{fmt}"] = buf.getvalue()
    plt.close(chart)
    with staged_output_directory(args.output) as staging:
        for name, payload in outputs.items():
            atomic_create_file(
                destination=staging / name, content=[payload], file_mode=0o600
            )


if __name__ == "__main__":
    main()
