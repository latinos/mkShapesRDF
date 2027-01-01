#!/usr/bin/env python
"""
--------- mkMergeDatacards.py
Make the datacards of a combination of eras (e.g. Run 3), summing the histograms of the single eras.
No merge configuration is needed: samples, cuts, variables, structure, nuisances and input files are
taken from the latest compiled configuration (configs/*.pkl) of each era, as mkDatacards does.

Run it from the folder that contains the era folders (e.g. HWW/VBF_DF, with 2022/, 2022EE/, ...),
after the histograms of each era have been merged (mkShapesRDF -o 2):

    python mkMergeDatacards.py --outputDirDatacard MergeRun3/datacards_comb/myTag

- To use only some eras, cuts or variables:
    python mkMergeDatacards.py --eras 2022,2022EE --onlyCuts topcr_2j --onlyVariables events

How the nuisances are combined (they are matched by the name they have in the datacard):

- shape in at least one era: shape. The eras (or samples) without it enter with their nominal.
- lnN in all the eras: stays lnN. If its value is not the same in all the eras, the average weighted
  with the yields of the eras is used, separately for each process
  (use --shapeIfDifferent to turn these into shapes too, which is the exact treatment).
- lnN missing in at least one era: becomes a shape, with the lnN applied only to the eras that have it.
- rateParam: the merged processes can only have one normalization, so the parameters of the single eras
  (CMS_hww_Topnorm2j_2022, CMS_hww_Topnorm2j_2023, ...) become one (CMS_hww_Topnorm2j).
- autoMCStats: kept, acting on the statistical uncertainties of the summed histograms.

An asymmetric lnN "a/b" is read as down/up, as combine does.
"""
import argparse
import collections
import contextlib
import glob
import os
import re
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed

ERA_PATTERN = re.compile(r"^20\d\d[A-Za-z]*$")

# One nuisance acting on one sample of one era.
#   kind "lnN"  : down and up are the multiplicative factors
#   kind "shape": suffix is the suffix of the input histograms (without Up/Down)
Effect = collections.namedtuple("Effect", "kind down up suffix symmetrize")


def commaList(value):
    return [s.strip() for s in value.split(",") if s.strip()]


def defaultParser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "-i",
        "--inputDir",
        default=".",
        help="folder with the configuration folders of the single eras (default: .)",
    )
    parser.add_argument(
        "-e",
        "--eras",
        type=commaList,
        default=None,
        help="comma separated era folders to combine (default: all the 20XX* folders with a compiled configuration)",
    )
    parser.add_argument(
        "-o",
        "--outputDirDatacard",
        default="./datacards_comb",
        help="output directory (default: ./datacards_comb)",
    )
    parser.add_argument(
        "-c", "--onlyCuts", type=commaList, default=None, help="comma separated cuts"
    )
    parser.add_argument(
        "-v",
        "--onlyVariables",
        type=commaList,
        default=None,
        help="comma separated variables",
    )
    parser.add_argument(
        "-j", "--nJobs", type=int, default=8, help="parallel processes (default: 8)"
    )
    parser.add_argument(
        "--shapeIfDifferent",
        action="store_true",
        help="turn into shapes also the lnN present in all the eras but with different values",
    )
    return parser


# ----------------------------------------------------- configuration of one era ------------------------------


