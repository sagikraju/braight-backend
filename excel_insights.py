#!/usr/bin/env python3
"""
excel_insights.py - Excel data explorer.

Opens a form where you choose an Excel (or CSV) file. The script then:
  1. works out what kind of data it is (yearly or dated time series, a table
     with years as columns, category/transaction data, or plain numbers),
  2. writes key insights in plain English (growth, peaks, top categories,
     outliers, relationships between columns, data-quality notes),
  3. asks for the inputs that make sense for that data - From year / To year
     for time series, the measure to analyse, an optional "Group by" and
     Sum or Average,
  4. draws charts: trend, year-on-year change, by category, distribution,
     correlation heatmap, plus a Data tab to view the rows.
Hover over a line or bar to see its exact value. "Save report" writes the
insights and every chart (PNG) to a folder.

Install:   pip install pandas openpyxl matplotlib
           (pip install xlrd as well for old .xls files)
Run:       python excel_insights.py
"""

import re
from pathlib import Path

import numpy as np
import pandas as pd

import matplotlib
import matplotlib.ticker
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.figure import Figure

# ---------------------------------------------------------------------------
# Colours (validated categorical order; text never uses series colours)
# ---------------------------------------------------------------------------
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
OTHER_GREY = "#9a9a9a"
INK, INK_2 = "#191919", "#666666"
GRID, AXIS = "#e7e7e7", "#c2c2c2"
UP, DOWN = "#257de0", "#ec4647"                    # diverging poles (blue / red)
DIVERGING = LinearSegmentedColormap.from_list("div", ["#ec4647", "#efefef", "#1b64be"])
MAX_GROUPS = 5                                      # more groups fold into "Other"

matplotlib.rcParams.update({
    "font.family": "sans-serif",
    "font.size": 10,
    "axes.edgecolor": AXIS, "axes.labelcolor": INK_2, "axes.titlecolor": INK,
    "axes.titlesize": 12, "axes.titleweight": "bold", "axes.titlelocation": "left",
    "xtick.color": INK_2, "ytick.color": INK_2,
    "axes.spines.top": False, "axes.spines.right": False,
    "legend.frameon": False, "legend.labelcolor": INK_2,
})


# ---------------------------------------------------------------------------
# Number formatting
# ---------------------------------------------------------------------------
def fmt(v, decimals=1):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return "-"
    a = abs(v)
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= limit:
            return f"{v / limit:,.{decimals}f}{suffix}"
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:,.{2 if a < 10 else decimals}f}"


def tick_fmt(v, _=None):
    """Axis ticks: 2.5K / 3K, never two identical labels."""
    a = abs(v)
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= limit:
            x = v / limit
            return f"{x:,.0f}{suffix}" if float(x).is_integer() else f"{x:,.1f}{suffix}"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.1f}"


def pct(v):
    return "-" if v is None or not np.isfinite(v) else f"{v:+.1f}%"


# ---------------------------------------------------------------------------
# Loading and cleaning
# ---------------------------------------------------------------------------
def load_sheets(path):
    path = Path(path)
    if path.suffix.lower() == ".csv":
        return {"CSV": pd.read_csv(path)}
    return pd.read_excel(path, sheet_name=None)


def fix_header(df):
    """If the real header isn't on the first row (title rows above it), find it."""
    unnamed = sum(str(c).startswith("Unnamed") for c in df.columns)
    if unnamed <= len(df.columns) / 2:
        return df
    for i in range(min(10, len(df))):
        row = df.iloc[i]
        filled = row.notna().sum()
        texty = sum(isinstance(v, str) or (isinstance(v, (int, float)) and 1900 <= v <= 2100) for v in row.dropna())
        if filled >= max(2, 0.6 * len(df.columns)) and texty >= 0.8 * filled:
            new = df.iloc[i + 1:].copy()
            new.columns = [str(v).strip() if pd.notna(v) else f"Column {j + 1}" for j, v in enumerate(row)]
            return new.reset_index(drop=True)
    return df


def clean(df):
    df = df.dropna(how="all").dropna(axis=1, how="all")
    df = fix_header(df)
    df.columns = [str(c).strip() for c in df.columns]
    # Numbers stored as text ("1,200", "₹ 500", "45%") -> numbers
    for c in df.columns:
        if df[c].dtype == object:
            s = df[c].dropna().astype(str).str.strip()
            if len(s) and s.str.fullmatch(r"[₹$€£]?\s?-?[\d,]+(\.\d+)?\s?%?").mean() > 0.9:
                df[c] = pd.to_numeric(df[c].astype(str).str.replace(r"[₹$€£,%\s]", "", regex=True),
                                      errors="coerce")
    return df.reset_index(drop=True)


# ---------------------------------------------------------------------------
# Working out what kind of data it is
# ---------------------------------------------------------------------------
YEAR_NAME = re.compile(r"\b(year|yr|fy|fiscal|financial year)\b", re.I)
YEAR_HEADER = re.compile(r"^(?:fy\s*|cy\s*)?((?:19|20)\d{2})(?:\s*[-/]\s*\d{2,4})?$", re.I)


