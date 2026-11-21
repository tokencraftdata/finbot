"""Build the KDD submission (ACM acmart, anonymous review) from ../paper.md.

paper.md stays the one source of the text. This script turns its body into body.tex with
pandoc, maps the author-year citations to BibTeX keys in references.bib, and compiles
main.tex. Run from anywhere:
  python docs/papers/kdd-2027/latex/build.py           # body.tex and main.pdf
  python docs/papers/kdd-2027/latex/build.py --no-pdf  # body.tex only
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "paper.md"

# (pattern over the markdown, replacement); \s+ lets a citation wrap across lines.
CITATIONS = [
    (r"\(\*Moffatt v\. Air Canada\*,\s+2024\)", r"(\\emph{Moffatt v. Air Canada} \\citeyear{moffatt2024})"),
    (r"\(Hines et al\.,\s+2024\)", r"\\citep{hines2024spotlighting}"),
    (r"CaMeL \(Debenedetti et al\.,\s+2025\)", r"CaMeL \\citep{debenedetti2025camel}"),
    (r"Beurer-Kellner et al\.\s+\(2025\)", r"\\citet{beurerkellner2025design}"),
    (r"\(Casanueva et al\.,\s+2020\)", r"\\citep{casanueva2020efficient}"),
    (r"\(Wilson,\s+1927\)", r"\\citep{wilson1927probable}"),
    (r"\(pass\^k,\s+Yao et al\.,\s+2024\)", r"(pass\\textsuperscript{k}, \\citealp{yao2024taubench})"),
    (r"\(Russinovich et al\.,\s+2025\)", r"\\citep{russinovich2025crescendo}"),
    (r"\(RARR,\s+Gao et al\.,\s+2023;\s+CRITIC,\s+Gou et al\.,\s+2024\)",
     r"(RARR, \\citealp{gao2023rarr}; CRITIC, \\citealp{gou2024critic})"),
    (r"\(FActScore,\s+Min et al\.,\s+2023;\s+MiniCheck,\s+Tang et al\.,\s+2024;\s+Claimify,\s+"
     r"Metropolitansky and Larson,\s+2025\)",
     r"(FActScore, \\citealp{min2023factscore}; MiniCheck, \\citealp{tang2024minicheck}; "
     r"Claimify, \\citealp{metropolitansky2025claimify})"),
    (r"\(Mohri and Hashimoto,\s+2024\)", r"\\citep{mohri2024conformal}"),
    (r"\(Greshake et al\.,\s+2023\)", r"\\citep{greshake2023indirect}"),
    (r"\(InjecAgent,\s+Zhan et al\.,\s+2024\)", r"(InjecAgent, \\citealp{zhan2024injecagent})"),
    (r"\(PoisonedRAG,\s+Zou et al\.,\s+2025\)", r"(PoisonedRAG, \\citealp{zou2025poisonedrag})"),
    (r"\(Wallace et al\.,\s+2024\)", r"\\citep{wallace2024instruction}"),
    (r"\(arXiv:2605\.11039,\s+2026\)", r"\\citep{granularity2026}"),
    (r"\(Wang et al\.,\s+2026\)", r"\\citep{wang2026agentspec}"),
    (r"\(Zheng et al\.,\s+2023\)", r"\\citep{zheng2023judging}"),
    (r"\(Yao et al\.,\s+2024\)", r"\\citep{yao2024taubench}"),
    (r"\(Debenedetti et al\.,\s+2024\)", r"\\citep{debenedetti2024agentdojo}"),
    (r"Nasr et al\.\s+\(2025\)", r"\\citet{nasr2025attacker}"),
    (r"\(CFPB,\s+2023\)", r"\\citep{cfpb2023chatbots}"),
    (r"Cohen's kappa between", r"Cohen's kappa \\citep{cohen1960coefficient} between"),
]
LEFTOVER = re.compile(r"\b[A-Z][a-z]+ et al\.,?\s+\(?\d{4}|\([A-Z][^()]*,\s+\d{4}\)")


def markdown_body(text: str) -> tuple[str, str, str]:
    """Split paper.md into title, abstract and body, with citations mapped."""
    title = re.search(r"^# (.+)$", text, re.M).group(1).strip()
    abstract = re.search(r"^## Abstract\n(.+?)(?=^## )", text, re.M | re.S).group(1).strip()
    body = re.search(r"^## 1\. .+?(?=^## References)", text, re.M | re.S).group(0)
    body = re.sub(r"^(#{2,4}) \d+(?:\.\d+)*\.? ", r"\1 ", body, flags=re.M)  # numbering is LaTeX's job
    for pattern, replacement in CITATIONS:
        body, n = re.subn(pattern, replacement, body)
        if n == 0:
            raise SystemExit(f"citation pattern not found: {pattern}")
    if left := LEFTOVER.findall(body):
        raise SystemExit(f"unmapped citations: {left}")
    return title, abstract, body


def tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise SystemExit(f"{name} is required (apt install pandoc latexmk texlive-publishers)")
    return path


def pandoc(markdown: str) -> str:
    cmd = [tool("pandoc"), "-f", "markdown+raw_tex", "-t", "latex", "--wrap=preserve",
           "--shift-heading-level-by=-1", "--no-highlight"]
    out = subprocess.run(cmd, input=markdown, capture_output=True, text=True, check=True).stdout  # noqa: S603
    # Code listings are wider than one column: float them across both, like the tables.
    out = re.sub(r"(\\begin\{verbatim\}.*?\\end\{verbatim\})",
                 r"\\begin{figure*}\n\\footnotesize\n\1\n\\end{figure*}", out, flags=re.S)
    return tables(out)


def tables(tex: str) -> str:
    """pandoc writes longtable, which acmart's two columns cannot hold: use table* + tabular."""
    def one(match: re.Match) -> str:
        spec, inner = match.group(1), match.group(2)
        inner = re.sub(r"\\end(first)?head|\\endlastfoot|\\endfoot", "", inner)
        inner = inner.replace("\\bottomrule\\noalign{}", "", 1) + "\\bottomrule\n"
        inner = re.sub(r"\\caption\{.*?\}\\tabularnewline", "", inner)
        spec = "{" + spec.replace(r"\columnwidth", r"\textwidth").replace(r"\linewidth", r"\textwidth") + "}"
        return ("\\begin{table*}\n\\small\n\\begin{tabular}" + spec + inner.rstrip() +
                "\n\\end{tabular}\n\\end{table*}")
    return re.sub(r"\\begin\{longtable\}\[\]\{(.*?@\{\})\}\n(.*?)\\end\{longtable\}", one, tex, flags=re.S)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-pdf", action="store_true")
    args = parser.parse_args()
    title, abstract, body = markdown_body(SOURCE.read_text())
    (HERE / "title.tex").write_text(title + "\n")
    (HERE / "abstract.tex").write_text(pandoc(abstract))
    (HERE / "body.tex").write_text("% Generated by build.py from ../paper.md; edit paper.md instead.\n" + pandoc(body))
    if not args.no_pdf:
        cmd = [tool("latexmk"), "-pdf", "-interaction=nonstopmode", "-halt-on-error", "main.tex"]
        subprocess.run(cmd, cwd=HERE, check=True, capture_output=True)  # noqa: S603
        print(f"wrote {HERE / 'main.pdf'}")


if __name__ == "__main__":
    main()
