# Signal-to-Campaign

A local workbench that turns a product brief and approved facts into editable
drafts for LinkedIn, X, Instagram, and Facebook. Review the evidence, revise the
copy, and export a structured draft pack. The scheduling workflow simulates
delivery; this project does not publish to social platforms.

## Run locally

Requires Python 3.11 or newer. The default demo has no third-party Python
dependencies, needs no credentials, and uses fictional products and fixed
templates.

    python -m stc.server --init-demo

Open <http://127.0.0.1:8765>. Pick a brief, generate the four drafts, review
the sources and platform checks, then edit or export. Scheduling requires
approval of the exact reviewed version; export alone is not approval.

## What is in this snapshot?

- The Python workflow, local browser interface, and automated tests.
- A synthetic corpus: 12 fictional products, 60 briefs, 180 evidence passages,
  and 480 platform-specific required-fact rows.
- Archived numerical summaries and a reproducible local evaluation. The
  snapshots in [experiments/final](experiments/final) describe the course run,
  not live campaigns. This copy does not contain the private evaluation
  materials or a production deployment.

## Reproduce the public evaluation

Run from a fresh checkout, without setting an optional model or embedding
backend. Use a new experiment path for a repeat run.

    python -m unittest discover -s tests
    python -m stc.evaluation freeze --directory runtime/public-run
    python -m stc.evaluation generate --directory runtime/public-run
    python scripts/final_evaluation.py
    python scripts/check_billing_period.py

New artifacts are written to the ignored runtime directory. The new run uses
the current checker; archived counts from the earlier checker are retained as
historical evidence. Wall times will vary. Optional Flask tests can be enabled
by installing the dependencies in requirements-hosted.txt.

## Findings

- All 960 frozen channel drafts passed the implemented structural checks.
  Several conditions produced identical text, so this does not establish a
  quality or editing-time improvement.
- The approved source was in the top three for 32 of 40 held-out briefs.
  Composite theme ranking recovered the named theme at rank one for 14 of 40,
  versus 40 of 40 using relevance alone on this fixture.
- The revised gate caught all eight original corruption types but missed every
  monthly-to-yearly billing-period substitution in the separate 160-draft
  probe. Human source review is still needed.