def year_of_header(col):
    if isinstance(col, (int, np.integer)) and 1900 <= col <= 2100:
        return int(col)
    m = YEAR_HEADER.match(str(col).strip())
    return int(m.group(1)) if m else None


def is_year_column(name, s):
    s = s.dropna()
    if not len(s) or not pd.api.types.is_numeric_dtype(s):
        return False
    whole = (s == s.round()).all()
    in_range = s.between(1900, 2100).all()
    named = bool(YEAR_NAME.search(str(name)))
    return whole and in_range and (named or (s.nunique() >= 2 and "id" not in str(name).lower()))


def is_date_column(name, s):
    if pd.api.types.is_datetime64_any_dtype(s):
        return True
    if s.dtype != object:
        return False
    sample = s.dropna().astype(str).head(200)
    if not len(sample) or not sample.str.contains(r"\d{1,4}[-/.]\d{1,2}|[A-Za-z]{3}[- ]\d{2,4}").mean() > 0.8:
        return False
    parsed = pd.to_datetime(sample, errors="coerce", dayfirst=True, format="mixed")
    return parsed.notna().mean() > 0.8


def profile(df):
    """Return a dict describing the sheet and a 'long' frame ready for analysis."""
    info = {"wide": False, "time_col": None, "granularity": None, "partial_years": {}}
    data = df.copy()

    # Years as column headers (e.g. Country | 2018 | 2019 | 2020) -> long format
    year_cols = [c for c in data.columns if year_of_header(c)]
    if len(year_cols) >= 3:
        id_cols = [c for c in data.columns if c not in year_cols]
        long = data.melt(id_vars=id_cols, value_vars=year_cols, var_name="Year", value_name="Value")
        long["Year"] = long["Year"].map(year_of_header)
        long["Value"] = pd.to_numeric(long["Value"], errors="coerce")
        data, info["wide"], info["time_col"], info["granularity"] = long, True, "Year", "yearly"
    else:
        for c in data.columns:
            if is_year_column(c, data[c]):
                info["time_col"], info["granularity"] = c, "yearly"
                data[c] = data[c].astype("Int64")
                break
        if not info["time_col"]:
            for c in data.columns:
                if is_date_column(c, data[c]):
                    data[c] = pd.to_datetime(data[c], errors="coerce", dayfirst=True, format="mixed")
                    info["time_col"] = c
                    gaps = data[c].dropna().sort_values().diff().dt.days.median()
                    info["granularity"] = ("daily" if gaps <= 2 else "weekly" if gaps <= 10 else
                                           "monthly" if gaps <= 45 else "quarterly" if gaps <= 120 else "yearly")
                    # Years that don't cover all their months (e.g. data only to June)
                    dt = data[c].dropna()
                    months = dt.groupby(dt.dt.year).agg(lambda x: x.dt.month.nunique())
                    full = months.max()
                    info["partial_years"] = {
                        int(y): f"{dt[dt.dt.year == y].min():%b}-{dt[dt.dt.year == y].max():%b}"
                        for y, n in months.items() if n < full and full >= 6}
                    break

    numeric, categorical, text = [], [], []
    for c in data.columns:
        if c == info["time_col"]:
            continue
        s = data[c]
        if pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s):
            name = str(c).lower()
            looks_like_id = ("id" in name.split() or name.endswith("_id") or name in ("id", "sr no", "s.no", "sno")
                             or (s.dropna().is_unique and (s.dropna() == s.dropna().round()).all()
                                 and s.dropna().is_monotonic_increasing and len(s.dropna()) > 5))
            nn = s.dropna()
            few_whole = (len(nn) > 20 and nn.nunique() <= 8 and (nn == nn.round()).all()
                         and not re.search(r"amount|sales|price|cost|count|qty|quantity|units|total|value|revenue",
                                           name))
            if looks_like_id:
                text.append(c)
            elif few_whole:
                data[c] = s.astype("Int64").astype(str).replace("<NA>", np.nan)
                categorical.append(c)
            else:
                numeric.append(c)
        elif pd.api.types.is_datetime64_any_dtype(s):
            continue
        else:
            n = s.nunique(dropna=True)
            if n == 0:
                continue
            (categorical if n <= max(30, 0.5 * len(s.dropna())) and n < len(s.dropna()) else text).append(c)

    if info["wide"]:
        numeric = ["Value"]
    info.update(numeric=numeric, categorical=categorical, text=text)
    if info["time_col"]:
        t = data[info["time_col"]]
        years = t.dropna().astype(int) if info["granularity"] == "yearly" and not pd.api.types.is_datetime64_any_dtype(t) \
            else t.dropna().dt.year
        data["_year"] = (t.astype("float").astype("Int64") if not pd.api.types.is_datetime64_any_dtype(t)
                         else t.dt.year.astype("Int64"))
        info["years"] = sorted(int(y) for y in years.unique())
        info["kind"] = ("Time series - years as columns (wide table)" if info["wide"] else
                        f"Time series ({info['granularity']}, by '{info['time_col']}')")
    elif categorical and numeric:
        info["kind"] = "Category data - numbers broken down by groups (e.g. sales by region)"
    elif categorical:
        info["kind"] = "List / survey data - mostly text categories"
    elif numeric:
        info["kind"] = "Numeric measurements"
    else:
        info["kind"] = "Text data"
    return info, data


