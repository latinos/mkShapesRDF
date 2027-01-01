
#!/usr/bin/env python
import os
import sys
import copy
import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed

import uproot
import numpy as np
import scipy.stats as stats
import matplotlib
# Use Agg backend for faster, non-interactive rendering
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import mplhep as hep
import hist
from hist import Hist

from mkShapesRDF.shapeAnalysis.ConfigLib import ConfigLib
import mkShapesRDF.shapeAnalysis.latinos.LatinosUtils as utils

hep.style.use("CMS")

# Supported year tags ordered by specificity (longest match first)
YEAR_TAGS = [
    "2016_postVFP", "2016", "2017", "2018",
    "2022EE", "2022", "2023BPix", "2023",
    "2024", "2025", "2026"
]


def defaultParser():
    parser = argparse.ArgumentParser(add_help=False)

    parser.add_argument(
        "-c",
        "--onlyCut",
        type=str,
        help="Cut to process",
        required=False,
        default="",
    )

    parser.add_argument(
        "-v",
        "--onlyVar",
        type=str,
        help="Variable to process",
        required=False,
        default="",
    )

    parser.add_argument(
        "-p",
        "--onlyPlot",
        type=str,
        help="Plot style: c, ratio, diff, or sig",
        required=False,
        default="c",
    )

    parser.add_argument(
        "-o",
        "--outDir",
        type=str,
        help="Output directory",
        required=False,
        default="./plots/",
    )

    parser.add_argument(
        "-i",
        "--inFile",
        type=str,
        nargs="*",
        help="Input file(s)",
        required=False,
        default=[],
    )

    parser.add_argument(
        "-b",
        "--brokenAxis",
        type=int,
        help="0 standard axis, >0 broken axis",
        required=False,
        default=0,
    )

    parser.add_argument(
        "-f",
        "--formats",
        type=str,
        nargs="+",
        help="Output file formats (e.g., png pdf svg). Default: png pdf",
        required=False,
        default=["png", "pdf"],
    )

    parser.add_argument(
        "-j",
        "--workers",
        type=int,
        help="Number of parallel worker processes (default: 1, use >1 for multiprocessing)",
        required=False,
        default=1,
    )

    parser.add_argument(
        "-l",
        "--lumi",
        type=float,
        help="Luminosity label in fb-1 (default: sum of the luminosities of the input years)",
        required=False,
        default=-1.0,
    )

    parser.add_argument(
        "--cutAlias",
        type=str,
        nargs="*",
        help="CUT=OTHER: read OTHER from the files that do not contain CUT (cut named differently in some years)",
        required=False,
        default=[],
    )

    return parser


def get_poisson_errors_vectorized(events):
    """Vectorized calculation of Garwood Poisson confidence intervals (1 sigma)."""
    alpha = 1.0 - 0.6827
    events = np.asarray(events, dtype=np.float64)

    # Lower bound: 0 where events == 0, else chi2.ppf(alpha / 2, 2 * events) / 2
    L = np.zeros_like(events)
    nonzero = events > 0
    L[nonzero] = stats.chi2.ppf(alpha / 2.0, 2.0 * events[nonzero]) / 2.0

    # Upper bound: chi2.isf(alpha / 2, 2 * (events + 1)) / 2
    U = stats.chi2.isf(alpha / 2.0, 2.0 * (events + 1.0)) / 2.0

    err_down = events - L
    err_up = np.where(nonzero, U - events, U)
    return err_down, err_up


def root_to_mpl_label(label):
    """Convert ROOT TLatex axis labels (e.g. 'm_{ll} [GeV]', '#Delta#phi_{ll}')
    to matplotlib mathtext; plain-text words and labels already using $ are kept."""
    if "$" in label:
        return label
    out = []
    for tok in label.split(" "):
        if "#" in tok or "_{" in tok or "^{" in tok:
            out.append("$" + tok.replace("#", "\\") + "$")
        else:
            out.append(tok)
    return " ".join(out)


def save_figure(fig, base_path, formats):
    """Save figure in all requested output formats."""
    for fmt in formats:
        clean_fmt = fmt.lstrip(".")
        out_path = f"{base_path}.{clean_fmt}"
        fig.savefig(out_path, bbox_inches="tight")
        print(f"Info: {clean_fmt} file {out_path} has been created")


def make_hist_from_arrays(axis, values, variances):
    """Fast reconstruction of a hist.Hist object from raw numpy arrays."""
    h = Hist(axis, storage=hist.storage.Weight())
    view = h.view(flow=False)
    view.value[:] = values
    view.variance[:] = variances
    return h