class Era:
    def __init__(self, inputDir, name):
        from mkShapesRDF.shapeAnalysis.ConfigLib import ConfigLib
        import mkShapesRDF.shapeAnalysis.latinos.LatinosUtils as utils

        self.name = name
        folder = os.path.join(os.path.abspath(inputDir), name)
        if not glob.glob(os.path.join(folder, "configs", "*.pkl")):
            raise RuntimeError(
                f"No compiled configuration in {folder}/configs, run mkShapesRDF -c 1"
            )

        config = {}
        with open(os.devnull, "w") as devnull, contextlib.redirect_stdout(devnull):
            ConfigLib.loadLatestPickle(os.path.join(folder, "configs"), config)

        self.tag = config["tag"]
        self.samples = config["samples"]
        self.cuts = config["cuts"]["cuts"]
        self.variables = config["variables"]
        self.structure = config["structure"]
        self.nuisances = config["nuisances"]
        self.inputFile = os.path.join(
            folder, config["outputFolder"], config["outputFile"]
        )
        if not os.path.isfile(self.inputFile):
            raise RuntimeError(f"Missing histograms of {name}: {self.inputFile}")

        # same preparation as in mkDatacards
        subsamplesmap = utils.flatten_samples(self.samples)
        categoriesmap = utils.flatten_cuts(self.cuts)
        utils.update_variables_with_categories(self.variables, categoriesmap)
        utils.update_nuisances_with_subsamples(self.nuisances, subsamplesmap)
        utils.update_nuisances_with_categories(self.nuisances, categoriesmap)

    def hasFolder(self, cut, variable):
        if cut not in self.cuts or variable not in self.variables:
            return False
        spec = self.variables[variable]
        return "cuts" not in spec or cut in spec["cuts"]

    def samplesInCut(self, cut):
        """samples of this era that enter the datacard of this cut"""
        return [
            s
            for s in self.samples
            if s in self.structure
            and cut not in self.structure[s].get("removeFromCuts", [])
        ]

    def scaleFactor(self, sample, cut):
        scale = self.structure[sample].get("scaleSampleForDatacard", 1.0)
        if isinstance(scale, dict):
            scale = scale.get(cut, 1.0)
        return float(scale)

    def effects(self, cut):
        """
        Constrained nuisances of this era in this cut.

        Returns ({name in the datacard: {sample: Effect}}, {name: group})
        """
        effects, groups = collections.OrderedDict(), {}
        processes = [
            s for s in self.samplesInCut(cut) if not self.structure[s]["isData"]
        ]

        for key, nuisance in self.nuisances.items():
            if key == "stat" or nuisance["type"] == "rateParam":
                continue
            if "cuts" in nuisance and cut not in nuisance["cuts"]:
                continue
            if nuisance["type"] not in ("lnN", "shape"):
                raise RuntimeError(
                    f"{self.name}: nuisance {key} has type {nuisance['type']}, which can't be merged"
                )

            name = nuisance["name"]
            if nuisance["type"] == "shape" and nuisance.get("skipCMS", 0) != 1:
                name = "CMS_" + name
            if nuisance.get("perRecoBin"):
                name += "_" + cut

            for sample in processes:
                restricted = nuisance.get("cuts_samples", {})
                if sample in restricted and cut not in restricted[sample]:
                    continue
                if nuisance.get("all") != 1 and sample not in nuisance.get(
                    "samples", {}
                ):
                    continue

                if nuisance["type"] == "lnN":
                    if nuisance.get("all") == 1:
                        value = nuisance["value"]
                    else:
                        value = nuisance["samples"][sample]
                    down, up = parseLnN(value)
                    effect = Effect("lnN", down, up, None, False)
                else:
                    if float(nuisance.get("AsLnN", 0)) >= 1.0:
                        raise RuntimeError(
                            f"{self.name}: nuisance {key} uses AsLnN, which is not supported in the merge"
                        )
                    effect = Effect(
                        "shape",
                        None,
                        None,
                        "_" + nuisance["name"],
                        bool(nuisance.get("symmetrize")),
                    )

                if sample in effects.setdefault(name, collections.OrderedDict()):
                    raise RuntimeError(
                        f"{self.name}: {name} is defined twice for {sample} in {cut}"
                    )
                effects[name][sample] = effect

            if name in effects and "group" in nuisance:
                groups[name] = nuisance["group"]

        return effects, groups

    def rateParams(self, cut):
        """{(name without the era, sample): initial value}"""
        params = collections.OrderedDict()
        for nuisance in self.nuisances.values():
            if nuisance["type"] != "rateParam":
                continue
            if "cuts" in nuisance and cut not in nuisance["cuts"]:
                continue
            name = re.sub(rf"_{re.escape(self.name)}(?=_|$)", "", nuisance["name"])
            for sample, value in nuisance["samples"].items():
                params[(name, sample)] = float(value)
        return params