AVERAGE_WORDS = re.compile(r"score|marks|rate|ratio|percent|%|pct|age|avg|average|mean|price|"
                           r"temp|temperature|hours|rating|growth|margin|index|per ", re.I)


def default_agg(measure):
    """Totals make sense for sales/units; averages for scores, rates, prices, ages."""
    return "Average" if measure and AVERAGE_WORDS.search(str(measure)) else "Sum"


# ---------------------------------------------------------------------------
# Analysis helpers
# ---------------------------------------------------------------------------
def yearly_series(data, info, measure, agg, year_from, year_to, group=None):
    """Return a DataFrame indexed by year: one column per group (or 'Total')."""
    d = data[(data["_year"] >= year_from) & (data["_year"] <= year_to)]
    func = "sum" if agg == "Sum" else "mean"
    if group:
        d = d.assign(**{group: d[group].fillna("(blank)")})
        top = d.groupby(group)[measure].sum().abs().sort_values(ascending=False)
        keep = list(top.index[:MAX_GROUPS])
        g = d[group].where(d[group].isin(keep), "Other")
        table = d.assign(_g=g).pivot_table(index="_year", columns="_g", values=measure, aggfunc=func)
        order = [k for k in keep if k in table.columns] + (["Other"] if "Other" in table.columns else [])
        table = table[order]
    else:
        table = d.groupby("_year")[measure].agg(func).to_frame("Total")
    table.index = table.index.astype(int)
    return table.sort_index()


def cagr(first, last, years):
    if years <= 0 or first is None or last is None or first <= 0 or last <= 0:
        return None
    return ((last / first) ** (1 / years) - 1) * 100


def time_insights(series, measure, agg, partial=None):
    s = series.dropna()
    out = []
    partial = {y: m for y, m in (partial or {}).items() if y in s.index}
    if partial and agg == "Sum":
        out.append("Careful: " + ", ".join(f"{y} only has data for {m}" for y, m in partial.items())
                   + ", so its total looks lower than a full year. Choose a year range without it, "
                   "or switch Combine to Average.")
    if len(s) < 2:
        return ["Not enough years in this range to show a trend."]
    y0, y1 = s.index[0], s.index[-1]
    first, last = s.iloc[0], s.iloc[-1]
    change = (last - first) / abs(first) * 100 if first else None
    word = "total" if agg == "Sum" else "average"
    out.append(f"{measure} ({word}) went from {fmt(first)} in {y0} to {fmt(last)} in {y1}"
               + (f" ({pct(change)})." if change is not None else "."))
    g = cagr(first, last, y1 - y0)
    if g is not None:
        out.append(f"That is an average growth of {g:.1f}% per year (CAGR).")
    out.append(f"Highest: {fmt(s.max())} in {s.idxmax()}. Lowest: {fmt(s.min())} in {s.idxmin()}.")
    yoy = s.pct_change().dropna() * 100
    yoy = yoy[np.isfinite(yoy)]
    if len(yoy):
        ups = (yoy > 0).mean()
        trend = ("a steady upward trend" if ups >= 0.75 else "a steady downward trend" if ups <= 0.25
                 else "an up-and-down pattern")
        out.append(f"It rose in {int((yoy > 0).sum())} of {len(yoy)} years - {trend}.")
        if yoy.max() > 0:
            out.append(f"Biggest rise: {pct(yoy.max())} in {yoy.idxmax()}.")
        if yoy.min() < 0:
            out.append(f"Biggest fall: {pct(yoy.min())} in {yoy.idxmin()}.")
    return out


def group_insights(table, measure):
    out = []
    t = table.drop(columns=["Other"], errors="ignore").dropna(how="all")
    if t.empty or len(t.index) < 1:
        return out
    last_year = t.index[-1]
    last = t.loc[last_year].dropna()
    if len(last):
        out.append(f"In {last_year}, '{last.idxmax()}' leads with {fmt(last.max())}.")
    growth = {}
    for col in t.columns:
        s = t[col].dropna()
        if len(s) >= 2 and s.iloc[0] > 0:
            growth[col] = (s.iloc[-1] - s.iloc[0]) / s.iloc[0] * 100
    if len(growth) >= 2:
        best = max(growth, key=growth.get)
        worst = min(growth, key=growth.get)
        out.append(f"Best change over the period: '{best}' ({pct(growth[best])}). "
                   f"Weakest: '{worst}' ({pct(growth[worst])}).")
    return out