def draw_legend(ax, histograms, plot_cfg, signals, all_mc_patch, total_mc_label):
    handles, labels = ax.get_legend_handles_labels()
    data_handles, data_labels = [], []
    other_handles, other_labels = [], []

    for h, l in zip(handles, labels):
        if "Data" in l:
            data_handles.append(h)
            data_labels.append(l)
        else:
            other_handles.append(h)
            other_labels.append(l)

    for signal in signals:
        col = plot_cfg[signal].get("color", plot_cfg[signal].get("color", "k"))
        sig_sum = np.sum(histograms[signal].values())
        sig_label = f"{plot_cfg[signal]['nameHR']} [{np.round(sig_sum, 1)}]"
        sig_patch = mpatches.Patch(fill=False, edgecolor=col, linewidth=2, label=sig_label)
        other_handles.append(sig_patch)
        other_labels.append(sig_label)

    other_handles.append(all_mc_patch)
    other_labels.append(total_mc_label)

    # Reverse backgrounds/signals/MC for proper stacking order, and place Data strictly last
    final_handles = other_handles[::-1] + data_handles
    final_labels = other_labels[::-1] + data_labels

    ax.legend(final_handles, final_labels, ncols=2, fontsize="x-small", loc="upper center")


def process_single_plot(
    cutName,
    variableName,
    var_cfg,
    plot_cfg,
    plot_samples_cfg,
    nuisances_by_year,
    inFile_list,
    year_file_map,
    plotStyle,
    outDir,
    brokenAxis,
    formats,
    lumi_label=171.0,
    cut_alias={},
):
    """Worker function to process and save a single (cutName, variableName) plot."""
    print(f"Processing: {cutName} / {variableName}")

    # Open ROOT files once per task (fast with uproot)
    df_year = {yr: uproot.open(fname) for yr, fname in year_file_map.items()}
    df_first = df_year[next(iter(df_year))]

    dir_path = f"{cutName}/{variableName}"

    def year_dir_path(f):
        """Directory of this cut in a file; use the --cutAlias name if the cut is
        called differently in that year (e.g. hww_sr_inc vs hww_sr_2j)."""
        if cutName not in {k.split(";")[0] for k in f.keys(recursive=False)} and cutName in cut_alias:
            return f"{cut_alias[cutName]}/{variableName}"
        return dir_path

    first_dir = df_first[year_dir_path(df_first)]
    dummy_key = first_dir.keys()[0].split(";")[0]
    template_hist = first_dir[dummy_key].to_hist()
    axis = template_hist.axes[0]
    nbins = len(template_hist.values())
    edges = axis.edges
    bin_widths = np.diff(edges)

    # Cache available keys per year directory to avoid repeated ROOT directory scans
    available_keys = {}
    dir_objects = {}
    for yr, f in df_year.items():
        d = f[year_dir_path(f)]
        dir_objects[yr] = d
        available_keys[yr] = {k.split(";")[0] for k in d.keys()}

    # Cache loaded histograms as (values, variances) tuples to prevent redundant I/O
    histo_cache = {}

    def get_histo_arrays(yr, h_name):
        cache_key = (yr, h_name)
        if cache_key not in histo_cache:
            if h_name not in available_keys[yr]:
                # Missing histogram in this year (e.g. sample absent): treat as empty
                print(f"Warning: {yr} {dir_path}/{h_name} not found, using zeros")
                histo_cache[cache_key] = (np.zeros(nbins), np.zeros(nbins))
                return histo_cache[cache_key]
            h_obj = dir_objects[yr][h_name].to_hist()
            # Copy arrays to ensure contiguous, writable float64 buffers
            vals = np.array(h_obj.values(), dtype=np.float64)
            vars_ = np.array(h_obj.variances(), dtype=np.float64)
            histo_cache[cache_key] = (vals, vars_)
        return histo_cache[cache_key]

    # Active nuisances for this cut, defined separately for each year:
    # a nuisance affects a year's file only if that year's configuration defines it
    def is_active(nuis_name, nuis):
        if nuis_name == "stat":
            return False
        if "cuts" in nuis and cutName not in nuis["cuts"]:
            return False
        if "cutspost" in nuis and cutName not in nuis["cutspost"]:
            return False
        if nuis.get("type") in ("rateParam", "lnU"):
            return False
        return True

    active_by_year = {
        yr: {n: nu for n, nu in nuisances_by_year[yr].items() if is_active(n, nu)}
        for yr in df_year
    }
    active_nuisances = {}
    for yr in df_year:
        for n in active_by_year[yr]:
            active_nuisances.setdefault(n, True)

    def shape_variation(yr, sampleName, nuis_name, nuis):
        """Up/down arrays (unscaled) of a shape nuisance; nominal if not available."""
        nom_val = get_histo_arrays(yr, f"histo_{sampleName}")[0]
        if "samples" in nuis and sampleName not in nuis["samples"]:
            return nom_val, nom_val
        bases = [nuis["name"], "CMS_" + nuis["name"]] if "name" in nuis else [nuis_name]
        for b in bases:
            if f"histo_{sampleName}_{b}Up" in available_keys[yr]:
                return (get_histo_arrays(yr, f"histo_{sampleName}_{b}Up")[0],
                        get_histo_arrays(yr, f"histo_{sampleName}_{b}Down")[0])
        return nom_val, nom_val

    # Initialize accumulators using pure NumPy arrays
    total_val = np.zeros(nbins, dtype=np.float64)
    total_var = np.zeros(nbins, dtype=np.float64)
    totalBkg_val = np.zeros(nbins, dtype=np.float64)
    totalBkg_var = np.zeros(nbins, dtype=np.float64)

    nuisanceHistos_up = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}
    nuisanceHistos_do = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}

    nuisance_signal_up = {}
    nuisance_signal_do = {}
    nuisance_signal_alt_up = {}
    nuisance_signal_alt_do = {}
    nuisance_bkg_up = {}
    nuisance_bkg_do = {}

    group_vals = {}
    group_vars = {}
    histograms = {}

    histogram_bkg = []
    histogram_stat_vars = []
    signals = []
    signals_alt = []
    backgrounds = []
    labels = []
    colors = []

    for plotName, p_cfg in plot_cfg.items():
        g_val = np.zeros(nbins, dtype=np.float64)
        g_var = np.zeros(nbins, dtype=np.float64)

        is_sig = p_cfg.get("isSignal", 0)
        if is_sig == 1:
            nuisance_signal_up[plotName] = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}
            nuisance_signal_do[plotName] = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}
        elif is_sig > 1:
            nuisance_signal_alt_up[plotName] = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}
            nuisance_signal_alt_do[plotName] = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}
        else:
            nuisance_bkg_up[plotName] = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}
            nuisance_bkg_do[plotName] = {n: np.zeros(nbins, dtype=np.float64) for n in active_nuisances}

        if "samples" in p_cfg:
            for sampleName in p_cfg["samples"]:
                s_cfg = plot_samples_cfg[sampleName]
                scale = s_cfg.get("scale", 1.0)
                if "cuts" in s_cfg and cutName in s_cfg["cuts"]:
                    scale = float(s_cfg["cuts"][cutName])
                scale2 = scale * scale

                nom_hname = f"histo_{sampleName}"

                # Accumulate nominal histograms across years
                for yr in df_year:
                    val, var = get_histo_arrays(yr, nom_hname)
                    g_val += val * scale
                    g_var += var * scale2

                    if "DATA" in sampleName or is_sig > 1:
                        continue

                    total_val += val * scale
                    total_var += var * scale2
                    if is_sig == 0:
                        totalBkg_val += val * scale
                        totalBkg_var += var * scale2

                # Accumulate nuisance variations (per-year definitions)
                for nuis_name in active_nuisances:
                    for yr in df_year:
                        val, _ = get_histo_arrays(yr, nom_hname)
                        nuis = active_by_year[yr].get(nuis_name)
                        if nuis is None:
                            up_arr = val * scale
                            do_arr = val * scale
                        elif nuis.get("type") == "lnN":
                            if "samples" in nuis:
                                values_str = nuis["samples"].get(sampleName, "1.0")
                            else:
                                values_str = nuis["value"]
                            if isinstance(values_str, (list, tuple)):
                                v_up, v_do = float(values_str[0]), float(values_str[1])
                            elif "/" in str(values_str):
                                v_do, v_up = map(float, str(values_str).split("/"))
                            else:
                                v_up = float(values_str)
                                v_do = 1.0 / v_up
                            up_arr = val * (v_up * scale)
                            do_arr = val * (v_do * scale)
                        else:
                            u, d = shape_variation(yr, sampleName, nuis_name, nuis)
                            up_arr = u * scale
                            do_arr = d * scale

                        if is_sig == 1:
                            nuisanceHistos_up[nuis_name] += up_arr
                            nuisanceHistos_do[nuis_name] += do_arr
                            nuisance_signal_up[plotName][nuis_name] += up_arr
                            nuisance_signal_do[plotName][nuis_name] += do_arr
                        elif is_sig > 1:
                            nuisance_signal_alt_up[plotName][nuis_name] += up_arr
                            nuisance_signal_alt_do[plotName][nuis_name] += do_arr
                        else:
                            nuisanceHistos_up[nuis_name] += up_arr
                            nuisanceHistos_do[nuis_name] += do_arr
                            nuisance_bkg_up[plotName][nuis_name] += up_arr
                            nuisance_bkg_do[plotName][nuis_name] += do_arr

        elif plotName == "DATA":
            for yr in df_year:
                val, var = get_histo_arrays(yr, "histo_DATA")
                g_val += val
                g_var += var

        # Handle blinding on DATA array directly
        if plotName == "DATA" and "blind" in var_cfg:
            if cutName in var_cfg["blind"]:
                blind_range = var_cfg["blind"][cutName]
                if blind_range == "full":
                    g_val[:] = 0.0
                    g_var[:] = 0.0
                elif isinstance(blind_range, (list, tuple)) and len(blind_range) == 2:
                    b0 = axis.index(blind_range[0])
                    b1 = axis.index(blind_range[1])
                    g_val[b0:b1 + 1] = 0.0
                    g_var[b0:b1 + 1] = 0.0
                elif isinstance(blind_range, (list, tuple)) and len(blind_range) > 2:
                    for iBin in blind_range:
                        idx = iBin - 1 if iBin > 0 else 0
                        g_val[idx] = 0.0
                        g_var[idx] = 0.0

        group_vals[plotName] = g_val
        group_vars[plotName] = g_var
        histograms[plotName] = make_hist_from_arrays(axis, g_val, g_var)

        if "DATA" not in plotName:
            if is_sig == 1:
                histogram_stat_vars.append(g_var)
                signals.append(plotName)
            elif is_sig > 1:
                signals_alt.append(plotName)
            else:
                histogram_stat_vars.append(g_var)
                histogram_bkg.append(histograms[plotName])
                backgrounds.append(plotName)
                labels.append(f"{p_cfg['nameHR']} [{np.round(np.sum(g_val), 1)}]")
                colors.append(p_cfg.get("color", p_cfg.get("color", "k")))

    # Reconstruct summary Hist objects
    histogram_total = make_hist_from_arrays(axis, total_val, total_var)
    histogram_totalBkg = make_hist_from_arrays(axis, totalBkg_val, totalBkg_var)
    hist_data = copy.deepcopy(histograms["DATA"])

    # Stack signals cleanly via numpy arrays
    histogram_sig = {}
    cum_sig_val = totalBkg_val.copy()
    cum_sig_var = totalBkg_var.copy()
    for signal in signals:
        cum_sig_val = cum_sig_val + group_vals[signal]
        cum_sig_var = cum_sig_var + group_vars[signal]
        histogram_sig[signal] = make_hist_from_arrays(axis, cum_sig_val, cum_sig_var)

    for signal in signals_alt:
        histogram_sig[signal] = make_hist_from_arrays(
            axis, totalBkg_val + group_vals[signal], totalBkg_var + group_vars[signal]
        )

    # Create Figure and Axes
    if brokenAxis:
        fig, (ax1, ax) = plt.subplots(
            2, 1, sharex=True, gridspec_kw={"height_ratios": [1, 1]}, figsize=(12, 12)
        )
        fig.subplots_adjust(hspace=0.01)
    else:
        fig, ax = plt.subplots()
        ax1 = None

    hep.cms.label("Preliminary", ax=ax, data=True, com=13.6, loc=0)
    hep.cms.lumitext(f"L = {lumi_label:.1f} $fb^{{-1}}$                    ", ax=ax)

    # Plot Backgrounds
    hep.histplot(histogram_bkg, stack=True, histtype="fill", ax=ax, color=colors, label=labels)
    if brokenAxis:
        hep.histplot(histogram_bkg, stack=True, histtype="fill", ax=ax1, color=colors, label=labels)

    # Plot Signals
    for signal in signals:
        col = plot_cfg[signal].get("color", plot_cfg[signal].get("color", "k"))
        histogram_sig[signal].plot1d(ax=ax, stack=False, histtype="step", xerr=True, yerr=0.0, color=col, zorder=4)
        if brokenAxis:
            histogram_sig[signal].plot1d(ax=ax1, stack=False, histtype="step", xerr=True, yerr=0.0, color=col, zorder=4)

    for signal in signals_alt:
        col = plot_cfg[signal].get("color", plot_cfg[signal].get("color", "k"))
        histogram_sig[signal].plot1d(
            ax=ax, stack=False, histtype="step", xerr=True, linestyle="dashed", yerr=0.0, color=col, zorder=4
        )
        if brokenAxis:
            histogram_sig[signal].plot1d(
                ax=ax1, stack=False, histtype="step", xerr=True, linestyle="dashed", yerr=0.0, color=col, zorder=4
            )

    # Plot Data with vectorized Poisson errors
    data_vals = group_vals["DATA"]
    data_var_do, data_var_up = get_poisson_errors_vectorized(data_vals)

    if plot_cfg["DATA"]["isBlind"] == 1:
        (hist_data * 0.0).plot1d(
            ax=ax, stack=False, histtype="errorbar", xerr=True, yerr=[data_var_do, data_var_up],
            color="k", label="Data", zorder=10
        )
        if brokenAxis:
            (hist_data * 0.0).plot1d(
                ax=ax1, stack=False, histtype="errorbar", xerr=True, yerr=[data_var_do, data_var_up],
                color="k", label="Data", zorder=10
            )
    else:
        data_sum = np.sum(data_vals)
        data_label = f"Data [{np.round(data_sum, 1)}]"
        hist_data.plot1d(
            ax=ax, stack=False, histtype="errorbar", xerr=True, yerr=[data_var_do, data_var_up],
            color="k", label=data_label, zorder=10
        )
        if brokenAxis:
            hist_data.plot1d(
                ax=ax1, stack=False, histtype="errorbar", xerr=True, yerr=[data_var_do, data_var_up],
                color="k", label=data_label, zorder=10
            )

    # Vectorized Total MC Uncertainty Band
    nuis_err2_up = np.sum(histogram_stat_vars, axis=0) if histogram_stat_vars else np.zeros(nbins)
    nuis_err2_do = nuis_err2_up.copy()

    for nuis_name in active_nuisances:
        up = nuisanceHistos_up[nuis_name]
        do = nuisanceHistos_do[nuis_name]
        up_is_up = up > total_val
        dup2 = np.square(up - total_val)
        ddo2 = np.square(do - total_val)
        nuis_err2_up += np.where(up_is_up, dup2, ddo2)
        nuis_err2_do += np.where(up_is_up, ddo2, dup2)

    nuis_err_up = np.sqrt(nuis_err2_up)
    nuis_err_do = np.sqrt(nuis_err2_do)

    for i in range(nbins):
        art = plt.Rectangle(
            [edges[i], total_val[i] - nuis_err_do[i]],
            bin_widths[i],
            nuis_err_up[i] + nuis_err_do[i],
            linewidth=0,
            fill=None,
            hatch="///",
            edgecolor="dimgray",
        )
        ax.add_artist(art)
        if brokenAxis:
            art2 = plt.Rectangle(
                [edges[i], total_val[i] - nuis_err_do[i]],
                bin_widths[i],
                nuis_err_up[i] + nuis_err_do[i],
                linewidth=0,
                fill=None,
                hatch="///",
                edgecolor="dimgray",
            )
            ax1.add_artist(art2)

    y_top = max(np.max(data_vals), np.max(total_val))
    if y_top == 0.0:
        y_top = 1.0
    ax.set_ylim([0, 2.5 * y_top])
    ax.set_xlim(edges[0], edges[-1])
    ax.set_ylabel("Events")

    total_mc_events = np.sum(total_val)
    total_mc_label = f"All MC [{np.round(total_mc_events, 1)}]"
    all_mc_patch = mpatches.Patch(
        fill=None, hatch="///", edgecolor="dimgray", linewidth=0.8, label=total_mc_label
    )

    # Style-specific subplots and saving
    if plotStyle == "c":
        ax.set_xlabel(root_to_mpl_label(var_cfg["xaxis"]))
        draw_legend(ax, histograms, plot_cfg, signals, all_mc_patch, total_mc_label)

        save_figure(fig, os.path.join(outDir, f"c_{cutName}_{variableName}"), formats)

        ax.set_ylim([0.1, 10000 * y_top])
        ax.set_yscale("log")
        save_figure(fig, os.path.join(outDir, f"log_c_{cutName}_{variableName}"), formats)

    elif plotStyle == "diff":
        ax.set_xlabel("")
        if brokenAxis:
            ax1.set_xlabel("")
            draw_legend(ax1, histograms, plot_cfg, signals, all_mc_patch, total_mc_label)
        else:
            draw_legend(ax, histograms, plot_cfg, signals, all_mc_patch, total_mc_label)

        ax.tick_params(axis="x", which="both", bottom=False, top=False, labelbottom=False)
        yhax = hep.append_axes(ax=ax, size=1.5, pad=0.3, position="bottom")
        yhax.set_xlim(edges[0], edges[-1])
        yhax.set_xlabel(root_to_mpl_label(var_cfg["xaxis"]))
        yhax.set_ylabel("Signal", loc="center")

        ymax = 0.0
        all_signals_diff = signals + signals_alt
        for signal in all_signals_diff:
            col = plot_cfg[signal].get("color", plot_cfg[signal].get("color", "k"))
            sig_vals = group_vals[signal]
            ymax = max(ymax, np.max(sig_vals))

            histograms[signal].plot1d(ax=yhax, histtype="step", color=col, yerr=0.0)

            s_err2_up = group_vars[signal].copy()
            s_err2_do = group_vars[signal].copy()
            is_alt = plot_cfg[signal].get("isSignal", 0) > 1

            for nuis_name in active_nuisances:
                up = nuisance_signal_alt_up[signal][nuis_name] if is_alt else nuisance_signal_up[signal][nuis_name]
                do = nuisance_signal_alt_do[signal][nuis_name] if is_alt else nuisance_signal_do[signal][nuis_name]
                up_is_up = up > sig_vals
                dup2 = np.square(up - sig_vals)
                ddo2 = np.square(do - sig_vals)
                s_err2_up += np.where(up_is_up, dup2, ddo2)
                s_err2_do += np.where(up_is_up, ddo2, dup2)

            s_err_up = np.sqrt(s_err2_up)
            s_err_do = np.sqrt(s_err2_do)

            for i in range(nbins):
                art = plt.Rectangle(
                    [edges[i], sig_vals[i] - s_err_do[i]],
                    bin_widths[i],
                    s_err_up[i] + s_err_do[i],
                    alpha=0.3,
                    facecolor=col,
                    color=None,
                )
                yhax.add_artist(art)

        yhax.set_ylim([0.0, 1.3 * ymax])

        diff_vals = data_vals - totalBkg_val
        thData_ratio = make_hist_from_arrays(axis, diff_vals, data_var_up ** 2)

        if plot_cfg["DATA"]["isBlind"] == 0:
            thData_ratio.plot1d(
                ax=yhax, stack=False, histtype="errorbar", xerr=True,
                yerr=[data_var_do, data_var_up], color="k", label="Data", zorder=10
            )

        save_figure(fig, os.path.join(outDir, f"cDiff_{cutName}_{variableName}"), formats)

        ax.set_ylim([0.1, 10000 * y_top])
        ax.set_yscale("log")
        save_figure(fig, os.path.join(outDir, f"log_cDiff_{cutName}_{variableName}"), formats)

    elif plotStyle == "sig":
        ax.set_xlabel("")
        if brokenAxis:
            ax1.set_xlabel("")
            draw_legend(ax1, histograms, plot_cfg, signals, all_mc_patch, total_mc_label)
        else:
            draw_legend(ax, histograms, plot_cfg, signals, all_mc_patch, total_mc_label)

        ax.tick_params(axis="x", which="both", bottom=False, top=False, labelbottom=False)
        yhax = hep.append_axes(ax=ax, size=1.5, pad=0.3, position="bottom")
        yhax.set_xlim(edges[0], edges[-1])
        yhax.set_xlabel(root_to_mpl_label(var_cfg["xaxis"]))
        yhax.set_ylabel("Signal", loc="center")

        bkg_stat_vars = [group_vars[b] for b in backgrounds]
        b_err2_up = np.sum(bkg_stat_vars, axis=0) if bkg_stat_vars else np.zeros(nbins)
        b_err2_do = b_err2_up.copy()

        for nuis_name in active_nuisances:
            up = nuisanceHistos_up[nuis_name]
            do = nuisanceHistos_do[nuis_name]
            up_is_up = up > total_val
            dup2 = np.square(up - total_val)
            ddo2 = np.square(do - total_val)
            b_err2_up += np.where(up_is_up, dup2, ddo2)
            b_err2_do += np.where(up_is_up, ddo2, dup2)

        b_err_up = np.where(total_val != 0.0, np.sqrt(b_err2_up), 0.0)
        b_err_do = np.where(total_val != 0.0, np.sqrt(b_err2_do), 0.0)

        for i in range(nbins):
            art = plt.Rectangle(
                [edges[i], -b_err_do[i]],
                bin_widths[i],
                b_err_up[i] + b_err_do[i],
                linewidth=0,
                fill=None,
                hatch="///",
                edgecolor="dimgray",
            )
            yhax.add_artist(art)

        ymax = 0.0
        for signal in histogram_sig:
            col = plot_cfg[signal].get("color", plot_cfg[signal].get("color", "k"))
            sig_vals = group_vals[signal]
            histograms[signal].plot1d(ax=yhax, histtype="step", color=col, yerr=0.0)
            ymax = max(ymax, np.max(sig_vals))

        yhax.set_ylim([0.0, 1.4 * ymax])

        diff_vals = data_vals - totalBkg_val
        thData_ratio = make_hist_from_arrays(axis, diff_vals, data_var_up ** 2)

        if plot_cfg["DATA"]["isBlind"] == 0:
            thData_ratio.plot1d(
                ax=yhax, stack=False, histtype="errorbar", xerr=True,
                yerr=[data_var_do, data_var_up], color="k", label="Data", zorder=10
            )

        save_figure(fig, os.path.join(outDir, f"cSig_{cutName}_{variableName}"), formats)

        ax.set_ylim([0.1, 10000 * y_top])
        ax.set_yscale("log")
        save_figure(fig, os.path.join(outDir, f"log_cSig_{cutName}_{variableName}"), formats)

    elif plotStyle == "ratio":
        ax.set_xlabel("")
        if brokenAxis:
            ax1.set_xlabel("")
            draw_legend(ax1, histograms, plot_cfg, signals, all_mc_patch, total_mc_label)
        else:
            draw_legend(ax, histograms, plot_cfg, signals, all_mc_patch, total_mc_label)

        ax.tick_params(axis="x", which="both", bottom=False, top=False, labelbottom=False)
        yhax = hep.append_axes(ax=ax, size=1.5, pad=0.3, position="bottom")
        yhax.set_xlim(edges[0], edges[-1])
        yhax.set_xlabel(root_to_mpl_label(var_cfg["xaxis"]))
        yhax.set_ylabel("Data/Expected", loc="center")

        pos_mask = total_val > 0.0
        ratio_vals = np.divide(data_vals, total_val, out=np.zeros_like(data_vals), where=pos_mask)
        ratio_var_up = np.divide(data_var_up, total_val, out=np.zeros_like(data_var_up), where=pos_mask)
        ratio_var_do = np.divide(data_var_do, total_val, out=np.zeros_like(data_var_do), where=pos_mask)

        thData_ratio = make_hist_from_arrays(axis, ratio_vals, ratio_var_up ** 2)

        if plot_cfg["DATA"]["isBlind"] == 0:
            thData_ratio.plot1d(
                ax=yhax, stack=False, histtype="errorbar", xerr=True,
                yerr=[ratio_var_do, ratio_var_up], color="k", label="Data", zorder=10
            )

        bkg_stat_vars = [group_vars[b] for b in backgrounds]
        r_err2_up = np.sum(bkg_stat_vars, axis=0) if bkg_stat_vars else np.zeros(nbins)
        r_err2_do = r_err2_up.copy()

        for nuis_name in active_nuisances:
            up = nuisanceHistos_up[nuis_name]
            do = nuisanceHistos_do[nuis_name]
            up_is_up = up > total_val
            dup2 = np.square(up - total_val)
            ddo2 = np.square(do - total_val)
            r_err2_up += np.where(up_is_up, dup2, ddo2)
            r_err2_do += np.where(up_is_up, ddo2, dup2)

        nonzero_mask = total_val != 0.0
        r_var_up = np.divide(np.sqrt(r_err2_up), total_val, out=np.zeros_like(total_val), where=nonzero_mask)
        r_var_do = np.divide(np.sqrt(r_err2_do), total_val, out=np.zeros_like(total_val), where=nonzero_mask)

        for i in range(nbins):
            art = plt.Rectangle(
                [edges[i], 1.0 - r_var_do[i]],
                bin_widths[i],
                r_var_up[i] + r_var_do[i],
                linewidth=0,
                fill=None,
                hatch="///",
                edgecolor="dimgray",
            )
            yhax.add_artist(art)

        yhax.set_ylim([0.5, 1.5])
        yhax.plot([edges[0], edges[-1]], [1, 1], color="k", linewidth=2, linestyle=":")

        save_figure(fig, os.path.join(outDir, f"cratio_{cutName}_{variableName}"), formats)

        if not brokenAxis:
            ax.set_ylim([0.1, 100000 * y_top])
            ax.set_yscale("log")
            save_figure(fig, os.path.join(outDir, f"log_cratio_{cutName}_{variableName}"), formats)

    plt.close(fig)


