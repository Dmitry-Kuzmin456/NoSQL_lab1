"""Построить график по итоговым замерам каталога."""

import csv
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.ticker import FixedLocator, FuncFormatter

RESULTS = Path(__file__).resolve().parent / "results"


def main() -> None:
    with (RESULTS / "summary.csv").open(newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))

    sizes = sorted({int(row["products"]) for row in rows})
    shares = sorted({int(row["range_pct"]) for row in rows})
    modes = [
        ("without_index", "Без индекса", "#A23E34", "o"),
        ("with_index", "С индексом", "#12675D", "s"),
    ]
    metrics = [("median_ms", "Медиана, мс"), ("db_hits", "Обращения к хранилищу")]

    fig, axes = plt.subplots(
        len(metrics),
        len(shares),
        figsize=(8.6, 4.7),
        sharex=True,
        sharey="row",
        layout="constrained",
        squeeze=False,
    )
    for column, share in enumerate(shares):
        axes[0, column].set_title(f"Диапазон охватывает {share}% товаров")
        for row_index, (field, label) in enumerate(metrics):
            ax = axes[row_index, column]
            for mode, name, color, marker in modes:
                series = sorted(
                    (
                        row
                        for row in rows
                        if int(row["range_pct"]) == share and row["mode"] == mode
                    ),
                    key=lambda row: int(row["products"]),
                )
                ax.plot(
                    sizes,
                    [float(row[field]) for row in series],
                    label=name,
                    color=color,
                    marker=marker,
                    linewidth=1.6,
                )
            ax.set_xscale("log")
            ax.xaxis.set_major_locator(FixedLocator(sizes))
            ax.xaxis.set_major_formatter(
                FuncFormatter(lambda value, _: f"{value:,.0f}".replace(",", " "))
            )
            ax.grid(axis="y", alpha=0.25)
            if column == 0:
                ax.set_ylabel(label)
            if row_index != 0:
                ax.set_yscale("log")
                ax.set_xlabel("Товаров в каталоге")
    axes[0, 0].set_ylim(0, 1.1 * max(float(row["median_ms"]) for row in rows))
    axes[0, -1].legend(loc="upper left", frameon=False)
    fig.savefig(RESULTS / "comparison.png", dpi=180)


if __name__ == "__main__":
    main()