def category_insights(d, cat, measure, agg="Sum"):
    out = []
    d = d.assign(**{cat: d[cat].fillna("(blank)")})
    if measure and agg == "Average":
        avg = d.groupby(cat)[measure].mean().dropna().sort_values(ascending=False)
        if len(avg) >= 2:
            out.append(f"By {cat}: highest average {measure} is '{avg.index[0]}' ({fmt(avg.iloc[0])}); "
                       f"lowest is '{avg.index[-1]}' ({fmt(avg.iloc[-1])}). Overall average {fmt(d[measure].mean())}.")
    elif measure:
        totals = d.groupby(cat)[measure].sum().sort_values(ascending=False)
        whole = totals.sum()
        if whole and len(totals):
            top_share = totals.iloc[0] / whole * 100
            out.append(f"By {cat}: '{totals.index[0]}' has the most {measure} "
                       f"({fmt(totals.iloc[0])}, {top_share:.0f}% of the total).")
            if len(totals) >= 5:
                top3 = totals.iloc[:3].sum() / whole * 100
                out.append(f"The top 3 {cat} values make up {top3:.0f}% of {measure}.")
            if len(totals) >= 2:
                out.append(f"Lowest {cat}: '{totals.index[-1]}' ({fmt(totals.iloc[-1])}).")
    else:
        counts = d[cat].value_counts()
        if len(counts):
            out.append(f"Most common {cat}: '{counts.index[0]}' ({counts.iloc[0]} rows, "
                       f"{counts.iloc[0] / counts.sum() * 100:.0f}%). {len(counts)} different values.")
    return out


def numeric_insights(d, cols):
    out = []
    for c in cols[:5]:
        s = d[c].dropna()
        if len(s) < 3:
            continue
        line = (f"{c}: average {fmt(s.mean())}, middle value {fmt(s.median())}, "
                f"range {fmt(s.min())} to {fmt(s.max())}.")
        q1, q3 = s.quantile([0.25, 0.75])
        iqr = q3 - q1
        outliers = s[(s < q1 - 1.5 * iqr) | (s > q3 + 1.5 * iqr)] if iqr > 0 else s.iloc[0:0]
        if len(outliers):
            line += f" {len(outliers)} unusual value(s) stand out from the rest."
        if s.mean() > 0 and s.mean() > 1.5 * s.median():
            line += " A few large values pull the average up."
        out.append(line)
    return out


def correlation_insights(d, cols):
    out = []
    if len(cols) < 2:
        return out
    corr = d[cols].corr(numeric_only=True)
    pairs = []
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            r = corr.loc[a, b]
            if pd.notna(r) and abs(r) >= 0.6:
                pairs.append((abs(r), a, b, r))
    for _, a, b, r in sorted(pairs, reverse=True)[:4]:
        direction = "rise together" if r > 0 else "move in opposite directions"
        strength = "very strongly" if abs(r) >= 0.85 else "strongly"
        out.append(f"{a} and {b} {strength} {direction} (r = {r:.2f}).")
    return out


def quality_notes(df):
    out = []
    missing = df.isna().mean().sort_values(ascending=False)
    bad = missing[missing > 0.05]
    for c, m in bad.head(4).items():
        out.append(f"'{c}' is {m * 100:.0f}% empty.")
    dups = int(df.duplicated().sum())
    if dups:
        out.append(f"{dups} row(s) are exact duplicates - check whether they should be counted twice.")
    const = [c for c in df.columns if df[c].nunique(dropna=True) == 1]
    if const:
        out.append("These columns have the same value in every row: " + ", ".join(map(str, const[:5])) + ".")
    return out or ["No empty columns or duplicate rows found."]


def build_insights(df, info, data, opts):
    """opts: measure, group, agg, year_from, year_to. Returns a list of (heading, [lines])."""
    measure, group, agg = opts.get("measure"), opts.get("group"), opts.get("agg", "Sum")
    sections = []
    overview = [f"Type of data: {info['kind']}.",
                f"{len(df):,} rows and {len(df.columns)} columns."]
    if info["numeric"]:
        overview.append("Number columns: " + ", ".join(map(str, info["numeric"][:8])) + ".")
    if info["categorical"]:
        overview.append("Category columns: " + ", ".join(map(str, info["categorical"][:8])) + ".")
    if info.get("years"):
        overview.append(f"Covers {info['years'][0]} to {info['years'][-1]} ({len(info['years'])} years).")
    sections.append(("Overview", overview))

    d = data
    if info["time_col"] and measure:
        yf, yt = opts["year_from"], opts["year_to"]
        d = data[(data["_year"] >= yf) & (data["_year"] <= yt)]
        total = yearly_series(data, info, measure, agg, yf, yt)["Total"]
        sections.append((f"Trend {yf}-{yt}", time_insights(total, measure, agg, info.get("partial_years"))))
        if group:
            table = yearly_series(data, info, measure, agg, yf, yt, group)
            lines = group_insights(table, measure)
            if lines:
                sections.append((f"By {group}", lines))

    cats = [group] if group else info["categorical"][:2]
    cat_lines = []
    for c in cats:
        if c and c in d.columns:
            cat_lines += category_insights(d, c, measure, agg)
    if cat_lines:
        sections.append(("Categories", cat_lines))

    nums = [measure] + [c for c in info["numeric"] if c != measure] if measure else info["numeric"]
    num_lines = numeric_insights(d, [c for c in nums if c])
    if num_lines:
        sections.append(("Numbers", num_lines))

    corr_lines = correlation_insights(d, info["numeric"][:10])
    if corr_lines:
        sections.append(("Relationships", corr_lines))

    sections.append(("Data quality", quality_notes(df)))
    return sections