def parseLnN(value):
    """(down, up) factors of a lnN written as "1.02" or "0.98/1.03" """
    if isinstance(value, (list, tuple)):
        down, up = value
    elif "/" in str(value):
        down, up = str(value).split("/")
    else:
        return 1.0 / float(value), float(value)
    return float(down), float(up)


def formatLnN(down, up):
    if abs(down * up - 1.0) < 1.0e-6:
        return "%.6g" % up
    return "%.6g/%.6g" % (down, up)


# ----------------------------------------------------- merge of one cut and variable -------------------------


def mergeStructure(eras, cut):
    """samples and structure of the combined datacard, checking that the eras agree"""
    samples, structure = collections.OrderedDict(), collections.OrderedDict()
    for era in eras:
        for sample in era.samplesInCut(cut):
            entry = {k: era.structure[sample][k] for k in ("isSignal", "isData")}
            if structure.setdefault(sample, entry) != entry:
                raise RuntimeError(
                    f"{sample} is not the same kind of process in all the eras (see structure.py)"
                )
            samples[sample] = {}
    return samples, structure


def mergeOne(eras, cut, variable, outputDir, shapeIfDifferent, tmpRoot):
    """make the combined datacard of one cut and variable, returns a summary"""
    import ROOT

    ROOT.gROOT.SetBatch(True)
    ROOT.gErrorIgnoreLevel = ROOT.kWarning
    ROOT.TH1.SetDefaultSumw2(True)
    ROOT.TH1.AddDirectory(False)

    summary = {"lnN": {}, "converted": {}, "missing": []}
    samples, structure = mergeStructure(eras, cut)
    processes = [s for s in samples if not structure[s]["isData"]]
    effects, groups = {}, {}
    for era in eras:
        effects[era.name], g = era.effects(cut)
        groups.update(g)

    files = {era.name: ROOT.TFile.Open(era.inputFile, "READ") for era in eras}
    folder = f"{cut}/{variable}"

    def read(era, sample, suffix=""):
        histo = files[era.name].Get(f"{folder}/histo_{sample}{suffix}")
        if not histo:
            return None
        scale = era.scaleFactor(sample, cut)
        if scale != 1.0:
            histo.Scale(scale)
        return histo

    # nominal histograms of each era
    nominal = {s: collections.OrderedDict() for s in samples}
    for era in eras:
        for sample in era.samplesInCut(cut):
            histo = read(era, sample)
            if histo is None:
                raise RuntimeError(
                    f"{folder}/histo_{sample} not found in {era.inputFile}"
                )
            if era.structure[sample].get("removeStatUnc"):
                for iBin in range(histo.GetNcells()):
                    histo.SetBinError(iBin, 0.0)
            nominal[sample][era.name] = histo

    workDir = tempfile.mkdtemp(prefix=f"{cut}_{variable}_", dir=tmpRoot)
    mergedFile = os.path.join(workDir, "merged.root")
    out = ROOT.TFile.Open(mergedFile, "RECREATE")
    out.mkdir(folder)
    out.cd(folder)

    def writeSum(histos, name):
        total = histos[0].Clone(name)
        for histo in histos[1:]:
            if histo.GetNcells() != total.GetNcells():
                raise RuntimeError(f"{folder}: the eras have a different binning")
            total.Add(histo)
        total.Write()

    for sample in samples:
        writeSum(list(nominal[sample].values()), f"histo_{sample}")

    def varied(era, sample, effect):
        """(down, up) histograms of one era"""
        nom = nominal[sample][era.name]
        if effect is None:
            return nom, nom
        if effect.kind == "lnN":
            down, up = nom.Clone(), nom.Clone()
            down.Scale(effect.down)
            up.Scale(effect.up)
            return down, up
        down = read(era, sample, effect.suffix + "Down")
        up = read(era, sample, effect.suffix + "Up")
        # like mkDatacards, use the nominal if a variation is missing
        if down is None or up is None:
            summary["missing"].append(f"{era.name} {folder} {sample}{effect.suffix}")
            down = nom if down is None else down
            up = nom if up is None else up
        if effect.symmetrize:
            half = up.Clone()
            half.Add(down, -1.0)
            half.Scale(0.5)
            up, down = nom.Clone(), nom.Clone()
            up.Add(half)
            down.Add(half, -1.0)
        return down, up

    # constrained nuisances
    nuisances = collections.OrderedDict()
    names = collections.OrderedDict((n, None) for era in eras for n in effects[era.name])
    for name in names:
        # effect of each era with the sample, None if the nuisance doesn't act on it
        bySample = collections.OrderedDict()
        for sample in processes:
            perEra = collections.OrderedDict(
                (era, effects[era.name].get(name, {}).get(sample))
                for era in eras
                if era.name in nominal[sample]
            )
            if any(e is not None for e in perEra.values()):
                bySample[sample] = perEra

        allEffects = [e for perEra in bySample.values() for e in perEra.values()]
        hasShape = any(e is not None and e.kind == "shape" for e in allEffects)
        inAllEras = all(name in effects[era.name] for era in eras) and all(
            e is not None for e in allEffects
        )
        sameValue = all(
            len({(e.down, e.up) for e in perEra.values() if e is not None}) == 1
            for perEra in bySample.values()
        )

        entry = {"name": name, "samples": collections.OrderedDict()}
        if name in groups:
            entry["group"] = groups[name]

        if not hasShape and inAllEras and (sameValue or not shapeIfDifferent):
            entry["type"] = "lnN"
            for sample, perEra in bySample.items():
                values = [(e.down, e.up) for e in perEra.values()]
                if len(set(values)) == 1:
                    down, up = values[0]
                else:
                    weights = [nominal[sample][e.name].Integral() for e in perEra]
                    if min(weights) < 0 or sum(weights) <= 0:
                        weights = [1.0] * len(values)
                    down, up = (
                        sum(w * v[i] for w, v in zip(weights, values)) / sum(weights)
                        for i in (0, 1)
                    )
                entry["samples"][sample] = formatLnN(down, up)
            if not sameValue:
                summary["lnN"][name] = dict(entry["samples"])
        else:
            entry["type"] = "shape"
            entry["skipCMS"] = 1  # the name is already the final one
            for sample, perEra in bySample.items():
                pairs = [varied(era, sample, e) for era, e in perEra.items()]
                out.cd(folder)
                writeSum([p[0] for p in pairs], f"histo_{sample}_{name}Down")
                writeSum([p[1] for p in pairs], f"histo_{sample}_{name}Up")
                entry["samples"][sample] = ["1", "1"]
            if any(e is not None and e.kind == "lnN" for e in allEffects):
                summary["converted"][name] = [
                    era.name for era in eras if name in effects[era.name]
                ]
        nuisances[name] = entry

    out.Close()
    for f in files.values():
        f.Close()

    # MC statistics
    stats = [era.nuisances.get("stat") for era in eras]
    if any(s is not None for s in stats):
        first = stats[0]
        if any(s != first for s in stats) or first["type"] != "auto":
            raise RuntimeError(
                "The stat nuisance must be autoMCStats, with the same settings in all the eras"
            )
        nuisances["stat"] = first

    # free normalizations
    rateParams = [era.rateParams(cut) for era in eras]
    for (name, sample), value in {k: v for p in rateParams for k, v in p.items()}.items():
        if sample not in processes:
            continue
        if any(p.get((name, sample)) != value for p in rateParams):
            raise RuntimeError(
                f"The rateParam {name} of {sample} in {cut} is not in all the eras with the same value"
            )
        nuisances[f"rateParam_{name}_{sample}"] = {
            "name": name,
            "type": "rateParam",
            "samples": {sample: value},
        }

    # write the datacard with the same code as for the single eras
    import mkShapesRDF.shapeAnalysis.latinos.mkDatacards as mkDatacards

    mkDatacards.structure = structure  # makeDatacards reads it as a global
    factory = mkDatacards.DatacardFactory()
    with open(os.path.join(workDir, "log.txt"), "w") as log:
        with contextlib.redirect_stdout(log):
            factory.makeDatacards(
                mergedFile,
                os.path.join(workDir, "cards"),
                {variable: {}},
                {cut: {}},
                samples,
                structure,
                nuisances,
            )
    destination = os.path.join(outputDir, cut, variable)
    if os.path.isdir(destination):
        shutil.rmtree(destination)
    source = os.path.join(workDir, "cards", cut, variable)
    shutil.copytree(source, destination)
    # network filesystems can lose a file without any error
    for path, _, fileNames in os.walk(source):
        for fileName in fileNames:
            made = os.path.join(path, fileName)
            copied = os.path.join(destination, os.path.relpath(made, source))
            if (
                not os.path.isfile(copied)
                or os.path.getsize(copied) != os.path.getsize(made)
            ):
                raise RuntimeError(f"{copied} was not written correctly")
    shutil.rmtree(workDir)
    return summary