def year_of_file(fileName):
    """Year tag from the file name (basename first, then the full path)."""
    for text in (os.path.basename(fileName), fileName):
        for y_tag in YEAR_TAGS:
            if y_tag in text:
                return y_tag
    return None


def find_era_configs(fileName):
    """Walk up from an input file to the configuration folder that produced it."""
    d = os.path.dirname(os.path.abspath(fileName))
    while d not in ("/", ""):
        if os.path.isdir(os.path.join(d, "configs")) and os.path.isfile(os.path.join(d, "configuration.py")):
            return d
        d = os.path.dirname(d)
    return None


def nuisances_for_year(nuisances, yr):
    """Fallback when a year's own configuration is not found: keep the nuisances
    without a year in the name, or whose year tag is exactly this year."""
    out = {}
    for n, nu in nuisances.items():
        matched = ""
        for y_str in YEAR_TAGS:
            if y_str in nu.get("name", n):
                matched = y_str
                break
        if matched in ("", yr):
            out[n] = nu
    return out


def makePlots(
    samples,
    variables,
    nuisances,
    plot,
    cuts,
    lumi,
    onlyCut=[],
    plotStyle="c",
    inFile="",
    outDir="",
    onlyVar="",
    brokenAxis=False,
    brokenValue=-1,
    formats=["png", "pdf"],
    workers=1,
    lumiLabel=-1.0,
    cutAlias={},
):
    plotCuts = onlyCut if len(onlyCut) > 0 else cuts

    print("======================================")
    print("\n        MAKE PLOTS (CAT STYLE)\n")
    print("======================================")
    print("\nInput file(s):")
    print(inFile)
    print(f"Output formats: {formats}")

    os.makedirs(outDir, exist_ok=True)

    # Map input files to year tags once, and take nuisances and luminosity
    # from the configuration of each year when it can be found
    year_file_map = {}
    nuisances_by_year = {}
    lumi_by_year = {}
    for fileName in inFile:
        y_tag = year_of_file(fileName)
        if y_tag is None:
            print(f"Error: cannot determine the year of {fileName}")
            sys.exit(1)
        if y_tag in year_file_map:
            print(f"Error: two input files for year {y_tag}")
            sys.exit(1)
        year_file_map[y_tag] = fileName
        eraDir = find_era_configs(fileName)
        if eraDir is not None:
            g = {}
            ConfigLib.loadLatestPickle(os.path.join(eraDir, "configs"), g)
            nuisances_by_year[y_tag] = g["nuisances"]
            lumi_by_year[y_tag] = g["lumi"]
            print(f"Info: {y_tag}: {fileName} (nuisances and lumi from {eraDir})")
        else:
            nuisances_by_year[y_tag] = nuisances_for_year(nuisances, y_tag)
            lumi_by_year[y_tag] = lumi if len(inFile) == 1 else 0.0
            print(f"Warning: {y_tag}: configuration not found for {fileName}, using local nuisances")
    lumi_label = lumiLabel if lumiLabel > 0 else sum(lumi_by_year.values())
    print(f"Luminosity label: {lumi_label:.1f} fb-1")

    plot_cfg = copy.deepcopy(plot["groupPlot"])
    plot_cfg["DATA"] = plot["plot"]["DATA"]
    plot_samples_cfg = plot["plot"]

    if onlyVar != "":
        variables = {onlyVar: variables[onlyVar]}

    # Build task list of (cutName, variableName)
    tasks = [(cutName, varName) for cutName in plotCuts for varName in variables]

    if workers > 1 and len(tasks) > 1:
        print(f"Running {len(tasks)} plots across {workers} parallel workers...")
        with ProcessPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    process_single_plot,
                    cutName,
                    varName,
                    variables[varName],
                    plot_cfg,
                    plot_samples_cfg,
                    nuisances_by_year,
                    inFile,
                    year_file_map,
                    plotStyle,
                    outDir,
                    brokenAxis,
                    formats,
                    lumi_label,
                    cutAlias,
                )
                for cutName, varName in tasks
            ]
            for future in as_completed(futures):
                future.result()
    else:
        for cutName, varName in tasks:
            process_single_plot(
                cutName,
                varName,
                variables[varName],
                plot_cfg,
                plot_samples_cfg,
                nuisances_by_year,
                inFile,
                year_file_map,
                plotStyle,
                outDir,
                brokenAxis,
                formats,
                lumi_label,
                cutAlias,
            )