# ---------------------------------------------------------------------------
# Charts (each fills a matplotlib Figure; returns hover points or None)
# hover points: list of (x_display_data, y_data, label_text)
# ---------------------------------------------------------------------------
def style_axes(ax, grid_axis="y"):
    ax.grid(axis=grid_axis, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(length=0)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(tick_fmt))


def message(fig, text):
    fig.clear()
    ax = fig.add_subplot(111)
    ax.axis("off")
    ax.text(0.5, 0.5, text, ha="center", va="center", color=INK_2, fontsize=11, wrap=True)
    return None


def chart_trend(fig, table, measure, agg, period, partial=None):
    fig.clear()
    if table is None or table.dropna(how="all").empty:
        return message(fig, "No time-series data for this selection.")
    ax = fig.add_subplot(111)
    points = []
    multi = len(table.columns) > 1
    for i, col in enumerate(table.columns):
        s = table[col].dropna()
        color = OTHER_GREY if col == "Other" else SERIES[i % len(SERIES)]
        ax.plot(s.index, s.values, color=color, linewidth=2, marker="o", markersize=6,
                markeredgecolor="white", markeredgewidth=1.5, label=str(col))
        points += [(x, y, f"{col if multi else measure}\n{x}: {fmt(y)}") for x, y in s.items()]
        if multi and len(table.columns) <= 4 and len(s):
            ax.annotate(str(col), (s.index[-1], s.iloc[-1]), xytext=(6, 0), textcoords="offset points",
                        va="center", color=INK_2, fontsize=9)
    ax.set_title(f"{measure} by year ({'total' if agg == 'Sum' else 'average'}, {period})")
    ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
    style_axes(ax)
    partial = {y: m for y, m in (partial or {}).items() if y in table.index}
    if partial and agg == "Sum":
        ax.text(0, -0.13 if not multi else -0.24, "* Part-year data: " +
                ", ".join(f"{y} ({m})" for y, m in partial.items()),
                transform=ax.transAxes, color=INK_2, fontsize=9)
    if multi:
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.07), ncol=min(6, len(table.columns)),
                  fontsize=9, handlelength=1.5)
        ax.margins(x=0.08)
    fig.tight_layout()
    return points


def chart_yoy(fig, series, measure):
    fig.clear()
    s = series.dropna()
    yoy = (s.pct_change() * 100).dropna()
    yoy = yoy[np.isfinite(yoy)]
    if yoy.empty:
        return message(fig, "Need at least two years to show year-on-year change.")
    ax = fig.add_subplot(111)
    colors = [UP if v >= 0 else DOWN for v in yoy.values]
    ax.bar(yoy.index, yoy.values, color=colors, width=0.7, edgecolor="white", linewidth=2)
    ax.axhline(0, color=AXIS, linewidth=1)
    ax.set_title(f"{measure}: change vs previous year (%)  -  blue = up, red = down")
    ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
    style_axes(ax)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:+.0f}%"))
    fig.tight_layout()
    return [(x, v, f"{x}: {pct(v)}") for x, v in yoy.items()]


def chart_category(fig, d, cat, measure, agg="Sum"):
    fig.clear()
    if not cat:
        return message(fig, "No category column found in this sheet.")
    d = d.assign(**{cat: d[cat].fillna("(blank)")})
    if measure and agg == "Average":
        totals = d.groupby(cat)[measure].mean().dropna().sort_values(ascending=False)
        label = f"Average {measure} by {cat}"
    elif measure:
        totals = d.groupby(cat)[measure].sum().sort_values(ascending=False)
        label = f"Total {measure} by {cat}"
    else:
        totals = d[cat].value_counts()
        label = f"Number of rows by {cat}"
    if totals.empty:
        return message(fig, "No data for this selection.")
    top = totals.head(10)
    if len(totals) > 10 and agg != "Average":
        top = pd.concat([top, pd.Series({"All others": totals.iloc[10:].sum()})])
    top = top.iloc[::-1]  # biggest at the top
    ax = fig.add_subplot(111)
    names = [str(n)[:28] for n in top.index]
    colors = [OTHER_GREY if n == "All others" else SERIES[0] for n in top.index]
    ax.barh(names, top.values, color=colors, height=0.7, edgecolor="white", linewidth=2)
    for y, v in enumerate(top.values):
        ax.annotate(fmt(v), (v, y), xytext=(4, 0), textcoords="offset points", va="center",
                    color=INK_2, fontsize=9)
    ax.set_title(label + (" (top 10)" if len(totals) > 10 else ""))
    style_axes(ax, grid_axis="x")
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(tick_fmt))
    ax.set_yticks(range(len(names)), names)
    ax.margins(x=0.12)
    fig.tight_layout()
    return [(v, y, f"{n}: {fmt(v)}") for y, (n, v) in enumerate(top.items())]