# ----------------------------------------------------- main --------------------------------------------------


def main():
    opt = defaultParser().parse_args()

    names = opt.eras
    if names is None:
        names = sorted(
            d
            for d in os.listdir(opt.inputDir)
            if ERA_PATTERN.match(d)
            and glob.glob(os.path.join(opt.inputDir, d, "configs", "*.pkl"))
        )
    if len(names) < 2:
        sys.exit(f"At least two eras are needed, found {names} in {opt.inputDir}")

    eras = [Era(opt.inputDir, name) for name in names]
    print("Eras to combine:")
    for era in eras:
        print(f"  {era.name:10s} {era.tag:40s} {era.inputFile}")

    # cuts and variables, which have to be the same in all the eras
    folders = {
        era.name: [
            (c, v) for c in era.cuts for v in era.variables if era.hasFolder(c, v)
        ]
        for era in eras
    }
    tasks = folders[eras[0].name]
    for era in eras[1:]:
        difference = set(tasks) ^ set(folders[era.name])
        if difference:
            sys.exit(
                f"{eras[0].name} and {era.name} have different cuts/variables: {sorted(difference)}"
            )
    for requested, index in ((opt.onlyCuts, 0), (opt.onlyVariables, 1)):
        if requested:
            unknown = set(requested) - {t[index] for t in tasks}
            if unknown:
                sys.exit(f"Unknown cuts/variables: {sorted(unknown)}")
            tasks = [t for t in tasks if t[index] in requested]

    outputDir = os.path.abspath(opt.outputDirDatacard)
    os.makedirs(outputDir, exist_ok=True)
    print(f"\nMaking {len(tasks)} datacards in {outputDir}")

    lnN, converted, missing = {}, {}, []
    tmpRoot = tempfile.mkdtemp(prefix="mkMergeDatacards_")
    try:
        with ProcessPoolExecutor(max_workers=max(1, opt.nJobs)) as executor:
            futures = {
                executor.submit(
                    mergeOne, eras, c, v, outputDir, opt.shapeIfDifferent, tmpRoot
                ): (c, v)
                for c, v in tasks
            }
            for future in as_completed(futures):
                summary = future.result()  # re-raises exceptions
                print("  done", "/".join(futures[future]), flush=True)
                converted.update(summary["converted"])
                missing += summary["missing"]
                for name, values in summary["lnN"].items():
                    lnN.setdefault(name, []).extend(values.values())
    finally:
        shutil.rmtree(tmpRoot, ignore_errors=True)

    print("\nlnN turned into shapes:" + ("" if converted else " none"))
    for name, present in converted.items():
        print(f"  {name}: defined in {', '.join(present)}")
    if lnN:
        print("lnN with different values in the eras, averaged with the yields:")
        for name, values in lnN.items():
            up = [parseLnN(v)[1] for v in values]
            print(f"  {name}: {min(up):.4f} - {max(up):.4f}")
    if missing:
        print(f"WARNING: {len(missing)} missing variations, nominal used:")
        for line in sorted(missing)[:20]:
            print("  " + line)


if __name__ == "__main__":
    main()