def main():
    parser = defaultParser()
    args = parser.parse_args()

    global cuts, plot
    configsFolder = "configs"
    ConfigLib.loadLatestPickle(os.path.abspath(configsFolder), globals())
    cuts = cuts["cuts"]
    subsamplesmap = utils.flatten_samples(samples)
    categoriesmap = utils.flatten_cuts(cuts)

    onlyCut = args.onlyCut
    onlyVar = args.onlyVar
    onlyPlot = args.onlyPlot
    outDir = args.outDir
    inFile = args.inFile
    brokenAxis = args.brokenAxis > 0.5
    brokenValue = args.brokenAxis
    formats = args.formats
    workers = args.workers

    if onlyPlot not in ["c", "ratio", "diff", "sig"]:
        print("Error: The only allowed plot styles are 'c', 'ratio', 'diff', or 'sig'")
        sys.exit(1)

    cuts_to_plot = [cutName for cutName in cuts if onlyCut in cutName]

    if not inFile:
        fileName = [f"{outputFolder}/{outputFile}"]
    else:
        fileName = ["".join(ff) for ff in inFile]

    makePlots(
        samples,
        variables,
        nuisances,
        plot,
        cuts,
        lumi,
        onlyCut=cuts_to_plot,
        plotStyle=onlyPlot,
        inFile=fileName,
        outDir=outDir,
        onlyVar=onlyVar,
        brokenAxis=brokenAxis,
        brokenValue=brokenValue,
        formats=formats,
        workers=workers,
        lumiLabel=args.lumi,
        cutAlias=dict(a.split("=", 1) for a in args.cutAlias),
    )


if __name__ == "__main__":
    main()
    print("DONE!")