def chart_distribution(fig, d, measure):
    fig.clear()
    if not measure:
        return message(fig, "No number column to show a distribution for.")
    s = d[measure].dropna()
    if len(s) < 3:
        return message(fig, "Not enough values for a distribution.")
    ax = fig.add_subplot(111)
    counts, edges, _ = ax.hist(s, bins=min(30, max(5, int(np.sqrt(len(s))))), color=SERIES[0],
                               edgecolor="white", linewidth=2)
    ax.axvline(s.median(), color=INK_2, linewidth=1.5, linestyle="--")
    ax.annotate(f"middle value {fmt(s.median())}", (s.median(), 1.0), xycoords=("data", "axes fraction"),
                xytext=(6, 0), textcoords="offset points", color=INK_2, fontsize=9, va="top",
                bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="none"))
    ax.set_title(f"How {measure} values are spread ({len(s):,} values)")
    ax.set_ylabel("Number of rows")
    style_axes(ax)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(tick_fmt))
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{int(v)}"))
    fig.tight_layout()
    mids = (edges[:-1] + edges[1:]) / 2
    return [(m, c, f"{fmt(edges[i])} to {fmt(edges[i + 1])}: {int(c)} rows")
            for i, (m, c) in enumerate(zip(mids, counts))]


def chart_correlation(fig, d, cols):
    fig.clear()
    cols = cols[:10]
    if len(cols) < 2:
        return message(fig, "Need at least two number columns to compare.")
    if len(cols) == 2:
        a, b = cols
        dd = d[[a, b]].dropna()
        if len(dd) > 3000:
            dd = dd.sample(3000, random_state=0)
        ax = fig.add_subplot(111)
        ax.scatter(dd[a], dd[b], s=18, color=SERIES[0], alpha=0.5, edgecolors="none")
        r = dd[a].corr(dd[b])
        ax.set_title(f"{b} vs {a}  (r = {r:.2f}; 1 = rise together, -1 = opposite)")
        ax.set_xlabel(str(a))
        ax.set_ylabel(str(b))
        style_axes(ax, grid_axis="both")
        ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(tick_fmt))
        fig.tight_layout()
        return None
    corr = d[cols].corr(numeric_only=True)
    ax = fig.add_subplot(111)
    im = ax.imshow(corr.values, cmap=DIVERGING, vmin=-1, vmax=1)
    names = [str(c)[:18] for c in cols]
    ax.set_xticks(range(len(cols)), names, rotation=35, ha="right")
    ax.set_yticks(range(len(cols)), names)
    for i in range(len(cols)):
        for j in range(len(cols)):
            v = corr.values[i, j]
            if np.isfinite(v):
                ax.text(j, i, f"{v:.2f}", ha="center", va="center", fontsize=8,
                        color="white" if abs(v) > 0.6 else INK)
    for side in ("left", "bottom"):
        ax.spines[side].set_visible(False)
    ax.tick_params(length=0)
    ax.set_title("How columns move together (1 = together, -1 = opposite)")
    fig.colorbar(im, ax=ax, fraction=0.04, pad=0.03).outline.set_visible(False)
    fig.tight_layout()
    return None


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------
def run_app():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

    NONE = "(none)"

    class App:
        def __init__(self, root):
            self.root = root
            self.sheets, self.df, self.data, self.info, self.path = {}, None, None, None, None
            self.figs, self.canvases, self.hover = {}, {}, {}
            self.sections = []

            root.title("Excel Insights")
            root.geometry("1150x800")
            root.minsize(900, 650)
            style = ttk.Style(root)
            style.configure("TNotebook.Tab", padding=(12, 5))

            top = ttk.Frame(root, padding=(12, 10, 12, 4))
            top.pack(fill="x")
            ttk.Button(top, text="📂 Choose file…", command=self.choose).pack(side="left")
            self.file_label = ttk.Label(top, text="No file chosen", foreground=INK_2)
            self.file_label.pack(side="left", padx=10)
            self.sheet = ttk.Combobox(top, state="readonly", width=22)
            self.sheet.bind("<<ComboboxSelected>>", lambda e: self.load_sheet())
            ttk.Label(top, text="Sheet:").pack(side="left", padx=(20, 4))
            self.sheet.pack(side="left")
            self.save_btn = ttk.Button(top, text="💾 Save report…", command=self.save, state="disabled")
            self.save_btn.pack(side="right")

            opts = ttk.Frame(root, padding=(12, 4, 12, 8))
            opts.pack(fill="x")
            self.measure = self.combo(opts, "Measure:", 22)
            self.group = self.combo(opts, "Group by:", 18)
            self.agg = self.combo(opts, "Combine:", 9, ["Sum", "Average"])
            self.agg.set("Sum")
            self.year_frame = ttk.Frame(opts)
            self.year_frame.pack(side="left")
            self.y_from = self.combo(self.year_frame, "From year:", 7)
            self.y_to = self.combo(self.year_frame, "To year:", 7)
            self.go = ttk.Button(opts, text="Analyze", command=self.analyze, state="disabled")
            self.go.pack(side="left", padx=(14, 0))
            for c in (self.group, self.agg, self.y_from, self.y_to):
                c.bind("<<ComboboxSelected>>", lambda e: self.analyze())
            self.measure.bind("<<ComboboxSelected>>",
                              lambda e: (self.agg.set(default_agg(self.measure.get())), self.analyze()))

            self.tabs = ttk.Notebook(root)
            self.tabs.pack(fill="both", expand=True, padx=12, pady=(0, 6))
            ins = ttk.Frame(self.tabs)
            self.text = tk.Text(ins, wrap="word", font=("Segoe UI", 11), padx=14, pady=10,
                                relief="flat", background="#ffffff", foreground=INK)
            sb = ttk.Scrollbar(ins, command=self.text.yview)
            self.text.configure(yscrollcommand=sb.set)
            self.text.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.text.tag_configure("h", font=("Segoe UI", 12, "bold"), spacing1=10, spacing3=4)
            self.text.tag_configure("b", lmargin1=12, lmargin2=26, spacing3=3)
            self.tabs.add(ins, text="Insights")

            for key, title in (("trend", "Trend"), ("yoy", "Year-on-year"), ("cat", "By category"),
                               ("dist", "Distribution"), ("corr", "Correlation")):
                frame = ttk.Frame(self.tabs)
                fig = Figure(figsize=(8, 5), dpi=100, facecolor="white")
                canvas = FigureCanvasTkAgg(fig, master=frame)
                canvas.get_tk_widget().pack(fill="both", expand=True)
                canvas.mpl_connect("motion_notify_event", lambda e, k=key: self.on_hover(k, e))
                self.figs[key], self.canvases[key] = fig, canvas
                self.tabs.add(frame, text=title)

            dframe = ttk.Frame(self.tabs)
            self.table = ttk.Treeview(dframe, show="headings")
            xs = ttk.Scrollbar(dframe, orient="horizontal", command=self.table.xview)
            ys = ttk.Scrollbar(dframe, orient="vertical", command=self.table.yview)
            self.table.configure(xscrollcommand=xs.set, yscrollcommand=ys.set)
            ys.pack(side="right", fill="y")
            xs.pack(side="bottom", fill="x")
            self.table.pack(fill="both", expand=True)
            self.tabs.add(dframe, text="Data")

            self.status = tk.StringVar(value="Choose an Excel file to begin.")
            ttk.Label(root, textvariable=self.status, foreground=INK_2, padding=(12, 0, 12, 8)).pack(anchor="w")
            self.year_frame.pack_forget()

        def combo(self, parent, label, width, values=()):
            ttk.Label(parent, text=label).pack(side="left", padx=(10, 4))
            c = ttk.Combobox(parent, state="readonly", width=width, values=list(values))
            c.pack(side="left")
            return c

        # ----- loading -----
        def choose(self):
            path = filedialog.askopenfilename(
                title="Choose an Excel file",
                filetypes=[("Excel files", "*.xlsx *.xlsm *.xls"), ("CSV files", "*.csv"), ("All files", "*.*")])
            if not path:
                return
            try:
                self.root.config(cursor="watch")
                self.root.update()
                self.sheets = load_sheets(path)
            except ImportError as exc:
                messagebox.showerror("Missing package", f"{exc}\n\nFor .xlsx files: pip install openpyxl\n"
                                                        "For old .xls files: pip install xlrd")
                return
            except Exception as exc:
                messagebox.showerror("Couldn't open file", str(exc))
                return
            finally:
                self.root.config(cursor="")
            self.path = Path(path)
            self.file_label.config(text=self.path.name, foreground=INK)
            names = list(self.sheets)
            self.sheet.config(values=names)
            best = max(names, key=lambda n: self.sheets[n].size)   # start on the biggest sheet
            self.sheet.set(best)
            self.load_sheet()

        def load_sheet(self):
            raw = self.sheets.get(self.sheet.get())
            df = clean(raw) if raw is not None else None
            if df is None or df.empty:
                messagebox.showinfo("Empty sheet", "This sheet has no data.")
                return
            self.df = df
            self.info, self.data = profile(df)
            info = self.info
            measures = info["numeric"]
            self.measure.config(values=measures or [NONE])
            self.measure.set(measures[0] if measures else NONE)
            self.agg.set(default_agg(measures[0] if measures else None))
            self.group.config(values=[NONE] + info["categorical"])
            self.group.set(NONE)
            if info.get("years"):
                ys = [str(y) for y in info["years"]]
                self.y_from.config(values=ys)
                self.y_to.config(values=ys)
                self.y_from.set(ys[0])
                self.y_to.set(ys[-1])
                self.year_frame.pack(side="left", before=self.go)
            else:
                self.year_frame.pack_forget()
            self.fill_table()
            self.go.config(state="normal")
            self.save_btn.config(state="normal")
            self.analyze()

        def fill_table(self):
            df = self.df
            cols = [str(c) for c in df.columns]
            self.table.delete(*self.table.get_children())
            self.table.config(columns=cols)
            for c in cols:
                self.table.heading(c, text=c)
                self.table.column(c, width=max(80, min(220, len(c) * 9)), stretch=False)
            for row in df.head(500).itertuples(index=False):
                self.table.insert("", "end", values=["" if pd.isna(v) else v for v in row])

        # ----- analysis -----
        def options(self):
            m = self.measure.get()
            g = self.group.get()
            o = {"measure": None if m in ("", NONE) else m,
                 "group": None if g in ("", NONE) else g,
                 "agg": self.agg.get() or "Sum"}
            if self.info.get("years"):
                yf, yt = int(self.y_from.get()), int(self.y_to.get())
                if yf > yt:
                    yf, yt = yt, yf
                    self.y_from.set(str(yf))
                    self.y_to.set(str(yt))
                o.update(year_from=yf, year_to=yt)
            return o

        def analyze(self):
            if self.df is None:
                return
            o = self.options()
            info, data = self.info, self.data
            try:
                self.sections = build_insights(self.df, info, data, o)
            except Exception as exc:
                self.sections = [("Problem", [f"Couldn't analyse this selection: {exc}"])]
            self.text.config(state="normal")
            self.text.delete("1.0", "end")
            for head, lines in self.sections:
                self.text.insert("end", head + "\n", "h")
                for line in lines:
                    self.text.insert("end", "•  " + line + "\n", "b")
            self.text.config(state="disabled")

            m, g, agg = o["measure"], o["group"], o["agg"]
            d = data
            if info.get("years") and m:
                yf, yt = o["year_from"], o["year_to"]
                d = data[(data["_year"] >= yf) & (data["_year"] <= yt)]
                table = yearly_series(data, info, m, agg, yf, yt, g)
                total = yearly_series(data, info, m, agg, yf, yt)["Total"]
                self.hover["trend"] = chart_trend(self.figs["trend"], table, m, agg, f"{yf}-{yt}",
                                                  info.get("partial_years"))
                self.hover["yoy"] = chart_yoy(self.figs["yoy"], total, m)
            else:
                self.hover["trend"] = message(self.figs["trend"], "This sheet has no year or date column, "
                                                                  "so there is no trend over time.")
                self.hover["yoy"] = message(self.figs["yoy"], "No year or date column in this sheet.")
            cat = g or (info["categorical"][0] if info["categorical"] else None)
            self.hover["cat"] = chart_category(self.figs["cat"], d, cat, m, agg)
            self.hover["dist"] = chart_distribution(self.figs["dist"], d, m)
            self.hover["corr"] = chart_correlation(self.figs["corr"], d,
                                                   [] if info["wide"] else info["numeric"])
            for k, canvas in self.canvases.items():
                self.tips_off(k)
                canvas.draw_idle()
            years = f", {o['year_from']}-{o['year_to']}" if "year_from" in o else ""
            self.status.set(f"{self.path.name} · {self.sheet.get()} · {len(self.df):,} rows{years}. "
                            "Hover over the charts to see values.")

        # ----- hover tooltips -----
        def tips_off(self, key):
            fig = self.figs[key]
            if fig.axes:
                ax = fig.axes[0]
                self.tips = getattr(self, "tips", {})
                self.tips[key] = ax.annotate("", (0, 0), xytext=(12, 12), textcoords="offset points",
                                             bbox=dict(boxstyle="round,pad=0.4", fc="white", ec=AXIS),
                                             color=INK, fontsize=9, visible=False, zorder=10)

        def on_hover(self, key, event):
            pts = self.hover.get(key)
            tip = getattr(self, "tips", {}).get(key)
            if not pts or tip is None:
                return
            ax = self.figs[key].axes[0]
            shown = False
            if event.inaxes == ax:
                best, best_d = None, 20.0  # pixels
                for x, y, label in pts:
                    if key == "cat":
                        px, py = ax.transData.transform((x, y))
                        dist = abs(py - event.y) if event.x <= px + 40 else 1e9
                    else:
                        px, py = ax.transData.transform((x, y))
                        dist = abs(px - event.x) if key in ("yoy", "dist") else np.hypot(px - event.x, py - event.y)
                    if dist < best_d:
                        best, best_d = (x, y, label), dist
                if best:
                    tip.xy = (best[0], best[1])
                    tip.set_text(best[2])
                    shown = True
            if tip.get_visible() != shown or shown:
                tip.set_visible(shown)
                self.canvases[key].draw_idle()

        # ----- save -----
        def save(self):
            folder = filedialog.askdirectory(title="Choose a folder for the report")
            if not folder:
                return
            base = Path(folder) / f"{self.path.stem}_{self.sheet.get()}_insights"
            lines = [f"Insights for {self.path.name} - sheet '{self.sheet.get()}'", ""]
            for head, items in self.sections:
                lines += [head.upper()] + [f"  - {x}" for x in items] + [""]
            Path(str(base) + ".txt").write_text("\n".join(lines), encoding="utf-8")
            for k, fig in self.figs.items():
                for t in getattr(self, "tips", {}).values():
                    t.set_visible(False)
                fig.savefig(f"{base}_{k}.png", dpi=150, bbox_inches="tight")
            messagebox.showinfo("Saved", f"Saved the insights and {len(self.figs)} charts to:\n{folder}")

    root = tk.Tk()
    app = App(root)
    root.mainloop()
    return app


if __name__ == "__main__":
    run_app()
